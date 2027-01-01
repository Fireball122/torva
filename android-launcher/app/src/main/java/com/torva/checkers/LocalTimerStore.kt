package com.torva.checkers

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/** Persistent local timers/alarms mirrored from the server for offline alarms. */
data class LocalTimer(
    val id: String,
    val label: String,
    val kind: String,
    val totalSeconds: Int,
    val fireAt: Double,
    val repeatDaily: Boolean,
    val volumeLevel: Int? = null,
    val ascending: Boolean = false,
    val ascendingStart: Int = 2,
    val ascendingMax: Int = 9,
    val ascendingStepSec: Int = 60,
    val media: JSONObject? = null,
    val cacheUrl: String = ""
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("id", id)
        put("label", label)
        put("kind", kind)
        put("total_seconds", totalSeconds)
        put("fire_at", fireAt)
        put("repeat_daily", repeatDaily)
        put("volume_level", volumeLevel ?: JSONObject.NULL)
        put("ascending", ascending)
        put("ascending_start", ascendingStart)
        put("ascending_max", ascendingMax)
        put("ascending_step_sec", ascendingStepSec)
        put("media", media ?: JSONObject.NULL)
        if (cacheUrl.isNotBlank()) put("cache_url", cacheUrl)
    }

    fun remainingSeconds(): Int = maxOf(0, (fireAt - System.currentTimeMillis() / 1000.0).toInt())

    fun mediaTitle(): String =
        media?.optString("title", "")?.takeIf { it.isNotBlank() }
            ?: media?.optString("query", "")?.takeIf { it.isNotBlank() }
            ?: ""

    companion object {
        fun fromJson(obj: JSONObject): LocalTimer {
            val mediaObj: JSONObject? = obj.optJSONObject("media")
                ?: obj.optString("media_json", "").takeIf { it.isNotBlank() }?.let { raw ->
                    runCatching { JSONObject(raw) }.getOrNull()
                }
            val cache = mediaObj?.optString("cache_url", "")?.takeIf { it.isNotBlank() }
                ?: obj.optString("cache_url", "")
            val volume = if (obj.has("volume_level") && !obj.isNull("volume_level")) obj.optInt("volume_level", 5) else null
            return LocalTimer(
                id = obj.optString("id", UUID.randomUUID().toString().take(8)),
                label = obj.optString("label", if (obj.optString("kind") == "alarm") "Alarm" else "Timer"),
                kind = obj.optString("kind", "timer"),
                totalSeconds = obj.optInt("total_seconds", obj.optInt("duration_seconds", 0)),
                fireAt = obj.optDouble("fire_at", 0.0),
                repeatDaily = obj.optBoolean("repeat_daily", false),
                volumeLevel = volume,
                ascending = obj.optBoolean("ascending", false),
                ascendingStart = obj.optInt("ascending_start", 2),
                ascendingMax = obj.optInt("ascending_max", 9),
                ascendingStepSec = obj.optInt("ascending_step_sec", 60),
                media = mediaObj,
                cacheUrl = cache
            )
        }
    }
}

/** Downloads and manages offline alarm MP3s under filesDir/alarm_cache with a 50 MB LRU cap. */
object AlarmCacheManager {
    const val MAX_BYTES: Long = 50L * 1024L * 1024L
    private const val DIR_NAME = "alarm_cache"
    private val lock = Any()
    private val client = OkHttpClient.Builder()
        .connectTimeout(6, TimeUnit.SECONDS)
        .readTimeout(35, TimeUnit.SECONDS)
        .build()
    private val executor = Executors.newSingleThreadExecutor { runnable ->
        Thread(runnable, "torva-alarm-cache").apply { isDaemon = true }
    }

    fun cacheDir(context: Context): File =
        File(context.applicationContext.filesDir, DIR_NAME).apply { mkdirs() }

    fun safeId(id: String): String = id.replace(Regex("[^A-Za-z0-9._-]"), "_")

    fun fileFor(context: Context, id: String): File =
        File(cacheDir(context), "${safeId(id)}.mp3")

    fun delete(context: Context, id: String) {
        synchronized(lock) {
            runCatching { fileFor(context, id).delete() }
        }
    }

