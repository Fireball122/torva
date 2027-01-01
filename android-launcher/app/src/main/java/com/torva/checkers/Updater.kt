package com.torva.checkers

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.security.MessageDigest
import java.util.Calendar
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Installs the app version published on the server. Android itself refuses a package signed with another key, so the
 * checksum only has to catch a broken download.
 */
object Updater {
    private const val TAG = "TorvaUpdate"
    private const val PREFS = "torva_update"
    private const val KEY_FAILED = "failed_code"
    private const val MAX_BYTES = 200L * 1024 * 1024
    private const val EXTRA_CODE = "code"

    private val busy = AtomicBoolean(false)
    private val executor = Executors.newSingleThreadExecutor { Thread(it, "torva-update").apply { isDaemon = true } }
    private val client = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .build()

    private class Release(val code: Int, val name: String, val sha256: String, val url: String)

    fun safeToRestart(context: Context): Boolean {
        val now = System.currentTimeMillis() / 1000.0
        val next = LocalTimerStore(context).all().map { it.fireAt - now }.filter { it > 0 }.minOrNull()
        return DeviceRules.safeToRestart(AlarmPlayer.currentAlarmId() != null, next)
    }

    /** `asked`: somebody wants it now, so the hour does not matter and a problem is worth telling. */
    fun check(context: Context, asked: Boolean) {
        val app = context.applicationContext
        if (!asked && !DeviceControl.isOwner(app)) return
        if (!busy.compareAndSet(false, true)) return
        executor.execute {
            try {
                update(app, asked)
            } catch (e: Exception) {
                Log.w(TAG, "update failed", e)
                if (asked) report(e.message ?: "something went wrong")
            } finally {
                busy.set(false)
            }
        }
    }

    private fun update(app: Context, asked: Boolean) {
        val release = latest(app)
        if (release == null || release.code <= BuildConfig.VERSION_CODE) {
            if (asked) report("there is no newer version")
            return
        }
        val failed = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getInt(KEY_FAILED, 0)
        val hour = Calendar.getInstance().get(Calendar.HOUR_OF_DAY)
        if (!asked && !DeviceRules.installsByItself(true, hour, BuildConfig.VERSION_CODE, release.code, failed)) return
        val apk = File(app.cacheDir, "update.apk")
        try {
            download(app, release, apk)
            // Asked again here: an alarm may have started during the download.
            if (!safeToRestart(app)) throw IOException("an alarm or timer is about to go off")
            install(app, release, apk)
        } finally {
            apk.delete()
        }
    }

    private fun url(app: Context, path: String) = KioskConfig.httpUrl(app).trimEnd('/') + "/" + path.trimStart('/')

    private fun latest(app: Context): Release? {
        client.newCall(Request.Builder().url(url(app, "/api/device/app")).build()).execute().use { response ->
            if (response.code == 404) return null // nothing published
            val body = response.body
            if (!response.isSuccessful || body == null) throw IOException("the server answered ${response.code}")
            val obj = JSONObject(body.string())
            return Release(
                obj.getInt("version_code"), obj.getString("version_name"), obj.getString("sha256"), obj.getString("url")
            )
        }
    }

    private fun download(app: Context, release: Release, target: File) {
        val digest = MessageDigest.getInstance("SHA-256")
        client.newCall(Request.Builder().url(url(app, release.url)).build()).execute().use { response ->
            val body = response.body
            if (!response.isSuccessful || body == null) throw IOException("the download answered ${response.code}")
            var total = 0L
            target.outputStream().use { out ->
                val input = body.byteStream()
                val buffer = ByteArray(64 * 1024)
                while (true) {
                    val n = input.read(buffer)
                    if (n < 0) break
                    total += n
                    if (total > MAX_BYTES) throw IOException("the download is too large")
                    digest.update(buffer, 0, n)
                    out.write(buffer, 0, n)
                }
            }
        }
        val actual = digest.digest().joinToString("") { "%02x".format(it) }
        if (!actual.equals(release.sha256, ignoreCase = true)) throw IOException("the download was damaged")
    }

    private fun install(app: Context, release: Release, apk: File) {
        val installer = app.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(app.packageName)
            setSize(apk.length())
        }
        val id = installer.createSession(params)
        try {
            installer.openSession(id).use { session ->
                session.openWrite("torva.apk", 0, apk.length()).use { out ->
                    apk.inputStream().use { it.copyTo(out) }
                    session.fsync(out)
                }
                val result = Intent(app, InstallResultReceiver::class.java).putExtra(EXTRA_CODE, release.code)
                var flags = PendingIntent.FLAG_UPDATE_CURRENT
                if (Build.VERSION.SDK_INT >= 31) flags = flags or PendingIntent.FLAG_MUTABLE // Android adds the outcome
                Log.i(TAG, "installing ${release.name} (${release.code})")
                session.commit(PendingIntent.getBroadcast(app, id, result, flags).intentSender)
            }
        } catch (e: Exception) {
            runCatching { installer.abandonSession(id) }
            throw e
        }
    }

    fun onResult(context: Context, intent: Intent) {
        val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)
        if (status == PackageInstaller.STATUS_SUCCESS) return
        if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
            // Not the device owner: Android asks on the screen, which the kiosk would hide.
            @Suppress("DEPRECATION")
            val question = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT) ?: return
            MainActivity.instance?.unlockFor("update", question)
            return
        }
        val why = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "status $status"
        Log.w(TAG, "install refused: $why")
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit().putInt(KEY_FAILED, intent.getIntExtra(EXTRA_CODE, 0)).apply()
        report("Android refused it")
    }

    private fun report(problem: String) {
        KioskService.instance?.reportProblem("update_app", problem)
    }
}

class InstallResultReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) = Updater.onResult(context, intent)
}
