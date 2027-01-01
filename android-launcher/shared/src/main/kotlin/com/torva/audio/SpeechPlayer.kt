package com.torva.audio

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTimestamp
import android.media.AudioTrack
import android.util.Log
import java.util.ArrayDeque
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import kotlin.math.max
import kotlin.math.min
import org.json.JSONObject

/** Decoded 16-bit PCM from a server WAV chunk. */
class WavData(val pcm: ShortArray, val sampleRate: Int, val channels: Int)

object Wav {
    /** Parses a RIFF/WAVE container with 16-bit PCM; null when it is anything else. */
    fun parse(bytes: ByteArray): WavData? {
        if (bytes.size < 44) return null
        if (bytes[0] != 'R'.code.toByte() || bytes[1] != 'I'.code.toByte() || bytes[2] != 'F'.code.toByte() || bytes[3] != 'F'.code.toByte()) {
            return null
        }
        var pos = 12
        var sampleRate = 22050
        var channels = 1
        var bits = 16
        var dataOffset = -1
        var dataLength = 0
        while (pos + 8 <= bytes.size) {
            val id = String(bytes, pos, 4, Charsets.US_ASCII)
            val size = le32(bytes, pos + 4)
            val body = pos + 8
            if (id == "fmt " && body + 16 <= bytes.size) {
                channels = le16(bytes, body + 2)
                sampleRate = le32(bytes, body + 4)
                bits = le16(bytes, body + 14)
            } else if (id == "data") {
                dataOffset = body
                dataLength = min(size, bytes.size - body)
                break
            }
            pos = body + size + (size and 1)
        }
        if (dataOffset < 0 || dataLength <= 0 || bits != 16) return null
        val samples = dataLength / 2
        val pcm = ShortArray(samples)
        for (i in 0 until samples) {
            val lo = bytes[dataOffset + i * 2].toInt() and 0xFF
            val hi = bytes[dataOffset + i * 2 + 1].toInt()
            pcm[i] = ((hi shl 8) or lo).toShort()
        }
        return WavData(pcm, sampleRate, channels)
    }

    private fun le16(b: ByteArray, o: Int) = (b[o].toInt() and 0xFF) or ((b[o + 1].toInt() and 0xFF) shl 8)
    private fun le32(b: ByteArray, o: Int) = le16(b, o) or (le16(b, o + 2) shl 16)
}

/** The part of an audio output [SpeechPlayer] needs; tests put a pretend speaker behind it. Counts are in frames. */
interface SpeechSink {
    val sampleRate: Int
    val channels: Int
    val bufferFrames: Int

    /** Blocks until written; returns the number of samples taken, 0 or less when the output is gone. */
    fun write(pcm: ShortArray, from: Int, count: Int): Int
    fun played(): Long

    /** Milliseconds since [frame] left the speaker (negative: still to come), or null while that is unknown. */
    fun agoMs(frame: Long): Double?
    fun underruns(): Int
    fun setVolume(level: Float)

    /** Silence at once; a write in progress returns. */
    fun halt()
    fun close()
}

class AudioTrackSink private constructor(
    private val track: AudioTrack,
    override val sampleRate: Int,
    override val channels: Int
) : SpeechSink {
    override val bufferFrames: Int = track.bufferSizeInFrames
    private val stamp = AudioTimestamp()

    override fun write(pcm: ShortArray, from: Int, count: Int) = track.write(pcm, from, count, AudioTrack.WRITE_BLOCKING)
    override fun played(): Long = track.playbackHeadPosition.toLong() and 0xFFFFFFFFL

    override fun agoMs(frame: Long): Double? {
        if (track.getTimestamp(stamp) && stamp.framePosition > 0) {
            return (System.nanoTime() - stamp.nanoTime) / 1e6 + (stamp.framePosition - frame) * 1000.0 / sampleRate
        }
        // Some outputs never give timestamps. The head position runs ahead of what is heard, but only by the mixer.
        val past = played() - frame
        return if (past > sampleRate / 2) past * 1000.0 / sampleRate else null
    }

    override fun underruns() = track.underrunCount
    override fun setVolume(level: Float) {
        track.setVolume(level)
    }

    override fun halt() {
        runCatching { track.pause() }
        runCatching { track.flush() }
    }

    override fun close() {
        runCatching { track.stop() }
        runCatching { track.release() }
    }

    companion object {
        val ATTRIBUTES: AudioAttributes = AudioAttributes.Builder()
            // Assistant speech must never touch STREAM_ALARM / alarm playback.
            .setUsage(AudioAttributes.USAGE_ASSISTANT)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()

        fun open(sampleRate: Int, channels: Int): SpeechSink? {
            val mask = if (channels >= 2) AudioFormat.CHANNEL_OUT_STEREO else AudioFormat.CHANNEL_OUT_MONO
            val minBuf = AudioTrack.getMinBufferSize(sampleRate, mask, AudioFormat.ENCODING_PCM_16BIT)
            if (minBuf <= 0) return null
            return try {
                val track = AudioTrack.Builder()
                    .setAudioAttributes(ATTRIBUTES)
                    .setAudioFormat(
                        AudioFormat.Builder()
                            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                            .setSampleRate(sampleRate)
                            .setChannelMask(mask)
                            .build()
                    )
                    .setBufferSizeInBytes(max(minBuf, 4096 * 2))
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .build()
                track.play()
                AudioTrackSink(track, sampleRate, max(1, min(channels, 2)))
            } catch (e: Exception) {
                Log.w("TorvaSpeech", "could not open the speaker", e)
                null
            }
        }
    }
}

