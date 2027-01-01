package com.torva.net

import java.net.HttpURLConnection
import java.net.Inet4Address
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.Socket
import java.net.URL
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Finds the Torva server on the home network, so nobody has to type an address: asks every machine on this
 * device's own subnet for /health. Blocking, about three seconds; never call it on the main thread.
 */
object ServerFinder {
    const val PORT = 8765
    private const val CONNECT_MS = 500
    private const val READ_MS = 2000

    fun find(port: Int = PORT): String? = search(neighbors(ownAddresses()), port, ::isTorva)

    fun search(hosts: List<String>, port: Int, check: (host: String, port: Int) -> Boolean): String? {
        val pool = Executors.newFixedThreadPool(48)
        try {
            val answers = hosts.map { host -> pool.submit<String?> { if (check(host, port)) "http://$host:$port" else null } }
            pool.shutdown()
            pool.awaitTermination(15, TimeUnit.SECONDS)
            return answers.filter { it.isDone }.firstNotNullOfOrNull { it.get() }
        } finally {
            pool.shutdownNow()
        }
    }

    /** The other 253 addresses that start like ours; home networks are /24 almost without exception. */
    fun neighbors(own: List<String>): List<String> = own.flatMap { address ->
        val prefix = address.substringBeforeLast('.')
        (1..254).map { "$prefix.$it" }.filter { it != address }
    }.distinct()

    private fun ownAddresses(): List<String> =
        NetworkInterface.getNetworkInterfaces()?.toList().orEmpty()
            .filter { it.isUp && !it.isLoopback }
            .flatMap { it.inetAddresses.toList() }
            .filter { it is Inet4Address && it.isSiteLocalAddress }
            .mapNotNull { it.hostAddress }

    /** /health lists the wake word and the displays; no other service on this port does. */
    fun looksLikeTorva(body: String): Boolean = "\"wakeword\"" in body && "\"displays\"" in body

    private fun isTorva(host: String, port: Int): Boolean = try {
        // A plain connect first: most addresses belong to nobody.
        Socket().use { it.connect(InetSocketAddress(host, port), CONNECT_MS) }
        val connection = URL("http://$host:$port/health").openConnection() as HttpURLConnection
        connection.connectTimeout = CONNECT_MS
        connection.readTimeout = READ_MS
        try {
            connection.responseCode == 200 && looksLikeTorva(connection.inputStream.bufferedReader().use { it.readText() })
        } finally {
            connection.disconnect()
        }
    } catch (_: java.io.IOException) {
        false // nobody there, or not a web server
    }
}
