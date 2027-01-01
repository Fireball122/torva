package com.torva.phone

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings as AndroidSettings
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.PermissionRequest
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.app.Activity
import android.app.AlertDialog
import android.text.InputType
import android.widget.EditText
import android.widget.LinearLayout
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.torva.net.ServerFinder
import org.json.JSONObject
import kotlin.concurrent.thread

/** Full-screen view of the Torva display page for this phone; the VoiceService owns the microphone, not the page. */
class MainActivity : Activity() {
    private lateinit var settings: Settings
    private lateinit var link: ServerLink
    private lateinit var web: WebView
    private lateinit var root: FrameLayout
    private val main = Handler(Looper.getMainLooper())
    private var showingOffline = false
    private var searching = false
    private val stateListener: () -> Unit = { main.post { applyCarWindow() } }
    private val retry = object : Runnable {
        override fun run() {
            if (showingOffline && settings.lanUrl.isNotEmpty()) loadPage()
            main.postDelayed(this, RETRY_MS)
        }
    }

    /** Exposed to the page as window.TorvaPhone. */
    private inner class Bridge {
        /** State for the menu's Phone page. */
        @JavascriptInterface
        fun phoneState(): String = JSONObject()
            .put("carMode", settings.carMode)
            .put("overlay", AndroidSettings.canDrawOverlays(this@MainActivity))
            .put("battery", getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(packageName))
            .toString()

        @JavascriptInterface
        fun setCarMode(mode: String) {
            settings.carMode = mode
            main.post {
                VoiceService.send(this@MainActivity, VoiceService.ACTION_REFRESH)
                applyCarWindow()
            }
        }

        /** Opens the Android screen for something only the system can grant. */
        @JavascriptInterface
        fun allow(what: String) {
            val uri = Uri.parse("package:$packageName")
            val action = when (what) {
                "overlay" -> AndroidSettings.ACTION_MANAGE_OVERLAY_PERMISSION
                "battery" -> AndroidSettings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS
                else -> AndroidSettings.ACTION_APPLICATION_DETAILS_SETTINGS
            }
            main.post { startActivity(Intent(action, uri)) }
        }

        @JavascriptInterface
        fun startListening() {
            VoiceService.send(this@MainActivity, VoiceService.ACTION_LISTEN)
        }

        /** From the offline page: another home address, another away address. */
        @JavascriptInterface
        fun changeServer() {
            main.post { askServer() }
        }

        /** The directions card's "Open in Maps" button. The WebView calls this on a background thread. */
        @JavascriptInterface
        fun openMaps(query: String, lat: Double, lon: Double, mode: String) {
            main.post { Actions(this@MainActivity).navigate(query, lat, lon, mode) }
        }
    }

    @SuppressLint("SetJavaScriptEnabled", "AddJavascriptInterface")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        settings = Settings(this)
        link = ServerLink(settings)
        if (savedInstanceState == null) requestMissingPermissions()

