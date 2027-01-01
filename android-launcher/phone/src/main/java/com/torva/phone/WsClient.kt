package com.torva.phone

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString.Companion.toByteString
import java.util.concurrent.TimeUnit

/** WebSocket client for the Torva device hub (copied from the Echo app so that app stays untouched). */
class WsClient(private val listener: Listener) {
    interface Listener {
        fun onOpen()
        fun onMessage(text: String)
        fun onClosed(reason: String)
        fun onFailure(error: Throwable)
    }

    private val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(15, TimeUnit.SECONDS)
        .build()

    private var webSocket: WebSocket? = null

    @Volatile
    var connected: Boolean = false
        private set

    @Volatile
    private var closing = false

    fun connect(url: String) {
        closing = false
        connected = false
        val request = Request.Builder().url(url).build()
        webSocket = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(ws: WebSocket, response: Response) {
                connected = true
                listener.onOpen()
            }

            override fun onMessage(ws: WebSocket, text: String) {
                listener.onMessage(text)
            }

            override fun onClosing(ws: WebSocket, code: Int, reason: String) {
                runCatching { ws.close(code, reason) }
            }

            override fun onClosed(ws: WebSocket, code: Int, reason: String) {
                connected = false
                if (!closing) listener.onClosed(reason.ifEmpty { "closed $code" })
            }

            override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) {
                connected = false
                if (!closing) listener.onFailure(t)
            }
        })
    }

    fun sendText(text: String): Boolean {
        if (!connected) return false
        return webSocket?.send(text) ?: false
    }

    fun sendBytes(bytes: ByteArray): Boolean {
        if (!connected) return false
        return webSocket?.send(bytes.toByteString()) ?: false
    }

    fun close() {
        closing = true
        connected = false
        runCatching { webSocket?.close(1000, "bye") }
        webSocket = null
    }
}
