package com.torva.checkers

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.graphics.BitmapFactory
import android.media.AudioManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.os.VibrationEffect
import android.os.Vibrator
import android.provider.Settings
import android.util.Base64
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString.Companion.toByteString
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.TimeUnit

/**
 * Foreground kiosk service:
 *  - streams continuous 16 kHz mono PCM16 audio to the server's /ws/device
 *  - plays server TTS chunks/chimes natively via AudioTrack
 *  - maintains local offline timers/alarms through AlarmManager
 *  - bridges browser UI PTT / enrollment requests
 */
class KioskService : Service() {

    companion object {
        @Volatile
        var instance: KioskService? = null

        const val ACTION_LOCAL_TIMER_FIRED = "com.torva.checkers.action.LOCAL_TIMER_FIRED"
        const val CHANNEL_ID = "torva_kiosk"
        const val ALERT_CHANNEL_ID = "torva_alerts"
        private const val MIC_CHECK_MS = 15_000L
        private const val STATUS_MS = 60_000L
        private const val ANSWER_MS = 5_000L
        private const val UPDATE_CHECK_MS = 30 * 60_000L

        fun ensureChannels(context: Context) {
            val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            val low = NotificationChannel(
                CHANNEL_ID,
                "Torva kiosk",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Keeps Torva listening and connected"
                setShowBadge(false)
            }
            val high = NotificationChannel(
                ALERT_CHANNEL_ID,
                "Torva timers & alarms",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Timer and alarm alerts"
                enableVibration(true)
            }
            nm.createNotificationChannel(low)
            nm.createNotificationChannel(high)
        }

        fun showTimerNotification(context: Context, timer: LocalTimer) {
            runCatching {
                ensureChannels(context)
                val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
                val intent = Intent(context, MainActivity::class.java).apply {
                    addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NEW_TASK)
                    putExtra("timer_fired", true)
                }
                val pi = PendingIntent.getActivity(
                    context,
                    timer.id.hashCode(),
                    intent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
                val title = if (timer.kind == "alarm") "Alarm · ${timer.label}" else "${timer.label} done"
                val trackTitle = timer.mediaTitle()
                val body = if (trackTitle.isNotBlank()) "Playing $trackTitle" else "Your ${timer.label} ${timer.kind} is finished."
                val notif = Notification.Builder(context, ALERT_CHANNEL_ID)
                    .setSmallIcon(android.R.drawable.ic_lock_idle_alarm)
                    .setContentTitle(title)
                    .setContentText(body)
                    .setAutoCancel(true)
                    .setContentIntent(pi)
                    .setFullScreenIntent(pi, true)
                    .build()
                nm.notify(timer.id.hashCode(), notif)
            }
        }

        fun showAlertNotification(
            context: Context,
            alertId: String,
            title: String,
            message: String,
            snapshotB64: String?
        ) {
            runCatching {
                ensureChannels(context)
                val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
                val intent = Intent(context, MainActivity::class.java).apply {
                    addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NEW_TASK)
                }
                val pi = PendingIntent.getActivity(
                    context,
                    alertId.hashCode(),
                    intent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
                val style: Notification.Style = if (!snapshotB64.isNullOrBlank()) {
                    val pictureStyle = Notification.BigPictureStyle()
                        .setBigContentTitle(title)
                        .setSummaryText(message)
                    runCatching {
                        val bytes = Base64.decode(snapshotB64, Base64.DEFAULT)
                        val bmp = BitmapFactory.decodeByteArray(bytes, 0, bytes.size)
                        if (bmp != null) pictureStyle.bigPicture(bmp)
                    }
                    pictureStyle
                } else {
                    Notification.BigTextStyle().bigText(message)
                }
                val notif = Notification.Builder(context, ALERT_CHANNEL_ID)
                    .setSmallIcon(android.R.drawable.ic_dialog_info)
                    .setContentTitle(title)
                    .setContentText(message)
                    .setStyle(style)
                    .setAutoCancel(true)
                    .setContentIntent(pi)
                    .setFullScreenIntent(pi, true)
                    .build()
                nm.notify(alertId.hashCode(), notif)
            }
        }
    }

