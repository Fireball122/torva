package com.torva.checkers

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.media.MediaPlayer
import android.os.Handler
import android.os.Looper
import java.io.File
import java.util.concurrent.Executors
import kotlin.math.PI
import kotlin.math.exp
import kotlin.math.min
import kotlin.math.roundToInt
import kotlin.math.sin

/**
 * Plays alarm-clock audio strictly on AudioAttributes.USAGE_ALARM / STREAM_ALARM:
 *  - cached Jellyfin MP3 at filesDir/alarm_cache/<alarm_id>.mp3, followed by similar songs downloaded one
 *    at a time from the server, until stopped; the alarm's own song repeats while the server is away
 *  - bundled synthesized chime loop only when no cached file exists
 *  - per-alarm volume 1..10 and minute-by-minute ascending ramp, restoring STREAM_ALARM on stop.
 */
class AlarmPlayer private constructor(private val appContext: Context) {
    private val handler = Handler(Looper.getMainLooper())
    private val audioManager = appContext.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    private var mediaPlayer: MediaPlayer? = null
    private var chimeTrack: AudioTrack? = null
    private var chimeThread: Thread? = null
    private var savedAlarmVolume: Int? = null
    private var currentTimer: LocalTimer? = null
    @Volatile
    private var stopped = false
    @Volatile
    private var activeId: String? = null
    private val loader = Executors.newSingleThreadExecutor()
    private val mixDir = File(appContext.cacheDir, "alarm_mix")
    private var mix: List<String> = emptyList() // loader thread only
    private var mixIndex = 0 // loader thread only
    private var song: File? = null // the alarm's own song
    private var playing: File? = null
    private var nextSong: File? = null // downloaded and waiting
    private var loading = false // main thread only
    private var volume = 1f

    companion object {
        private const val DUCKED_VOLUME = 0.15f
        private const val DUCK_MS = 8000L
        // The song drowns out a spoken "stop", and the server has no copy of it to subtract: leave regular openings.
        private const val DIP_MS = 3000L
        private const val DIP_EVERY_MS = 15000L
        private const val FIRST_DIP_MS = 6000L

        @Volatile
        private var active: AlarmPlayer? = null

        @Synchronized
        fun start(context: Context, timer: LocalTimer) {
            val existing = active
            if (existing != null && existing.activeId == timer.id && !existing.stopped) return
            existing?.stopInternal(deleteCacheOnStop = true)
            val player = AlarmPlayer(context.applicationContext)
            active = player
            player.play(timer)
        }

        @Synchronized
        fun stopCurrent() {
            active?.stopInternal(deleteCacheOnStop = true)
            active = null
        }

        /** Play quietly for a few seconds so a spoken "stop" or "turn it off" can be heard. */
        @Synchronized
        fun duck() {
            active?.duckNow()
        }

        fun currentAlarmId(): String? = active?.activeId
    }

    private fun play(timer: LocalTimer) {
        currentTimer = timer
        activeId = timer.id
        stopped = false
        configureVolumeAndRamp(timer)
        handler.postDelayed(listenDip, FIRST_DIP_MS)

        mixDir.listFiles()?.forEach { it.delete() }
        val file = AlarmCacheManager.fileFor(appContext, timer.id)
        if (file.isFile && file.length() > 0L && playSong(file)) {
            song = file
            val itemId = timer.media?.optString("item_id").orEmpty()
            if (itemId.isNotBlank()) queueNextSong(itemId)
            return
        }
        playFallbackChime()
    }

    private fun duckNow() {
        handler.post {
            handler.removeCallbacks(restoreVolume)
            setPlayerVolume(DUCKED_VOLUME)
            handler.postDelayed(restoreVolume, DUCK_MS)
        }
    }

    private val restoreVolume = Runnable { setPlayerVolume(1f) }

    private val listenDip = object : Runnable {
        override fun run() {
            if (stopped) return
            if (volume == 1f) { // not already quiet because somebody is talking
                setPlayerVolume(DUCKED_VOLUME)
                handler.postDelayed(restoreVolume, DIP_MS)
            }
            handler.postDelayed(this, DIP_EVERY_MS)
        }
    }

    private fun setPlayerVolume(level: Float) {
        volume = level
        runCatching { mediaPlayer?.setVolume(level, level) }
        runCatching { chimeTrack?.setVolume(level) }
    }

    private fun queueNextSong(itemId: String) {
        if (stopped || loading || nextSong != null) return
        loading = true
        loader.execute {
            val ready = downloadNext(itemId)
            handler.post {
                loading = false
                nextSong = ready
            }
        }
    }

    private fun downloadNext(itemId: String): File? {
        if (stopped) return null
        if (mix.isEmpty()) mix = AlarmCacheManager.mix(appContext, itemId)
        if (mix.isEmpty()) return null
        mixDir.mkdirs()
        val target = File(mixDir, "${AlarmCacheManager.safeId(activeId ?: itemId)}_${mixIndex}.mp3")
        val url = mix[mixIndex++ % mix.size]
        return target.takeIf { AlarmCacheManager.fetch(appContext, url, it) }
    }

    private fun playNext(itemId: String) {
        if (stopped) return
        val previous = playing
        val next = nextSong ?: song
        nextSong = null
        mediaPlayer?.let { runCatching { it.release() } }
        mediaPlayer = null
        if (next == null || !playSong(next)) {
            if (song?.let { playSong(it) } != true) playFallbackChime()
        }
        if (previous != null && previous != song && previous != playing) previous.delete()
        if (itemId.isNotBlank()) queueNextSong(itemId)
    }

