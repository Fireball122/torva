package com.torva.phone

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioManager
import android.net.Uri
import android.os.Build
import android.provider.AlarmClock
import android.provider.ContactsContract
import android.provider.Settings as AndroidSettings
import android.util.Log
import android.view.KeyEvent
import org.json.JSONObject
import java.util.Locale

/** URI builders that do not touch Android classes, so they can be unit tested on the JVM. */
object ActionUris {
    const val MAPS_PACKAGE = "com.google.android.apps.maps"

    fun navigate(lat: Double, lon: Double, mode: String): String {
        val m = if (mode in setOf("d", "w", "b", "l")) mode else "d"
        return "google.navigation:q=${fmt(lat)},${fmt(lon)}&mode=$m"
    }

    fun geoFallback(lat: Double, lon: Double, query: String): String =
        "geo:${fmt(lat)},${fmt(lon)}?q=${java.net.URLEncoder.encode(query, "UTF-8")}"

    /** Search-by-name navigation for when the server only gave a place name (offline parser). */
    fun navigateByName(place: String): String =
        "google.navigation:q=${java.net.URLEncoder.encode(place, "UTF-8")}&mode=d"

    private fun fmt(v: Double): String = String.format(Locale.US, "%.6f", v)
}

/** Carries out `device_action` frames from the server and the offline parser's intents on the phone. */
class Actions(private val context: Context) {
    private val app = context.applicationContext
    private val audioManager = app.getSystemService(Context.AUDIO_SERVICE) as AudioManager

    fun dispatch(action: JSONObject) {
        try {
            when (action.optString("action")) {
                "navigate" -> navigate(
                    action.optString("query"),
                    action.optDouble("lat", Double.NaN),
                    action.optDouble("lon", Double.NaN),
                    action.optString("mode", "d"),
                )
                "call" -> call(action.optString("name"), action.optString("number"))
                "timer" -> timer(action.optInt("seconds", 0), action.optString("label"))
                "alarm" -> alarm(action.optInt("hour", 0), action.optInt("minute", 0), action.optString("label"))
                "media" -> media(action.optString("command"))
                "open_app" -> openApp(action.optString("app"))
                "volume_set" -> setVolumePercent(action.optInt("level", 80))
                "volume_delta" -> adjustVolume(action.optInt("delta", 0))
                "volume_mute" -> audioManager.adjustStreamVolume(
                    AudioManager.STREAM_MUSIC,
                    if (action.optBoolean("muted", false)) AudioManager.ADJUST_MUTE else AudioManager.ADJUST_UNMUTE,
                    0,
                )
                else -> Log.i(TAG, "ignoring device_action ${action.optString("action")}")
            }
        } catch (e: Exception) {
            Log.w(TAG, "device_action failed: $action", e)
        }
    }