    private lateinit var wsClient: WsClient
    private lateinit var linkLog: LinkLog
    private lateinit var audioStreamer: AudioStreamer
    private lateinit var ttsPlayer: TtsPlayer
    private lateinit var timerStore: LocalTimerStore
    private lateinit var audioManager: AudioManager
    private val mainHandler = Handler(Looper.getMainLooper())
    private val okHttp = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    private var reconnectRunnable: Runnable? = null
    private var reconnectDelay = 2000L
    @Volatile
    private var connecting = false
    @Volatile
    private var audioStarted = false
    @Volatile
    private var enrolling = false

    /** Microphone off: audio is dropped here, on the device, so nothing leaves it. */
    @Volatile
    var micMuted = false
        private set
    private var enrollWebSocket: WebSocket? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    /** Android 14 refuses the microphone to a service that starts while nothing is on screen; see [goForeground]. */
    private var micInForeground = false
    private var lastScreenWakeAt = 0L
    private val recentFiredAt = java.util.concurrent.ConcurrentHashMap<String, Long>()

    private fun wakeDisplay(reason: String) {
        val now = SystemClock.elapsedRealtime()
        if (now - lastScreenWakeAt < 800L) return
        lastScreenWakeAt = now
        MainActivity.instance?.wakeDisplayFromEvent()
    }

    private fun shouldHandleFire(id: String): Boolean {
        if (id.isBlank()) return true
        val now = System.currentTimeMillis()
        val prev = recentFiredAt.put(id, now)
        if (recentFiredAt.size > 60) {
            val it = recentFiredAt.entries.iterator()
            while (it.hasNext()) {
                if (now - it.next().value > 20000L) it.remove()
            }
        }
        return prev == null || now - prev > 6000L
    }

    private val wsListener = object : WsClient.Listener {
        override fun onOpen() {
            connecting = false
            reconnectDelay = 2000L
            linkLog.up(DeviceInfo.rssi(this@KioskService))
            runCatching {
                val hello = JSONObject()
                    .put("type", "hello")
                    .put("device_id", KioskConfig.deviceId(this@KioskService))
                wsClient.sendText(hello.toString())
                sendStatus()
                if (micMuted) sendMicMute() // the server forgets it across restarts
            }
        }

        override fun onMessage(text: String) {
            handleServerMessage(text)
        }

        override fun onClosed(reason: String) {
            linkLog.down(DeviceInfo.rssi(this@KioskService))
            connecting = false
            scheduleReconnect()
        }

        override fun onFailure(error: Throwable) {
            linkLog.down(DeviceInfo.rssi(this@KioskService))
            connecting = false
            scheduleReconnect()
        }
    }

    override fun onCreate() {
        super.onCreate()
        instance = this
        micMuted = KioskConfig.micMuted(this)
        ensureChannels(this)
        goForeground()

        ttsPlayer = TtsPlayer(this) { sendJson(it) }
        timerStore = LocalTimerStore(this)
        audioManager = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        linkLog = LinkLog(File(filesDir, "link_log.tsv"), System::currentTimeMillis, SystemClock::elapsedRealtime) {
            Log.w("TorvaKiosk", "the connection record is not saved", it)
        }
        linkLog.start(DeviceInfo.rssi(this))
        wsClient = WsClient(wsListener)
        audioStreamer = AudioStreamer(this)

        runCatching {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Torva:KioskWakeLock").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
        runCatching {
            // Wi-Fi power saving delays and drops packets, and this device is always on mains power.
            val wifi = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
            @Suppress("DEPRECATION") // its replacement only works while the screen is on
            wifiLock = wifi.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "Torva:KioskWifi").apply {
                setReferenceCounted(false)
                acquire()
            }
        }.onFailure { Log.w("TorvaKiosk", "no Wi-Fi lock", it) }
        runCatching {
            (getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager)
                .registerDefaultNetworkCallback(networkBack, mainHandler)
        }.onFailure { Log.w("TorvaKiosk", "no network callback", it) }
        runCatching { timerStore.rescheduleAll() }
        startAudioIfPermitted()
        mainHandler.postDelayed(micCheck, MIC_CHECK_MS)
        mainHandler.postDelayed(statusTick, STATUS_MS)
        mainHandler.postDelayed(linkTick, LinkLog.PING_MS)
        mainHandler.postDelayed(updateTick, UPDATE_CHECK_MS)
        connectWs()
    }

