package com.torva.phone

import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/** Wake word model files cached under filesDir/wake, refreshed from the server whenever it is reachable. */
class WakeAssets(
    private val dir: File,
    private val link: ServerLink,
    private val http: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .build(),
) {
    data class Loaded(
        val mel: ByteArray,
        val embedding: ByteArray,
        val classifier: ByteArray,
        val phrase: String,
        val threshold: Float,
        val cooldownMs: Long,
    )

    private val manifestFile get() = File(dir, "manifest.json")

    /** True when a full set of model files has been downloaded at least once. */
    fun hasModel(): Boolean = REQUIRED.all { File(dir, it).isFile } && manifestFile.isFile

    /** Compare with the server's manifest and download any file whose hash differs. Returns true if anything changed. */
    fun sync(endpoint: Endpoint): Boolean {
        dir.mkdirs()
        val manifestText = get(endpoint, "/api/wakeword/manifest")?.toString(Charsets.UTF_8) ?: return false
        val manifest = JSONObject(manifestText)
        val files = manifest.getJSONArray("files")
        var changed = false
        for (i in 0 until files.length()) {
            val entry = files.getJSONObject(i)
            val name = entry.getString("name")
            if (name !in REQUIRED) continue
            val sha = entry.getString("sha256")
            val target = File(dir, name)
            if (target.isFile && sha256(target.readBytes()) == sha) continue
            val data = get(endpoint, "/api/wakeword/file/$name") ?: return changed
            if (sha256(data) != sha) return changed // never swap in a file that does not match its manifest
            val tmp = File(dir, "$name.tmp")
            tmp.writeBytes(data)
            if (!tmp.renameTo(target)) {
                target.writeBytes(data)
                tmp.delete()
            }
            changed = true
        }
        val previous = if (manifestFile.isFile) manifestFile.readText() else ""
        val trimmed = JSONObject()
            .put("phrase", manifest.optString("phrase"))
            .put("threshold", manifest.optDouble("threshold", 0.5))
            .put("cooldown_ms", manifest.optLong("cooldown_ms", 1400L))
            .toString()
        if (trimmed != previous) {
            manifestFile.writeText(trimmed)
            changed = true
        }
        return changed
    }

    fun load(): Loaded? {
        if (!hasModel()) return null
        val meta = JSONObject(manifestFile.readText())
        return Loaded(
            mel = File(dir, "melspectrogram.onnx").readBytes(),
            embedding = File(dir, "embedding_model.onnx").readBytes(),
            classifier = File(dir, "torva.onnx").readBytes(),
            phrase = meta.optString("phrase"),
            threshold = meta.optDouble("threshold", 0.5).toFloat(),
            cooldownMs = meta.optLong("cooldown_ms", 1400L),
        )
    }

    private fun get(endpoint: Endpoint, path: String): ByteArray? = try {
        val builder = Request.Builder().url(link.httpUrl(path, endpoint))
        link.authHeaders(endpoint).forEach { (k, v) -> builder.header(k, v) }
        http.newCall(builder.build()).execute().use { resp -> if (resp.isSuccessful) resp.body?.bytes() else null }
    } catch (_: Exception) {
        null
    }

    companion object {
        val REQUIRED = listOf("torva.onnx", "melspectrogram.onnx", "embedding_model.onnx")

        fun sha256(data: ByteArray): String =
            MessageDigest.getInstance("SHA-256").digest(data).joinToString("") { "%02x".format(it) }
    }
}
