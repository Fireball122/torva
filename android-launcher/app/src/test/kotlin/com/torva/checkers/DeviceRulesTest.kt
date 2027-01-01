package com.torva.checkers

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class DeviceRulesTest {
    @Test
    fun aRestartNeverSwallowsAnAlarm() {
        assertTrue(DeviceRules.safeToRestart(ringing = false, secondsToNext = null))
        assertTrue(DeviceRules.safeToRestart(ringing = false, secondsToNext = 3600.0))
        assertFalse(DeviceRules.safeToRestart(ringing = false, secondsToNext = 120.0))
        assertFalse(DeviceRules.safeToRestart(ringing = true, secondsToNext = null))
    }

    @Test
    fun updatesByItselfOnlyAtNightAsOwnerAndNeverTheSameFailureTwice() {
        fun installs(owner: Boolean = true, hour: Int = 3, installed: Int = 9, offered: Int = 10, failed: Int = 0) =
            DeviceRules.installsByItself(owner, hour, installed, offered, failed)
        assertTrue(installs())
        assertTrue(installs(hour = 4))
        assertFalse(installs(hour = 5))
        assertFalse(installs(hour = 14))
        assertFalse(installs(owner = false))
        assertFalse(installs(offered = 9))
        assertFalse(installs(offered = 8))
        assertFalse(installs(failed = 10))
        assertTrue(installs(offered = 11, failed = 10))
    }

    @Test
    fun otherScreensGetTheirOwnStableName() {
        assertEquals("screen-lenovo-tab-m10-3f9a", DeviceRules.screenId("Lenovo Tab M10", "aa12bb3F9A"))
        assertEquals("screen-3f9a", DeviceRules.screenId("***", "3f9a"))
        val id = DeviceRules.screenId("A very long tablet name that goes on and on", "00ff")
        assertEquals(id, DeviceRules.cleanId(id))
    }

    @Test
    fun aNameFromOutsideIsChecked() {
        assertEquals("kitchen", DeviceRules.cleanId(" Kitchen "))
        assertNull(DeviceRules.cleanId("phone-sam")) // the server treats these as phones
        assertNull(DeviceRules.cleanId("a b"))
        assertNull(DeviceRules.cleanId("x&device_id=y"))
        assertNull(DeviceRules.cleanId(null))
    }

    @Test
    fun aServerAddressCanBeTypedShort() {
        assertEquals("http://192.168.50.10:8765/", DeviceRules.serverUrl("192.168.50.10"))
        assertEquals("http://192.168.50.10:8765/", DeviceRules.serverUrl(" http://192.168.50.10:8765/ "))
        assertEquals("http://homeserver:9000/", DeviceRules.serverUrl("Homeserver:9000"))
        assertEquals("https://torva.example.com/", DeviceRules.serverUrl("https://torva.example.com"))
        listOf("", "not an address", "http://", "ftp://x", "host:99999", "host/path").forEach {
            assertNull(it, DeviceRules.serverUrl(it))
        }
    }
}