    /**
     * With the microphone when Android allows it. It does not before the permission is given, nor (from Android 14) right
     * after a boot; the service then runs without it and asks again each time the screen comes to the front.
     */
    private fun goForeground() {
        val notification = buildOngoingNotification()
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            startForeground(1, notification)
            micInForeground = true
            return
        }
        val playback = ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        micInForeground = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED &&
            runCatching {
                startForeground(1, notification, playback or ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
            }.onFailure { Log.w("TorvaKiosk", "no microphone in the background yet", it) }.isSuccess
        if (!micInForeground) startForeground(1, notification, playback)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        goForegroundWithMic()
        if (intent?.action == ACTION_LOCAL_TIMER_FIRED) {
            val raw = intent.getStringExtra("timer_json")
            if (raw != null) {
                val timer = runCatching { LocalTimer.fromJson(JSONObject(raw)) }.getOrNull()
                if (timer != null) onLocalTimerFired(timer)
            }
        }
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        reconnectRunnable?.let { mainHandler.removeCallbacks(it) }
        reconnectRunnable = null
        mainHandler.removeCallbacks(micCheck)
        mainHandler.removeCallbacks(statusTick)
        mainHandler.removeCallbacks(linkTick)
        mainHandler.removeCallbacks(updateTick)
        runCatching {
            (getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager).unregisterNetworkCallback(networkBack)
        }
        stopEnrollment()
        runCatching { wsClient.close() }
        runCatching { audioStreamer.stop() }
        runCatching { AlarmPlayer.stopCurrent() }
        runCatching { ttsPlayer.release() }
        runCatching { wakeLock?.release() }
        wakeLock = null
        runCatching { wifiLock?.release() }
        wifiLock = null
        runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        if (instance === this) instance = null
        super.onDestroy()
    }

