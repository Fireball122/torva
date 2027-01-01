package com.torva.net

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ServerFinderTest {
    @Test
    fun asksEveryNeighborButNotItself() {
        val hosts = ServerFinder.neighbors(listOf("192.168.50.7"))
        assertEquals(253, hosts.size)
        assertFalse("192.168.50.7" in hosts)
        assertTrue("192.168.50.1" in hosts && "192.168.50.254" in hosts)
        assertEquals(emptyList<String>(), ServerFinder.neighbors(emptyList()))
    }

    @Test
    fun returnsTheOneThatAnswers() {
        val hosts = ServerFinder.neighbors(listOf("192.168.50.7"))
        assertEquals("http://192.168.50.10:8765", ServerFinder.search(hosts, 8765) { host, _ -> host == "192.168.50.10" })
        assertNull(ServerFinder.search(hosts, 8765) { _, _ -> false })
    }

    @Test
    fun anotherWebServerIsNotTorva() {
        assertTrue(ServerFinder.looksLikeTorva("""{"status":"ok","wakeword":{},"displays":[]}"""))
        assertFalse(ServerFinder.looksLikeTorva("""{"status":"ok"}"""))
    }
}