    fun sync(context: Context, timers: List<LocalTimer>) {
        val app = context.applicationContext
        val wanted = timers
            .filter { it.kind == "alarm" && it.cacheUrl.isNotBlank() }
            .associateBy { it.id }
        val activeId = AlarmPlayer.currentAlarmId()
        synchronized(lock) {
            val dir = cacheDir(app)
            val wantedNames = wanted.keys.map { "${safeId(it)}.mp3" }.toSet()
            dir.listFiles()?.forEach { file ->
                if (!file.isFile) return@forEach
                val known = file.name in wantedNames || file.name == "${safeId(activeId ?: "")}.mp3"
                if (!known) {
                    runCatching { file.delete() }
                }
            }
        }
        for (timer in wanted.values) {
            val target = fileFor(app, timer.id)
            if (target.isFile && target.length() > 0L) {
                target.setLastModified(System.currentTimeMillis())
            } else {
                download(app, timer)
            }
        }
        enforceCap(app, activeId)
    }

    private fun download(context: Context, timer: LocalTimer) {
        val app = context.applicationContext
        val id = timer.id
        val target = fileFor(app, id)
        if (target.isFile && target.length() > 0L) return
        executor.execute {
            if (target.isFile && target.length() > 0L) return@execute
            if (fetch(app, timer.cacheUrl, target)) {
                synchronized(lock) { target.setLastModified(System.currentTimeMillis()) }
            }
            enforceCap(app, AlarmPlayer.currentAlarmId())
        }
    }

    private fun serverUrl(context: Context, raw: String): String {
        val path = raw.trim()
        if (path.startsWith("http://") || path.startsWith("https://")) return path
        return KioskConfig.httpUrl(context).trimEnd('/') + (if (path.startsWith("/")) path else "/$path")
    }

    /** Blocking download; `target` appears only when the whole body arrived. */
    fun fetch(context: Context, url: String, target: File): Boolean {
        val tmp = File(target.parentFile, "${target.nameWithoutExtension}.tmp")
        return try {
            client.newCall(Request.Builder().url(serverUrl(context, url)).build()).execute().use { response ->
                val body = response.body
                if (!response.isSuccessful || body == null) return false
                tmp.outputStream().use { out -> body.byteStream().use { input -> input.copyTo(out) } }
            }
            if (tmp.length() <= 0L) return false
            synchronized(lock) {
                if (target.exists()) target.delete()
                if (!tmp.renameTo(target)) tmp.copyTo(target, overwrite = true)
            }
            true
        } catch (e: Exception) {
            Log.w("TorvaAlarm", "download failed: ${e.message}")
            false
        } finally {
            if (tmp.exists()) tmp.delete()
        }
    }

    /** Server paths of the songs that follow an alarm's own song; empty when the server cannot be asked. */
    fun mix(context: Context, itemId: String): List<String> = try {
        val url = serverUrl(context, "/api/alarms/mix/$itemId")
        client.newCall(Request.Builder().url(url).build()).execute().use { response ->
            val tracks = response.body?.takeIf { response.isSuccessful }?.let { JSONObject(it.string()).optJSONArray("tracks") }
            (0 until (tracks?.length() ?: 0)).map { tracks!!.getString(it) }
        }
    } catch (e: Exception) {
        Log.w("TorvaAlarm", "mix unavailable: ${e.message}")
        emptyList()
    }

    private fun enforceCap(context: Context, protectedId: String?) {
        val protectedName = protectedId?.let { "${safeId(it)}.mp3" }
        synchronized(lock) {
            val files = cacheDir(context).listFiles()
                ?.filter { it.isFile && (it.name.endsWith(".mp3") || it.name.endsWith(".tmp")) }
                ?.sortedBy { it.lastModified() }
                ?.toMutableList()
                ?: return
            var total = files.sumOf { it.length() }
            if (total <= MAX_BYTES) return
            // First drop stale temp files, then LRU mp3 files (never the actively playing alarm).
            for (file in files.toList()) {
                if (file.name.endsWith(".tmp")) {
                    val len = file.length()
                    if (file.delete()) {
                        total -= len
                        files.remove(file)
                    }
                }
            }
            val iter = files.sortedBy { it.lastModified() }.iterator()
            while (total > MAX_BYTES && iter.hasNext()) {
                val file = iter.next()
                if (file.name == protectedName) continue
                val len = file.length()
                if (file.delete()) total -= len
            }
        }
    }
}

class LocalTimerStore(private val context: Context) {
    private val prefs = context.getSharedPreferences("torva_local_timers", Context.MODE_PRIVATE)

