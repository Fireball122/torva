package com.torva.checkers

import android.content.Context
import android.content.SharedPreferences
import android.os.Build
import android.provider.Settings
import java.io.File

/** Runtime configuration of the kiosk: which server, and which display this is. */
object KioskConfig {
    private const val PREFS = "torva_kiosk"
    private const val KEY_HTTP = "server_http"
    private const val KEY_DEVICE_ID = "device_id"

    // Nothing listens here; it only keeps every URL valid until the address is known.
    private const val NO_SERVER = "http://127.0.0.1:8765/"

    /** The Echo Show 5: its Mute button driver exists nowhere else. */
    val isEcho: Boolean by lazy {
        Build.DEVICE.equals("checkers", ignoreCase = true) || File("/sys/devices/platform/amazon-gating").exists()
    }

    private fun prefs(context: Context): SharedPreferences =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun hasServer(context: Context): Boolean =
        BuildConfig.TORVA_HTTP_URL.isNotEmpty() || prefs(context).contains(KEY_HTTP)

    fun httpUrl(context: Context): String {
        val raw = prefs(context).getString(KEY_HTTP, null) ?: BuildConfig.TORVA_HTTP_URL.ifEmpty { NO_SERVER }
        return if (raw.endsWith("/")) raw else "$raw/"
    }

    /** The name the server knows this display by. Chosen once: settings and history on the server hang on it. */
    @Synchronized
    fun deviceId(context: Context): String {
        prefs(context).getString(KEY_DEVICE_ID, null)?.let { return it }
        // Versions before 1.8 called every display echo-show-5, so an app that has run before keeps that name. Its
        // WebView left a folder; a first start asks here (TorvaApp) before there is one.
        val ranBefore = File(context.applicationInfo.dataDir, "app_webview").exists()
        val id = if (isEcho || ranBefore) {
            DeviceRules.ECHO_ID
        } else {
            val unique = Settings.Secure.getString(context.contentResolver, Settings.Secure.ANDROID_ID).orEmpty()
            DeviceRules.screenId(Build.MODEL, unique)
        }
        prefs(context).edit().putString(KEY_DEVICE_ID, id).apply()
        return id
    }

    fun setDeviceId(context: Context, raw: String): Boolean {
        val id = DeviceRules.cleanId(raw) ?: return false
        prefs(context).edit().putString(KEY_DEVICE_ID, id).apply()
        return true
    }

    fun wsUrl(context: Context): String {
        val http = httpUrl(context)
        val base = http.replaceFirst("http://", "ws://").replaceFirst("https://", "wss://").trimEnd('/')
        return "$base/ws/device?device_id=${deviceId(context)}"
    }

    fun enrollWsUrl(context: Context): String {
        val http = httpUrl(context)
        val base = http.replaceFirst("http://", "ws://").replaceFirst("https://", "wss://").trimEnd('/')
        return "$base/ws/enrollment"
    }

    fun micMuted(context: Context): Boolean = prefs(context).getBoolean("mic_muted", false)

    fun setMicMuted(context: Context, muted: Boolean) {
        prefs(context).edit().putBoolean("mic_muted", muted).apply()
    }

    /** False when `url` cannot be a server address; the old one stays. */
    fun setHttpUrl(context: Context, url: String): Boolean {
        val clean = DeviceRules.serverUrl(url) ?: return false
        prefs(context).edit().putString(KEY_HTTP, clean).apply()
        KioskService.instance?.reconnect()
        return true
    }
}
