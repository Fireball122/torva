package com.torva.checkers

/** The decisions of the kiosk that need no Android, so they can be tested. */
object DeviceRules {
    const val ECHO_ID = "echo-show-5"
    private const val ALARM_MARGIN_S = 5 * 60.0
    private val QUIET_HOURS = 3..4

    /** A restart must not swallow an alarm: nothing may be ringing or due before the app is back. */
    fun safeToRestart(ringing: Boolean, secondsToNext: Double?): Boolean =
        !ringing && (secondsToNext == null || secondsToNext > ALARM_MARGIN_S)

    /** Update without being asked: only when no screen question comes up, in the small hours, and not one that failed. */
    fun installsByItself(owner: Boolean, hour: Int, installed: Int, offered: Int, failed: Int): Boolean =
        owner && hour in QUIET_HOURS && offered > installed && offered != failed

    /** A stable name for a display that is not the Echo, such as "screen-lenovo-tab-m10-3f9a". */
    fun screenId(model: String, unique: String): String {
        val name = model.lowercase().replace(Regex("[^a-z0-9]+"), "-").trim('-').take(24).trim('-')
        val tail = unique.lowercase().filter { it.isLetterOrDigit() }.takeLast(4)
        return listOf("screen", name, tail).filter { it.isNotEmpty() }.joinToString("-")
    }

    fun cleanId(raw: String?): String? =
        raw?.trim()?.lowercase()?.takeIf { it.matches(Regex("[a-z0-9][a-z0-9_-]{1,47}")) && !it.startsWith("phone-") }

    /** "192.168.50.10" becomes "http://192.168.50.10:8765/"; null when it cannot be an address. */
    fun serverUrl(raw: String): String? {
        val m = Regex("(?i)(?:(https?)://)?([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?::(\\d{1,5}))?/*").matchEntire(raw.trim()) ?: return null
        val (scheme, host, port) = m.destructured
        if (port.isNotEmpty() && port.toInt() !in 1..65535) return null
        val secure = scheme.equals("https", ignoreCase = true)
        val shownPort = port.ifEmpty { if (secure) "" else "8765" }
        return "${if (secure) "https" else "http"}://${host.lowercase()}${if (shownPort.isEmpty()) "" else ":$shownPort"}/"
    }
}