/**
 * Plays the chunks of a reply on one output that stays open between them, topped up with counted silence.
 *
 * The server subtracts this audio from the microphone and opens the microphone when the reply ends, so it has to know
 * when each chunk really played. A new output per chunk left gaps of unknown length; here every gap is an exact number
 * of frames, reported with the chunk that follows it.
 */
class SpeechPlayer(
    private val open: (sampleRate: Int, channels: Int) -> SpeechSink? = AudioTrackSink::open,
    /** A server chunk plays: [gapMs] after the end of the previous one or, when that is unknown, since [agoMs]. */
    private val onStart: (clip: Int, gapMs: Double?, agoMs: Double?) -> Unit = { _, _, _ -> },
    /** Everything up to this server chunk has been heard or dropped. */
    private val onDone: (clip: Int) -> Unit = {},
    private val onBusy: (busy: Boolean) -> Unit = {}
) {
    private class Item(val wav: WavData, val scale: Float, val clip: Int, val epoch: Int)
    private class Start(val clip: Int, val frame: Long, val gapMs: Double?)

    private val queue = LinkedBlockingQueue<Item>()
    private val lock = Any()
    @Volatile private var epoch = 0
    @Volatile private var running = true
    @Volatile private var sink: SpeechSink? = null
    private var lastQueued = 0 // guarded by lock
    private var lastDone = 0 // guarded by lock

    // The worker's own bookkeeping for the open output.
    private var sinkEpoch = 0
    private var written = 0L
    private var audioEnd = 0L
    private var reportedEnd = -1L
    private var underruns = 0
    private var finished = true
    private var quietSince = 0L
    private val starts = ArrayDeque<Start>()

    /** True while anything is playing or queued. */
    @Volatile var busy = false
        private set

    @Volatile var volume = 1f
        set(value) {
            field = value.coerceIn(0f, 1f)
            runCatching { sink?.setVolume(field) }
        }

    private val worker = Thread({ work() }, "torva-speech").apply { isDaemon = true; start() }

    /** [clip] is the server's number for this chunk; 0 for sounds the app makes itself, which are not reported. */
    fun enqueue(wav: WavData, scale: Float = 1f, clip: Int = 0) {
        if (wav.pcm.isEmpty() || wav.sampleRate <= 0) return
        synchronized(lock) {
            busy = true
            if (clip > 0) lastQueued = clip
            queue.put(Item(wav, scale.coerceIn(0f, 1f), clip, epoch))
        }
    }

    fun stopAll() {
        val dropped = synchronized(lock) {
            epoch += 1
            queue.clear()
            busy = false
            takeDone(lastQueued)
        }
        runCatching { sink?.halt() }
        onBusy(false)
        if (dropped > 0) onDone(dropped)
    }

    fun release() {
        running = false
        stopAll()
        worker.interrupt()
    }

    /** The clip number to report as done, or 0 when it already was. Caller holds [lock]. */
    private fun takeDone(clip: Int): Int {
        if (clip <= lastDone) return 0
        lastDone = clip
        return clip
    }

    private fun work() {
        try {
            while (running) {
                val item = if (sink == null) queue.take() else queue.poll(POLL_MS, TimeUnit.MILLISECONDS)
                try {
                    if (item == null) idle() else if (item.epoch == epoch) play(item)
                } catch (e: IllegalStateException) { // the output was torn down underneath us
                    Log.w("TorvaSpeech", "speaker failed", e)
                    closeSink()
                    finish()
                }
            }
        } catch (_: InterruptedException) {
            // release()
        }
        closeSink()
    }

    private fun play(item: Item) {
        val wav = item.wav
        sink?.let { s ->
            val sameFormat = s.sampleRate == wav.sampleRate && s.channels == max(1, min(wav.channels, 2))
            if (sinkEpoch != epoch) closeSink() else if (!sameFormat) {
                drain(s)
                closeSink()
            }
        }
        val s = sink ?: open(wav.sampleRate, wav.channels)?.also {
            it.setVolume(volume)
            sink = it
            sinkEpoch = item.epoch
            written = 0
            audioEnd = 0
            reportedEnd = -1
            underruns = 0
        }
        if (s == null) {
            if (queue.isEmpty()) finish()
            return
        }
        onBusy(true)
        finished = false
        if (item.clip > 0) {
            val dropouts = s.underruns()
            val known = reportedEnd >= 0 && dropouts == underruns
            underruns = dropouts
            starts.add(Start(item.clip, written, if (known) (written - reportedEnd) * 1000.0 / s.sampleRate else null))
            reportedEnd = written + wav.pcm.size / s.channels
        }
        val pcm = if (item.scale >= 1f) wav.pcm else ShortArray(wav.pcm.size) { (wav.pcm[it] * item.scale).toInt().toShort() }
        val total = pcm.size - pcm.size % s.channels
        var offset = 0
        while (offset < total && item.epoch == epoch) {
            val count = min(CHUNK, total - offset)
            if (!put(s, pcm, offset, count)) return
            offset += count
            report(s)
        }
        audioEnd = written
        quietSince = nowMs()
    }

    private fun idle() {
        val s = sink ?: return
        if (sinkEpoch != epoch) { // stopped while the output was being opened: onBusy(true) may have come after the stop
            closeSink()
            return finish()
        }
        topUp(s)
        report(s)
        if (!finished) {
            val heard = s.agoMs(audioEnd)?.let { it >= 0 } ?: (s.played() >= audioEnd)
            if (heard || nowMs() - quietSince > STUCK_MS) finish()
        } else if (nowMs() - quietSince > LINGER_MS) {
            closeSink()
        }
    }

    /** Keep a little silence ahead of the speaker, so the next chunk follows after a known number of frames. */
    private fun topUp(s: SpeechSink) {
        // An output only starts once its buffer is full, so a short clip needs the whole buffer behind it.
        val ahead = if (s.played() == 0L) s.bufferFrames else min(s.bufferFrames, s.sampleRate * LEAD_MS / 1000)
        val missing = ahead - (written - s.played())
        if (missing > 0) put(s, ShortArray((missing * s.channels).toInt()), 0, (missing * s.channels).toInt())
    }

    private fun put(s: SpeechSink, pcm: ShortArray, from: Int, count: Int): Boolean {
        var done = 0
        while (done < count) {
            if (sinkEpoch != epoch) return false
            val n = s.write(pcm, from + done, count - done)
            if (n <= 0) {
                if (sinkEpoch == epoch) { // not stopped on purpose: the output died
                    closeSink()
                    finish()
                }
                return false
            }
            done += n
            written += n / s.channels
        }
        return true
    }

    private fun drain(s: SpeechSink) {
        val until = nowMs() + STUCK_MS
        while (sinkEpoch == epoch && s.played() < audioEnd && nowMs() < until) {
            topUp(s)
            report(s)
            Thread.sleep(POLL_MS)
        }
    }

    private fun report(s: SpeechSink) {
        while (true) {
            val next = starts.peek() ?: return
            val ago = if (next.gapMs == null) s.agoMs(next.frame)?.takeIf { it >= 0 } ?: return else null
            starts.poll()
            onStart(next.clip, next.gapMs, ago)
        }
    }

    private fun finish() {
        finished = true
        quietSince = nowMs()
        val clip = synchronized(lock) {
            if (queue.isNotEmpty()) return
            busy = false
            takeDone(lastQueued)
        }
        onBusy(false)
        if (clip > 0) onDone(clip)
    }

    private fun closeSink() {
        starts.clear()
        val s = sink ?: return
        sink = null
        s.close()
    }

    private fun nowMs() = System.nanoTime() / 1_000_000

    companion object {
        fun startMessage(clip: Int, gapMs: Double?, agoMs: Double?): JSONObject =
            JSONObject().put("type", "playback_start").put("clip", clip).put("gap_ms", gapMs).put("ago_ms", agoMs)

        fun doneMessage(clip: Int): JSONObject = JSONObject().put("type", "playback_done").put("clip", clip)

        private const val CHUNK = 2048
        private const val POLL_MS = 5L
        private const val LEAD_MS = 80
        private const val LINGER_MS = 2000L
        private const val STUCK_MS = 5000L
    }
}