    fun all(): List<LocalTimer> {
        val raw = prefs.getString("timers", "[]") ?: "[]"
        return try {
            val arr = JSONArray(raw)
            (0 until arr.length()).mapNotNull { i ->
                arr.optJSONObject(i)?.let { runCatching { LocalTimer.fromJson(it) }.getOrNull() }
            }
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun saveAll(list: List<LocalTimer>) {
        val arr = JSONArray()
        list.forEach { arr.put(it.toJson()) }
        prefs.edit().putString("timers", arr.toString()).apply()
    }

    fun replaceFromServer(serverArray: JSONArray?): List<LocalTimer> {
        if (serverArray == null) return all()
        val out = ArrayList<LocalTimer>()
        for (i in 0 until serverArray.length()) {
            val obj = serverArray.optJSONObject(i) ?: continue
            runCatching { LocalTimer.fromJson(obj) }.getOrNull()?.let { out.add(it) }
        }
        // An alarm the server no longer lists was cancelled. rescheduleAll() only schedules what it is given, so
        // without this the old AlarmManager entry survives and the alarm still rings (found 2026-12-18).
        val keep = out.map { it.id }.toSet()
        all().filter { it.id !in keep }.forEach { stale ->
            cancel(stale.id)
            // A ringing alarm reopens its song between follow-on songs; sync() removes the file once it stops.
            if (stale.id != AlarmPlayer.currentAlarmId()) AlarmCacheManager.delete(context, stale.id)
        }
        saveAll(out)
        rescheduleAll(out)
        AlarmCacheManager.sync(context, out)
        return out
    }

    fun upsert(timer: LocalTimer) {
        val list = all().filterNot { it.id == timer.id }.toMutableList()
        list.add(timer)
        saveAll(list)
        schedule(timer)
        if (timer.kind == "alarm" && timer.cacheUrl.isNotBlank()) {
            AlarmCacheManager.sync(context, list)
        }
    }

    fun remove(id: String, deleteCache: Boolean = true) {
        cancel(id)
        saveAll(all().filterNot { it.id == id })
        if (deleteCache) AlarmCacheManager.delete(context, id)
    }

    fun timerFired(timer: LocalTimer) {
        if (timer.kind == "alarm" && timer.repeatDaily) {
            val next = timer.copy(fireAt = timer.fireAt + 86400.0)
            upsert(next)
        } else {
            // Keep a one-shot alarm's cached track until playback is dismissed/stopped.
            remove(timer.id, deleteCache = false)
        }
    }

    fun rescheduleAll(timers: List<LocalTimer> = all()) {
        val am = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val nowSec = System.currentTimeMillis() / 1000.0
        timers.forEach { timer ->
            if (timer.fireAt > nowSec + 0.5) {
                schedule(timer, am)
            } else if (timer.kind == "alarm" && timer.repeatDaily) {
                var next = timer.fireAt
                while (next <= nowSec) next += 86400.0
                schedule(timer.copy(fireAt = next), am)
            } else {
                cancel(timer.id)
            }
        }
    }

    private fun pendingIntent(timer: LocalTimer): PendingIntent {
        val intent = Intent(context, AlarmReceiver::class.java).apply {
            action = "com.torva.checkers.TIMER_FIRED"
            data = Uri.parse("torva://timer/${timer.id}")
            putExtra("timer_json", timer.toJson().toString())
        }
        var flags = PendingIntent.FLAG_UPDATE_CURRENT
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            flags = flags or PendingIntent.FLAG_IMMUTABLE
        }
        return PendingIntent.getBroadcast(context, timer.id.hashCode(), intent, flags)
    }

    private fun schedule(timer: LocalTimer, am: AlarmManager = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager) {
        val triggerAt = (timer.fireAt * 1000.0).toLong()
        if (triggerAt <= System.currentTimeMillis()) return
        val pi = pendingIntent(timer)
        try {
            am.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, triggerAt, pi)
        } catch (_: SecurityException) {
            try {
                am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, triggerAt, pi)
            } catch (_: Exception) {
            }
        } catch (_: Exception) {
        }
    }

    private fun cancel(id: String) {
        val am = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val intent = Intent(context, AlarmReceiver::class.java).apply {
            action = "com.torva.checkers.TIMER_FIRED"
            data = Uri.parse("torva://timer/$id")
        }
        var flags = PendingIntent.FLAG_UPDATE_CURRENT
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            flags = flags or PendingIntent.FLAG_IMMUTABLE
        }
        val pi = PendingIntent.getBroadcast(context, id.hashCode(), intent, flags)
        runCatching { am.cancel(pi) }
    }
}
