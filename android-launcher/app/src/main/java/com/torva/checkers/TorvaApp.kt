package com.torva.checkers

import android.app.Application
import android.content.Context
import android.util.Log
import java.io.File

/** Keeps the last crash on disk so the server hears about it; nobody reads the log of a screen on a shelf. */
class TorvaApp : Application() {
    override fun onCreate() {
        super.onCreate()
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, error ->
            runCatching {
                crashFile(this).writeText(
                    "${BuildConfig.VERSION_NAME} ${thread.name}: ${Log.getStackTraceString(error)}".take(MAX_CHARS)
                )
            }
            previous?.uncaughtException(thread, error)
        }
        KioskConfig.deviceId(this)
        DeviceControl.applyPolicies(this)
    }

    companion object {
        private const val MAX_CHARS = 1800

        private fun crashFile(context: Context) = File(context.filesDir, "last_crash.txt")

        fun lastCrash(context: Context): String? =
            runCatching { crashFile(context).takeIf { it.isFile }?.readText() }.getOrNull()?.takeIf { it.isNotBlank() }

        fun forgetCrash(context: Context) {
            crashFile(context).delete()
        }
    }
}
