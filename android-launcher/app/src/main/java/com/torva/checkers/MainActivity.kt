package com.torva.checkers

import android.Manifest
import android.app.Activity
import android.app.ActivityManager
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.content.pm.ActivityInfo
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Rect
import android.graphics.SurfaceTexture
import android.hardware.Camera
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.media.AudioManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.util.Base64
import android.util.Log
import android.text.InputType
import android.view.Gravity
import android.view.InputDevice
import android.view.KeyEvent
import android.view.MotionEvent
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.provider.Settings
import android.webkit.ConsoleMessage
import android.webkit.CookieManager
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.TextView
import android.widget.Toast
import com.torva.net.ServerFinder
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread
import kotlin.math.abs
import kotlin.math.roundToInt

/** Kiosk HOME launcher: boots straight into Torva. Made for the Echo Show 5, works on other Android screens. */
class MainActivity : Activity() {
    private var webView: WebView? = null
    private var appWebView: WebView? = null
    private var appCloseButton: View? = null
    private lateinit var container: FrameLayout
    private lateinit var offlineView: TextView
    private val handler = Handler(Looper.getMainLooper())
    private var pageStarted = false
    private var pageLoaded = false
    private var reloadPending = false
    private var webViewInitialized = false
    private var webViewAttempts = 0

    // Echo Show 5 hardware bridges
    private var sensorManager: SensorManager? = null
    private var lightSensor: Sensor? = null
    private var lastLux: Float = -1f
    private var lastLuxEmitAt = 0L
    private var lightRegistered = false
    @Volatile
    private var cameraCovered = false
    @Volatile
    private var cameraCoverSupported = false
    private var coverPollRunnable: Runnable? = null
    private var snapshotCamera: Camera? = null
    private var snapshotTexture: SurfaceTexture? = null
    private val snapshotInFlight = AtomicBoolean(false)
    private var snapshotTimeout: Runnable? = null
    @Volatile
    private var currentBrightness = 1f

    // ------------------------------------------------ kiosk lock / exit combo
    // Exit combo: hold Volume Down + press the physical Mute button at the same time.
    // On this Echo Show port the mute button is exposed through the amazon-gating
    // driver as KEY_POWER (0x74); its mute state also flips /sys/.../gating/state.
    @Volatile
    private var kioskLocked = true
    /** What Android says, not what Torva asked for: the two differ until the lock really took. */
    val isKioskLocked: Boolean get() = isLockTaskActive()
    private var kioskUnlockedUntil = 0L
    private var lockTaskRequested = false
    private var volumeDownHeld = false
    private var volumeUpHeld = false
    private var volumeDownDownAt = 0L
    private var muteHeld = false
    private var lastMuteAt = 0L
    private var lastComboUnlockAt = 0L
    private var lastGatingState: Int? = null
    private var gatingPollRunnable: Runnable? = null

    // Idle display sleep: keep the screen awake while the user is interacting or
    // speaking, then release keep-awake so Android can sleep/lock while kiosk mode
    // remains pinned. Wake happens on touch, key press, or any server voice/alert event.
    private var uiKeepAwakeRequested = false
    private var screenKeepAwake = false
    private var lastUserActivityAt = SystemClock.elapsedRealtime()
    private val idleSleepRunnable = Runnable {
        if (isFinishing || isDestroyed) return@Runnable
        if (uiKeepAwakeRequested) {
            scheduleIdleSleep()
            return@Runnable
        }
        if (SystemClock.elapsedRealtime() - lastUserActivityAt >= IDLE_SLEEP_MS) {
            setKeepScreenOnFlag(false)
            Log.d("TorvaKiosk", "idle sleep: released keep-screen-on")
        } else {
            scheduleIdleSleep()
        }
    }

    private val relockCheckRunnable = Runnable {
        if (!kioskLocked && SystemClock.elapsedRealtime() >= kioskUnlockedUntil) {
            lockKioskAgain()
        }
    }
    private val lockAgainRunnable = Runnable { if (kioskLocked && !isFinishing && !isDestroyed) enterLockTaskMode() }

    /** The way out on any screen: both volume buttons for three seconds. The Echo also has Volume Down + Mute. */
    private val bothVolumesRunnable = Runnable {
        if (volumeDownHeld && volumeUpHeld) openSettings("both volume buttons")
    }
    private val enforceLeaveRunnable = Runnable {
        if (kioskLocked && !isFinishing && !isDestroyed) {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            if (!pm.isInteractive) return@Runnable
            if (!isLockTaskActive()) {
                bringSelfToFront()
                enterLockTaskMode()
            }
        }
    }

