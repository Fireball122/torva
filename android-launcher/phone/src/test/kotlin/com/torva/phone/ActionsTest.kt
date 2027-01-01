package com.torva.phone

import org.junit.Assert.assertEquals
import org.junit.Test

class ActionsTest {
    @Test
    fun navigateUriMatchesGoogleMapsFormat() {
        assertEquals(
            "google.navigation:q=39.750000,-104.980000&mode=d",
            ActionUris.navigate(39.75, -104.98, "d"),
        )
    }

    @Test
    fun walkingAndCyclingModesPassThrough() {
        assertEquals("google.navigation:q=1.000000,2.000000&mode=w", ActionUris.navigate(1.0, 2.0, "w"))
        assertEquals("google.navigation:q=1.000000,2.000000&mode=b", ActionUris.navigate(1.0, 2.0, "b"))
    }

    @Test
    fun unknownModeDefaultsToDriving() {
        assertEquals("google.navigation:q=1.000000,2.000000&mode=d", ActionUris.navigate(1.0, 2.0, "x"))
    }

    @Test
    fun geoFallbackCarriesTheQuery() {
        assertEquals("geo:39.750000,-104.980000?q=Union+Station", ActionUris.geoFallback(39.75, -104.98, "Union Station"))
    }

    @Test
    fun navigateByNameEncodesThePlace() {
        assertEquals("google.navigation:q=the+airport&mode=d", ActionUris.navigateByName("the airport"))
    }
}