    private fun configureVolumeAndRamp(timer: LocalTimer) {
        val max = audioManager.getStreamMaxVolume(AudioManager.STREAM_ALARM).coerceAtLeast(1)
        val startLevel = when {
            timer.ascending -> timer.ascendingStart
            timer.volumeLevel != null -> timer.volumeLevel
            else -> null
        } ?: return
        savedAlarmVolume = runCatching { audioManager.getStreamVolume(AudioManager.STREAM_ALARM) }.getOrNull()
        val clampedStart = startLevel.coerceIn(1, 10)
        applyAlarmLevel(max, clampedStart)
        if (!timer.ascending) return

        val maxLevel = timer.ascendingMax.coerceIn(1, 10).coerceAtLeast(clampedStart)
        if (maxLevel <= clampedStart) return
        val stepMs = timer.ascendingStepSec.coerceAtLeast(1) * 1000L
        val runnable = object : Runnable {
            var current = clampedStart
            override fun run() {
                if (stopped || current >= maxLevel) return
                current += 1
                applyAlarmLevel(max, current)
                handler.postDelayed(this, stepMs)
            }
        }
        handler.postDelayed(runnable, stepMs)
    }

    private fun applyAlarmLevel(max: Int, level: Int) {
        val target = ((level.coerceIn(1, 10) / 10.0) * max).roundToInt().coerceIn(0, max)
        runCatching { audioManager.setStreamVolume(AudioManager.STREAM_ALARM, target, 0) }
    }

    private fun playSong(file: File): Boolean {
        val mp = MediaPlayer()
        return try {
            mp.setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_ALARM)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                    .build()
            )
            mp.setDataSource(file.absolutePath)
            val itemId = currentTimer?.media?.optString("item_id").orEmpty()
            mp.setOnCompletionListener { playNext(itemId) }
            mp.setVolume(volume, volume)
            mp.setOnErrorListener { _, _, _ ->
                runCatching { mp.release() }
                if (mediaPlayer === mp) mediaPlayer = null
                if (!stopped) {
                    handler.post {
                        mediaPlayer?.let { runCatching { it.release() } }
                        mediaPlayer = null
                        // A bad follow-on song goes back to the alarm's own; only that failing means the chime.
                        if (song != null && file != song) playNext(itemId) else playFallbackChime()
                    }
                }
                true
            }
            mp.prepare()
            mp.start()
            mediaPlayer = mp
            playing = file
            true
        } catch (_: Exception) {
            runCatching { mp.release() }
            false
        }
    }

    private fun playFallbackChime() {
        if (stopped) return
        val rate = 24000
        val pcm = buildAlarmChime(rate)
        val minBuf = AudioTrack.getMinBufferSize(rate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT)
        if (minBuf <= 0) return
        val track = try {
            AudioTrack.Builder()
                .setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_ALARM)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .build()
                )
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setSampleRate(rate)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                        .build()
                )
                .setBufferSizeInBytes(maxOf(minBuf, 8192))
                .setTransferMode(AudioTrack.MODE_STREAM)
                .build()
        } catch (_: Exception) {
            return
        }
        chimeTrack = track
        runCatching { track.play() }
        val thread = Thread({
            try {
                while (!stopped) {
                    val written = track.write(pcm, 0, pcm.size, AudioTrack.WRITE_BLOCKING)
                    if (written <= 0) break
                }
            } catch (_: Exception) {
            }
        }, "torva-alarm-chime").apply { isDaemon = true; start() }
        chimeThread = thread
    }

    private fun buildAlarmChime(rate: Int): ShortArray {
        val notes = listOf(
            880.0 to 0.16, 0.0 to 0.08, 880.0 to 0.16, 0.0 to 0.08,
            1174.66 to 0.24, 0.0 to 0.10, 880.0 to 0.20, 0.0 to 0.45
        )
        val total = notes.sumOf { (rate * it.second).toInt() }
        val pcm = ShortArray(total)
        var offset = 0
        for ((freq, dur) in notes) {
            val count = (rate * dur).toInt()
            if (freq > 0.0) {
                for (i in 0 until count) {
                    val t = i.toDouble() / rate
                    val env = min(1.0, t / 0.012) * exp(-t * (3.6 / maxOf(dur, 0.05)))
                    val v = sin(2.0 * PI * freq * t) * env * 0.42
                    pcm[offset + i] = (v * 32767.0).toInt().coerceIn(-32768, 32767).toShort()
                }
            }
            offset += count
        }
        return pcm
    }

    private fun stopInternal(deleteCacheOnStop: Boolean) {
        stopped = true
        handler.removeCallbacksAndMessages(null)
        loader.shutdownNow()
        mixDir.listFiles()?.forEach { it.delete() }
        val mp = mediaPlayer
        mediaPlayer = null
        if (mp != null) {
            runCatching { mp.stop() }
            runCatching { mp.release() }
        }
        val track = chimeTrack
        chimeTrack = null
        if (track != null) {
            runCatching { track.pause() }
            runCatching { track.flush() }
            runCatching { track.stop() }
            runCatching { track.release() }
        }
        chimeThread?.interrupt()
        chimeThread = null
        savedAlarmVolume?.let { original ->
            runCatching { audioManager.setStreamVolume(AudioManager.STREAM_ALARM, original, 0) }
        }
        savedAlarmVolume = null
        val timer = currentTimer
        if (deleteCacheOnStop && timer != null && timer.kind == "alarm" && !timer.repeatDaily) {
            AlarmCacheManager.delete(appContext, timer.id)
        }
        activeId = null
    }
}