    // ------------------------------------------------------------- notification
    private fun buildOngoingNotification(): Notification {
        val intent = Intent(this, MainActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        }
        val pi = PendingIntent.getActivity(
            this,
            0,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return Notification.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("Torva")
            .setContentText("Listening locally · no Amazon")
            .setOngoing(true)
            .setContentIntent(pi)
            .build()
    }

    // ------------------------------------------------------------------ connect
    private fun connectWs() {
        if (connecting || wsClient.connected) return
        connecting = true
        runCatching {
            wsClient.connect(KioskConfig.wsUrl(this))
        }.onFailure {
            connecting = false
            scheduleReconnect()
        }
    }

    private fun scheduleReconnect() {
        reconnectRunnable?.let { mainHandler.removeCallbacks(it) }
        val runnable = Runnable {
            reconnectRunnable = null
            connectWs()
        }
        reconnectRunnable = runnable
        mainHandler.postDelayed(runnable, reconnectDelay)
        reconnectDelay = minOf(10000L, reconnectDelay + 1000L)
    }

    /** The router is back: do not sit out the rest of the waiting time. */
    private val networkBack = object : ConnectivityManager.NetworkCallback() {
        override fun onLost(network: Network) = linkLog.wifi(false, null)

        override fun onAvailable(network: Network) {
            linkLog.wifi(true, DeviceInfo.rssi(this@KioskService))
            val waiting = reconnectRunnable ?: return
            mainHandler.removeCallbacks(waiting)
            reconnectRunnable = null
            reconnectDelay = 2000L
            connectWs()
        }
    }

    /** Drop the connection and open a new one, to the server address of now. */
    fun reconnect() {
        mainHandler.post {
            reconnectRunnable?.let { mainHandler.removeCallbacks(it) }
            reconnectRunnable = null
            linkLog.start(DeviceInfo.rssi(this))
            wsClient.close()
            connecting = false
            connectWs()
        }
    }

    // ------------------------------------------------------- status and updates
    private val statusTick = object : Runnable {
        override fun run() {
            sendStatus()
            mainHandler.postDelayed(this, STATUS_MS)
        }
    }

    private val linkTick = object : Runnable {
        override fun run() {
            linkLog.nextPing()?.let { sendJson(JSONObject().put("type", "link_ping").put("id", it)) }
            handOverLinkLog()
            mainHandler.postDelayed(this, LinkLog.PING_MS)
        }
    }

    private fun handOverLinkLog() {
        val events = linkLog.pending().ifEmpty { return }
        val rows = JSONArray()
        for (e in events) {
            val row = JSONObject().put("id", e.id).put("t", e.t / 1000.0).put("kind", e.kind).put("wifi", e.wifi)
            if (e.seconds > 0) row.put("s", e.seconds)
            e.rssi?.let { row.put("rssi", it) }
            rows.put(row)
        }
        sendJson(JSONObject().put("type", "link_log").put("now", System.currentTimeMillis() / 1000.0).put("events", rows))
    }

    private val updateTick = object : Runnable {
        override fun run() {
            Updater.check(this@KioskService, asked = false)
            mainHandler.postDelayed(this, UPDATE_CHECK_MS)
        }
    }

    private fun sendStatus() {
        if (!wsClient.connected) return
        runCatching {
            val info = DeviceInfo.collect(this)
            MainActivity.instance?.let { info.put("kiosk_locked", it.isKioskLocked) }
            val crash = TorvaApp.lastCrash(this)
            if (crash != null) info.put("last_crash", crash)
            if (sendJson(JSONObject().put("type", "device_status").put("info", info)) && crash != null) {
                TorvaApp.forgetCrash(this)
            }
        }.onFailure { Log.w("TorvaKiosk", "status not sent", it) }
    }

    /** Something the user asked for did not work; the server says so out loud. */
    fun reportProblem(action: String, problem: String) {
        Log.w("TorvaKiosk", "$action: $problem")
        sendJson(JSONObject().put("type", "device_problem").put("action", action).put("problem", problem))
    }

    // -------------------------------------------------------------------- audio
    private fun startAudioIfPermitted() {
        if (audioStarted) return
        audioStarted = audioStreamer.start { bytes -> onAudioFrame(bytes) }
    }

    private fun goForegroundWithMic() {
        if (micInForeground) return
        goForeground()
        // What was opened without the right to listen may only hear silence.
        if (micInForeground && audioStarted) restartAudio("the microphone is allowed now")
    }

    fun retryAudio() {
        goForegroundWithMic()
        startAudioIfPermitted()
    }

    private fun restartAudio(why: String) {
        Log.w("TorvaKiosk", "restarting the microphone: $why")
        audioStreamer.stop()
        audioStarted = false
        startAudioIfPermitted()
    }

    private val micCheck = object : Runnable {
        override fun run() {
            if (audioStreamer.stalled()) restartAudio("no audio from the driver") else startAudioIfPermitted()
            mainHandler.postDelayed(this, MIC_CHECK_MS)
        }
    }

    private fun onAudioFrame(bytes: ByteArray) {
        if (micMuted) return
        if (enrolling) {
            val ws = enrollWebSocket
            if (ws != null) {
                runCatching { ws.send(bytes.toByteString()) }
            }
        } else if (wsClient.connected) {
            wsClient.sendBytes(bytes)
        }
    }

    // -------------------------------------------------------------- server I/O
    private fun handleServerMessage(text: String) {
        val obj = runCatching { JSONObject(text) }.getOrNull() ?: return
        when (obj.optString("type")) {
            "init", "timers" -> {
                runCatching { timerStore.replaceFromServer(obj.optJSONArray("timers")) }
                if (obj.optString("type") == "init") {
                    linkLog.greeted(if (obj.has("link_seen")) obj.optLong("link_seen") else null)
                    handOverLinkLog()
                }
            }
            "link_pong" -> linkLog.pong(obj.optLong("id"), obj.optDouble("busy_s", 0.0), DeviceInfo.rssi(this))
            "link_ack" -> {
                linkLog.acknowledged(obj.optLong("id"))
                handOverLinkLog()
            }
            "tts_chunk" -> {
                wakeDisplay("tts")
                val b64 = obj.optString("audio_b64", "")
                val scale = obj.optDouble("volume_scale", 1.0).toFloat().coerceIn(0f, 1f)
                if (b64.isNotEmpty()) ttsPlayer.enqueueWavBase64(b64, scale, obj.optInt("clip"))
                else ttsPlayer.speak(obj.optString("text", "")) // the server's voice failed: use the device's own
            }
            "restart_mic" -> mainHandler.post { restartAudio("asked by the server") }
            "wake" -> {
                wakeDisplay("wake")
                AlarmPlayer.duck()
                val b64 = obj.optString("audio_b64", "")
                if (b64.isNotEmpty()) {
                    ttsPlayer.stopAll()
                    ttsPlayer.enqueueWavBase64(b64, 1f, obj.optInt("clip"))
                }
            }
            // Ends speech only: every new turn sends it, and an alarm keeps playing until "alarm_stop".
            "cancelled" -> ttsPlayer.stopAll()
            // The spoken "Snoozed" or "Alarm off" follows at once; a posted stopAll() could cut it off.
            "alarm_stop" -> stopAlert(speech = false)
            "timer_fired" -> {
                wakeDisplay("timer")
                handleServerTimerFired(obj)
            }
            "ha_alert" -> {
                wakeDisplay("alert")
                onHaAlert(obj)
            }
            "follow_up_listen" -> {
                // Server-side DeviceSession opens the capture window from continuous PCM.
            }
            // Muted or unmuted from the screen or by another display.
            "mute" -> applyMicMuted(obj.optBoolean("value", false))
            "device_action" -> {
                val action = obj.optJSONObject("action") ?: obj
                applyDeviceAction(action)
            }
        }
    }

    private fun handleServerTimerFired(obj: JSONObject) {
        if (obj.optString("source") == "device") return
        val tObj = obj.optJSONObject("timer")
        val timer = tObj?.let { runCatching { LocalTimer.fromJson(it) }.getOrNull() }
        val id = timer?.id ?: tObj?.optString("id", "") ?: ""
        if (id.isNotBlank() && !shouldHandleFire(id)) return
        val speech = obj.optString("speech", "")
        if (timer != null && timer.kind == "alarm") {
            mainHandler.post {
                ttsPlayer.stopAll()
                runCatching { timerStore.remove(timer.id, deleteCache = false) }
                AlarmPlayer.start(this, timer)
                showTimerNotification(this, timer)
                runCatching {
                    val vibrator = getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
                    vibrator.vibrate(VibrationEffect.createOneShot(700, VibrationEffect.DEFAULT_AMPLITUDE))
                }
            }
            return
        }
        mainHandler.post {
            if (timer != null) runCatching { timerStore.remove(timer.id) }
            ttsPlayer.stopAll()
            ttsPlayer.enqueueChime("done")
            if (speech.isNotEmpty()) ttsPlayer.speak(speech)
            if (timer != null) showTimerNotification(this, timer)
        }
    }

    private fun onHaAlert(obj: JSONObject) {
        val alertId = obj.optString("id", "ha_alert")
        val title = obj.optString("title", "Home Assistant")
        val message = obj.optString("message", "")
        val snapshot = obj.optString("snapshot_b64", "").takeIf { it.isNotBlank() }
        mainHandler.post {
            runCatching { showAlertNotification(this, alertId, title, message, snapshot) }
            ttsPlayer.enqueueChime("alarm")
            if (message.isNotBlank()) ttsPlayer.speak("$title. $message")
            runCatching {
                val vibrator = getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
                vibrator.vibrate(VibrationEffect.createOneShot(550, VibrationEffect.DEFAULT_AMPLITUDE))
            }
        }
    }

    private fun applyDeviceAction(action: JSONObject) {
        val kind = action.optString("action", "")
        when (kind) {
            "volume_set" -> setVolumePercent(action.optInt("level", 80).toDouble())
            "volume_delta" -> adjustVolumeBy(action.optInt("delta", 0))
            "volume_mute" -> setMuted(action.optBoolean("muted", false))
            // After a moment, so the spoken answer is not cut off.
            "reboot" -> mainHandler.postDelayed({ rebootDevice() }, ANSWER_MS)
            "restart_app" -> mainHandler.postDelayed({ startOver() }, ANSWER_MS)
            "update_app" -> Updater.check(this, asked = true)
            "kiosk_unlock" -> MainActivity.instance?.unlockFor("server", Intent(Settings.ACTION_SETTINGS))
                ?: reportProblem(kind, "the Torva screen is not open")
            "kiosk_lock" -> MainActivity.instance?.lockNow()
            else -> Log.w("TorvaKiosk", "unknown device action $kind")
        }
    }

    private fun rebootDevice() {
        val problem = if (Updater.safeToRestart(this)) DeviceControl.reboot(this) else "an alarm or timer is about to go off"
        if (problem != null) reportProblem("reboot", problem)
    }

    /** Everything that can get stuck, started afresh without ending the process: alarms keep ringing. */
    private fun startOver() {
        MainActivity.instance?.rebuildWebView("asked by the server")
        restartAudio("asked by the server")
        reconnect()
    }

    fun volumeState(): JSONObject {
        val max = audioManager.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val cur = audioManager.getStreamVolume(AudioManager.STREAM_MUSIC)
        val muted = runCatching { audioManager.isStreamMute(AudioManager.STREAM_MUSIC) }.getOrDefault(cur == 0)
        return JSONObject()
            .put("percent", Math.round(cur * 100.0 / max))
            .put("muted", muted)
    }

    fun setVolumePercent(percent: Double) {
        val max = audioManager.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val pct = percent.coerceIn(0.0, 100.0)
        val target = Math.round(pct / 100.0 * max).toInt().coerceIn(0, max)
        // Speech plays on this same stream. Scaling the player as well turned Torva down twice (30% became 9%).
        runCatching { audioManager.setStreamVolume(AudioManager.STREAM_MUSIC, target, 0) }
        if (pct > 0.0) {
            runCatching {
                audioManager.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_UNMUTE, 0)
            }
        }
    }

