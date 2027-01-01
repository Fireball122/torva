package com.torva.checkers

import android.Manifest
import android.app.admin.DeviceAdminReceiver
import android.app.admin.DevicePolicyManager
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.Build
import android.provider.Settings
import android.util.Log

/**
 * What Torva may do once it is the device owner (`dpm set-device-owner com.torva.checkers/.TorvaAdminReceiver`):
 * a kiosk nobody can swipe out of, no lock screen, no permission questions, silent updates and a reboot on request.
 * Without ownership every call here does nothing and the app behaves as before.
 */
object DeviceControl {
    private const val TAG = "TorvaOwner"

    private fun dpm(context: Context) =
        context.getSystemService(Context.DEVICE_POLICY_SERVICE) as DevicePolicyManager

    private fun admin(context: Context) = ComponentName(context, TorvaAdminReceiver::class.java)

    fun isOwner(context: Context): Boolean =
        runCatching { dpm(context).isDeviceOwnerApp(context.packageName) }.getOrDefault(false)

    /** Each policy stands alone: a device that refuses one still gets the others. */
    fun applyPolicies(context: Context) {
        if (!isOwner(context)) return
        val dpm = dpm(context)
        val admin = admin(context)
        // System UI is allowed too, or the kiosk hides the question that lets a computer connect over USB debugging.
        policy("kiosk") { dpm.setLockTaskPackages(admin, arrayOf(context.packageName, "com.android.systemui")) }
        policy("lock screen") { dpm.setKeyguardDisabled(admin, true) }
        policy("home app") {
            val home = IntentFilter(Intent.ACTION_MAIN).apply {
                addCategory(Intent.CATEGORY_HOME)
                addCategory(Intent.CATEGORY_DEFAULT)
            }
            dpm.addPersistentPreferredActivity(admin, home, ComponentName(context, MainActivity::class.java))
        }
        policy("network time") { dpm.setGlobalSetting(admin, Settings.Global.AUTO_TIME, "1") } // alarms ring by this clock
        val permissions = arrayListOf(Manifest.permission.RECORD_AUDIO, Manifest.permission.CAMERA)
        if (Build.VERSION.SDK_INT >= 33) permissions.add(Manifest.permission.POST_NOTIFICATIONS)
        permissions.forEach { name ->
            policy(name) {
                dpm.setPermissionGrantState(
                    admin, context.packageName, name, DevicePolicyManager.PERMISSION_GRANT_STATE_GRANTED
                )
            }
        }
    }

    /** Ownership can arrive while the app is already running, after the policies had their turn at start. */
    fun ensureKioskAllowed(context: Context) {
        if (!dpm(context).isLockTaskPermitted(context.packageName)) applyPolicies(context)
    }

    private fun policy(name: String, apply: () -> Unit) {
        runCatching(apply).onFailure { Log.w(TAG, "$name not applied", it) }
    }

    /** Null when the reboot is on its way, otherwise why it cannot happen. */
    fun reboot(context: Context): String? {
        if (!isOwner(context)) return "Torva does not own this device"
        return runCatching { dpm(context).reboot(admin(context)) }.exceptionOrNull()?.let {
            Log.w(TAG, "reboot refused", it)
            it.message ?: "the device refused"
        }
    }

    @Suppress("DEPRECATION") // the only way back without a factory reset
    fun release(context: Context) {
        if (!isOwner(context)) return
        val dpm = dpm(context)
        policy("lock screen") { dpm.setKeyguardDisabled(admin(context), false) }
        policy("home app") { dpm.clearPackagePersistentPreferredActivities(admin(context), context.packageName) }
        policy("release") { dpm.clearDeviceOwnerApp(context.packageName) }
        Log.i(TAG, "owner after release: ${isOwner(context)}")
    }
}

class TorvaAdminReceiver : DeviceAdminReceiver() {
    override fun onEnabled(context: Context, intent: Intent) {
        DeviceControl.applyPolicies(context)
    }
}

/** Gives the device back. Only a computer with USB debugging can send this (the manifest asks for DUMP). */
class ReleaseReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action == ACTION) DeviceControl.release(context)
    }

    private companion object {
        const val ACTION = "com.torva.checkers.RELEASE_OWNER"
    }
}
