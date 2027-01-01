package com.torva.phone

import com.torva.audio.Wav
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs

/**
 * Feeds the same clip openWakeWord saw (see scripts/gen_wake_golden.py) through [OpenWakeWord] in 1280-sample
 * chunks and compares every frame's score with the Python scores.
 */
class OpenWakeWordParityTest {
    private fun resource(name: String): ByteArray =
        javaClass.classLoader!!.getResourceAsStream(name)!!.use { it.readBytes() }

    @Test
    fun scoresMatchOpenWakeWordWithinOneHundredth() {
        val wav = Wav.parse(resource("wake_sample.wav"))!!
        assertEquals(16000, wav.sampleRate)
        val golden = JSONObject(String(resource("wake_golden.json"))).getJSONArray("scores")
        val frames = wav.pcm.size / OpenWakeWord.FRAME
        assertEquals("frame count", golden.length(), frames)
        assertTrue("fixture must contain a real detection", (0 until golden.length()).maxOf { golden.getDouble(it) } > 0.3)

        OpenWakeWord(
            resource("melspectrogram.onnx"), resource("embedding_model.onnx"), resource("torva.onnx"),
            threshold = 0.5f, cooldownMs = 1400,
        ).use { detector ->
            var worst = 0.0
            for (i in 0 until frames) {
                val chunk = wav.pcm.copyOfRange(i * OpenWakeWord.FRAME, (i + 1) * OpenWakeWord.FRAME)
                val got = detector.score(chunk).toDouble()
                val want = golden.getDouble(i)
                worst = maxOf(worst, abs(got - want))
                assertTrue("frame $i: kotlin $got vs python $want", abs(got - want) <= 0.01)
            }
            println("max parity difference: $worst")
        }
    }

    @Test
    fun firesAtLeastOnceAndNeverInsideTheCooldown() {
        val wav = Wav.parse(resource("wake_sample.wav"))!!
        OpenWakeWord(
            resource("melspectrogram.onnx"), resource("embedding_model.onnx"), resource("torva.onnx"),
            threshold = 0.5f, cooldownMs = 1400,
        ).use { detector ->
            val fireTimes = ArrayList<Long>()
            var now = 0L
            for (i in 0 until wav.pcm.size / OpenWakeWord.FRAME) {
                val chunk = wav.pcm.copyOfRange(i * OpenWakeWord.FRAME, (i + 1) * OpenWakeWord.FRAME)
                if (detector.feed(chunk, now) != null) fireTimes.add(now)
                now += 80
            }
            println("fires at ms: $fireTimes")
            assertTrue("the wake word must be detected", fireTimes.isNotEmpty())
            fireTimes.zipWithNext().forEach { (a, b) -> assertTrue("fires $a and $b are inside the cooldown", b - a >= 1400) }
        }
    }
}
