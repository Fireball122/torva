package com.torva.checkers

import android.content.Context
import android.speech.tts.TextToSpeech
import android.util.Base64
import com.torva.audio.SpeechPlayer
import com.torva.audio.Wav
import com.torva.audio.WavData
import java.util.Locale
import kotlin.math.PI
import kotlin.math.exp
import kotlin.math.min
import kotlin.math.sin
import org.json.JSONObject

/** Plays server TTS chunks (base64 WAV) and chimes, plus TextToSpeech. [report] tells the server what really played. */
class TtsPlayer(private val context: Context, report: (JSONObject) -> Unit = {}) {
    private val player = SpeechPlayer(
        onStart = { clip, gap, ago -> report(SpeechPlayer.startMessage(clip, gap, ago)) },
        onDone = { report(SpeechPlayer.doneMessage(it)) }
    )
    private var tts: TextToSpeech? = null
    @Volatile
    private var ttsReady = false

    init {
        try {
            tts = TextToSpeech(context.applicationContext) { status ->
                if (status == TextToSpeech.SUCCESS) {
                    runCatching {
                        tts?.language = Locale.US
                        tts?.setSpeechRate(1.0f)
                    }
                    ttsReady = true
                }
            }
        } catch (_: Exception) {
            tts = null
        }
    }

    /** Decode a base64 WAV (server TTS chunk/chime) and queue it for playback. */
    fun enqueueWavBase64(b64: String, volumeScale: Float = 1f, clip: Int = 0) {
        if (b64.isBlank()) return
        val bytes = try {
            Base64.decode(b64, Base64.DEFAULT)
        } catch (_: IllegalArgumentException) {
            return
        }
        player.enqueue(Wav.parse(bytes) ?: return, volumeScale, clip)
    }

    fun enqueueChime(kind: String) = player.enqueue(chimeFor(kind))

    /** Speak text with Android's native TTS engine (used for timer/alarm alerts). */
    fun speak(text: String) {
        if (text.isBlank()) return
        val engine = tts
        if (engine != null && ttsReady) {
            runCatching {
                engine.speak(text, TextToSpeech.QUEUE_ADD, null, "torva_${System.nanoTime()}")
            }
        }
    }

    fun stopAll() {
        player.stopAll()
        runCatching { tts?.stop() }
    }

    fun release() {
        player.release()
        runCatching { tts?.stop() }
        runCatching { tts?.shutdown() }
        tts = null
    }

    private fun chimeFor(kind: String): WavData {
        val rate = 24000
        val notes: List<Pair<Double, Double>> = when (kind) {
            "alarm" -> listOf(
                880.0 to 0.16, 0.0 to 0.06, 880.0 to 0.16, 0.0 to 0.06,
                1174.66 to 0.22, 0.0 to 0.05, 880.0 to 0.2
            )
            "done" -> listOf(1174.66 to 0.12, 880.0 to 0.2)
            "error" -> listOf(329.63 to 0.15, 246.94 to 0.22)
            else -> listOf(880.0 to 0.1, 1174.66 to 0.16)
        }
        val total = notes.sumOf { (rate * it.second).toInt() }
        val pcm = ShortArray(total)
        var offset = 0
        for ((freq, dur) in notes) {
            val count = (rate * dur).toInt()
            if (freq > 0.0) {
                for (i in 0 until count) {
                    val t = i.toDouble() / rate
                    val env = min(1.0, t / 0.012) * exp(-t * (4.0 / maxOf(dur, 0.05)))
                    val v = sin(2.0 * PI * freq * t) * env * 0.34
                    pcm[offset + i] = (v * 32767.0).toInt().coerceIn(-32768, 32767).toShort()
                }
            }
            offset += count
        }
        return WavData(pcm, rate, 1)
    }
}
