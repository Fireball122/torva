package com.torva.phone

/** What the user asked for, in terms the phone can do without the server. */
sealed class VoiceIntent {
    data class Navigate(val place: String) : VoiceIntent()
    data class Call(val name: String) : VoiceIntent()
    data class Timer(val seconds: Int) : VoiceIntent()
    data class Alarm(val hour: Int, val minute: Int) : VoiceIntent()
    object Time : VoiceIntent()
    object Date : VoiceIntent()

    /** command is one of play, pause, next, previous, stop. */
    data class Media(val command: String) : VoiceIntent()
    data class Volume(val up: Boolean) : VoiceIntent()
    data class OpenApp(val app: String) : VoiceIntent()
    data class SetPersona(val persona: String) : VoiceIntent()
}

/** Pure-Kotlin phrase matcher used when the server cannot be reached. Returns null for anything it does not know. */
object IntentParser {
    private val numberWords = mapOf(
        "a" to 1, "an" to 1, "one" to 1, "two" to 2, "three" to 3, "four" to 4, "five" to 5, "six" to 6,
        "seven" to 7, "eight" to 8, "nine" to 9, "ten" to 10, "eleven" to 11, "twelve" to 12, "fifteen" to 15,
        "twenty" to 20, "thirty" to 30, "forty five" to 45, "forty-five" to 45, "sixty" to 60,
    )
    private const val NUM = "(\\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty[ -]five|sixty)"

    private val navigate = Regex("^(?:navigate|drive|directions?|route)\\s+(?:me\\s+)?to\\s+(.+)$|^take me to\\s+(.+)$|^(take me home)$|^(?:drive|navigate) home$")
    private val homepage = Regex("^(?:my\\s+)?(?:home\\s*page|homepage|home\\s*screen)\\b")
    private val call = Regex("^(?:call|phone|ring)\\s+(.+)$")
    private val timer = Regex("^(?:set|start)\\s+(?:a|an|the)?\\s*timer\\s+for\\s+$NUM\\s+(second|minute|hour)s?$|^(?:set|start)\\s+(?:a|an)\\s+$NUM[ -](second|minute|hour)\\s+timer$")
    private val halfHour = Regex("^(?:set|start)\\s+a\\s+timer\\s+for\\s+half an hour$")
    private val alarm = Regex("^(?:set|wake me)\\s*(?:an?\\s+)?(?:up\\s+)?(?:alarm\\s+)?(?:for|at)\\s+(\\d{1,2})(?::(\\d{2}))?\\s*(am|pm|a\\.m\\.|p\\.m\\.)$")
    private val time = Regex("^(?:what(?:'s| is)? the time|what time is it(?: now)?|tell me the time|what's the time)$")
    private val date = Regex("^(?:what(?:'s| is)? (?:the )?(?:date|day)(?: today| is it)?|what day is it(?: today)?|what's today's date)$")
    private val media = Regex("^(?:please\\s+)?(pause|play|resume|stop|next|skip|previous|go back)(?:\\s+(?:the\\s+)?(?:music|song|track|audio|playback|podcast))?$")
    private val volume = Regex("^(?:turn\\s+)?(?:the\\s+)?volume\\s+(up|down)$|^turn it (up|down)$")
    private val open = Regex("^(?:open|launch|start)\\s+(.+)$")
    private val persona = Regex("^(?:be|go|switch to|talk)\\s+(wild|straight|relaxed)(?:\\s+mode)?(?:\\s+with me)?$")

    fun parse(raw: String): VoiceIntent? {
        val text = raw.lowercase().replace(Regex("[.!?,]+$"), "").replace(Regex("\\s+"), " ").trim()
            .removePrefix("please ").removePrefix("hey torva ").removePrefix("torva ").trim()
        if (text.isEmpty()) return null

        navigate.find(text)?.let { m ->
            val place = (m.groups[1]?.value ?: m.groups[2]?.value
                ?: if (m.groups[3] != null || text.endsWith(" home")) "home" else null)?.trim()
            if (!place.isNullOrEmpty() && !homepage.containsMatchIn(place)) return VoiceIntent.Navigate(place)
        }
        call.find(text)?.let { return VoiceIntent.Call(it.groupValues[1].trim()) }
        if (halfHour.matches(text)) return VoiceIntent.Timer(1800)
        timer.find(text)?.let { m ->
            val g = m.groupValues
            val count = if (g[1].isNotEmpty()) g[1] else g[3]
            val unit = if (g[2].isNotEmpty()) g[2] else g[4]
            val n = number(count) ?: return null
            val mult = when (unit) {
                "hour" -> 3600
                "minute" -> 60
                else -> 1
            }
            if (n > 0) return VoiceIntent.Timer(n * mult)
        }
        alarm.find(text)?.let { m ->
            val hour12 = m.groupValues[1].toInt()
            val minute = m.groupValues[2].ifEmpty { "0" }.toInt()
            if (hour12 in 1..12 && minute in 0..59) {
                val pm = m.groupValues[3].startsWith("p")
                val hour = (hour12 % 12) + if (pm) 12 else 0
                return VoiceIntent.Alarm(hour, minute)
            }
        }
        if (time.matches(text)) return VoiceIntent.Time
        if (date.matches(text)) return VoiceIntent.Date
        media.find(text)?.let { m ->
            val command = when (m.groupValues[1]) {
                "pause" -> "pause"
                "play", "resume" -> "play"
                "next", "skip" -> "next"
                "previous", "go back" -> "previous"
                else -> "stop"
            }
            return VoiceIntent.Media(command)
        }
        volume.find(text)?.let { m ->
            val dir = m.groupValues[1].ifEmpty { m.groupValues[2] }
            return VoiceIntent.Volume(dir == "up")
        }
        persona.find(text)?.let { return VoiceIntent.SetPersona(it.groupValues[1]) }
        open.find(text)?.let { m ->
            val app = m.groupValues[1].trim().removePrefix("the ").removePrefix("my ")
            if (app.isNotEmpty()) return VoiceIntent.OpenApp(app)
        }
        return null
    }

    private fun number(token: String): Int? = token.toIntOrNull() ?: numberWords[token]
}
