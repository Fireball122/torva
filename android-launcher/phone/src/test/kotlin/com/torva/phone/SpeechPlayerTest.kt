package com.torva.phone

import com.torva.audio.SpeechPlayer
import com.torva.audio.SpeechSink
import com.torva.audio.WavData
import java.util.concurrent.CopyOnWriteArrayList
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

private const val RATE = 24000

/** A pretend speaker that plays in real time once its buffer has filled, like an AudioTrack does. */
private class FakeSink(override val sampleRate: Int, override val channels: Int) : SpeechSink {
    override val bufferFrames = 4096
    val samples = ArrayList<Short>()
    @Volatile var closed = false
    @Volatile private var halted = false
    private var startedAt = 0L

    private fun frames() = synchronized(samples) { samples.size / channels }

    override fun write(pcm: ShortArray, from: Int, count: Int): Int {
        var n = 0
        while (n < count) {
            if (halted) return n
            if (frames() - played() >= bufferFrames) {
                Thread.sleep(1)
                continue
            }
            synchronized(samples) { repeat(channels) { samples.add(pcm[from + n + it]) } }
            n += channels
            if (startedAt == 0L && frames() >= bufferFrames) startedAt = System.nanoTime()
        }
        return n
    }

    override fun played(): Long =
        if (startedAt == 0L) 0 else minOf(frames().toLong(), (System.nanoTime() - startedAt) * sampleRate / 1_000_000_000)

    override fun agoMs(frame: Long): Double? = if (startedAt == 0L) null else (played() - frame) * 1000.0 / sampleRate
    override fun underruns() = 0
    override fun setVolume(level: Float) = Unit
    override fun halt() {
        halted = true
    }

    override fun close() {
        closed = true
    }
}

class SpeechPlayerTest {
    private val sinks = CopyOnWriteArrayList<FakeSink>()
    private val events = CopyOnWriteArrayList<Triple<String, Int, Double?>>()
    private val player = SpeechPlayer(
        open = { rate, channels -> FakeSink(rate, channels).also { sinks.add(it) } },
        onStart = { clip, gap, ago ->
            assertTrue("exactly one of gap and ago", (gap == null) != (ago == null))
            events.add(Triple(if (gap != null) "gap" else "ago", clip, gap ?: ago))
        },
        onDone = { events.add(Triple("done", it, null)) }
    )

    @After
    fun tearDown() = player.release()

    private fun tone(ms: Int, value: Int, channels: Int = 1) =
        WavData(ShortArray(RATE * ms / 1000 * channels) { value.toShort() }, RATE, channels)

    private fun await(what: String, timeoutMs: Long = 4000, check: () -> Boolean) {
        val until = System.nanoTime() + timeoutMs * 1_000_000
        while (!check()) {
            if (System.nanoTime() > until) throw AssertionError("timed out waiting for $what; events=$events")
            Thread.sleep(2)
        }
    }

    @Test
    fun `chunks sent together play without a gap on one output`() {
        player.enqueue(tone(300, 100), clip = 1)
        player.enqueue(tone(300, 200), clip = 2)
        await("done") { events.any { it.first == "done" } }
        assertEquals(1, sinks.size)
        assertEquals(listOf("ago", "gap", "done"), events.map { it.first })
        assertEquals(0.0, events[1].third!!, 0.0)
        assertEquals(2, events[2].second)
        assertFalse(player.busy)
        val s = sinks[0].samples
        assertEquals(200, s[RATE * 300 / 1000].toInt())
    }

    @Test
    fun `the reported gap is exactly the silence between two chunks`() {
        player.enqueue(tone(250, 100), clip = 5)
        await("first chunk heard") { events.any { it.first == "done" && it.second == 5 } }
        Thread.sleep(120)
        player.enqueue(tone(250, 200), clip = 6)
        await("second start") { events.any { it.second == 6 } }
        await("second done") { events.any { it.first == "done" && it.second == 6 } }
        val gap = events.first { it.second == 6 }
        assertEquals("gap", gap.first)
        val s = synchronized(sinks[0].samples) { sinks[0].samples.toList() }
        val firstEnd = s.indexOfLast { it.toInt() == 100 } + 1
        val secondStart = s.indexOfFirst { it.toInt() == 200 }
        assertEquals((secondStart - firstEnd) * 1000.0 / RATE, gap.third!!, 0.001)
        assertTrue(gap.third!! > 100)
    }

    @Test
    fun `done waits for the sound, not for the last write`() {
        val began = System.nanoTime()
        player.enqueue(tone(600, 100), clip = 1)
        await("done") { events.any { it.first == "done" } }
        assertTrue((System.nanoTime() - began) / 1_000_000 >= 590)
    }

    @Test
    fun `a clip shorter than the buffer is still played`() {
        player.enqueue(tone(60, 100), clip = 1)
        await("done", 1500) { events.any { it.first == "done" } }
    }

    @Test
    fun `stopping reports done at once and the next reply starts afresh`() {
        player.enqueue(tone(2000, 100), clip = 1)
        player.enqueue(tone(2000, 100), clip = 2)
        await("start") { events.any { it.first == "ago" } }
        player.stopAll()
        assertFalse(player.busy)
        assertEquals(Triple("done", 2, null), events.last())
        player.enqueue(tone(250, 200), clip = 3)
        await("new reply done") { events.any { it.first == "done" && it.second == 3 } }
        assertEquals(2, sinks.size)
        assertTrue(sinks[0].closed)
        assertNull(events.firstOrNull { it.first == "gap" })
        assertEquals(1, events.count { it.first == "done" && it.second == 2 })
    }

    @Test
    fun `stereo is counted in frames and quieter chunks are scaled`() {
        player.enqueue(tone(300, 100, channels = 2), scale = 0.5f, clip = 1)
        player.enqueue(tone(300, 100, channels = 2), clip = 2)
        val began = System.nanoTime()
        await("done") { events.any { it.first == "done" } }
        val ms = (System.nanoTime() - began) / 1_000_000
        assertTrue("took $ms ms", ms in 560..1100)
        assertEquals(50, sinks[0].samples[10].toInt())
        assertEquals(0.0, events.first { it.first == "gap" }.third!!, 0.0)
    }

    @Test
    fun `a stop while the output opens does not leave the phone thinking it speaks`() {
        val busy = CopyOnWriteArrayList<Boolean>()
        val opening = java.util.concurrent.CountDownLatch(1)
        val slow = SpeechPlayer(
            open = { rate, channels ->
                opening.countDown()
                Thread.sleep(150)
                FakeSink(rate, channels)
            },
            onBusy = { busy.add(it) }
        )
        slow.enqueue(tone(300, 100), clip = 1)
        opening.await()
        slow.stopAll()
        await("the output to open") { busy.contains(true) }
        await("quiet after the stop") { !busy.last() }
        slow.release()
    }

    @Test
    fun `the app's own sounds are not reported`() {
        player.enqueue(tone(200, 100))
        await("quiet") { !player.busy }
        assertTrue(events.isEmpty())
        assertNotNull(sinks.firstOrNull())
    }
}
