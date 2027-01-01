package com.torva.phone

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import ai.onnxruntime.TensorInfo
import java.nio.FloatBuffer

/**
 * Streaming openWakeWord detector that reproduces openwakeword/utils.py::AudioFeatures and Model.predict for
 * 1280-sample (80 ms) frames: raw tail of the last 1760 samples -> melspectrogram (x / 10 + 2) -> windows of 76 mel
 * rows -> 96-float embeddings -> classifier over the last N embeddings.
 */
class OpenWakeWord(
    melBytes: ByteArray,
    embeddingBytes: ByteArray,
    classifierBytes: ByteArray,
    val threshold: Float,
    val cooldownMs: Long,
    private val env: OrtEnvironment = OrtEnvironment.getEnvironment(),
) : AutoCloseable {
    private val options = OrtSession.SessionOptions().apply {
        setIntraOpNumThreads(1)
        setInterOpNumThreads(1)
    }
    private val melSession = env.createSession(melBytes, options)
    private val embeddingSession = env.createSession(embeddingBytes, options)
    private val classifierSession = env.createSession(classifierBytes, options)
    private val melInput = melSession.inputNames.first()
    private val embeddingInput = embeddingSession.inputNames.first()
    private val classifierInput = classifierSession.inputNames.first()

    /** Number of embedding rows the classifier looks at (shape[1] of its input, 16 for the shipped models). */
    private val classifierFrames: Int = run {
        val shape = (classifierSession.inputInfo[classifierInput]!!.info as TensorInfo).shape
        shape[1].toInt().takeIf { it > 0 } ?: 16
    }

    private val rawTail = ShortArray(RAW_TAIL)
    private var rawFilled = 0
    private val melRows = ArrayDeque<FloatArray>()
    private val features = ArrayDeque<FloatArray>()
    private var framesSeen = 0
    private var cooldownUntil = 0L
    private var hotFrames = 0
    private val initialFeatures: List<FloatArray> = embedZeros()

    init {
        reset()
    }

    /** Forget all audio history, as openWakeWord does after a detection or a model swap. */
    fun reset() {
        rawFilled = 0
        melRows.clear()
        repeat(MEL_INITIAL_ROWS) { melRows.addLast(FloatArray(MEL_BINS) { 1f }) }
        features.clear()
        initialFeatures.forEach { features.addLast(it.copyOf()) }
        framesSeen = 0
        hotFrames = 0
    }

    /** Raw classifier score for one 1280-sample frame. The first five scores after a reset are zero. */
    fun score(frame: ShortArray): Float {
        require(frame.size == FRAME) { "frame must be $FRAME samples" }
        appendRaw(frame)
        val mel = melspectrogram(rawTail, rawFilled)
        mel.forEach { melRows.addLast(it) }
        while (melRows.size > MEL_MAX_ROWS) melRows.removeFirst()
        if (melRows.size >= WINDOW) {
            val window = melRows.toList().takeLast(WINDOW)
            features.addLast(embed(listOf(window))[0])
        }
        while (features.size > FEATURE_MAX_ROWS) features.removeFirst()
        val raw = classify()
        framesSeen += 1
        return if (framesSeen <= ZERO_FIRST) 0f else raw
    }

    /**
     * Scores the frame and applies the threshold, patience and cooldown. Returns the score when the wake word fired.
     */
    fun feed(frame: ShortArray, nowMs: Long): Float? {
        val s = score(frame)
        // One hot frame is usually a sound-alike; the name stays hot for several (server: audio.wake_patience).
        hotFrames = if (s >= threshold) hotFrames + 1 else 0
        if (hotFrames >= PATIENCE && nowMs >= cooldownUntil) {
            cooldownUntil = nowMs + cooldownMs
            reset()
            return s
        }
        return null
    }

    private fun appendRaw(frame: ShortArray) {
        if (frame.size >= RAW_TAIL) {
            System.arraycopy(frame, frame.size - RAW_TAIL, rawTail, 0, RAW_TAIL)
            rawFilled = RAW_TAIL
            return
        }
        val keep = minOf(rawFilled, RAW_TAIL - frame.size)
        if (keep > 0) System.arraycopy(rawTail, rawFilled - keep, rawTail, 0, keep)
        System.arraycopy(frame, 0, rawTail, keep, frame.size)
        rawFilled = keep + frame.size
    }

    /** Runs the melspectrogram model on the last `count` samples held in `samples`; returns rows of 32 bins. */
    private fun melspectrogram(samples: ShortArray, count: Int): List<FloatArray> {
        val data = FloatArray(count) { samples[it].toFloat() }
        return melOf(data)
    }

    private fun melOf(data: FloatArray): List<FloatArray> {
        OnnxTensor.createTensor(env, FloatBuffer.wrap(data), longArrayOf(1, data.size.toLong())).use { input ->
            melSession.run(mapOf(melInput to input)).use { out ->
                val tensor = out[0] as OnnxTensor
                val buf = tensor.floatBuffer
                val total = buf.remaining()
                val flat = FloatArray(total)
                buf.get(flat)
                val rows = total / MEL_BINS
                return List(rows) { r ->
                    FloatArray(MEL_BINS) { c -> flat[r * MEL_BINS + c] / 10f + 2f }
                }
            }
        }
    }

    /** Embeds each 76 x 32 window; returns one 96-float vector per window. */
    private fun embed(windows: List<List<FloatArray>>): List<FloatArray> {
        val n = windows.size
        val flat = FloatArray(n * WINDOW * MEL_BINS)
        var p = 0
        for (w in windows) for (row in w) for (v in row) flat[p++] = v
        OnnxTensor.createTensor(
            env, FloatBuffer.wrap(flat), longArrayOf(n.toLong(), WINDOW.toLong(), MEL_BINS.toLong(), 1)
        ).use { input ->
            embeddingSession.run(mapOf(embeddingInput to input)).use { out ->
                val buf = (out[0] as OnnxTensor).floatBuffer
                val all = FloatArray(buf.remaining())
                buf.get(all)
                return List(n) { i -> all.copyOfRange(i * EMBED_DIM, (i + 1) * EMBED_DIM) }
            }
        }
    }

    /** openWakeWord seeds the feature buffer with the embeddings of 10 s of digital silence. */
    private fun embedZeros(): List<FloatArray> {
        val mel = melOf(FloatArray(ZERO_SAMPLES))
        val windows = ArrayList<List<FloatArray>>()
        var i = 0
        while (i < mel.size) {
            if (i + WINDOW <= mel.size) windows.add(mel.subList(i, i + WINDOW))
            i += 8
        }
        return if (windows.isEmpty()) emptyList() else embed(windows)
    }

    private fun classify(): Float {
        val rows = features.toList().takeLast(classifierFrames)
        if (rows.size < classifierFrames) return 0f
        val flat = FloatArray(classifierFrames * EMBED_DIM)
        var p = 0
        for (row in rows) for (v in row) flat[p++] = v
        OnnxTensor.createTensor(
            env, FloatBuffer.wrap(flat), longArrayOf(1, classifierFrames.toLong(), EMBED_DIM.toLong())
        ).use { input ->
            classifierSession.run(mapOf(classifierInput to input)).use { out ->
                val buf = (out[0] as OnnxTensor).floatBuffer
                return buf.get(0)
            }
        }
    }

    override fun close() {
        runCatching { melSession.close() }
        runCatching { embeddingSession.close() }
        runCatching { classifierSession.close() }
        runCatching { options.close() }
    }

    companion object {
        const val FRAME = 1280
        private const val RAW_TAIL = FRAME + 480
        private const val MEL_BINS = 32
        private const val MEL_INITIAL_ROWS = 76
        private const val MEL_MAX_ROWS = 970
        private const val WINDOW = 76
        private const val EMBED_DIM = 96
        private const val FEATURE_MAX_ROWS = 120
        private const val ZERO_SAMPLES = 160000
        private const val ZERO_FIRST = 5
        private const val PATIENCE = 2
    }
}