    private val lightListener = object : SensorEventListener {
        override fun onSensorChanged(event: SensorEvent?) {
            val lux = event?.values?.firstOrNull() ?: return
            val now = SystemClock.elapsedRealtime()
            if (lastLux < 0f || abs(lux - lastLux) >= 2f || now - lastLuxEmitAt >= 800L) {
                lastLux = lux
                lastLuxEmitAt = now
                emitEvent(
                    "torva-lux",
                    JSONObject()
                        .put("lux", lux.toDouble())
                        .put("ts", System.currentTimeMillis() / 1000.0)
                )
            }
        }

        override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) {}
    }

    private var searching = false

    private val reloadRunnable = Runnable {
        reloadPending = false
        if (!pageLoaded) {
            val wv = webView
            if (wv != null) {
                Log.d(TAG, "Reloading page (pageStarted=$pageStarted pageLoaded=$pageLoaded)")
                pageStarted = false
                wv.loadUrl(KioskConfig.httpUrl(this))
            } else if (!webViewInitialized) {
                initWebView()
            }
        }
    }

    private val watchdogRunnable = object : Runnable {
        override fun run() {
            if (isFinishing || isDestroyed || !webViewInitialized) return
            val wv = webView ?: return
            if (!pageLoaded) {
                Log.d(TAG, "Watchdog reload (started=$pageStarted loaded=$pageLoaded attempts=$webViewAttempts)")
                pageStarted = false
                reloadPending = false
                offlineView.text = "Torva is starting…"
                offlineView.visibility = View.VISIBLE
                wv.loadUrl(KioskConfig.httpUrl(this@MainActivity))
            }
            if (webViewAttempts < 30) {
                webViewAttempts += 1
                handler.postDelayed(this, 8000)
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        instance = this
        // The manifest says landscape, for the Echo; anything else may be held or mounted either way.
        if (!KioskConfig.isEcho) requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_FULL_USER
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
        }
        window.addFlags(
            WindowManager.LayoutParams.FLAG_FULLSCREEN or
                WindowManager.LayoutParams.FLAG_DISMISS_KEYGUARD or
                WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED
        )
        if (savedInstanceState == null) applySetup(intent)

        container = FrameLayout(this)
        container.setBackgroundColor(Color.parseColor("#000000"))

        offlineView = TextView(this).apply {
            text = "Torva is starting…"
            setTextColor(Color.parseColor("#8B9BA8"))
            textSize = 15f
            gravity = Gravity.CENTER
            setBackgroundColor(Color.parseColor("#000000"))
            visibility = View.VISIBLE
            setOnClickListener { if (!searching) askServerAddress() }
        }
        container.addView(offlineView, FrameLayout.LayoutParams(-1, -1))
        setContentView(container)

        noteUserActivity()
        hideSystemUi()
        startKioskService()
        checkPermissions()

        // On cold boot the Allwinner WebView provider can take a while to become ready.
        // Draw the placeholder first, then create WebView once the system has settled.
        val uptime = SystemClock.elapsedRealtime()
        val delayMs = if (uptime < 60_000L) 12_000L else 250L
        Log.d(TAG, "onCreate uptime=${uptime}ms webViewInitDelay=${delayMs}ms")
        handler.postDelayed({ if (KioskConfig.hasServer(this)) initWebView() else findServer() }, delayMs)
    }

    /** First start: look for the server on the home network, and ask only when it does not answer. */
    private fun findServer() {
        if (searching) return
        searching = true
        offlineView.text = "Looking for your Torva server…"
        offlineView.visibility = View.VISIBLE
        thread(name = "torva-find") {
            val found = ServerFinder.find()
            handler.post {
                searching = false
                if (isFinishing || isDestroyed) return@post
                // The address may have come in over adb meanwhile.
                if (KioskConfig.hasServer(this) || (found != null && KioskConfig.setHttpUrl(this, found))) {
                    reloadHome()
                } else {
                    offlineView.text = "No Torva server found on this network.\n\nTap to enter its address"
                    askServerAddress()
                }
            }
        }
    }

    /** `am start ... --es server_url http://host:8765 --es device_id kitchen`; true when something changed. */
    private fun applySetup(intent: Intent?): Boolean {
        val id = intent?.getStringExtra("device_id")?.let { KioskConfig.setDeviceId(this, it) } == true
        val url = intent?.getStringExtra("server_url")?.let { KioskConfig.setHttpUrl(this, it) } == true
        if (id && !url) KioskService.instance?.reconnect()
        return id || url
    }

    /** Offered on the "reconnecting" screen, where no menu can be reached. */
    private fun askServerAddress() {
        if (isFinishing || isDestroyed) return
        val field = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine()
            hint = "192.168.1.20"
            if (KioskConfig.hasServer(this@MainActivity)) setText(KioskConfig.httpUrl(this@MainActivity))
            selectAll()
        }
        AlertDialog.Builder(this)
            .setTitle("Torva server address")
            .setView(field)
            .setPositiveButton("Connect") { _, _ ->
                if (KioskConfig.setHttpUrl(this, field.text.toString())) {
                    reloadHome()
                } else {
                    Toast.makeText(this, "That is not a server address", Toast.LENGTH_LONG).show()
                }
            }
            .setNeutralButton("Search again") { _, _ -> findServer() }
            .setNegativeButton("Cancel", null)
            .setOnDismissListener { hideSystemUi() }
            .show()
    }

    private fun showOffline() {
        offlineView.text = "Torva is reconnecting…\n\nTap to change the server address"
        offlineView.visibility = View.VISIBLE
    }

    /** A new page in a new WebView: after its renderer died, or when somebody asks for a restart. */
    fun rebuildWebView(reason: String) {
        runOnUiThread {
            if (isFinishing || isDestroyed) return@runOnUiThread
            Log.w(TAG, "new WebView: $reason")
            handler.removeCallbacks(watchdogRunnable)
            handler.removeCallbacks(reloadRunnable)
            closeWebAppInternal()
            webView?.let { old ->
                container.removeView(old)
                runCatching { old.destroy() }
            }
            webView = null
            webViewInitialized = false
            webViewAttempts = 0
            pageStarted = false
            pageLoaded = false
            reloadPending = false
            showOffline()
            handler.postDelayed({ initWebView() }, 1000L)
        }
    }

    private fun initWebView() {
        if (webViewInitialized || isFinishing || isDestroyed) return
        Log.d(TAG, "initWebView start attempt=${webViewAttempts + 1}")
        WebView.setWebContentsDebuggingEnabled(true)
        val wv = try {
            WebView(this)
        } catch (t: Throwable) {
            Log.e(TAG, "WebView creation failed", t)
            webViewAttempts += 1
            if (webViewAttempts < 30) {
                handler.postDelayed({ initWebView() }, 5000)
            }
            return
        }

        wv.apply {
            setBackgroundColor(Color.parseColor("#000000"))
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.mediaPlaybackRequiresUserGesture = false
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
            settings.cacheMode = WebSettings.LOAD_DEFAULT
            settings.setSupportZoom(false)
            settings.builtInZoomControls = false
            settings.displayZoomControls = false
            settings.loadWithOverviewMode = true
            settings.useWideViewPort = true
            isLongClickable = false
            setOnLongClickListener { true }
            setLayerType(View.LAYER_TYPE_HARDWARE, null)
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                    val url = request?.url?.toString() ?: return false
                    return !(url.startsWith("http://") || url.startsWith("https://"))
                }

                override fun onPageStarted(view: WebView?, url: String?, favicon: android.graphics.Bitmap?) {
                    Log.d(TAG, "onPageStarted $url")
                    pageStarted = true
                    pageLoaded = false
                    offlineView.visibility = View.GONE
                    // Allow reconnects after an error once the page starts loading.
                    reloadPending = false
                    handler.removeCallbacks(reloadRunnable)
                    hideSystemUi()
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    Log.d(TAG, "onPageFinished $url")
                    pageStarted = false
                    pageLoaded = true
                    offlineView.visibility = View.GONE
                    hideSystemUi()
                }

                override fun onReceivedError(
                    view: WebView?,
                    request: WebResourceRequest?,
                    error: WebResourceError?
                ) {
                    if (request?.isForMainFrame == true) {
                        Log.d(TAG, "onReceivedError main frame")
                        pageStarted = false
                        pageLoaded = false
                        showOffline()
                        scheduleReload()
                    }
                }

                // Android kills the renderer when memory runs low. Unanswered, that ends the whole app.
                override fun onRenderProcessGone(view: WebView?, detail: RenderProcessGoneDetail?): Boolean {
                    rebuildWebView("renderer gone, crashed=${detail?.didCrash()}")
                    return true
                }
            }
            webChromeClient = object : WebChromeClient() {
                override fun onPermissionRequest(request: PermissionRequest?) {
                    runCatching { request?.grant(request.resources) }
                }

                override fun onConsoleMessage(msg: ConsoleMessage?): Boolean {
                    if (msg != null) {
                        Log.d("TorvaUI", "${msg.messageLevel()}: ${msg.message()} (${msg.sourceId()}:${msg.lineNumber()})")
                    }
                    return super.onConsoleMessage(msg)
                }
            }
            addJavascriptInterface(TorvaBridge(this@MainActivity), "TorvaNative")
        }

        webView = wv
        webViewInitialized = true
        container.addView(wv, 0, FrameLayout.LayoutParams(-1, -1))
        wv.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ -> updateGestureExclusion() }
        wv.post { updateGestureExclusion() }
        hideSystemUi()
        Log.d(TAG, "initWebView done, loading ${KioskConfig.httpUrl(this)}")
        wv.loadUrl(KioskConfig.httpUrl(this))
        handler.postDelayed(watchdogRunnable, 8000)
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        setIntent(intent)
        noteUserActivity()
        if (applySetup(intent)) reloadHome()
    }

    override fun onResume() {
        super.onResume()
        noteUserActivity()
        applyKioskStateOnResume()
        hideSystemUi()
        startKioskService()
        registerLightSensor()
        startCameraCoverPolling()
        startGatingPoll()
        if (!webViewInitialized) {
            // In case the deferred init was cancelled; initWebView is idempotent.
            return
        }
        if (!pageLoaded && !pageStarted && !reloadPending) {
            scheduleReload()
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) {
            hideSystemUi()
            updateGestureExclusion()
        }
    }

    override fun onUserLeaveHint() {
        super.onUserLeaveHint()
        if (kioskLocked) {
            handler.postDelayed({ if (kioskLocked) bringSelfToFront() }, 120L)
        }
    }

    override fun onConfigurationChanged(newConfig: android.content.res.Configuration) {
        super.onConfigurationChanged(newConfig)
        hideSystemUi()
    }

    override fun onPause() {
        unregisterLightSensor()
        stopGatingPoll()
        if (kioskLocked) {
            handler.postDelayed(enforceLeaveRunnable, 450L)
        }
        super.onPause()
    }

    override fun dispatchTouchEvent(ev: MotionEvent): Boolean {
        noteUserActivity()
        return super.dispatchTouchEvent(ev)
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        noteUserActivity()
        val code = event.keyCode
        val now = SystemClock.elapsedRealtime()
        if (code == KeyEvent.KEYCODE_VOLUME_DOWN) {
            if (event.action == KeyEvent.ACTION_DOWN) {
                if (!volumeDownHeld) {
                    volumeDownHeld = true
                    volumeDownDownAt = now
                    Log.d("TorvaKiosk", "volume_down down")
                    if (muteHeld) {
                        toggleMicMute() // Mute went down first and already toggled: put it back, this is the exit combo
                        openSettings("volume_down+mute")
                    }
                }
                val service = KioskService.instance
                val state = service?.adjustVolumeBy(-5) ?: adjustVolumeFallback(-5)
                emitEvent("torva-volume", state)
            } else if (event.action == KeyEvent.ACTION_UP) {
                volumeDownHeld = false
            }
            watchBothVolumes(event)
            return true
        }
        if (code == KeyEvent.KEYCODE_VOLUME_UP) {
            if (event.action == KeyEvent.ACTION_DOWN) {
                val service = KioskService.instance
                val state = service?.adjustVolumeBy(5) ?: adjustVolumeFallback(5)
                emitEvent("torva-volume", state)
            }
            volumeUpHeld = event.action == KeyEvent.ACTION_DOWN
            watchBothVolumes(event)
            return true
        }
        if (code == KeyEvent.KEYCODE_VOLUME_MUTE || code == KeyEvent.KEYCODE_MUTE) {
            if (event.action == KeyEvent.ACTION_DOWN) {
                muteHeld = true
                onMuteButtonPressed("key:$code")
            } else if (event.action == KeyEvent.ACTION_UP) {
                muteHeld = false
            }
            return true
        }
        // The Echo Show 5 gating driver wires the physical Mute button to KEY_POWER.
        // If it reaches us, treat it as Mute (never as screen sleep).
        if (code == KeyEvent.KEYCODE_POWER) {
            if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) {
                onMuteButtonPressed("power/mute")
            }
            return true
        }
        if (kioskLocked && event.action == KeyEvent.ACTION_DOWN) {
            if (code == KeyEvent.KEYCODE_HOME ||
                code == KeyEvent.KEYCODE_APP_SWITCH ||
                code == KeyEvent.KEYCODE_BACK ||
                code == KeyEvent.KEYCODE_MENU ||
                code == KeyEvent.KEYCODE_SEARCH ||
                code == KeyEvent.KEYCODE_ESCAPE
            ) {
                Log.d("TorvaKiosk", "blocked navigation key $code")
                return true
            }
        }
        return super.dispatchKeyEvent(event)
    }

    private fun watchBothVolumes(event: KeyEvent) {
        if (event.repeatCount > 0) return
        handler.removeCallbacks(bothVolumesRunnable)
        if (volumeDownHeld && volumeUpHeld) handler.postDelayed(bothVolumesRunnable, 3000L)
    }

    // -------------------------------------------------------- kiosk lock mode
    private fun isLockTaskActive(): Boolean {
        val am = getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
        val state = am.lockTaskModeState
        return state == ActivityManager.LOCK_TASK_MODE_PINNED || state == ActivityManager.LOCK_TASK_MODE_LOCKED
    }

    private fun enterLockTaskMode() {
        DeviceControl.ensureKioskAllowed(this)
        // Pinned before Torva became the device owner: pin again, this time so nobody can swipe out.
        val am = getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
        if (am.lockTaskModeState == ActivityManager.LOCK_TASK_MODE_PINNED && DeviceControl.isOwner(this)) {
            runCatching { stopLockTask() }
            // Android finishes that a moment later; until then it still answers "pinned".
            handler.removeCallbacks(lockAgainRunnable)
            handler.postDelayed(lockAgainRunnable, 500L)
            return
        }
        if (isLockTaskActive()) {
            lockTaskRequested = true
            return
        }
        runCatching {
            startLockTask()
            lockTaskRequested = true
            Log.d("TorvaKiosk", "startLockTask requested")
        }.onFailure { Log.w("TorvaKiosk", "startLockTask failed: ${it.message}") }
    }

    private fun applyKioskStateOnResume() {
        handler.removeCallbacks(enforceLeaveRunnable)
        if (!kioskLocked && kioskUnlockedUntil > 0L && SystemClock.elapsedRealtime() >= kioskUnlockedUntil) {
            kioskLocked = true
            kioskUnlockedUntil = 0L
        }
        if (kioskLocked) {
            enterLockTaskMode()
            handler.removeCallbacks(relockCheckRunnable)
        } else {
            runCatching { stopLockTask() }
            lockTaskRequested = false
            showSystemUiForUnlocked()
            scheduleRelockCheck()
        }
    }

    /** Unlock for five minutes and open `then` (the Android settings, or a question Android has to ask). */
    fun unlockFor(source: String, then: Intent) {
        runOnUiThread {
            if (isFinishing || isDestroyed) return@runOnUiThread
            unlockKioskByCombo(source)
            runCatching { startActivity(then.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
                .onFailure { Log.w("TorvaKiosk", "could not open $then", it) }
        }
    }

    /** Torva is also the home screen, so an unlocked kiosk alone leads nowhere. */
    private fun openSettings(source: String) = unlockFor(source, Intent(Settings.ACTION_SETTINGS))

    fun lockNow() {
        runOnUiThread { if (!kioskLocked) lockKioskAgain() }
    }

    private fun unlockKioskByCombo(source: String) {
        val now = SystemClock.elapsedRealtime()
        if (now - lastComboUnlockAt < 700L) return
        lastComboUnlockAt = now
        Log.d("TorvaKiosk", "unlock combo triggered by $source")
        kioskLocked = false
        kioskUnlockedUntil = now + 5 * 60_000L
        runCatching { stopLockTask() }
        lockTaskRequested = false
        showSystemUiForUnlocked()
        Toast.makeText(this, "Kiosk unlocked for 5 minutes", Toast.LENGTH_SHORT).show()
        scheduleRelockCheck()
    }

    private fun scheduleRelockCheck() {
        handler.removeCallbacks(relockCheckRunnable)
        val remain = (kioskUnlockedUntil - SystemClock.elapsedRealtime()).coerceAtLeast(0L)
        handler.postDelayed(relockCheckRunnable, remain)
    }

    private fun lockKioskAgain() {
        if (isFinishing || isDestroyed) return
        kioskLocked = true
        kioskUnlockedUntil = 0L
        handler.removeCallbacks(relockCheckRunnable)
        enterLockTaskMode()
        hideSystemUi()
        bringSelfToFront()
        Toast.makeText(this, "Torva kiosk locked", Toast.LENGTH_SHORT).show()
    }

    private fun bringSelfToFront() {
        if (!kioskLocked || isFinishing || isDestroyed) return
        val intent = Intent(this, MainActivity::class.java).apply {
            addFlags(
                Intent.FLAG_ACTIVITY_REORDER_TO_FRONT or
                    Intent.FLAG_ACTIVITY_SINGLE_TOP or
                    Intent.FLAG_ACTIVITY_NEW_TASK
            )
        }
        runCatching { startActivity(intent) }
    }

    private fun onMuteButtonPressed(source: String) {
        val now = SystemClock.elapsedRealtime()
        // The gating driver can surface the same press as both a key event and a
        // latch-state transition; collapse duplicates into one logical press.
        if (lastMuteAt > 0L && now - lastMuteAt < 300L) return
        Log.d("TorvaKiosk", "mute button event ($source)")
        lastMuteAt = now
        if (volumeDownHeld && (muteHeld || source == "power/mute" || (source.startsWith("gating") && now - volumeDownDownAt <= 800L))) {
            openSettings("$source+volume_down")
        } else if (!source.startsWith("gating")) {
            toggleMicMute()
        }
    }

    private fun toggleMicMute() {
        val service = KioskService.instance ?: return
        service.setMicMuted(!service.micMuted)
    }

    fun emitMicMuted(muted: Boolean) {
        emitEvent("torva-mic-mute", JSONObject().put("muted", muted))
    }

    private fun startGatingPoll() {
        if (gatingPollRunnable != null) return
        val runnable = object : Runnable {
            override fun run() {
                pollGatingState()
                val delay = if (volumeDownHeld) 35L else 100L
                if (!isFinishing && !isDestroyed) handler.postDelayed(this, delay)
            }
        }
        gatingPollRunnable = runnable
        handler.post(runnable)
    }

    private fun stopGatingPoll() {
        gatingPollRunnable?.let { handler.removeCallbacks(it) }
        gatingPollRunnable = null
    }

    private fun pollGatingState() {
        val state = try {
            File("/sys/devices/platform/amazon-gating/state").readText().trim().toIntOrNull()
        } catch (_: Throwable) {
            null
        }
        if (state == null) return
        val previous = lastGatingState
        if (previous != null && state != previous) {
            Log.d("TorvaKiosk", "gating state $previous -> $state")
            onMuteButtonPressed("gating:$state")
        }
        lastGatingState = state
    }

    @Deprecated("Kiosk launcher")
    override fun onBackPressed() {
        // Kiosk: consume Back so the launcher stays in front.
    }

    // ---------------------------------------------------- screen wake / sleep
    private fun setKeepScreenOnFlag(enabled: Boolean) {
        if (screenKeepAwake == enabled) return
        screenKeepAwake = enabled
        if (enabled) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    private fun scheduleIdleSleep() {
        handler.removeCallbacks(idleSleepRunnable)
        val remaining = (IDLE_SLEEP_MS - (SystemClock.elapsedRealtime() - lastUserActivityAt)).coerceAtLeast(1000L)
        handler.postDelayed(idleSleepRunnable, remaining)
    }

    private fun noteUserActivity() {
        lastUserActivityAt = SystemClock.elapsedRealtime()
        setKeepScreenOnFlag(true)
        scheduleIdleSleep()
    }

    fun setUiKeepAwake(awake: Boolean) {
        uiKeepAwakeRequested = !!awake
        if (awake) noteUserActivity() else scheduleIdleSleep()
        Log.d("TorvaKiosk", "ui keep awake=$awake")
    }

    /** Called by KioskService when a wake word, voice response, alarm, or alert arrives. */
    fun wakeDisplayFromEvent() {
        runOnUiThread {
            if (isFinishing || isDestroyed) return@runOnUiThread
            noteUserActivity()
            wakeScreenNow()
        }
    }

    private fun wakeScreenNow() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
        }
        @Suppress("DEPRECATION")
        val wakeLock = (getSystemService(Context.POWER_SERVICE) as PowerManager).newWakeLock(
            PowerManager.SCREEN_BRIGHT_WAKE_LOCK or
                PowerManager.ACQUIRE_CAUSES_WAKEUP or
                PowerManager.ON_AFTER_RELEASE,
            "Torva:WakeDisplay"
        )
        runCatching { wakeLock.acquire(2500L) }
        if (!kioskLocked) return // somebody is in the Android settings: speech must not pull Torva over them
        val intent = Intent(this, MainActivity::class.java).apply {
            addFlags(
                Intent.FLAG_ACTIVITY_REORDER_TO_FRONT or
                    Intent.FLAG_ACTIVITY_SINGLE_TOP or
                    Intent.FLAG_ACTIVITY_NEW_TASK
            )
        }
        runCatching { startActivity(intent) }
        hideSystemUi()
    }

    override fun onDestroy() {
        handler.removeCallbacksAndMessages(null)
        if (instance === this) instance = null
        stopGatingPoll()
        unregisterLightSensor()
        coverPollRunnable?.let { handler.removeCallbacks(it) }
        coverPollRunnable = null
        snapshotTimeout?.let { handler.removeCallbacks(it) }
        snapshotTimeout = null
        releaseSnapshotCamera()
        closeWebAppInternal()
        webView?.let { runCatching { it.destroy() } }
        webView = null
        super.onDestroy()
    }

    /** Open a capability view (for example Jellyfin) full-screen over the Torva home UI. */
    fun openWebApp(url: String, name: String = "App") {
        if (!url.startsWith("http://") && !url.startsWith("https://")) return
        runOnUiThread {
            if (isFinishing || isDestroyed) return@runOnUiThread
            closeWebAppInternal()
            noteUserActivity()
            val wv = WebView(this)
            wv.setBackgroundColor(Color.BLACK)
            wv.setLayerType(View.LAYER_TYPE_HARDWARE, null)
            wv.isLongClickable = false
            wv.setOnLongClickListener { true }
            wv.settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                databaseEnabled = true
                mediaPlaybackRequiresUserGesture = false
                mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
                cacheMode = WebSettings.LOAD_DEFAULT
                setSupportZoom(false)
                builtInZoomControls = false
                displayZoomControls = false
                useWideViewPort = true
                loadWithOverviewMode = true
            }
            runCatching {
                CookieManager.getInstance().setAcceptCookie(true)
                CookieManager.getInstance().setAcceptThirdPartyCookies(wv, true)
            }
            wv.webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                    val target = request?.url?.toString() ?: return false
                    return !(target.startsWith("http://") || target.startsWith("https://"))
                }

                override fun onPageFinished(view: WebView?, loadedUrl: String?) {
                    hideSystemUi()
                    Log.d("TorvaAppView", "loaded ${name}: $loadedUrl")
                }

                override fun onRenderProcessGone(view: WebView?, detail: RenderProcessGoneDetail?): Boolean {
                    closeWebAppInternal()
                    return true
                }
            }
            wv.webChromeClient = object : WebChromeClient() {
                override fun onPermissionRequest(request: PermissionRequest?) {
                    runCatching { request?.grant(request.resources) }
                }

                override fun onConsoleMessage(msg: ConsoleMessage?): Boolean {
                    return super.onConsoleMessage(msg)
                }
            }
            appWebView = wv
            container.addView(wv, FrameLayout.LayoutParams(-1, -1))
            // The view covers everything and the kiosk swallows Back, so without this only a voice command closes it.
            val back = android.widget.Button(this).apply {
                text = "Back to Torva"
                isAllCaps = false
                textSize = 16f
                setTextColor(Color.WHITE)
                setBackgroundColor(Color.argb(217, 31, 36, 44))
                setOnClickListener { closeWebApp() }
            }
            val height = (48 * resources.displayMetrics.density).toInt()
            container.addView(back, FrameLayout.LayoutParams(-2, height, android.view.Gravity.BOTTOM or android.view.Gravity.END))
            appCloseButton = back
            wv.requestFocus()
            wv.loadUrl(url)
            hideSystemUi()
            Log.d("TorvaAppView", "opening ${name} at $url")
        }
    }

    fun closeWebApp() {
        runOnUiThread { closeWebAppInternal() }
    }

    private fun closeWebAppInternal() {
        appWebView?.let { wv ->
            runCatching {
                container.removeView(wv)
                wv.stopLoading()
                wv.destroy()
            }
            Log.d("TorvaAppView", "closed")
        }
        appWebView = null
        appCloseButton?.let { container.removeView(it) }
        appCloseButton = null
        hideSystemUi()
    }

    fun reloadHome() {
        pageStarted = false
        pageLoaded = false
        showOffline()
        val wv = webView
        if (wv != null) {
            wv.loadUrl(KioskConfig.httpUrl(this))
        } else if (!webViewInitialized) {
            initWebView()
        }
    }

    private fun scheduleReload() {
        if (reloadPending) return
        reloadPending = true
        handler.postDelayed(reloadRunnable, 4000)
    }

    private fun showSystemUiForUnlocked() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            window.setDecorFitsSystemWindows(false)
            val controller = window.insetsController
            if (controller != null) {
                controller.systemBarsBehavior = WindowInsetsController.BEHAVIOR_DEFAULT
                controller.show(WindowInsets.Type.statusBars() or WindowInsets.Type.navigationBars())
            }
        } else {
            @Suppress("DEPRECATION")
            window.decorView.systemUiVisibility = View.SYSTEM_UI_FLAG_LAYOUT_STABLE
        }
    }

    /**
     * Android 11 gesture navigation otherwise steals swipes that start at the
     * right edge. Reserve a centered right-edge band for Torva's settings swipe.
     * Android caps exclusion zones at 200dp per edge, so keep a central band
     * rather than the full height.
     */
    private fun updateGestureExclusion() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return
        val wv = webView ?: return
        val w = wv.width
        val h = wv.height
        if (w <= 0 || h <= 0) return
        val density = resources.displayMetrics.density
        val edgeWidth = (120f * density).toInt().coerceIn(72, maxOf(72, w / 3))
        val bandHeight = (200f * density).toInt().coerceIn(120, h)
        val top = ((h - bandHeight) / 2).coerceAtLeast(0)
        runCatching {
            wv.systemGestureExclusionRects = listOf(Rect(w - edgeWidth, top, w, top + bandHeight))
        }.onFailure { Log.w("TorvaKiosk", "gesture exclusion failed: ${it.message}") }
    }

    private fun hideSystemUi() {
        if (!kioskLocked) {
            showSystemUiForUnlocked()
            return
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            window.setDecorFitsSystemWindows(false)
            val controller = window.insetsController
            if (controller != null) {
                controller.hide(WindowInsets.Type.statusBars() or WindowInsets.Type.navigationBars())
                controller.systemBarsBehavior =
                    WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            }
        } else {
            @Suppress("DEPRECATION")
            window.decorView.systemUiVisibility = (
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY or
                    View.SYSTEM_UI_FLAG_FULLSCREEN or
                    View.SYSTEM_UI_FLAG_HIDE_NAVIGATION or
                    View.SYSTEM_UI_FLAG_LAYOUT_STABLE or
                    View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN or
                    View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                )
        }
    }

    private fun startKioskService() {
        runCatching {
            val intent = Intent(this, KioskService::class.java)
            startForegroundService(intent)
        }
    }

    private fun checkPermissions() {
        val needed = ArrayList<String>()
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.RECORD_AUDIO)
        }
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.CAMERA)
        }
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            needed.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (needed.isNotEmpty()) {
            requestPermissions(needed.toTypedArray(), REQUEST_PERMISSIONS)
        }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQUEST_PERMISSIONS) {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                startKioskService()
                handler.postDelayed({ KioskService.instance?.retryAudio() }, 500)
                handler.postDelayed({ KioskService.instance?.retryAudio() }, 1500)
            }
        }
    }

    fun setNativeBrightness(level: Double) {
        runOnUiThread {
            val value = level.toFloat().coerceIn(0.01f, 1.0f)
            currentBrightness = value
            val attrs = window.attributes
            attrs.screenBrightness = value
            window.attributes = attrs
        }
    }

    // -------------------------------------------------------- hardware sensors
    private fun registerLightSensor() {
        if (lightRegistered) return
        val sm = getSystemService(Context.SENSOR_SERVICE) as? SensorManager ?: return
        sensorManager = sm
        val sensor = sm.getDefaultSensor(Sensor.TYPE_LIGHT) ?: return
        lightSensor = sensor
        lightRegistered = runCatching {
            sm.registerListener(lightListener, sensor, SensorManager.SENSOR_DELAY_NORMAL)
        }.getOrDefault(false)
    }

    private fun unregisterLightSensor() {
        if (!lightRegistered) return
        runCatching { sensorManager?.unregisterListener(lightListener) }
        lightRegistered = false
    }

    private fun startCameraCoverPolling() {
        if (coverPollRunnable != null) return
        val runnable = object : Runnable {
            override fun run() {
                val state = readCameraCoverState()
                if (state != null) {
                    cameraCoverSupported = true
                    if (state != cameraCovered) {
                        cameraCovered = state
                        emitEvent(
                            "torva-camera-cover",
                            JSONObject().put("covered", state).put("supported", true)
                        )
                    }
                }
                handler.postDelayed(this, 1500L)
            }
        }
        coverPollRunnable = runnable
        runnable.run()
    }

    private fun readCameraCoverState(): Boolean? {
        // The switch is SW_CAMERA_LENS_COVER (0x09) on the Echo Show 5
        // gpio-keys input device. Query the framework InputManager service
        // using the real InputDevice id first, then try all ids as a fallback.
        val service = getSystemService(Context.INPUT_SERVICE) ?: return null
        val method = try {
            service.javaClass.methods.firstOrNull {
                it.name == "getSwitchState" && it.parameterTypes.size == 2
            }
        } catch (t: Throwable) {
            Log.d(TAG, "cover reflection lookup failed: ${t.javaClass.simpleName}: ${t.message}")
            null
        } ?: return null
        val ids = ArrayList<Int>()
        try {
            for (id in InputDevice.getDeviceIds()) {
                val dev = InputDevice.getDevice(id)
                if (dev?.name?.equals("gpio-keys", ignoreCase = true) == true) {
                    ids.add(0, id)
                } else {
                    ids.add(id)
                }
            }
        } catch (t: Throwable) {
            Log.d(TAG, "cover input device enumeration failed: ${t.message}")
        }
        ids.add(-1)
        for (id in ids) {
            try {
                val value = method.invoke(service, id, 0x09) as? Int
                if (value != null && value >= 0) {
                    Log.d(TAG, "cover switch device=$id value=$value")
                    return value > 0
                }
            } catch (t: Throwable) {
                Log.d(TAG, "cover getSwitchState device=$id failed: ${t.javaClass.simpleName}: ${t.message}")
            }
        }
        return null
    }

    fun isCameraCovered(): Boolean = cameraCovered
    fun supportsCameraCover(): Boolean = cameraCoverSupported

    private fun emitEvent(name: String, payload: JSONObject) {
        val wv = webView ?: return
        val js = "window.dispatchEvent(new CustomEvent('$name',{detail:${payload.toString()}}));"
        runOnUiThread { runCatching { wv.evaluateJavascript(js, null) } }
    }

    // --------------------------------------------------------- camera snapshot
    fun captureSnapshot() {
        runOnUiThread {
            if (cameraCovered) {
                emitSnapshot(false, null, "Privacy shutter is closed.")
                return@runOnUiThread
            }
            if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
                emitSnapshot(false, null, "Camera permission is not granted.")
                return@runOnUiThread
            }
            if (!snapshotInFlight.compareAndSet(false, true)) return@runOnUiThread
            try {
                @Suppress("DEPRECATION")
                val camera = Camera.open(0)
                snapshotCamera = camera
                @Suppress("DEPRECATION")
                val params = camera.parameters
                params.jpegQuality = 65
                @Suppress("DEPRECATION")
                val sizes = params.supportedPictureSizes
                val preferred = sizes
                    ?.filter { it.width in 640..1280 }
                    ?.minByOrNull { abs(it.width - 960) + abs(it.height - 540) }
                    ?: sizes?.firstOrNull()
                if (preferred != null) params.setPictureSize(preferred.width, preferred.height)
                @Suppress("DEPRECATION")
                camera.parameters = params
                val texture = SurfaceTexture(0)
                snapshotTexture = texture
                @Suppress("DEPRECATION")
                camera.setPreviewTexture(texture)
                @Suppress("DEPRECATION")
                camera.startPreview()
                @Suppress("DEPRECATION")
                camera.takePicture(null, null, Camera.PictureCallback { data, _ ->
                    if (data == null || data.isEmpty()) {
                        emitSnapshot(false, null, "Camera returned no image.")
                    } else {
                        val jpeg = downscaleJpeg(data, 640)
                        val b64 = Base64.encodeToString(jpeg, Base64.NO_WRAP)
                        emitSnapshot(true, "data:image/jpeg;base64,$b64", null)
                    }
                })
                val timeout = Runnable {
                    if (snapshotInFlight.compareAndSet(true, false)) {
                        snapshotTimeout = null
                        releaseSnapshotCamera()
                        emitEvent(
                            "torva-snapshot",
                            JSONObject()
                                .put("ok", false)
                                .put("error", "Camera timed out.")
                                .put("shutter_closed", cameraCovered)
                                .put("ts", System.currentTimeMillis() / 1000.0)
                        )
                    }
                }
                snapshotTimeout = timeout
                handler.postDelayed(timeout, 7000L)
            } catch (t: Throwable) {
                snapshotInFlight.set(false)
                releaseSnapshotCamera()
                emitSnapshot(false, null, t.message ?: "Camera is unavailable.")
            }
        }
    }

    private fun emitSnapshot(ok: Boolean, dataUrl: String?, error: String?) {
        snapshotTimeout?.let { handler.removeCallbacks(it) }
        snapshotTimeout = null
        releaseSnapshotCamera()
        snapshotInFlight.set(false)
        val payload = JSONObject()
            .put("ok", ok)
            .put("shutter_closed", cameraCovered)
            .put("ts", System.currentTimeMillis() / 1000.0)
        if (ok && dataUrl != null) payload.put("data_url", dataUrl) else payload.put("error", error ?: "Camera unavailable.")
        emitEvent("torva-snapshot", payload)
    }

    private fun releaseSnapshotCamera() {
        val cam = snapshotCamera
        snapshotCamera = null
        if (cam != null) {
            @Suppress("DEPRECATION")
            runCatching { cam.stopPreview() }
            @Suppress("DEPRECATION")
            runCatching { cam.release() }
        }
        val tex = snapshotTexture
        snapshotTexture = null
        runCatching { tex?.release() }
    }

    private fun downscaleJpeg(data: ByteArray, maxWidth: Int): ByteArray {
        val bmp = BitmapFactory.decodeByteArray(data, 0, data.size) ?: return data
        val ratio = maxWidth.toFloat() / bmp.width
        val scaled = if (ratio < 1f) {
            Bitmap.createScaledBitmap(bmp, maxWidth, (bmp.height * ratio).roundToInt().coerceAtLeast(1), true)
        } else {
            bmp
        }
        val out = ByteArrayOutputStream()
        scaled.compress(Bitmap.CompressFormat.JPEG, 62, out)
        if (scaled !== bmp) scaled.recycle()
        bmp.recycle()
        return out.toByteArray()
    }

    // ------------------------------------------------------- volume / diagnostics
    private fun adjustVolumeFallback(delta: Int): JSONObject {
        val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val max = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val cur = am.getStreamVolume(AudioManager.STREAM_MUSIC)
        val target = (cur + Math.round(max * delta / 100f)).coerceIn(0, max)
        runCatching { am.setStreamVolume(AudioManager.STREAM_MUSIC, target, 0) }
        return JSONObject()
            .put("percent", Math.round(target * 100f / max))
            .put("muted", target == 0)
    }

    fun emitVolumeState() {
        val state = KioskService.instance?.volumeState() ?: adjustVolumeFallback(0)
        emitEvent("torva-volume", state)
    }

    fun hapticTick() {
        runCatching {
            val vibrator = getSystemService(Context.VIBRATOR_SERVICE) as android.os.Vibrator
            vibrator.vibrate(android.os.VibrationEffect.createOneShot(18, 80))
        }
    }

    fun emitDeviceInfo() {
        emitEvent("torva-device-info", JSONObject(deviceInfoJson()))
        emitVolumeState()
        if (lastLux >= 0f) {
            emitEvent("torva-lux", JSONObject().put("lux", lastLux.toDouble()))
        }
        emitEvent(
            "torva-camera-cover",
            JSONObject().put("covered", cameraCovered).put("supported", cameraCoverSupported)
        )
    }

    fun deviceInfoJson(): String = DeviceInfo.collect(this)
        .put("lux", if (lastLux >= 0f) lastLux.toDouble() else JSONObject.NULL)
        .put("camera_covered", cameraCovered)
        .put("camera_cover_supported", cameraCoverSupported)
        .put("brightness", currentBrightness.toDouble())
        .put("kiosk_locked", isKioskLocked)
        .toString()

    companion object {
        private const val REQUEST_PERMISSIONS = 1001
        private const val TAG = "TorvaUI"
        private const val IDLE_SLEEP_MS = 10 * 60_000L

        @Volatile
        var instance: MainActivity? = null
            private set
    }
}
