package com.torva.phone

import android.content.Context
import android.content.SharedPreferences
import com.torva.net.ServerFinder

/** Phone settings in SharedPreferences "torva_phone". */
class Settings(context: Context) : LinkConfig {
    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences("torva_phone", Context.MODE_PRIVATE)

    /** Empty until the app has found the server or you typed its address. */
    override var lanUrl: String
        get() = prefs.getString("lanUrl", "") ?: ""
        set(value) = prefs.edit().putString("lanUrl", clean(value)).apply()

    /** Optional: the server's Tailscale address, used away from home. */
    override var tailUrl: String
        get() = prefs.getString("tailUrl", "") ?: ""
        set(value) = prefs.edit().putString("tailUrl", clean(value)).apply()

    override var token: String
        get() = prefs.getString("token", "") ?: ""
        set(value) = prefs.edit().putString("token", value).apply()

    override var deviceId: String
        get() = prefs.getString("deviceId", null)?.takeIf { it.isNotEmpty() } ?: defaultDeviceId()
        set(value) = prefs.edit().putString("deviceId", value).apply()

    /** auto = follow Android Auto, on = always car mode, off = never. */
    var carMode: String
        get() = prefs.getString("carMode", "auto") ?: "auto"
        set(value) = prefs.edit().putString("carMode", if (value in CAR_MODES) value else "auto").apply()

    var offlineEnabled: Boolean
        get() = prefs.getBoolean("offlineEnabled", true)
        set(value) = prefs.edit().putBoolean("offlineEnabled", value).apply()

    /** Persona chosen while offline; pushed to the server when the link is back. */
    var pendingPersona: String
        get() = prefs.getString("pendingPersona", "") ?: ""
        set(value) = prefs.edit().putString("pendingPersona", value).apply()

    /** Last persona list fetched from the server (JSON), used for spoken lines while offline. */
    var personaCache: String
        get() = prefs.getString("personaCache", "") ?: ""
        set(value) = prefs.edit().putString("personaCache", value).apply()

    /** The server treats "phone-" ids as phones; the model name tells two phones apart. */
    private fun defaultDeviceId(): String =
        "phone-" + android.os.Build.MODEL.lowercase().replace(Regex("[^a-z0-9]+"), "-").trim('-')

    /** "192.168.50.10" becomes "http://192.168.50.10:8765"; empty stays empty. */
    private fun clean(url: String): String {
        val bare = url.trim().trimEnd('/')
        if (bare.isEmpty()) return ""
        val full = if ("://" in bare) bare else "http://$bare"
        return if (full.startsWith("http://") && !Regex(":\\d+$").containsMatchIn(full)) "$full:${ServerFinder.PORT}" else full
    }

    companion object {
        val CAR_MODES = setOf("auto", "on", "off")
    }
}
