package com.torva.checkers

import java.io.File

/**
 * The last 24 hours of this display's connection, noted here because the server cannot see why a display went quiet.
 * Kept in a file across restarts and handed to the server after every reconnect (see server/link_log.py).
 */
class LinkLog(
    private val file: File,
    private val wall: () -> Long,
    private val ticks: () -> Long,
    private val problem: (Throwable) -> Unit = {}
) {
    /** `ticks` is 0 for a note of an earlier run; `t` is what the clock said, which is wrong until it is set after a boot. */
    data class Event(
        val id: Long, val t: Long, val kind: String, val seconds: Double, val wifi: Boolean, val rssi: Int?, val ticks: Long = 0
    )

    private val events = ArrayDeque<Event>()
    private var lines = 0
    private var lastId = 0L
    private var acked = 0L
    private var connected = false
    private var wifi = true
    /** The server keeps this record too; an older one does not answer heartbeats, which is not a stall. */
    private var understood = false
    private var pingId = 0L
    private var pingAt = 0L

    init {
        runCatching { if (file.exists()) file.readLines().mapNotNullTo(events, ::parse) }.onFailure(problem)
        lastId = events.maxOfOrNull { it.id } ?: 0L
        rewrite()
    }

    /** The app started, or dropped its connection on purpose: what follows is not a lost connection. */
    @Synchronized
    fun start(rssi: Int?) {
        connected = false
        forgetPing()
        note("start", 0.0, rssi)
    }

    @Synchronized
    fun up(rssi: Int?) {
        connected = true
        understood = false
        forgetPing()
        note("up", 0.0, rssi)
    }

    /** Called for every failed attempt; only the first one after a working connection is a drop. */
    @Synchronized
    fun down(rssi: Int?) {
        if (!connected) return
        connected = false
        val silent = if (pingId != 0L) (ticks() - pingAt) / 1000.0 else 0.0
        forgetPing()
        note("down", silent, rssi)
    }

    @Synchronized
    fun wifi(on: Boolean, rssi: Int?) {
        if (wifi == on) return
        wifi = on
        note(if (on) "wifi_on" else "wifi_off", 0.0, rssi)
    }

    /** The server's greeting: the newest note it has, or null when it keeps no record. */
    @Synchronized
    fun greeted(seen: Long?) {
        understood = seen != null
        acked = seen ?: 0L
        lastId = maxOf(lastId, acked) // this app may have been installed afresh
    }

    @Synchronized
    fun acknowledged(id: Long) {
        acked = maxOf(acked, id)
    }

    /** The heartbeat to send now; null while the previous one is still unanswered. */
    @Synchronized
    fun nextPing(): Long? {
        if (!connected || !understood || pingId != 0L) return null
        pingAt = ticks()
        pingId = maxOf(pingAt, 1L)
        return pingId
    }

    /** `busy` is how long the server was occupied with something else; that is not the network's fault. */
    @Synchronized
    fun pong(id: Long, busy: Double, rssi: Int?) {
        if (id != pingId || id == 0L) return
        val waited = (ticks() - pingAt) / 1000.0 - busy
        forgetPing()
        if (waited > STALL_S) note("slow", waited, rssi)
    }

    /** What the server does not have yet, oldest first, timed by the clock of now. */
    @Synchronized
    fun pending(): List<Event> {
        if (!connected || !understood) return emptyList()
        val offset = wall() - ticks()
        return events.asSequence().filter { it.id > acked }.take(BATCH)
            .map { if (it.ticks > 0) it.copy(t = it.ticks + offset) else it }.toList()
    }

    private fun forgetPing() {
        pingId = 0L
    }

    private fun note(kind: String, seconds: Double, rssi: Int?) {
        val now = wall()
        lastId = maxOf(lastId + 1, now)
        val event = Event(lastId, now, kind, seconds, wifi, rssi, ticks())
        events.addLast(event)
        while (events.size > MAX_EVENTS) events.removeFirst()
        if (lines > 2 * MAX_EVENTS) return rewrite()
        runCatching { file.appendText(format(event)) }.onFailure(problem)
        lines++
    }

    /** Forget what is older than a day. The newest older note stays: it tells how long there has been a record. */
    private fun rewrite() {
        val oldest = wall() - KEEP_MS
        while (events.size > MAX_EVENTS || (events.size > 1 && events[1].t < oldest)) events.removeFirst()
        lines = events.size
        runCatching {
            val fresh = File(file.path + ".new")
            fresh.writeText(events.joinToString("", transform = ::format))
            check(fresh.renameTo(file)) { "could not replace ${file.name}" }
        }.onFailure(problem)
    }

    private fun format(e: Event) = "${e.id}\t${e.t}\t${e.kind}\t${e.seconds}\t${e.wifi}\t${e.rssi ?: ""}\n"

    /** null for a line that was cut off by a power failure. */
    private fun parse(line: String): Event? {
        val p = line.split('\t')
        if (p.size != 6) return null
        return Event(
            p[0].toLongOrNull() ?: return null, p[1].toLongOrNull() ?: return null, p[2],
            p[3].toDoubleOrNull() ?: return null, p[4] == "true", p[5].toIntOrNull()
        )
    }

    companion object {
        const val PING_MS = 5_000L
        const val BATCH = 200
        const val MAX_EVENTS = 8000
        private const val STALL_S = 2.0
        private const val KEEP_MS = 24 * 3_600_000L
    }
}
