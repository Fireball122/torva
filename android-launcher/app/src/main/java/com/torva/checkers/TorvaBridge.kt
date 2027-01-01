package com.torva.checkers

import android.webkit.JavascriptInterface

/** JS bridge exposed to the Torva WebView as window.TorvaNative. */
class TorvaBridge(private val activity: MainActivity) {

    @JavascriptInterface
    fun isNative(): String = "true"

    @JavascriptInterface
    fun pttStart() {
        KioskService.instance?.sendPttStart()
    }

    @JavascriptInterface
    fun pttEnd() {
        KioskService.instance?.sendPttEnd()
    }

    @JavascriptInterface
    fun cancel() {
        KioskService.instance?.sendCancel()
    }

    @JavascriptInterface
    fun startEnrollment(phrase: String?, samples: Int) {
        KioskService.instance?.startEnrollment(phrase ?: "", samples)
    }

    @JavascriptInterface
    fun stopEnrollment() {
        KioskService.instance?.stopEnrollment()
    }

    @JavascriptInterface
    fun setServerUrl(url: String?) {
        if (!url.isNullOrBlank()) {
            activity.runOnUiThread { if (KioskConfig.setHttpUrl(activity, url)) activity.reloadHome() }
        }
    }

    @JavascriptInterface
    fun getDeviceId(): String = KioskConfig.deviceId(activity)

    @JavascriptInterface
    fun getServerUrl(): String = KioskConfig.httpUrl(activity)

    @JavascriptInterface
    fun setBrightness(level: Double) {
        activity.setNativeBrightness(level)
    }

    @JavascriptInterface
    fun stopAlert() {
        val service = KioskService.instance
        if (service != null) service.stopAlert() else AlarmPlayer.stopCurrent()
    }

    @JavascriptInterface
    fun captureSnapshot() {
        activity.captureSnapshot()
    }

    @JavascriptInterface
    fun isCameraCovered(): Boolean = activity.isCameraCovered()

    @JavascriptInterface
    fun supportsCameraCover(): Boolean = activity.supportsCameraCover()

    @JavascriptInterface
    fun getDeviceInfo(): String = activity.deviceInfoJson()

    @JavascriptInterface
    fun refreshHardware() {
        activity.emitDeviceInfo()
    }

    @JavascriptInterface
    fun setVolume(level: Double) {
        KioskService.instance?.setVolumePercent(level * 100.0)
        activity.emitVolumeState()
    }

    @JavascriptInterface
    fun setMuted(muted: Boolean) {
        KioskService.instance?.setMuted(muted)
        activity.emitVolumeState()
    }

    @JavascriptInterface
    fun isMicMuted(): Boolean = KioskService.instance?.micMuted ?: KioskConfig.micMuted(activity)

    @JavascriptInterface
    fun setMicMuted(muted: Boolean) {
        KioskService.instance?.setMicMuted(muted)
    }

    @JavascriptInterface
    fun hapticTick() {
        activity.hapticTick()
    }

    @JavascriptInterface
    fun setKeepAwake(awake: Boolean) {
        activity.setUiKeepAwake(awake)
    }

    @JavascriptInterface
    fun openWebApp(url: String?, name: String?) {
        val target = url?.trim().orEmpty()
        if (target.startsWith("http://") || target.startsWith("https://")) {
            activity.openWebApp(target, name?.trim().orEmpty().ifBlank { "App" })
        }
    }

    @JavascriptInterface
    fun closeWebApp() {
        activity.closeWebApp()
    }
}
