package com.torva.checkers

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class LinkLogTest {
    @get:Rule
    val folder = TemporaryFolder()

    private var wall = 1_800_000_000_000L
    private var ticks = 50_000L
    private val file by lazy { File(folder.root, "link_log.tsv") }

    private fun log() = LinkLog(file, { wall }, { ticks }, { throw it })

    private fun pass(ms: Long) {
        wall += ms
        ticks += ms
    }

    private fun LinkLog.connect(seen: Long? = 0L) {
        up(-42)
        greeted(seen)
    }

    @Test
    fun aDropIsNotedOnceWithHowLongItWasQuiet() {
        val log = log()
        log.start(null)
        log.connect()
        assertNotNull(log.nextPing())
        pass(20_000)
        log.wifi(false, null)
        log.down(null)
        repeat(5) { pass(3_000); log.down(null) } // failed attempts while it is away
        log.wifi(true, -50)
        log.connect()
        val sent = log.pending()
        assertEquals(listOf("start", "up", "wifi_off", "down", "wifi_on", "up"), sent.map { it.kind })
        assertEquals(20.0, sent[3].seconds, 0.001)
        assertEquals(false, sent[3].wifi)
        assertTrue(sent.zipWithNext().all { (a, b) -> a.id < b.id })
    }

    @Test
    fun onlyALateAnswerIsAStallAndNotOneTheServerWasBusyFor() {
        val log = log()
        log.connect()
        val first = log.nextPing()!!
        assertNull(log.nextPing()) // one at a time
        pass(300)
        log.pong(first, 0.0, -42)
        pass(5_000)
        val busy = log.nextPing()!!
        pass(6_000)
        log.pong(busy, 5.5, -42)
        pass(5_000)
        val late = log.nextPing()!!
        pass(4_000)
        log.pong(late, 0.0, -42)
        log.pong(late, 0.0, -42) // twice does not count
        val slow = log.pending().filter { it.kind == "slow" }
        assertEquals(listOf(4.0), slow.map { it.seconds })
    }

    @Test
    fun anOlderServerIsLeftAlone() {
        val log = log()
        log.connect(seen = null)
        assertNull(log.nextPing())
        assertTrue(log.pending().isEmpty())
    }

    @Test
    fun handsOverInPartsAndOnlyWhatIsNew() {
        val log = log()
        repeat(150) { log.up(null); log.down(null) }
        log.connect()
        val first = log.pending()
        assertEquals(LinkLog.BATCH, first.size)
        log.acknowledged(first.last().id)
        assertEquals(101, log.pending().size)
        log.acknowledged(log.pending().last().id)
        assertTrue(log.pending().isEmpty())
    }

    @Test
    fun remembersAcrossARestartAndForgetsAfterADay() {
        log().apply { start(null); up(-40); down(-90) }
        pass(25 * 3_600_000L)
        log().apply { start(null) }
        file.appendText("18000\t17") // the power went out in the middle of a line
        val log = log()
        log.connect()
        assertEquals(listOf("down", "start", "up"), log.pending().map { it.kind })
        assertEquals(-90, log.pending().first().rssi)
    }

    @Test
    fun aClockSetAfterTheBootDoesNotStretchTheRecord() {
        val right = wall
        wall = 1_000L
        val log = log()
        log.start(null)
        pass(9_000)
        wall = right
        log.connect()
        assertEquals(listOf(right - 9_000, right), log.pending().map { it.t })
    }

    @Test
    fun aFreshInstallIsNotTakenForOldNotes() {
        val log = log()
        log.start(null)
        log.connect(seen = wall + 60_000)
        log.down(null)
        log.connect(seen = wall + 60_000)
        assertEquals(listOf("down", "up"), log.pending().map { it.kind })
    }
}