    /**
     * Hands the route to Google Maps. Android blocks activity starts from the background, so unless the app is in
     * front (or holds the display-over-other-apps exemption) the same intent is also offered as a one-tap notification.
     */
    fun navigate(query: String, lat: Double, lon: Double, mode: String) {
        val hasCoords = !lat.isNaN() && !lon.isNaN()
        val uri = if (hasCoords) ActionUris.navigate(lat, lon, mode) else ActionUris.navigateByName(query)
        val maps = Intent(Intent.ACTION_VIEW, Uri.parse(uri)).apply {
            setPackage(ActionUris.MAPS_PACKAGE)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        val fallback = Intent(
            Intent.ACTION_VIEW,
            Uri.parse(if (hasCoords) ActionUris.geoFallback(lat, lon, query) else "geo:0,0?q=${Uri.encode(query)}"),
        ).apply { addFlags(Intent.FLAG_ACTIVITY_NEW_TASK) }
        val mapsInstalled = maps.resolveActivity(app.packageManager) != null
        val intent = if (mapsInstalled) maps else fallback
        val canStartNow = AppState.foreground || AndroidSettings.canDrawOverlays(app)
        var started = false
        if (canStartNow) {
            started = try {
                app.startActivity(intent)
                true
            } catch (_: ActivityNotFoundException) {
                false
            } catch (_: SecurityException) {
                false
            }
        }
        if (!started || !AppState.foreground) postNavigateNotification(query, intent)
    }

    private fun postNavigateNotification(query: String, intent: Intent) {
        val nm = app.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        ensureAlertChannel(nm)
        val pending = PendingIntent.getActivity(
            app, query.hashCode(), intent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val label = query.ifBlank { "your destination" }
        val notification = Notification.Builder(app, ALERT_CHANNEL)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle("Navigate to $label")
            .setContentText("Tap to start navigation in Google Maps")
            .setCategory(Notification.CATEGORY_NAVIGATION)
            .setContentIntent(pending)
            .setFullScreenIntent(pending, true)
            .setAutoCancel(true)
            .setTimeoutAfter(120_000)
            .build()
        nm.notify(NAV_NOTIFICATION_ID, notification)
    }

    fun call(name: String, number: String) {
        val digits = number.filter { it.isDigit() || it == '+' }
        val target = digits.ifEmpty { lookupNumber(name) ?: "" }
        if (target.isEmpty()) {
            Log.i(TAG, "no number for '$name'")
            return
        }
        val granted = app.checkSelfPermission(Manifest.permission.CALL_PHONE) == PackageManager.PERMISSION_GRANTED
        val intent = Intent(if (granted) Intent.ACTION_CALL else Intent.ACTION_DIAL, Uri.parse("tel:$target"))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        app.startActivity(intent)
    }

    private fun lookupNumber(name: String): String? {
        if (name.isBlank() || app.checkSelfPermission(Manifest.permission.READ_CONTACTS) != PackageManager.PERMISSION_GRANTED) return null
        val uri = Uri.withAppendedPath(ContactsContract.CommonDataKinds.Phone.CONTENT_FILTER_URI, Uri.encode(name))
        app.contentResolver.query(uri, arrayOf(ContactsContract.CommonDataKinds.Phone.NUMBER), null, null, null)?.use { c ->
            if (c.moveToFirst()) return c.getString(0)
        }
        return null
    }

    fun timer(seconds: Int, label: String) {
        if (seconds <= 0) return
        val intent = Intent(AlarmClock.ACTION_SET_TIMER)
            .putExtra(AlarmClock.EXTRA_LENGTH, seconds)
            .putExtra(AlarmClock.EXTRA_MESSAGE, label.ifBlank { "Timer" })
            .putExtra(AlarmClock.EXTRA_SKIP_UI, true)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        app.startActivity(intent)
    }

    fun alarm(hour: Int, minute: Int, label: String) {
        val intent = Intent(AlarmClock.ACTION_SET_ALARM)
            .putExtra(AlarmClock.EXTRA_HOUR, hour)
            .putExtra(AlarmClock.EXTRA_MINUTES, minute)
            .putExtra(AlarmClock.EXTRA_MESSAGE, label)
            .putExtra(AlarmClock.EXTRA_SKIP_UI, true)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        app.startActivity(intent)
    }

    fun media(command: String) {
        val key = when (command) {
            "play" -> KeyEvent.KEYCODE_MEDIA_PLAY
            "pause" -> KeyEvent.KEYCODE_MEDIA_PAUSE
            "stop" -> KeyEvent.KEYCODE_MEDIA_STOP
            "next" -> KeyEvent.KEYCODE_MEDIA_NEXT
            "previous" -> KeyEvent.KEYCODE_MEDIA_PREVIOUS
            else -> return
        }
        audioManager.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, key))
        audioManager.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_UP, key))
    }

    /** Launches the installed app whose label best matches `label`. */
    fun openApp(label: String): Boolean {
        val wanted = label.trim().lowercase()
        if (wanted.isEmpty()) return false
        val pm = app.packageManager
        val launcher = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        val candidates = pm.queryIntentActivities(launcher, 0)
        val best = candidates.firstOrNull { it.loadLabel(pm).toString().lowercase() == wanted }
            ?: candidates.firstOrNull { it.loadLabel(pm).toString().lowercase().contains(wanted) }
            ?: return false
        val intent = pm.getLaunchIntentForPackage(best.activityInfo.packageName) ?: return false
        app.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        return true
    }

    fun setVolumePercent(percent: Int) {
        val max = audioManager.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val target = Math.round(percent.coerceIn(0, 100) / 100.0 * max).toInt().coerceIn(0, max)
        audioManager.setStreamVolume(AudioManager.STREAM_MUSIC, target, 0)
    }

    fun adjustVolume(deltaPercent: Int) {
        val max = audioManager.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val cur = audioManager.getStreamVolume(AudioManager.STREAM_MUSIC)
        setVolumePercent((cur * 100.0 / max + deltaPercent).toInt())
    }

    companion object {
        private const val TAG = "TorvaActions"
        const val ALERT_CHANNEL = "torva_alerts"
        const val NAV_NOTIFICATION_ID = 4101

        fun ensureAlertChannel(nm: NotificationManager) {
            if (Build.VERSION.SDK_INT >= 26 && nm.getNotificationChannel(ALERT_CHANNEL) == null) {
                val channel = NotificationChannel(ALERT_CHANNEL, "Torva alerts", NotificationManager.IMPORTANCE_HIGH)
                nm.createNotificationChannel(channel)
            }
        }
    }
}

/** Process-wide flags set by the activities. */
object AppState {
    @Volatile
    var foreground: Boolean = false
}