        web = WebView(this).apply {
            setBackgroundColor(Color.BLACK)
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.mediaPlaybackRequiresUserGesture = false
            addJavascriptInterface(Bridge(), "TorvaPhone")
            webChromeClient = object : WebChromeClient() {
                // The service owns the microphone; the page must never open its own.
                override fun onPermissionRequest(request: PermissionRequest) {
                    request.deny()
                }
            }
            webViewClient = object : WebViewClient() {
                override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                    if (request.isForMainFrame) showOffline()
                }
            }
        }
        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false)

        root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        root.addView(web, ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
        setContentView(root)
        applyEchoShowFrame(root)
    }

    /** The only setup there is: Android's own permission prompts, once. */
    private fun requestMissingPermissions() {
        val wanted = mutableListOf(
            Manifest.permission.RECORD_AUDIO,
            Manifest.permission.ACCESS_FINE_LOCATION,
            Manifest.permission.ACCESS_COARSE_LOCATION,
            Manifest.permission.READ_CONTACTS,
            Manifest.permission.CALL_PHONE,
        )
        if (Build.VERSION.SDK_INT >= 33) wanted += Manifest.permission.POST_NOTIFICATIONS
        val missing = wanted.filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (missing.isNotEmpty()) requestPermissions(missing.toTypedArray(), 1)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        startVoiceIfAllowed()
    }

    private fun startVoiceIfAllowed() {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            VoiceService.start(this)
        }
    }

    /**
     * Edge-to-edge display that adapts to portrait (480x960) and landscape (960x480) without reloading on rotation.
     * The notch and rounded corners are kept clear with inset padding, recomputed whenever insets or orientation change.
     */
    private fun applyEchoShowFrame(root: FrameLayout) {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.attributes = window.attributes.apply {
            layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
        }
        window.statusBarColor = Color.BLACK
        window.navigationBarColor = Color.BLACK
        WindowInsetsControllerCompat(window, root).apply {
            systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            hide(WindowInsetsCompat.Type.systemBars())
        }
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val safe = insets.getInsets(WindowInsetsCompat.Type.displayCutout() or WindowInsetsCompat.Type.systemBars())
            view.setPadding(safe.left, safe.top, safe.right, safe.bottom)
            WindowInsetsCompat.CONSUMED
        }
        ViewCompat.requestApplyInsets(root)
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        if (::root.isInitialized) {
            ViewCompat.requestApplyInsets(root)
        }
    }

    override fun onResume() {
        super.onResume()
        AppState.foreground = true
        ServiceState.addListener(stateListener)
        applyCarWindow()
        startVoiceIfAllowed()
        loadPage()
        web.evaluateJavascript("window.torvaPhoneRefresh && window.torvaPhoneRefresh()", null)
        main.postDelayed(retry, RETRY_MS)
    }

    override fun onPause() {
        AppState.foreground = false
        ServiceState.removeListener(stateListener)
        main.removeCallbacks(retry)
        super.onPause()
    }

    override fun onDestroy() {
        web.destroy()
        super.onDestroy()
    }

    private fun carActive(): Boolean = when (settings.carMode) {
        "on" -> true
        "off" -> false
        else -> ServiceState.carProjected
    }

    private fun applyCarWindow() {
        if (carActive()) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    /** First start: look for the server on the home network, and ask only when it does not answer. */
    private fun findServer() {
        if (searching) return
        searching = true
        thread(name = "torva-find") {
            val found = ServerFinder.find()
            main.post {
                searching = false
                if (isFinishing || isDestroyed) return@post
                if (found == null) {
                    showOffline()
                    askServer()
                } else {
                    settings.lanUrl = found
                    loadPage()
                }
            }
        }
    }

    private fun askServer() {
        if (isFinishing || isDestroyed) return
        fun field(hintText: String, value: String) = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine()
            hint = hintText
            setText(value)
        }
        val home = field("At home, like 192.168.1.20", settings.lanUrl)
        val away = field("Away, over Tailscale (optional)", settings.tailUrl)
        val form = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(home)
            addView(away)
        }
        AlertDialog.Builder(this)
            .setTitle("Torva server address")
            .setView(form)
            .setPositiveButton("Connect") { _, _ ->
                settings.lanUrl = home.text.toString()
                settings.tailUrl = away.text.toString()
                showingOffline = true
                loadPage()
            }
            .setNeutralButton("Search again") { _, _ -> findServer() }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun loadPage() {
        if (settings.lanUrl.isEmpty() && settings.tailUrl.isEmpty()) {
            findServer()
            return
        }
        thread(name = "torva-page") {
            val url = link.pageUrl(link.pickBase())
            main.post {
                if (web.url == null || showingOffline) {
                    showingOffline = false
                    web.loadUrl(url)
                }
            }
        }
    }

    private fun showOffline() {
        main.post {
            if (!showingOffline) {
                showingOffline = true
                web.loadUrl("file:///android_asset/offline.html")
            }
        }
    }

    companion object {
        private const val RETRY_MS = 10_000L
    }
}
