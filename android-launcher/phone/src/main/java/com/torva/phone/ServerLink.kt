package com.torva.phone

import okhttp3.OkHttpClient
import okhttp3.Request
import java.net.URLEncoder
import java.util.concurrent.TimeUnit

enum class LinkState { ONLINE, CONNECTING, OFFLINE }

/** The bits of [Settings] the link needs, so it can be tested on the JVM. */
interface LinkConfig {
    val lanUrl: String
    val tailUrl: String
    val token: String
    val deviceId: String
}

/** Where to talk to the server right now. Tailnet requests carry the device token; LAN requests need none. */
data class Endpoint(val base: String, val viaTailnet: Boolean)

/**
 * Picks the home LAN address when it answers quickly, otherwise the Tailscale address, and tracks whether the
 * server is reachable at all (three failed connects in a row mean OFFLINE).
 */
class ServerLink(
    private val config: LinkConfig,
    private val probe: (url: String, timeoutMs: Int) -> Boolean = { url, timeoutMs -> httpProbe(url, timeoutMs) },
) {
    @Volatile
    var state: LinkState = LinkState.CONNECTING
        private set

    @Volatile
    private var failures = 0

    fun pickBase(): Endpoint {
        val lan = config.lanUrl.trimEnd('/').ifEmpty { NO_SERVER }
        // Without an away address the home one is all there is.
        return if (config.tailUrl.isEmpty() || probe("$lan/health", LAN_PROBE_MS)) {
            Endpoint(lan, viaTailnet = false)
        } else {
            Endpoint(config.tailUrl.trimEnd('/'), viaTailnet = true)
        }
    }

    fun wsUrl(path: String, endpoint: Endpoint): String {
        val scheme = if (endpoint.base.startsWith("https://")) "wss://" else "ws://"
        val host = endpoint.base.substringAfter("://")
        val query = StringBuilder("device_id=").append(enc(config.deviceId))
        if (endpoint.viaTailnet && config.token.isNotEmpty()) query.append("&token=").append(enc(config.token))
        return "$scheme$host$path?$query"
    }

    fun httpUrl(path: String, endpoint: Endpoint): String = endpoint.base + path

    fun authHeaders(endpoint: Endpoint): Map<String, String> =
        if (endpoint.viaTailnet && config.token.isNotEmpty()) mapOf("Authorization" to "Bearer ${config.token}") else emptyMap()

    /** URL for the display page; on the tailnet the token rides along once so the WebView gets its cookie. */
    fun pageUrl(endpoint: Endpoint): String {
        val sb = StringBuilder(endpoint.base).append("/?device_id=").append(enc(config.deviceId))
        if (endpoint.viaTailnet && config.token.isNotEmpty()) sb.append("&token=").append(enc(config.token))
        return sb.toString()
    }

    fun onConnected() {
        failures = 0
        state = LinkState.ONLINE
    }

    fun onConnectFailure() {
        failures += 1
        state = if (failures >= OFFLINE_AFTER) LinkState.OFFLINE else LinkState.CONNECTING
    }

    /** Wait before the next connect attempt: 1, 2, 4, 8 then 15 seconds. */
    fun backoffMs(): Long = BACKOFF_MS[(failures - 1).coerceIn(0, BACKOFF_MS.size - 1)]

    private fun enc(v: String): String = URLEncoder.encode(v, "UTF-8")

    companion object {
        // Nothing listens here; it only keeps every URL valid until the address is known.
        const val NO_SERVER = "http://127.0.0.1:8765"
        const val LAN_PROBE_MS = 800
        const val OFFLINE_AFTER = 3
        val BACKOFF_MS = longArrayOf(1000, 2000, 4000, 8000, 15000)

        private val probeClient: OkHttpClient by lazy {
            OkHttpClient.Builder()
                .connectTimeout(LAN_PROBE_MS.toLong(), TimeUnit.MILLISECONDS)
                .readTimeout(LAN_PROBE_MS.toLong(), TimeUnit.MILLISECONDS)
                .callTimeout(LAN_PROBE_MS.toLong(), TimeUnit.MILLISECONDS)
                .build()
        }

        fun httpProbe(url: String, timeoutMs: Int): Boolean = try {
            val client = probeClient.newBuilder().callTimeout(timeoutMs.toLong(), TimeUnit.MILLISECONDS).build()
            client.newCall(Request.Builder().url(url).build()).execute().use { it.isSuccessful }
        } catch (_: Exception) {
            false
        }
    }
}
