package com.torva.checkers

import android.app.ActivityManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.media.AudioManager
import android.net.wifi.WifiManager
import android.os.BatteryManager
import android.os.Build
import android.os.Environment
import android.os.StatFs
import android.os.SystemClock
import android.webkit.WebView
import org.json.JSONObject
import java.net.Inet4Address
import java.net.NetworkInterface

/** What this device is and how it is doing, for the settings menu and for the server. */
object DeviceInfo {
    fun collect(context: Context): JSONObject {
        val app = context.applicationContext
        val obj = JSONObject()
        obj.put("app_version", BuildConfig.VERSION_NAME)
        obj.put("app_code", BuildConfig.VERSION_CODE)
        obj.put("device_id", KioskConfig.deviceId(app))
        obj.put("owner", DeviceControl.isOwner(app))
        obj.put("clock", System.currentTimeMillis() / 1000.0)
        obj.put("webview", runCatching { WebView.getCurrentWebViewPackage()?.versionName }.getOrNull() ?: JSONObject.NULL)
        obj.put("model", Build.MODEL)
        obj.put("android", Build.VERSION.RELEASE)
        obj.put("sdk", Build.VERSION.SDK_INT)
        val screen = app.resources.displayMetrics
        obj.put("display", "${screen.widthPixels}x${screen.heightPixels}")
        obj.put("camera_supported", app.packageManager.hasSystemFeature(PackageManager.FEATURE_CAMERA_ANY))
        val audio = app.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val maxVol = audio.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        obj.put("volume_percent", Math.round(audio.getStreamVolume(AudioManager.STREAM_MUSIC) * 100f / maxVol))
        obj.put("muted", audio.isStreamMute(AudioManager.STREAM_MUSIC))
        putWifi(app, obj)
        obj.put("ip", localIp() ?: JSONObject.NULL)
        val mem = ActivityManager.MemoryInfo()
        (app.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager).getMemoryInfo(mem)
        obj.put("mem_avail_mb", mem.availMem / (1024 * 1024))
        obj.put("mem_total_mb", mem.totalMem / (1024 * 1024))
        val stat = StatFs(Environment.getDataDirectory().path)
        obj.put("storage_free_mb", stat.availableBytes / (1024 * 1024))
        obj.put("storage_total_mb", stat.totalBytes / (1024 * 1024))
        val battery = app.getSystemService(Context.BATTERY_SERVICE) as BatteryManager
        obj.put("battery_percent", battery.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY))
        val power = app.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        obj.put("ac_powered", (power?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0) != 0)
        obj.put("uptime_seconds", SystemClock.elapsedRealtime() / 1000)
        return obj
    }

    @Suppress("DEPRECATION") // the replacement needs a network callback and hides the same numbers on older Android
    private fun wifiNow(app: Context) = runCatching {
        (app.getSystemService(Context.WIFI_SERVICE) as WifiManager).connectionInfo
    }.getOrNull()?.takeIf { it.networkId != -1 || it.rssi > NO_SIGNAL_DBM }

    fun rssi(context: Context): Int? = wifiNow(context.applicationContext)?.rssi

    private fun putWifi(app: Context, obj: JSONObject) {
        val info = wifiNow(app)
        val ssid = info?.ssid?.trim('"')?.takeIf { it.isNotEmpty() && it != "<unknown ssid>" }
        obj.put("wifi_ssid", ssid ?: JSONObject.NULL)
        obj.put("wifi_rssi", info?.rssi ?: JSONObject.NULL)
        obj.put("wifi_mhz", info?.frequency?.takeIf { it > 0 } ?: JSONObject.NULL)
        obj.put("wifi_mbps", info?.linkSpeed?.takeIf { it > 0 } ?: JSONObject.NULL)
    }

    private fun localIp(): String? = runCatching {
        NetworkInterface.getNetworkInterfaces().asSequence()
            .flatMap { it.inetAddresses.asSequence() }
            .filterIsInstance<Inet4Address>()
            .firstOrNull { !it.isLoopbackAddress && it.isSiteLocalAddress }
            ?.hostAddress
    }.getOrNull()

    private const val NO_SIGNAL_DBM = -127
}
