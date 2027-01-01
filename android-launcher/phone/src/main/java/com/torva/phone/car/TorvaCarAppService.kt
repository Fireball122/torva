package com.torva.phone.car

import android.content.Intent
import android.os.Handler
import android.os.Looper
import androidx.car.app.CarAppService
import androidx.car.app.CarContext
import androidx.car.app.Screen
import androidx.car.app.Session
import androidx.car.app.model.Action
import androidx.car.app.model.ActionStrip
import androidx.car.app.model.Pane
import androidx.car.app.model.PaneTemplate
import androidx.car.app.model.Row
import androidx.car.app.model.Template
import androidx.car.app.validation.HostValidator
import androidx.lifecycle.DefaultLifecycleObserver
import androidx.lifecycle.LifecycleOwner
import com.torva.phone.BuildConfig
import com.torva.phone.ServiceState
import com.torva.phone.VoiceService

/**
 * Android Auto status screen. Android Auto does not admit third-party voice assistants, so the car experience is:
 * the wake word and microphone on the phone, replies through the car speakers, navigation in Google Maps on the
 * car display, and this screen showing what Torva is doing.
 */
class TorvaCarAppService : CarAppService() {
    override fun createHostValidator(): HostValidator =
        // Sideloaded debug builds are not on Google's allow-list, so debug accepts any host.
        if (BuildConfig.DEBUG) HostValidator.ALLOW_ALL_HOSTS_VALIDATOR else HostValidator.Builder(applicationContext).build()

    override fun onCreateSession(): Session = TorvaCarSession()
}

class TorvaCarSession : Session() {
    override fun onCreateScreen(intent: Intent): Screen = StatusScreen(carContext)
}

class StatusScreen(carContext: CarContext) : Screen(carContext) {
    private val main = Handler(Looper.getMainLooper())
    private val listener: () -> Unit = { main.post { invalidate() } }

    init {
        lifecycle.addObserver(object : DefaultLifecycleObserver {
            override fun onStart(owner: LifecycleOwner) {
                ServiceState.addListener(listener)
            }

            override fun onStop(owner: LifecycleOwner) {
                ServiceState.removeListener(listener)
            }
        })
    }

    override fun onGetTemplate(): Template {
        val answer = ServiceState.lastAnswer.trim().take(120).ifEmpty { "-" }
        val pane = Pane.Builder()
            .addRow(Row.Builder().setTitle("State").addText(ServiceState.phase.ifEmpty { "Idle" }).build())
            .addRow(Row.Builder().setTitle("Last answer").addText(answer).build())
            .addAction(
                Action.Builder()
                    .setTitle("Navigate home")
                    .setOnClickListener { VoiceService.send(carContext, VoiceService.ACTION_NAV_HOME) }
                    .build()
            )
            .addAction(
                Action.Builder()
                    .setTitle("Stop")
                    .setOnClickListener { VoiceService.send(carContext, VoiceService.ACTION_STOP) }
                    .build()
            )
            .build()
        val strip = ActionStrip.Builder()
            .addAction(
                Action.Builder()
                    .setTitle("Switch mode")
                    .setOnClickListener { VoiceService.send(carContext, VoiceService.ACTION_SWITCH_MODE) }
                    .build()
            )
            .build()
        return PaneTemplate.Builder(pane)
            .setTitle("Torva")
            .setHeaderAction(Action.APP_ICON)
            .setActionStrip(strip)
            .build()
    }
}