    fun adjustVolumeBy(delta: Int): JSONObject {
        val max = audioManager.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val cur = audioManager.getStreamVolume(AudioManager.STREAM_MUSIC)
        val pct = (cur * 100.0 / max + delta).coerceIn(0.0, 100.0)
        val target = Math.round(pct / 100.0 * max).toInt().coerceIn(0, max)
        runCatching { audioManager.setStreamVolume(AudioManager.STREAM_MUSIC, target, 0) }
        return volumeState()
    }

    /** The Mute button and the menu end up here. */
    fun setMicMuted(muted: Boolean) {
        if (muted == micMuted) return
        applyMicMuted(muted)
        sendMicMute()
        ttsPlayer.enqueueChime(if (muted) "done" else "wake")
    }

    private fun applyMicMuted(muted: Boolean) {
        micMuted = muted
        KioskConfig.setMicMuted(this, muted)
        MainActivity.instance?.emitMicMuted(muted)
    }

    private fun sendMicMute() {
        sendJson(JSONObject().put("type", "mute").put("value", micMuted))
    }

    fun setMuted(muted: Boolean) {
        runCatching {
            audioManager.adjustStreamVolume(
                AudioManager.STREAM_MUSIC,
                if (muted) AudioManager.ADJUST_MUTE else AudioManager.ADJUST_UNMUTE,
                0
            )
        }
    }

