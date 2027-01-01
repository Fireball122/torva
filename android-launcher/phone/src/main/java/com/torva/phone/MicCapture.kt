package com.torva.phone

import android.Manifest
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
 * 16 kHz mono PCM16 microphone capture in 20 ms frames, with a two-second ring for the wake pre-roll.
 *
 * A phone call or another app can take the microphone away. Capture opens it again until [stop] is called.
 */
class MicCapture(private val context: Context) {
    @Volatile
    private var running = false

    /** Which capture thread is the current one; a thread left hanging in the driver must not come back to life. */
    @Volatile
    private var session = 0
    private var thread: Thread? = null
    @Volatile
    private var record: AudioRecord? = null

    private val ring = ShortArray(RING_SAMPLES)
    private var ringHead = 0
    private var ringFilled = 0
    private val ringLock = Any()

    @Volatile
    var effectsStatus: String = "aec=unavailable ns=unavailable"
        private set

    fun hasPermission(): Boolean =
        context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    /** Start capturing; false only without the microphone permission. */
    fun start(onFrame: (ShortArray) -> Unit): Boolean {
        if (running) return true
        if (!hasPermission()) return false
        running = true
        val mine = ++session
        thread = Thread({ captureLoop(mine, onFrame) }, "torva-phone-mic").also { it.start() }
        return true
    }

    private fun captureLoop(mine: Int, onFrame: (ShortArray) -> Unit) {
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
            Log.w(TAG, "microphone lost, opening it again in $wait ms")
            SystemClock.sleep(wait)
            wait = minOf(wait * 2, RETRY_MAX_MS)
        }
    }

    /** Read until the microphone fails or capture is stopped; true when any audio arrived. */
    private fun pump(rec: AudioRecord, mine: Int, onFrame: (ShortArray) -> Unit): Boolean {
        var heard = false
        try {
            rec.startRecording()
        } catch (e: Exception) {
            Log.w(TAG, "microphone did not start", e)
            return false
        }
        val buf = ShortArray(FRAME_SAMPLES)
        while (session == mine) {
            val n = try {
                rec.read(buf, 0, buf.size)
            } catch (e: Exception) {
                Log.w(TAG, "microphone read failed", e)
                return heard
            }
            if (n < 0) {
                Log.w(TAG, "microphone read error $n")
                return heard
            }
            if (n == 0) {
                SystemClock.sleep(5)
                continue
            }
            heard = true
            val frame = buf.copyOf(n)
            pushRing(frame)
            try {
                onFrame(frame)
            } catch (e: Exception) {
                Log.w(TAG, "frame handler failed", e)
            }
        }
        return heard
    }

    /** The last `seconds` of audio as little-endian PCM16 bytes (wake pre-roll). */
    fun snapshot(seconds: Double): ByteArray {
        synchronized(ringLock) {
            val want = minOf(ringFilled, (seconds * SAMPLE_RATE).toInt())
            val out = ByteArray(want * 2)
            var idx = (ringHead - want + RING_SAMPLES) % RING_SAMPLES
            for (i in 0 until want) {
                val v = ring[idx].toInt()
                out[i * 2] = (v and 0xFF).toByte()
                out[i * 2 + 1] = ((v shr 8) and 0xFF).toByte()
                idx = (idx + 1) % RING_SAMPLES
            }
            return out
        }
    }

    private fun pushRing(frame: ShortArray) {
        synchronized(ringLock) {
            for (s in frame) {
                ring[ringHead] = s
                ringHead = (ringHead + 1) % RING_SAMPLES
            }
            ringFilled = minOf(RING_SAMPLES, ringFilled + frame.size)
        }
    }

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
        Log.i(TAG, "mic session $audioSession effects: $effectsStatus")
        return listOfNotNull(echoCanceler, noiseSuppressor)
    }

    private fun createRecord(): AudioRecord? {
        val minBuf = AudioRecord.getMinBufferSize(SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val bufSize = maxOf(minBuf, FRAME_SAMPLES * 2 * 8)
        for (source in intArrayOf(MediaRecorder.AudioSource.VOICE_RECOGNITION, MediaRecorder.AudioSource.MIC)) {
            try {
                val rec = AudioRecord.Builder()
                    .setAudioSource(source)
                    .setAudioFormat(
                        AudioFormat.Builder()
                            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                            .setSampleRate(SAMPLE_RATE)
                            .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                            .build()
                    )
                    .setBufferSizeInBytes(bufSize)
                    .build()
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
        if (rec != null) runCatching { rec.stop() } // wakes a thread that is waiting in read()
        runCatching { thread?.join(600) }
        if (rec != null) runCatching { rec.release() }
        record = null
        thread = null
    }

    companion object {
        const val SAMPLE_RATE = 16000
        const val FRAME_SAMPLES = 320
        private const val RING_SAMPLES = SAMPLE_RATE * 2
        private const val RETRY_FIRST_MS = 500L
        private const val RETRY_MAX_MS = 15_000L
        private const val TAG = "TorvaMic"

        fun toBytes(frame: ShortArray): ByteArray {
            val out = ByteArray(frame.size * 2)
            for (i in frame.indices) {
                val v = frame[i].toInt()
                out[i * 2] = (v and 0xFF).toByte()
                out[i * 2 + 1] = ((v shr 8) and 0xFF).toByte()
            }
            return out
        }
    }
}
