package com.torva.phone

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class IntentParserTest {
    private fun p(text: String) = IntentParser.parse(text)

    @Test fun navigateTo() = assertEquals(VoiceIntent.Navigate("union station"), p("Navigate to Union Station"))
    @Test fun driveTo() = assertEquals(VoiceIntent.Navigate("the airport"), p("drive to the airport"))
    @Test fun directionsTo() = assertEquals(VoiceIntent.Navigate("colorado springs"), p("directions to Colorado Springs"))
    @Test fun takeMeTo() = assertEquals(VoiceIntent.Navigate("the office"), p("take me to the office."))
    @Test fun takeMeHome() = assertEquals(VoiceIntent.Navigate("home"), p("take me home"))
    @Test fun driveHome() = assertEquals(VoiceIntent.Navigate("home"), p("drive home"))

    @Test fun callName() = assertEquals(VoiceIntent.Call("mom"), p("call mom"))
    @Test fun callFullName() = assertEquals(VoiceIntent.Call("john smith"), p("Call John Smith"))

    @Test fun timerMinutes() = assertEquals(VoiceIntent.Timer(300), p("set a timer for 5 minutes"))
    @Test fun timerOneMinute() = assertEquals(VoiceIntent.Timer(60), p("set a timer for one minute"))
    @Test fun timerSeconds() = assertEquals(VoiceIntent.Timer(30), p("set a timer for 30 seconds"))
    @Test fun timerHours() = assertEquals(VoiceIntent.Timer(7200), p("set a timer for two hours"))
    @Test fun timerAdjective() = assertEquals(VoiceIntent.Timer(600), p("set a 10 minute timer"))
    @Test fun timerHalfHour() = assertEquals(VoiceIntent.Timer(1800), p("set a timer for half an hour"))

    @Test fun alarmAm() = assertEquals(VoiceIntent.Alarm(7, 0), p("set an alarm for 7 am"))
    @Test fun alarmPmMinutes() = assertEquals(VoiceIntent.Alarm(19, 30), p("set an alarm for 7:30 pm"))
    @Test fun alarmNoon() = assertEquals(VoiceIntent.Alarm(12, 0), p("set an alarm for 12 pm"))
    @Test fun alarmMidnight() = assertEquals(VoiceIntent.Alarm(0, 15), p("set an alarm for 12:15 am"))

    @Test fun timeNow() = assertEquals(VoiceIntent.Time, p("what time is it"))
    @Test fun timeAsk() = assertEquals(VoiceIntent.Time, p("what's the time"))
    @Test fun dateAsk() = assertEquals(VoiceIntent.Date, p("what's the date"))
    @Test fun dayAsk() = assertEquals(VoiceIntent.Date, p("what day is it"))

    @Test fun pause() = assertEquals(VoiceIntent.Media("pause"), p("pause"))
    @Test fun playMusic() = assertEquals(VoiceIntent.Media("play"), p("play the music"))
    @Test fun resume() = assertEquals(VoiceIntent.Media("play"), p("resume"))
    @Test fun skip() = assertEquals(VoiceIntent.Media("next"), p("skip"))
    @Test fun next() = assertEquals(VoiceIntent.Media("next"), p("next"))
    @Test fun previous() = assertEquals(VoiceIntent.Media("previous"), p("previous song"))
    @Test fun stop() = assertEquals(VoiceIntent.Media("stop"), p("stop"))

    @Test fun volumeUp() = assertEquals(VoiceIntent.Volume(true), p("volume up"))
    @Test fun volumeDown() = assertEquals(VoiceIntent.Volume(false), p("turn the volume down"))

    @Test fun openApp() = assertEquals(VoiceIntent.OpenApp("spotify"), p("open Spotify"))
    @Test fun launchApp() = assertEquals(VoiceIntent.OpenApp("camera"), p("launch the camera"))

    @Test fun personaWild() = assertEquals(VoiceIntent.SetPersona("wild"), p("be wild"))
    @Test fun personaStraight() = assertEquals(VoiceIntent.SetPersona("straight"), p("go straight"))
    @Test fun personaRelaxed() = assertEquals(VoiceIntent.SetPersona("relaxed"), p("switch to relaxed mode"))

    @Test fun politePrefix() = assertEquals(VoiceIntent.Timer(120), p("Please set a timer for 2 minutes"))

    // Things the offline parser must leave alone.
    @Test fun weatherIsUnknown() = assertNull(p("what's the weather like"))
    @Test fun jokeIsUnknown() = assertNull(p("tell me a joke"))
    @Test fun homepageIsNotNavigation() = assertNull(p("take me to my homepage"))
    @Test fun timerNeedsDuration() = assertNull(p("set a timer"))
    @Test fun callNeedsName() = assertNull(p("call"))
    @Test fun emptyIsUnknown() = assertNull(p("   "))
}