    private fun sendJson(obj: JSONObject): Boolean {
        return runCatching { wsClient.sendText(obj.toString()) }.getOrDefault(false)
    }

    // ------------------------------------------------------------- bridge hooks
    fun sendPttStart() {
        AlarmPlayer.duck()
        sendJson(JSONObject().put("type", "ptt_start"))
    }

    fun sendPttEnd() {
        sendJson(JSONObject().put("type", "ptt_end"))
    }

    fun sendCancel() {
        sendJson(JSONObject().put("type", "cancel"))
    }

    fun stopAlert(speech: Boolean = true) {
        mainHandler.post {
            if (speech) ttsPlayer.stopAll()
            AlarmPlayer.stopCurrent()
            runCatching {
                val vibrator = getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
                vibrator.cancel()
            }
        }
    }

    @Synchronized
    fun startEnrollment(phrase: String, samples: Int) {
        stopEnrollmentInternal()
        val request = Request.Builder().url(KioskConfig.enrollWsUrl(this)).build()
        enrolling = true
        val ws = okHttp.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                runCatching {
                    val start = JSONObject()
                        .put("type", "start")
                        .put("phrase", phrase)
                        .put("samples", samples)
                    webSocket.send(start.toString())
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                val state = runCatching { JSONObject(text).optString("state", "") }.getOrDefault("")
                if (state == "labeling" || state == "training" || state == "done" || state == "error") {
                    synchronized(this@KioskService) {
                        if (enrollWebSocket === webSocket) {
                            enrolling = false
                            enrollWebSocket = null
                            runCatching { webSocket.close(1000, "enrollment finished") }
                        }
                    }
                }
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                synchronized(this@KioskService) {
                    if (enrollWebSocket === webSocket) {
                        enrolling = false
                        enrollWebSocket = null
                    }
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                synchronized(this@KioskService) {
                    if (enrollWebSocket === webSocket) {
                        enrolling = false
                        enrollWebSocket = null
                    }
                }
            }
        })
        enrollWebSocket = ws
    }

    @Synchronized
    fun stopEnrollment() {
        stopEnrollmentInternal()
    }

    private fun stopEnrollmentInternal() {
        enrolling = false
        val ws = enrollWebSocket
        enrollWebSocket = null
        if (ws != null) runCatching { ws.close(1000, "stopped") }
    }

    // ------------------------------------------------------------------- timers
    private fun timerSpeech(timer: LocalTimer): String = when (timer.kind) {
        "reminder" -> "Reminder: ${timer.label}."
        "alarm" -> "${timer.label.ifEmpty { "Alarm" }}."
        else -> "Your ${timer.label.ifEmpty { "Timer" }} timer is done."
    }

    fun onLocalTimerFired(timer: LocalTimer) {
        mainHandler.post {
            if (timer.id.isNotBlank() && !shouldHandleFire(timer.id)) return@post
            wakeDisplay("local_timer")
            ttsPlayer.stopAll()
            if (timer.kind == "alarm") {
                AlarmPlayer.start(this, timer)
            } else {
                ttsPlayer.enqueueChime("done")
                ttsPlayer.speak(timerSpeech(timer))
            }
            showTimerNotification(this, timer)
            sendJson(
                JSONObject()
                    .put("type", "local_timer_fired")
                    .put("timer", timer.toJson())
            )
            runCatching {
                val vibrator = getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
                vibrator.vibrate(VibrationEffect.createOneShot(600, VibrationEffect.DEFAULT_AMPLITUDE))
            }
        }
    }
}
