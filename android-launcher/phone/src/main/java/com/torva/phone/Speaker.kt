package com.torva.phone

import android.content.Context
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.util.Base64
import com.torva.audio.AudioTrackSink
import com.torva.audio.SpeechPlayer
import com.torva.audio.Wav
import org.json.JSONObject

/**
 * Plays server speech and chimes as assistant audio. Audio focus is requested (ducking other apps, such as music or
 * Maps guidance) before the first chunk of a reply and given back after the last one. [report] tells the server what
 * really played.
 */
class Speaker(context: Context, report: (JSONObject) -> Unit) {
    private val audioManager = context.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    private val focusLock = Any()
    private var focus: AudioFocusRequest? = null // guarded by focusLock
    private val player = SpeechPlayer(
        onStart = { clip, gap, ago -> report(SpeechPlayer.startMessage(clip, gap, ago)) },
        onDone = { report(SpeechPlayer.doneMessage(it)) },
        onBusy = { if (it) requestFocus() else abandonFocus() }
    )

    /** True while a chunk is playing or queued; the wake word is not listened for meanwhile. */
    val busy: Boolean get() = player.busy

    fun enqueueWavBase64(b64: String, volumeScale: Float = 1f, clip: Int = 0) {
        val bytes = try {
            Base64.decode(b64, Base64.DEFAULT)
        } catch (_: IllegalArgumentException) {
            return
        }
        player.enqueue(Wav.parse(bytes) ?: return, volumeScale, clip)
    }

    fun stopAll() = player.stopAll()

    fun release() = player.release()

    private fun requestFocus() = synchronized(focusLock) {
        if (focus != null) return
        val request = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
            .setAudioAttributes(AudioTrackSink.ATTRIBUTES)
            .setOnAudioFocusChangeListener { }
            .build()
        if (audioManager.requestAudioFocus(request) == AudioManager.AUDIOFOCUS_REQUEST_GRANTED) focus = request
    }

    private fun abandonFocus() = synchronized(focusLock) {
        val request = focus ?: return
        focus = null
        runCatching { audioManager.abandonAudioFocusRequest(request) }
        Unit
    }
}
