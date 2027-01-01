package com.torva.phone

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ServerLinkTest {
    private val config = object : LinkConfig {
        override val lanUrl = "http://192.168.50.10:8765"
        override val tailUrl = "http://100.64.0.10:8765"
        override val token = "sekrit"
        override val deviceId = "phone-pixel"
    }

    @Test
    fun reachableLanIsChosenWithoutToken() {
        val probed = ArrayList<Pair<String, Int>>()
        val link = ServerLink(config) { url, ms -> probed.add(url to ms); true }
        val ep = link.pickBase()
        assertEquals(Endpoint("http://192.168.50.10:8765", viaTailnet = false), ep)
        assertEquals(listOf("http://192.168.50.10:8765/health" to 800), probed)
        assertEquals("ws://192.168.50.10:8765/ws/device?device_id=phone-pixel", link.wsUrl("/ws/device", ep))
        assertTrue(link.authHeaders(ep).isEmpty())
    }

    @Test
    fun unreachableLanFallsBackToTailnetWithToken() {
        val link = ServerLink(config) { _, _ -> false }
        val ep = link.pickBase()
        assertEquals(Endpoint("http://100.64.0.10:8765", viaTailnet = true), ep)
        assertEquals("ws://100.64.0.10:8765/ws/device?device_id=phone-pixel&token=sekrit", link.wsUrl("/ws/device", ep))
        assertEquals(mapOf("Authorization" to "Bearer sekrit"), link.authHeaders(ep))
        assertTrue(link.pageUrl(ep).endsWith("/?device_id=phone-pixel&token=sekrit"))
    }

    @Test
    fun withoutAnAwayAddressTheHomeAddressIsKept() {
        val homeOnly = object : LinkConfig by config {
            override val tailUrl = ""
        }
        val ep = ServerLink(homeOnly) { _, _ -> false }.pickBase()
        assertEquals(Endpoint("http://192.168.50.10:8765", viaTailnet = false), ep)
    }

    @Test
    fun threeFailuresMeanOffline() {
        val link = ServerLink(config) { _, _ -> false }
        assertEquals(LinkState.CONNECTING, link.state)
        link.onConnectFailure()
        assertEquals(LinkState.CONNECTING, link.state)
        link.onConnectFailure()
        assertEquals(LinkState.CONNECTING, link.state)
        link.onConnectFailure()
        assertEquals(LinkState.OFFLINE, link.state)
        link.onConnected()
        assertEquals(LinkState.ONLINE, link.state)
    }

    @Test
    fun backoffGrowsToFifteenSeconds() {
        val link = ServerLink(config) { _, _ -> false }
        val waits = (1..7).map { link.onConnectFailure(); link.backoffMs() }
        assertEquals(listOf(1000L, 2000L, 4000L, 8000L, 15000L, 15000L, 15000L), waits)
        assertFalse(link.state == LinkState.ONLINE)
    }
}
