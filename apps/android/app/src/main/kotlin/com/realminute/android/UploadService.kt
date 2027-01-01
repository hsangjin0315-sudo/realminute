package com.realminute.android

import android.content.Context
import android.webkit.CookieManager
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.io.RandomAccessFile
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

object UploadService {
    private const val CHUNK_BYTES = 32000
    private const val WAV_HEADER_BYTES = 44
    private const val CONNECT_TIMEOUT = 2000
    private const val READ_TIMEOUT = 2500
    private const val BACKOFF_MS = 2000L
    private const val MAX_REPLY_BYTES = 256 * 1024
    private const val MAX_RECEIPT_REPLY_BYTES = 2 * 1024 * 1024

    private data class Binding(val context: Context, val origin: String, val scope: String,
                               val epoch: Int, val queue: UploadQueue,
                               val onEvent: (String, Map<String, Any>) -> Unit)

    private data class Reply(val status: Int?, val text: String, val block: String?)

    private class UploadOrigin(val server: AllowedOrigin.Origin) {
        val base = AllowedOrigin.url(server)
        val cookies = CookieManager.getInstance().getCookie("$base/api/meetings/device-profile").orEmpty()
        var csrf: String? = null

        fun scope(principal: String) = AccountScope.derive(server, principal) { NotificationBridge.sha256(it) }
    }

    @Volatile private var bound: Binding? = null
    private var worker: Thread? = null
    private val wakeup = Object()

    private inline fun <T> Binding.withQueue(action: UploadQueue.() -> T): T? =
        synchronized(UploadService) { if (bound === this) queue.action() else null }

    @Synchronized
    fun bind(context: Context, origin: String, scope: String, epoch: Int,
             queue: UploadQueue, onEvent: (String, Map<String, Any>) -> Unit) {
        val current = bound
        if (current == null || current.queue !== queue || current.epoch != epoch ||
            current.origin != origin || current.scope != scope) {
            bound = Binding(context.applicationContext, origin, scope, epoch, queue, onEvent)
        }
        wake(origin, scope)
    }

    @Synchronized
    fun release() {
        bound = null
        synchronized(wakeup) { wakeup.notifyAll() }
    }

    @Synchronized
    fun wake(origin: String, scope: String) {
        val current = bound
        if (current == null || current.origin != origin || current.scope != scope) return
        if (worker?.isAlive != true) {
            worker = Thread { run() }.apply { isDaemon = true; start() }
            return
        }
        synchronized(wakeup) { wakeup.notifyAll() }
    }

    private fun emit(binding: Binding, state: String, message: String, key: String) {
        binding.onEvent("segmentUploadState", mapOf(
            "state" to state, "message" to message, "recordingKey" to key))
    }

    private fun run() {
        while (true) {
            val binding = synchronized(this) {
                if (bound == null) worker = null
                bound
            } ?: return
            val row = if (scan(binding)) binding.withQueue {
                activeRecord() ?: pending(binding.scope, binding.origin).firstOrNull()
            } else null
            if (row != null) upload(row, binding)
            if (row == null || binding.withQueue { row.status == "retrying" } == true) {
                synchronized(wakeup) { if (bound === binding) wakeup.wait(BACKOFF_MS) }
            }
        }
    }

    private fun canSend(row: LocalUpload.Row, binding: Binding): Boolean {
        return UploadDecision.canSend(row.scope, row.origin, binding.scope, binding.origin, bound === binding)
    }

    private fun scan(binding: Binding): Boolean {
        if (bound !== binding ||
            AllowedOrigin.parse(binding.origin, OriginPolicy.allowDebugLoopback(BuildConfig.DEBUG)) == null) return false
        val folder = java.io.File(java.io.File(binding.context.filesDir, "recordings"), binding.scope)
        val files = folder.listFiles() ?: return true
        for (audio in files) {
            if (bound !== binding) return false
            if (!audio.name.endsWith(".raw")) continue
            val key = audio.name.removeSuffix(".raw")
            if (!LocalUpload.isKey(key) || !audio.isFile || audio.length() <= 0L) continue
            val raw = java.io.File(folder, "$key.upload")
            if (!raw.isFile) continue
            val sidecar = try { JSONObject(raw.readText()) } catch (_: Exception) { continue }
            if (sidecar.optString("key", "") != key ||
                sidecar.optString("scope", "") != binding.scope ||
                sidecar.optString("origin", "") != binding.origin ||
                !sidecar.optBoolean("finalized", false)) continue
            val even = (audio.length() / 2 * 2).toInt()
            val chunks = (even + CHUNK_BYTES - 1) / CHUNK_BYTES
            val entry = LocalUpload.Row(key, binding.scope, binding.origin,
                sidecar.optString("date", ""), even, 0, chunks, null, "ready", null, false,
                sidecar.optBoolean("partial", false), true)
            binding.withQueue { add(entry) }
        }
        return true
    }

