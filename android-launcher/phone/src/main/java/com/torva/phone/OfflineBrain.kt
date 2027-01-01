package com.torva.phone

import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import android.util.Log
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Used only while the server is unreachable: the wake word still fires (it runs on the phone), the phone's own
 * speech recognizer turns the request into text, [IntentParser] decides what it means and Android's voice answers.
 */
class OfflineBrain(
    private val context: Context,
    private val settings: Settings,
    private val actions: Actions,
) {
    private val main = Handler(Looper.getMainLooper())
    private var recognizer: SpeechRecognizer? = null
    private var tts: TextToSpeech? = null
    private var ttsReady = false

    @Volatile
    var listening = false
        private set

    fun start() {
        main.post {
            if (tts == null) {
                tts = TextToSpeech(context.applicationContext) { status ->
                    if (status == TextToSpeech.SUCCESS) {
                        tts?.language = Locale.UK
                        ttsReady = true
                    }
                }
            }
        }
    }

    fun stop() {
        main.post {
            runCatching { recognizer?.destroy() }
            recognizer = null
            runCatching { tts?.shutdown() }
            tts = null
            ttsReady = false
            listening = false
        }
    }

    /** Speech through Android's own voice, usable without the server (also used for timer and alert text). */
    fun speak(text: String) {
        if (text.isBlank()) return
        main.post { if (ttsReady) tts?.speak(text, TextToSpeech.QUEUE_ADD, null, "torva-${System.nanoTime()}") }
    }

    /** One recognition pass; the result is parsed and acted on. */
    fun listenOnce(onFinished: () -> Unit = {}) {
        main.post {
            if (listening) return@post
            val recognizer = createRecognizer()
            if (recognizer == null) {
                speak(UNAVAILABLE)
                onFinished()
                return@post
            }
            this.recognizer?.destroy()
            this.recognizer = recognizer
            listening = true
            recognizer.setRecognitionListener(object : RecognitionListener {
                override fun onResults(results: Bundle?) {
                    listening = false
                    val text = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull().orEmpty()
                    if (text.isNotBlank()) handle(text)
                    onFinished()
                }

                override fun onError(error: Int) {
                    listening = false
                    Log.i(TAG, "recognizer error $error")
                    onFinished()
                }

                override fun onReadyForSpeech(params: Bundle?) {}
                override fun onBeginningOfSpeech() {}
                override fun onRmsChanged(rmsdB: Float) {}
                override fun onBufferReceived(buffer: ByteArray?) {}
                override fun onEndOfSpeech() {}
                override fun onPartialResults(partialResults: Bundle?) {}
                override fun onEvent(eventType: Int, params: Bundle?) {}
            })
            recognizer.startListening(
                Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
                    .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                    .putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true)
                    .putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
            )
        }
    }

    private fun createRecognizer(): SpeechRecognizer? {
        if (android.os.Build.VERSION.SDK_INT >= 31 && SpeechRecognizer.isOnDeviceRecognitionAvailable(context)) {
            return SpeechRecognizer.createOnDeviceSpeechRecognizer(context)
        }
        return if (SpeechRecognizer.isRecognitionAvailable(context)) SpeechRecognizer.createSpeechRecognizer(context) else null
    }

    /** Runs a transcript through the parser and speaks the result. Public so it can be tested by hand. */
    fun handle(text: String) {
        val intent = IntentParser.parse(text)
        if (intent == null) {
            speak(UNAVAILABLE)
            return
        }
        when (intent) {
            is VoiceIntent.Navigate -> {
                actions.navigate(intent.place, Double.NaN, Double.NaN, "d")
                speak(ack())
            }
            is VoiceIntent.Call -> {
                actions.call(intent.name, "")
                speak(ack())
            }
            is VoiceIntent.Timer -> {
                actions.timer(intent.seconds, "")
                speak("${ack()} Timer set for ${spokenDuration(intent.seconds)}.")
            }
            is VoiceIntent.Alarm -> {
                actions.alarm(intent.hour, intent.minute, "")
                speak("${ack()} Alarm set for ${spokenClock(intent.hour, intent.minute)}.")
            }
            VoiceIntent.Time -> speak("It's ${SimpleDateFormat("h:mm a", Locale.UK).format(Date())}.")
            VoiceIntent.Date -> speak("Today is ${SimpleDateFormat("EEEE, MMMM d", Locale.UK).format(Date())}.")
            is VoiceIntent.Media -> {
                actions.media(intent.command)
                speak(ack())
            }
            is VoiceIntent.Volume -> {
                actions.adjustVolume(if (intent.up) 10 else -10)
                speak(ack())
            }
            is VoiceIntent.OpenApp -> speak(if (actions.openApp(intent.app)) ack() else "I can't find that app.")
            is VoiceIntent.SetPersona -> {
                settings.pendingPersona = intent.persona
                speak(personaLine(intent.persona, "switch_line") ?: "Okay, ${intent.persona} mode.")
            }
        }
    }

    private fun ack(): String = personaLine(activePersona(), "ack_lines") ?: "Done."

    private fun activePersona(): String = settings.pendingPersona.ifEmpty { "relaxed" }

    /** A spoken line from the persona list cached at the last connect, or null if never fetched. */
    private fun personaLine(persona: String, key: String): String? {
        val cache = settings.personaCache
        if (cache.isEmpty()) return null
        return try {
            val list = JSONObject(cache).getJSONArray("personas")
            for (i in 0 until list.length()) {
                val p = list.getJSONObject(i)
                if (p.optString("id") != persona) continue
                val value = p.opt(key)
                if (value is org.json.JSONArray) return if (value.length() > 0) value.getString(kotlin.random.Random.nextInt(value.length())) else null
                return (value as? String)?.takeIf { it.isNotBlank() }
            }
            null
        } catch (_: Exception) {
            null
        }
    }

    companion object {
        private const val TAG = "TorvaOffline"
        const val UNAVAILABLE = "I'm offline, so I can only do navigation, calls, timers, alarms and the basics."

        fun spokenDuration(seconds: Int): String {
            val h = seconds / 3600
            val m = (seconds % 3600) / 60
            val s = seconds % 60
            val parts = ArrayList<String>()
            if (h > 0) parts.add("$h hour" + if (h != 1) "s" else "")
            if (m > 0) parts.add("$m minute" + if (m != 1) "s" else "")
            if (s > 0 || parts.isEmpty()) parts.add("$s second" + if (s != 1) "s" else "")
            return parts.joinToString(" ")
        }

        fun spokenClock(hour: Int, minute: Int): String {
            val h12 = if (hour % 12 == 0) 12 else hour % 12
            val suffix = if (hour < 12) "AM" else "PM"
            return if (minute == 0) "$h12 $suffix" else "$h12:${"%02d".format(minute)} $suffix"
        }
    }
}
