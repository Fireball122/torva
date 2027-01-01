package com.torva.checkers

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import org.json.JSONObject

/** Receives AlarmManager broadcasts for local offline timers/alarms. */
class AlarmReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val raw = intent.getStringExtra("timer_json") ?: return
        val timer = runCatching { LocalTimer.fromJson(JSONObject(raw)) }.getOrNull() ?: return
        // Persist firing: remove one-shot timers (keeping cached alarm audio until stopped)
        // or schedule tomorrow's daily alarm.
        runCatching { LocalTimerStore(context).timerFired(timer) }

        val service = KioskService.instance
        if (service != null) {
            service.onLocalTimerFired(timer)
            return
        }

        // Fallback when the foreground service is not alive: start it; if that fails,
        // play the cached alarm MP3 (or bundled chime) directly on USAGE_ALARM.
        KioskService.showTimerNotification(context, timer)
        runCatching {
            val svcIntent = Intent(context, KioskService::class.java).apply {
                action = KioskService.ACTION_LOCAL_TIMER_FIRED
                putExtra("timer_json", raw)
            }
            context.startForegroundService(svcIntent)
        }.onFailure {
            if (timer.kind == "alarm") {
                AlarmPlayer.start(context.applicationContext, timer)
            } else {
                playFallbackChime(context, timer)
            }
        }
    }

    private fun playFallbackChime(context: Context, timer: LocalTimer) {
        // Non-alarm timer fallback when the kiosk service cannot be started.
        runCatching {
            val tts = TtsPlayer(context.applicationContext)
            tts.enqueueChime("done")
            tts.speak(
                when (timer.kind) {
                    "reminder" -> "Reminder: ${timer.label}."
                    else -> "Your ${timer.label.ifEmpty { "Timer" }} timer is done."
                }
            )
        }
    }
}
