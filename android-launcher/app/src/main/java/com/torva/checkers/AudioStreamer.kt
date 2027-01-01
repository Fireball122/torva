package com.torva.checkers

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AudioEffect
import android.media.audiofx.NoiseSuppressor
import android.os.SystemClock
import android.util.Log

/**
 * Continuous 16 kHz mono PCM16 capture from the Echo Show 5 microphone.
 *
 * Android can take the microphone away at any time (the audio service restarts, another app grabs it, it is not ready
 * at boot). Capture therefore never ends by itself: it opens the microphone again until [stop] is called.
 */
class AudioStreamer(private val context: Context) {
    @Volatile
    private var running = false

    /** Which capture thread is the current one; a thread left hanging in the driver must not come back to life. */
    @Volatile
    private var session = 0
    private var thread: Thread? = null
    @Volatile
    private var record: AudioRecord? = null

    @Volatile
    private var lastFrameAt = 0L

    /** "aec=on ns=off" style summary of which platform effects are really attached to the mic session. */
    @Volatile
    var effectsStatus: String = "aec=unavailable ns=unavailable"
        private set

    fun hasPermission(): Boolean =
        context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    /** Start capturing; false only without the microphone permission. */
    fun start(onFrame: (ByteArray) -> Unit): Boolean {
        if (running) return true
        if (!hasPermission()) return false
        running = true
        lastFrameAt = SystemClock.elapsedRealtime()
        val mine = ++session
        thread = Thread({ captureLoop(mine, onFrame) }, "torva-audio-capture").also { it.start() }
        return true
    }

    /** True when capture should be delivering audio but has not for [STALLED_MS]: the driver itself is stuck. */
    fun stalled(): Boolean = running && SystemClock.elapsedRealtime() - lastFrameAt > STALLED_MS

    private fun captureLoop(mine: Int, onFrame: (ByteArray) -> Unit) {
        var wait = RETRY_FIRST_MS
        while (session == mine) {
            val rec = createRecord()
            if (rec != null) {
                record = rec
                val effects = attachEffects(rec)
                if (pump(rec, mine, onFrame)) wait = RETRY_FIRST_MS
                effects.forEach { runCatching { it.release() } }
                runCatching { rec.release() }
            }
            if (session != mine) return
            Log.w("TorvaAudio", "microphone lost, opening it again in $wait ms")
            SystemClock.sleep(wait)
            wait = minOf(wait * 2, RETRY_MAX_MS)
        }
    }

    /** Read until the microphone fails or capture is stopped; true when any audio arrived. */
    private fun pump(rec: AudioRecord, mine: Int, onFrame: (ByteArray) -> Unit): Boolean {
        var heard = false
        try {
            rec.startRecording()
        } catch (e: Exception) {
            Log.w("TorvaAudio", "microphone did not start", e)
            return false
        }
        val samples = ShortArray(320) // 20 ms @ 16 kHz
        val out = ByteArray(samples.size * 2)
        while (session == mine) {
            val n = try {
                rec.read(samples, 0, samples.size)
            } catch (e: Exception) {
                Log.w("TorvaAudio", "microphone read failed", e)
                return heard
            }
            if (n < 0) {
                Log.w("TorvaAudio", "microphone read error $n")
                return heard
            }
            if (n == 0) {
                SystemClock.sleep(5)
                continue
            }
            heard = true
            lastFrameAt = SystemClock.elapsedRealtime()
            for (i in 0 until n) {
                val v = samples[i].toInt()
                out[i * 2] = (v and 0xFF).toByte()
                out[i * 2 + 1] = ((v shr 8) and 0xFF).toByte()
            }
            try {
                onFrame(out.copyOf(n * 2))
            } catch (e: Exception) {
                Log.w("TorvaAudio", "frame handler failed", e)
            }
        }
        return heard
    }

    /**
     * Barge-in ("Torva, stop") has to work while our own TTS or ducked music is playing, so the mic session gets the
     * platform echo canceller and noise suppressor wherever the device ships them. Both are optional: the source stays
     * VOICE_RECOGNITION so the wake-word model sees the level it was trained on, and a missing effect is logged, not fatal.
     */
    private fun attachEffects(rec: AudioRecord): List<AudioEffect> {
        val audioSession = rec.audioSessionId
        val echoCanceler = runCatching {
            if (AcousticEchoCanceler.isAvailable()) AcousticEchoCanceler.create(audioSession)?.also { it.enabled = true } else null
        }.getOrNull()
        val noiseSuppressor = runCatching {
            if (NoiseSuppressor.isAvailable()) NoiseSuppressor.create(audioSession)?.also { it.enabled = true } else null
        }.getOrNull()
        val aecOn = echoCanceler?.enabled == true
        val nsOn = noiseSuppressor?.enabled == true
        effectsStatus = "aec=${if (aecOn) "on" else "unavailable"} ns=${if (nsOn) "on" else "unavailable"}"
        Log.i("TorvaAudio", "mic session $audioSession effects: $effectsStatus")
        return listOfNotNull(echoCanceler, noiseSuppressor)
    }

    @SuppressLint("MissingPermission") // refused is one of the failures caught below; the caller tries again later
    private fun createRecord(): AudioRecord? {
        val minBuf = AudioRecord.getMinBufferSize(
            16000,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        )
        val bufSize = maxOf(minBuf, 320 * 2 * 8)
        val sources = intArrayOf(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            MediaRecorder.AudioSource.MIC
        )
        for (source in sources) {
            try {
                val builder = AudioRecord.Builder()
                    .setAudioSource(source)
                    .setAudioFormat(
                        AudioFormat.Builder()
                            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                            .setSampleRate(16000)
                            .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                            .build()
                    )
                    .setBufferSizeInBytes(bufSize)
                val rec = builder.build()
                if (rec.state == AudioRecord.STATE_INITIALIZED) return rec
                runCatching { rec.release() }
            } catch (_: Exception) {
            }
        }
        return null
    }

    fun stop() {
        running = false
        session++
        val rec = record
        if (rec != null) {
            runCatching { rec.stop() } // wakes a thread that is waiting in read()
        }
        runCatching { thread?.join(600) }
        if (rec != null) {
            runCatching { rec.release() }
        }
        record = null
        thread = null
    }

    private companion object {
        const val RETRY_FIRST_MS = 500L
        const val RETRY_MAX_MS = 15_000L
        const val STALLED_MS = 40_000L // longer than RETRY_MAX_MS plus the time it takes to open
    }
}
