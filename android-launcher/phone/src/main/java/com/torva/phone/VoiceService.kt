package com.torva.phone

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.location.LocationManager
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import com.torva.phone.car.CarConnectionWatcher
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

/** Observable status for the car screen and the activity. */
object ServiceState {
    @Volatile
    var phase: String = "Idle"

    @Volatile
    var lastAnswer: String = ""

    @Volatile
    var carProjected: Boolean = false

    @Volatile
    var linkState: LinkState = LinkState.CONNECTING

    private val listeners = CopyOnWriteArrayList<() -> Unit>()

    fun addListener(l: () -> Unit) {
        listeners.add(l)
    }

    fun removeListener(l: () -> Unit) {
        listeners.remove(l)
    }

    fun changed() {
        listeners.forEach { runCatching { it() } }
    }
}

/**
 * Foreground service that owns the microphone: runs the wake word on the phone, streams the request to the Torva
 * server, plays the reply, carries out device actions (navigation, calls, timers) and falls back to the offline
 * parser when the server cannot be reached.
 */
class VoiceService : Service(), WsClient.Listener {
    private lateinit var settings: Settings
    private lateinit var link: ServerLink
    private lateinit var mic: MicCapture
    private lateinit var speaker: Speaker
    private lateinit var actions: Actions
    private lateinit var offline: OfflineBrain
    private lateinit var wakeAssets: WakeAssets
    private lateinit var ws: WsClient
    private val main = Handler(Looper.getMainLooper())
    private val http = OkHttpClient.Builder().connectTimeout(5, TimeUnit.SECONDS).readTimeout(10, TimeUnit.SECONDS).build()

    @Volatile
    private var detector: OpenWakeWord? = null
    private val wakeFrame = ShortArray(OpenWakeWord.FRAME)
    private var wakeFill = 0

    @Volatile
    private var endpoint: Endpoint? = null

    @Volatile
    private var streaming = false

    @Volatile
    private var streamUntil = 0L

    @Volatile
    private var offlineBusy = false