    private fun upload(row: LocalUpload.Row, binding: Binding) {
        if (!canSend(row, binding)) return
        if (binding.withQueue { begin(row.key, binding.scope, binding.origin) } != true) return
        val server = AllowedOrigin.parse(binding.origin, OriginPolicy.allowDebugLoopback(BuildConfig.DEBUG)) ?: return
        val folder = java.io.File(java.io.File(binding.context.filesDir, "recordings"), binding.scope)
        val audio = java.io.File(folder, "${row.key}.raw")
        try {
            val origin = UploadOrigin(server)
            emit(binding, "uploading", "서버에 올리는 중입니다. 녹음은 이 기기에 남아 있습니다.", row.key)
            val profile = send(binding, origin, "GET", "/api/meetings/device-profile", null, null)
            val kind = UploadDecision.outcome(profile.status, profile.block)
            if (kind != "advance") {
                hold(binding, row, kind)
                return
            }
            val principal = JSONObject(profile.text).optString("principal", "")
            if (origin.scope(principal) != row.scope) {
                if (binding.withQueue { finish(row.key, row.scope, row.origin, "blocked", "device-account") } != true) return
                emit(binding, "blocked", "계정이 달라 서버로 올리지 않았습니다. 녹음은 이 기기에 남아 있습니다.", row.key)
                return
            }
            val started = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", Locale.US).apply {
                timeZone = TimeZone.getTimeZone("UTC")
            }
            val startBody = JSONObject()
                .put("device_recording_key", row.key)
                .put("device_principal", principal)
                .put("mime_type", "audio/wav")
                .put("meeting_date", row.date)
                .put("time_zone", TimeZone.getDefault().id)
            val sidecar = java.io.File(folder, "${row.key}.upload")
            val stamp = try { JSONObject(sidecar.readText()).optLong("startedAt", System.currentTimeMillis()) }
                catch (_: Exception) { System.currentTimeMillis() }
            startBody.put("recording_started_at", started.format(Date(stamp)))
            val start = send(binding, origin, "POST", "/api/meetings/start", null, startBody.toString().toByteArray())
            val startKind = UploadDecision.outcome(start.status, start.block)
            if (startKind != "advance") {
                hold(binding, row, startKind)
                return
            }
            val sid = JSONObject(start.text).optString("session_id", "")
            if (sid.isEmpty() || !canSend(row, binding)) {
                hold(binding, row, "retry")
                return
            }
            binding.withQueue { progress(row.key, row.scope, row.origin, 0, sid) }
            val receipts = send(binding, origin, "GET", "/api/meetings/session",
                "id=${encode(sid)}&device_receipts=1&verify=1", null)
            val receiptKind = UploadDecision.outcome(receipts.status, receipts.block)
            if (receiptKind != "advance") {
                hold(binding, row, receiptKind)
                return
            }
            val received = JSONObject(receipts.text).getJSONObject("receipts")
            val bySeq = mutableMapOf<Int, String>()
            val names = received.keys()
            while (names.hasNext()) {
                val name = names.next()
                val entry = received.optJSONObject(name) ?: continue
                bySeq[name.toIntOrNull() ?: continue] = entry.optString("sha", "")
            }
            RandomAccessFile(audio, "r").use { file ->
                val even = (audio.length() / 2 * 2).toInt()
                var seq = 0
                while (seq * CHUNK_BYTES < even) {
                    if (!canSend(row, binding)) return
                    val payload = readChunk(file, seq, even)
                    if (bySeq[seq] == sha256(payload)) {
                        binding.withQueue { progress(row.key, row.scope, row.origin, seq + 1, sid) }
                        seq++
                        continue
                    }
                    val reply = send(binding, origin, "POST", "/api/meetings/chunk",
                        "session_id=${encode(sid)}&seq=$seq", payload)
                    val kind = UploadDecision.outcome(reply.status, reply.block)
                    if (kind != "advance") {
                        hold(binding, row, kind)
                        return
                    }
                    binding.withQueue { progress(row.key, row.scope, row.origin, seq + 1, sid) }
                    seq++
                }
            }
            if (!canSend(row, binding)) return
            val stopBody = JSONObject()
                .put("session_id", sid)
                .put("chunk_total", row.totalChunks)
                .put("duration_seconds", row.bytes / 32000.0)
            if (row.partial) stopBody.put("interrupted", true)
            val stop = send(binding, origin, "POST", "/api/meetings/stop", null, stopBody.toString().toByteArray())
            val stopKind = UploadDecision.outcome(stop.status, stop.block)
            if (stopKind != "advance") {
                hold(binding, row, stopKind)
                return
            }
            if (binding.withQueue { finish(row.key, row.scope, row.origin, "sent", null) } != true) return
            emit(binding, "completed", "서버에 저장했습니다. 회의 목록에서 회의록을 만들 수 있습니다.", row.key)
        } catch (_: Exception) {
            hold(binding, row, "retry")
        }
    }

    @Synchronized
    private fun hold(binding: Binding, row: LocalUpload.Row, kind: String) {
        if (bound !== binding) return
        if (kind == "login") {
            bound = null
            binding.queue.revoke()
            emit(binding, "login", "로그인이 만료돼 올리기를 멈췄습니다. 다시 로그인하면 이어서 올립니다.", row.key)
            return
        }
        val blocked = kind == "blocked"
        val state = if (blocked) "blocked" else "retrying"
        binding.queue.finish(row.key, row.scope, row.origin, state, if (blocked) "server" else null)
        val message = if (blocked)
            "서버로 올리지 못했습니다. 녹음은 이 기기에 남아 있습니다."
        else
            "서버에 닿지 않아 이 기기에 모으고 있습니다. 다시 시도할 수 있습니다."
        emit(binding, state, message, row.key)
    }

    private fun readChunk(file: RandomAccessFile, seq: Int, even: Int): ByteArray {
        val offset = seq * CHUNK_BYTES
        val length = kotlin.math.min(CHUNK_BYTES, even - offset)
        val pcm = ByteArray(length)
        file.seek(offset.toLong())
        file.readFully(pcm)
        if (seq != 0) return pcm
        val framed = ByteArray(WAV_HEADER_BYTES + length)
        val header = wavHeader()
        System.arraycopy(header, 0, framed, 0, header.size)
        System.arraycopy(pcm, 0, framed, header.size, length)
        return framed
    }

    private fun wavHeader(): ByteArray {
        val out = ByteArray(WAV_HEADER_BYTES)
        fun put(offset: Int, value: Int, size: Int) {
            for (i in 0 until size) out[offset + i] = ((value shr (i * 8)) and 0xff).toByte()
        }
        val riff = "RIFF".toByteArray(Charsets.US_ASCII)
        System.arraycopy(riff, 0, out, 0, 4)
        put(4, 0x7fffffff, 4)
        val wave = "WAVEfmt ".toByteArray(Charsets.US_ASCII)
        System.arraycopy(wave, 0, out, 8, 8)
        put(16, 16, 4)
        put(20, 1, 2)
        put(22, 1, 2)
        put(24, 16000, 4)
        put(28, 32000, 4)
        put(32, 2, 2)
        put(34, 16, 2)
        val data = "data".toByteArray(Charsets.US_ASCII)
        System.arraycopy(data, 0, out, 36, 4)
        put(40, 0x7fffffff, 4)
        return out
    }

    private fun sha256(data: ByteArray): String {
        val bytes = MessageDigest.getInstance("SHA-256").digest(data)
        return bytes.joinToString("") { "%02x".format(it) }
    }

    private fun encode(value: String): String = URLEncoder.encode(value, "UTF-8")

    private fun readReply(stream: InputStream, limit: Int): String? {
        val bytes = ByteArrayOutputStream()
        val buffer = ByteArray(8192)
        while (true) {
            val read = stream.read(buffer, 0, minOf(buffer.size, limit + 1 - bytes.size()))
            if (read == -1) return bytes.toString("UTF-8")
            if (bytes.size() + read > limit) return null
            bytes.write(buffer, 0, read)
        }
    }

    private fun loadSession(binding: Binding, origin: UploadOrigin, renewed: Boolean): Reply? {
        val names = origin.cookies.split(';').map { it.trim().substringBefore('=') }
        val local = "rm_session" in names || "__Host-rm_session" in names
        val phone = !local && "rm_phone" in names
        val invalid = Reply(403, "", "invalid-session")
        val mismatch = Reply(401, "", "device-account")
        val session = send(binding, origin, "GET", "/auth/session", null, null)
        val token: String?
        if (session.status == 404 && phone) {
            token = null
        } else if (session.status != 200) {
            return session
        } else {
            val json = try { JSONObject(session.text) } catch (_: Exception) { return invalid }
            if (json.opt("ok") != true) return invalid
            val user = json.opt("user") as? String ?: return invalid
            if (!phone && origin.scope(NotificationBridge.sha256(user)) != binding.scope) return mismatch
            token = json.opt("csrf") as? String
            if (token == null && (local || phone || renewed || json.has("csrf"))) return invalid
            if (token != null && (token.isEmpty() || token.any { it !in '!'..'~' })) return invalid
        }
        if (renewed || phone) {
            val profile = send(binding, origin, "GET", "/api/meetings/device-profile", null, null)
            if (profile.status != 200) return profile
            if (origin.scope(JSONObject(profile.text).optString("principal", "")) != binding.scope) return mismatch
        }
        if (bound !== binding) return Reply(null, "", "revoked")
        origin.csrf = token.orEmpty()
        return null
    }

    private fun send(binding: Binding, origin: UploadOrigin, method: String,
                     path: String, query: String?, body: ByteArray?, renewed: Boolean = false): Reply {
        if (!UploadDecision.isAllowedPath(path)) return Reply(null, "", "invalid_path")
        if (bound !== binding) return Reply(null, "", "revoked")
        val endpoint = origin.base + path + (if (query == null) "" else "?$query")
        if (!AllowedOrigin.matchesUrl(origin.server, endpoint)) return Reply(null, "", "invalid_url")
        if (method == "POST" && origin.csrf == null) {
            loadSession(binding, origin, renewed)?.let { return it }
        }
        var connection: HttpURLConnection? = null
        val reply = try {
            val cookies = CookieManager.getInstance().getCookie(endpoint).orEmpty()
            if (cookies != origin.cookies) return Reply(401, "", "device-account")
            if (bound !== binding) return Reply(null, "", "revoked")
            val url = URL(endpoint)
            connection = url.openConnection() as HttpURLConnection
            connection.connectTimeout = CONNECT_TIMEOUT
            connection.readTimeout = READ_TIMEOUT
            connection.useCaches = false
            connection.instanceFollowRedirects = false
            connection.requestMethod = method
            connection.setRequestProperty("Accept", "application/json")
            connection.setRequestProperty("X-Requested-With", "XMLHttpRequest")
            connection.setRequestProperty("Origin", origin.base)
            if (cookies.isNotEmpty()) connection.setRequestProperty("Cookie", cookies)
            val token = origin.csrf
            if (method == "POST" && !token.isNullOrEmpty()) connection.setRequestProperty("X-CSRF-Token", token)
            if (bound !== binding) return Reply(null, "", "revoked")
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type",
                    if (path == "/api/meetings/chunk") "application/octet-stream" else "application/json")
                connection.outputStream.use {
                    if (bound !== binding) return Reply(null, "", "revoked")
                    it.write(body)
                }
            }
            if (bound !== binding) return Reply(null, "", "revoked")
            val status = connection.responseCode
            if (status == HttpURLConnection.HTTP_UNAUTHORIZED) return Reply(status, "", null)
            val location = connection.getHeaderField("Location")
            if (location != null && !AllowedOrigin.matchesUrl(origin.server, location)) {
                return Reply(401, "", "authRequired")
            }
            val stream = if (status in 200..299) connection.inputStream else connection.errorStream
            val receipts = path == "/api/meetings/session" || path == "/api/meetings/stop"
            val limit = if (status == 200 && receipts) MAX_RECEIPT_REPLY_BYTES else MAX_REPLY_BYTES
            val text = if (stream == null) "" else stream.use { readReply(it, limit) }
                ?: return Reply(403, "", "response-too-large")
            if (status == 200) return Reply(status, text, null)
            val json = try { JSONObject(text) } catch (_: Exception) { null }
            Reply(status, text, json?.optString("block", "") ?: "")
        } catch (_: Exception) {
            Reply(null, "", "network")
        } finally {
            connection?.disconnect()
        }
        if (method != "POST" || reply.status != 403 || reply.block != "csrf-stale") return reply
        origin.csrf = null
        if (renewed) return Reply(403, "", "csrf-rejected")
        return send(binding, origin, method, path, query, body, renewed = true)
    }
}
