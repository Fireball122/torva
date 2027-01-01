package com.torva.phone.car

import android.content.Context
import androidx.car.app.connection.CarConnection
import androidx.lifecycle.Observer

/** Reports whether the phone is currently projecting to Android Auto. Must be started on the main thread. */
class CarConnectionWatcher(private val context: Context, private val onChange: (projected: Boolean) -> Unit) {
    private var connection: CarConnection? = null
    private val observer = Observer<Int> { type -> onChange(type == CarConnection.CONNECTION_TYPE_PROJECTION) }

    fun start() {
        if (connection != null) return
        connection = CarConnection(context.applicationContext).also { it.type.observeForever(observer) }
    }

    fun stop() {
        connection?.type?.removeObserver(observer)
        connection = null
    }
}