    @Volatile
    private var lastSentMode = ""
    private var started = false
    private var carWatcher: CarConnectionWatcher? = null
    private val modeListener: () -> Unit = { main.post { sendHelloIfModeChanged() } }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        settings = Settings(this)
        link = ServerLink(settings)
        mic = MicCapture(this)
        speaker = Speaker(this) { ws.sendText(it.toString()) }
        actions = Actions(this)
        offline = OfflineBrain(this, settings, actions)
        wakeAssets = WakeAssets(File(filesDir, "wake"), link)
        ws = WsClient(this)
        createChannels()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // startForegroundService() obliges us to call startForeground() quickly, whatever the action is.
        if (!started) {
            started = true
            enterForeground()
            ServiceState.addListener(modeListener)
            carWatcher = CarConnectionWatcher(this) { projected ->
                ServiceState.carProjected = projected
                ServiceState.changed()
            }.also { main.post { it.start() } }
            offline.start()
            scheduleConnect(0)
            startMic()
            scheduleLocationRefresh()
        }
        when (intent?.action) {
            ACTION_STOP -> {
                shutdown()
                return START_NOT_STICKY
            }
            ACTION_LISTEN -> {
                beginListening("tap")
            }
            ACTION_NAV_HOME -> {
                actions.navigate("home", Double.NaN, Double.NaN, "d")
            }
            ACTION_SWITCH_MODE -> {
                settings.carMode = if (settings.carMode == "on") "off" else "on"
                sendHelloIfModeChanged()
            }
            ACTION_REFRESH -> {
                main.post { reconnectNow() }
            }
        }
        return START_STICKY
    }

    private fun enterForeground() {
        val notification = buildNotification()
        var type = ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED) {
            type = type or ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION
        }
        try {
            startForeground(NOTIFICATION_ID, notification, type)
        } catch (e: Exception) {
            // Missing microphone permission or a background start the system refuses: nothing useful can run.
            Log.w(TAG, "could not enter foreground", e)
            stopSelf()
        }
    }

    private fun createChannels() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.createNotificationChannel(NotificationChannel(SERVICE_CHANNEL, "Torva listening", NotificationManager.IMPORTANCE_LOW))
        Actions.ensureAlertChannel(nm)
    }

    private fun buildNotification(): Notification {
        fun service(action: String, code: Int): PendingIntent = PendingIntent.getService(
            this, code, Intent(this, VoiceService::class.java).setAction(action),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return Notification.Builder(this, SERVICE_CHANNEL)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle("Torva is listening")
            .setContentText("Say the wake word, or tap Listen")
            .setOngoing(true)
            .setContentIntent(open)
            .addAction(Notification.Action.Builder(null, "Listen", service(ACTION_LISTEN, 1)).build())
            .addAction(Notification.Action.Builder(null, "Open", open).build())
            .addAction(Notification.Action.Builder(null, "Stop", service(ACTION_STOP, 2)).build())
            .build()
    }

    // ------------------------------------------------------------------------------------------- microphone
    private fun startMic() {
        if (!mic.start { frame -> onMicFrame(frame) }) {
            Log.w(TAG, "microphone did not start")
            ServiceState.phase = "No microphone"
            ServiceState.changed()
        }
    }

    private fun onMicFrame(frame: ShortArray) {
        val now = SystemClock.elapsedRealtime()
        if (streaming) {
            if (now < streamUntil) {
                ws.sendBytes(MicCapture.toBytes(frame))
                return
            }
            streaming = false
        }
        if (speaker.busy || offlineBusy) {
            wakeFill = 0
            return
        }
        val det = detector ?: return
        var i = 0
        while (i < frame.size) {
            val take = minOf(frame.size - i, wakeFrame.size - wakeFill)
            System.arraycopy(frame, i, wakeFrame, wakeFill, take)
            wakeFill += take
            i += take
            if (wakeFill == wakeFrame.size) {
                wakeFill = 0
                val score = try {
                    det.feed(wakeFrame, now)
                } catch (e: Exception) {
                    Log.w(TAG, "wake detector failed", e)
                    null
                }
                if (score != null) {
                    onWake(score)
                    return
                }
            }
        }
    }

    private fun onWake(score: Float) {
        Log.i(TAG, "wake word, score $score")
        beginListening("wake", score)
    }

    private fun beginListening(source: String, score: Float = 1f) {
        val now = SystemClock.elapsedRealtime()
        speaker.stopAll()
        if (ws.connected && link.state == LinkState.ONLINE) {
            sendLocation()
            // Two seconds hold the whole wake word, so the server can check it was really said.
            val pre = if (source == "wake") Base64.encodeToString(mic.snapshot(2.0), Base64.NO_WRAP) else ""
            val msg = JSONObject().put("type", "wake_local").put("score", score.toDouble())
            if (pre.isNotEmpty()) msg.put("pre_roll_b64", pre)
            ws.sendText(msg.toString())
            streaming = true
            streamUntil = now + CAPTURE_MAX_MS
            setPhase("Listening")
        } else if (settings.offlineEnabled) {
            offlineBusy = true
            setPhase("Listening (offline)")
            mic.stop() // the system recognizer needs the microphone to itself
            offline.listenOnce {
                main.post {
                    offlineBusy = false
                    setPhase("Idle")
                    startMic()
                }
            }
        }
    }

    // ------------------------------------------------------------------------------------------- connection
    private fun scheduleConnect(delayMs: Long) {
        main.postDelayed({ thread(name = "torva-connect") { connectNow() } }, delayMs)
    }

    private fun reconnectNow() {
        ws.close()
        scheduleConnect(0)
    }

    private fun connectNow() {
        val ep = link.pickBase()
        endpoint = ep
        ws.connect(link.wsUrl("/ws/device", ep))
    }

    override fun onOpen() {
        link.onConnected()
        ServiceState.linkState = link.state
        setPhase("Idle")
        lastSentMode = ""
        sendHello()
        ws.sendText(JSONObject().put("type", "set_wake_enabled").put("enabled", false).toString())
        sendLocation()
        syncAssetsAsync()
        pushPendingPersonaAsync()
    }

    override fun onClosed(reason: String) = connectionLost()

    override fun onFailure(error: Throwable) {
        Log.i(TAG, "connection failed: ${error.message}")
        connectionLost()
    }

    private fun connectionLost() {
        streaming = false
        link.onConnectFailure()
        ServiceState.linkState = link.state
        ServiceState.changed()
        scheduleConnect(link.backoffMs())
    }

    private fun effectiveMode(): String = when (settings.carMode) {
        "on" -> "car"
        "off" -> "home"
        else -> if (ServiceState.carProjected) "car" else "home"
    }

    private fun sendHello() {
        val mode = effectiveMode()
        lastSentMode = mode
        val caps = JSONArray(listOf("nav", "call", "timer", "alarm", "media", "open_app", "volume"))
        ws.sendText(
            JSONObject().put("type", "hello").put("device_id", settings.deviceId).put("mode", mode).put("caps", caps).toString()
        )
    }

    private fun sendHelloIfModeChanged() {
        if (ws.connected && effectiveMode() != lastSentMode) sendHello()
    }

    @SuppressLint("MissingPermission")
    private fun sendLocation() {
        if (!ws.connected) return
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) return
        val lm = getSystemService(Context.LOCATION_SERVICE) as LocationManager
        val best = listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER, LocationManager.PASSIVE_PROVIDER)
            .mapNotNull { runCatching { lm.getLastKnownLocation(it) }.getOrNull() }
            .maxByOrNull { it.time } ?: return
        ws.sendText(
            JSONObject().put("type", "location").put("lat", best.latitude).put("lon", best.longitude).put("label", "here").toString()
        )
    }

    private fun scheduleLocationRefresh() {
        main.postDelayed({
            if (effectiveMode() == "car") sendLocation()
            if (started) scheduleLocationRefresh()
        }, 60_000)
    }

    private fun syncAssetsAsync() {
        thread(name = "torva-assets") {
            val ep = endpoint ?: return@thread
            val changed = runCatching { wakeAssets.sync(ep) }.getOrDefault(false)
            if (changed || detector == null) loadDetector()
            fetchPersonaCache(ep)
        }
    }

    private fun loadDetector() {
        val loaded = wakeAssets.load()
        if (loaded == null) {
            ServiceState.phase = "Connect once to download the wake word"
            ServiceState.changed()
            return
        }
        try {
            val fresh = OpenWakeWord(loaded.mel, loaded.embedding, loaded.classifier, loaded.threshold, loaded.cooldownMs)
            val old = detector
            detector = fresh
            wakeFill = 0
            old?.close()
        } catch (e: Throwable) {
            Log.e(TAG, "wake word models could not be loaded; use the Listen button", e)
            ServiceState.phase = "Wake word unavailable, use Listen"
            ServiceState.changed()
        }
    }

    private fun fetchPersonaCache(ep: Endpoint) {
        try {
            val builder = Request.Builder().url(link.httpUrl("/api/personas", ep))
            link.authHeaders(ep).forEach { (k, v) -> builder.header(k, v) }
            http.newCall(builder.build()).execute().use { resp ->
                if (resp.isSuccessful) settings.personaCache = resp.body?.string().orEmpty()
            }
        } catch (_: Exception) {
        }
    }

    /** A persona picked while offline is applied to the server once it is reachable again. */
    private fun pushPendingPersonaAsync() {
        val pending = settings.pendingPersona
        if (pending.isEmpty()) return
        thread(name = "torva-persona") {
            val ep = endpoint ?: return@thread
            try {
                val body = JSONObject().put("persona", pending).put("scope", "device").put("device_id", settings.deviceId)
                    .toString().toRequestBody("application/json".toMediaTypeOrNull())
                val builder = Request.Builder().url(link.httpUrl("/api/persona", ep)).post(body)
                link.authHeaders(ep).forEach { (k, v) -> builder.header(k, v) }
                http.newCall(builder.build()).execute().use { if (it.isSuccessful) settings.pendingPersona = "" }
            } catch (_: Exception) {
            }
        }
    }

    // ------------------------------------------------------------------------------------------- server frames
    override fun onMessage(text: String) {
        val obj = runCatching { JSONObject(text) }.getOrNull() ?: return
        when (obj.optString("type")) {
            "wake" -> obj.optString("audio_b64").takeIf { it.isNotEmpty() }?.let { speaker.enqueueWavBase64(it, 1f, obj.optInt("clip")) }
            "state" -> onState(obj.optString("phase"))
            "tts_chunk" -> {
                val b64 = obj.optString("audio_b64", "")
                if (b64.isNotEmpty() && b64 != "null") {
                    speaker.enqueueWavBase64(b64, obj.optDouble("volume_scale", 1.0).toFloat(), obj.optInt("clip"))
                }
                val spoken = obj.optString("text")
                if (spoken.isNotEmpty() && !obj.optBoolean("filler", false)) {
                    ServiceState.lastAnswer = if (obj.optInt("seq", 1) <= 1) spoken else ServiceState.lastAnswer + " " + spoken
                    ServiceState.changed()
                }
            }
            "tts_done" -> {
                if (obj.optBoolean("follow_up", false)) {
                    // The server reopens its own capture window; keep sending microphone audio for it.
                    streaming = true
                    streamUntil = SystemClock.elapsedRealtime() + FOLLOW_UP_MS
                }
            }
            "cancelled" -> {
                speaker.stopAll()
                streaming = false
            }
            "device_action" -> {
                val action = obj.optJSONObject("action") ?: obj
                main.post { actions.dispatch(action) }
            }
            "timer_fired" -> offline.speak(obj.optString("speech"))
            "ha_alert" -> offline.speak(obj.optString("message").ifEmpty { obj.optString("speech") })
        }
    }

    private fun onState(phase: String) {
        when (phase) {
            "listening" -> {
                streaming = true
                streamUntil = SystemClock.elapsedRealtime() + CAPTURE_MAX_MS
                setPhase("Listening")
            }
            "thinking" -> {
                streaming = false
                setPhase("Thinking")
            }
            "speaking" -> {
                streaming = false
                setPhase("Speaking")
            }
            else -> {
                streaming = false
                setPhase("Idle")
            }
        }
    }

    private fun setPhase(phase: String) {
        ServiceState.phase = phase
        ServiceState.changed()
    }

    private fun shutdown() {
        started = false
        ServiceState.removeListener(modeListener)
        main.removeCallbacksAndMessages(null)
        carWatcher?.stop()
        ws.close()
        mic.stop()
        speaker.release()
        offline.stop()
        detector?.close()
        detector = null
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        if (started) shutdown()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "TorvaVoice"
        const val ACTION_STOP = "com.torva.phone.STOP"
        const val ACTION_LISTEN = "com.torva.phone.LISTEN"
        const val ACTION_NAV_HOME = "com.torva.phone.NAV_HOME"
        const val ACTION_SWITCH_MODE = "com.torva.phone.SWITCH_MODE"
        const val ACTION_REFRESH = "com.torva.phone.REFRESH"
        private const val SERVICE_CHANNEL = "torva_service"
        private const val NOTIFICATION_ID = 4001
        private const val CAPTURE_MAX_MS = 14_000L
        private const val FOLLOW_UP_MS = 6_500L

        fun start(context: Context) {
            context.startForegroundService(Intent(context, VoiceService::class.java))
        }

        fun send(context: Context, action: String) {
            context.startForegroundService(Intent(context, VoiceService::class.java).setAction(action))
        }
    }
}
