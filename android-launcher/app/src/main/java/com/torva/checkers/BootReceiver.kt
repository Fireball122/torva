package com.torva.checkers

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** Boots straight into Torva after reboot and restores local alarm schedules. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action ?: return
        if (action != Intent.ACTION_BOOT_COMPLETED &&
            action != "android.intent.action.QUICKBOOT_POWERON" &&
            action != Intent.ACTION_MY_PACKAGE_REPLACED
        ) return

        // Re-arm all persisted timers/alarms immediately.
        runCatching { LocalTimerStore(context).rescheduleAll() }

        runCatching {
            val svc = Intent(context, KioskService::class.java)
            context.startForegroundService(svc)
        }
        runCatching {
            val home = Intent(context, MainActivity::class.java).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            }
            context.startActivity(home)
        }
    }
}
