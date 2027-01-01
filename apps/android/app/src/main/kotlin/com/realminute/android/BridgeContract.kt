package com.realminute.android

object OriginPolicy {
    fun allowDebugLoopback(debug: Boolean): Boolean {
        return debug
    }

    fun isLoopback(host: String): Boolean {
        return host == "127.0.0.1" || host == "localhost"
    }

    fun isAllowed(scheme: String, host: String, allowDebugLoopback: Boolean): Boolean {
        if (scheme == "https") {
            return true
        }
        return allowDebugLoopback && scheme == "http" && isLoopback(host)
    }
}

object AllowedOrigin {
    data class Origin(val scheme: String, val host: String, val port: Int)
    data class Location(val scheme: String, val host: String, val port: Int, val path: String, val query: String, val fragment: String, val userinfo: String)

    fun defaultPort(scheme: String): Int {
        if (scheme == "http") {
            return 80
        }
        return 443
    }

    fun url(origin: Origin): String {
        if (origin.port == defaultPort(origin.scheme)) {
            return origin.scheme + "://" + origin.host
        }
        return origin.scheme + "://" + origin.host + ":" + origin.port.toString()
    }

    fun parsePort(raw: String): Int? {
        var value = raw.toIntOrNull()
        if (value == null || value < 1 || value > 65535) {
            return null
        }
        return value
    }

    fun splitUrl(raw: String): Location? {
        var text = raw.trim()
        if (text.length == 0 || text.length > 2048) {
            return null
        }
        var scheme = ""
        var rest = text
        var sep = text.indexOf("://")
        if (sep >= 0) {
            scheme = text.substring(0, sep).lowercase()
            rest = text.substring(sep + 3)
        }
        var fragment = ""
        var fragmentAt = rest.indexOf("#")
        if (fragmentAt >= 0) {
            fragment = rest.substring(fragmentAt + 1)
            rest = rest.substring(0, fragmentAt)
        }
        var query = ""
        var queryAt = rest.indexOf("?")
        if (queryAt >= 0) {
            query = rest.substring(queryAt + 1)
            rest = rest.substring(0, queryAt)
        }
        var path = ""
        var slash = rest.indexOf("/")
        if (slash >= 0) {
            path = rest.substring(slash)
            rest = rest.substring(0, slash)
        }
        var userinfo = ""
        var at = rest.indexOf("@")
        if (at >= 0) {
            userinfo = rest.substring(0, at)
            rest = rest.substring(at + 1)
        }
        var host = rest.lowercase()
        var port = defaultPort(scheme)
        if (rest.startsWith("[")) {
            var close = rest.indexOf("]")
            if (close < 0) {
                return null
            }
            host = rest.substring(0, close + 1).lowercase()
            var after = rest.substring(close + 1)
            if (after.length > 0) {
                if (!after.startsWith(":")) {
                    return null
                }
                var parsed = parsePort(after.substring(1))
                if (parsed == null) {
                    return null
                }
                port = parsed
            }
        } else {
            var colon = rest.indexOf(":")
            if (colon >= 0) {
                host = rest.substring(0, colon).lowercase()
                var parsed = parsePort(rest.substring(colon + 1))
                if (parsed == null) {
                    return null
                }
                port = parsed
            }
        }
        if (scheme.length == 0 || host.length == 0 || host.indexOf(" ") >= 0) {
            return null
        }
        return Location(scheme, host, port, path, query, fragment, userinfo)
    }

    fun parse(raw: String, allowDebugLoopback: Boolean = false): Origin? {
        var loc = splitUrl(raw)
        if (loc == null || !OriginPolicy.isAllowed(loc.scheme, loc.host, allowDebugLoopback)
            || loc.userinfo.length > 0 || loc.query.length > 0 || loc.fragment.length > 0) {
            return null
        }
        if (loc.path.length > 0 && loc.path != "/") {
            return null
        }
        if (loc.host.startsWith("[") && !loc.host.endsWith("]")) {
            return null
        }
        if (loc.host.indexOf(" ") >= 0 || loc.host.indexOf("/") >= 0) {
            return null
        }
        return Origin(loc.scheme, loc.host, loc.port)
    }

    fun matchesUrl(origin: Origin, rawUrl: String): Boolean {
        var loc = splitUrl(rawUrl)
        if (loc == null || loc.scheme != origin.scheme || loc.host != origin.host || loc.port != origin.port) {
            return false
        }
        return true
    }
}

object AccountScope {
    fun isPrincipal(principal: String): Boolean {
        if (principal.length != 64 || principal == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855") {
            return false
        }
        var i = 0
        while (i < principal.length) {
            var c = principal[i]
            var hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')
            if (!hex) {
                return false
            }
            i++
        }
        return true
    }

    fun derive(origin: AllowedOrigin.Origin, principal: String, sha256: (String) -> String): String? {
        if (!isPrincipal(principal)) {
            return null
        }
        var material = "realminute-vault-v1" + "\u0000" + AllowedOrigin.url(origin) + "\u0000" + principal
        return sha256(material)
    }
}

object BridgeRequest {
    data class Request(val id: String, val action: String, val data: Map<String, Any?>)

    fun isHex(value: String, count: Int): Boolean {
        if (value.length != count) {
            return false
        }
        var i = 0
        while (i < value.length) {
            var c = value[i]
            if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) {
                return false
            }
            i++
        }
        return true
    }

    fun isUuid(value: String): Boolean {
        if (value.length != 36 || value[8] != '-' || value[13] != '-' || value[18] != '-' || value[23] != '-') {
            return false
        }
        var i = 0
        while (i < value.length) {
            var c = value[i]
            if (c != '-' && !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) {
                return false
            }
            i++
        }
        return true
    }

    fun isValidTag(tag: String): Boolean {
        if (tag.length == 0 || tag.length > 64) {
            return false
        }
        var i = 0
        while (i < tag.length) {
            var c = tag[i]
            var ok = (c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                || c == '-' || c == '_' || c == ':'
            if (!ok) {
                return false
            }
            i++
        }
        return true
    }

    fun isValidDestination(id: String): Boolean {
        if (id.length == 0 || id.length > 128) {
            return false
        }
        var first = id[0]
        if (!first.isLetterOrDigit() && first != '_') {
            return false
        }
        var i = 1
        while (i < id.length) {
            var c = id[i]
            if (!c.isLetterOrDigit() && c != '_' && c != '.' && c != '-') {
                return false
            }
            i++
        }
        return true
    }

    fun allowedStartFields(): List<String> {
        return listOf("prepared_session_id", "speech_language", "audience", "meeting_date", "time_zone", "backup_of")
    }

    fun startFields(data: Map<String, Any?>): Map<String, String> {
        var result = mutableMapOf<String, String>()
        var raw = data["startFields"]
        if (raw is Map<*, *>) {
            var keys = allowedStartFields()
            var i = 0
            while (i < keys.size) {
                var key = keys[i]
                var value = raw[key]
                if (value is String && value.length > 0 && value.length <= 200) {
                    result[key] = value
                }
                i++
            }
        }
        return result
    }

    fun parse(body: Map<String, Any?>): Request? {
        var id = body["id"]
        var action = body["action"]
        if (!(id is String) || id.length == 0 || id.length > 64 || !(action is String)) {
            return null
        }
        if (action == "retryUpload" || action == "deleteRecording") {
            var key = body["key"]
            if (!(key is String) || !isHex(key, 32)) {
                return null
            }
            return Request(id, action, body)
        }
        if (action == "getCapabilities" || action == "clearAccount" || action == "stopRecording"
            || action == "discardRecording" || action == "getRecordingState" || action == "listRecordings"
            || action == "logout" || action == "openServerSettings" || action == "requestNotifications") {
            if (action == "syncAccount" && body.containsKey("scope")) {
                return null
            }
            return Request(id, action, body)
        }
        if (action == "syncAccount") {
            if (body.containsKey("scope")) {
                return null
            }
            return Request(id, action, body)
        }
        if (action == "claimRecording") {
            var key = body["key"]
            if (!(key is String) || !isHex(key, 32)) {
                return null
            }
            return Request(id, action, body)
        }
        if (action == "exportRecording") {
            var key = body["key"]
            if (!(key is String) || !isUuid(key)) {
                return null
            }
            return Request(id, action, body)
        }
        if (action == "setSystemAudio") {
            if (!(body["on"] is Boolean)) {
                return null
            }
            return Request(id, action, body)
        }
        if (action == "startRecording") {
            var withSystemAudio = body["withSystemAudio"]
            if (withSystemAudio != null && !(withSystemAudio is Boolean)) {
                return null
            }
            return Request(id, action, body)
        }
        if (action == "showNotification") {
            var title = body["title"]
            var text = body["body"]
            var tag = body["tag"]
            if (!(title is String) || title.length == 0 || title.length > 200
                || !(text is String) || text.length > 500
                || !(tag is String) || !isValidTag(tag)) {
                return null
            }
            var sid = body["sessionId"]
            var principal = body["principal"]
            if (sid != null) {
                if (!(sid is String) || !isValidDestination(sid) || !(principal is String)) {
                    return null
                }
            }
            return Request(id, action, body)
        }
        return null
    }
}

object ServerSettings {
    fun isAllowed(raw: String, allowDebugLoopback: Boolean = false): Boolean {
        return AllowedOrigin.parse(raw, allowDebugLoopback) != null
    }
}

object NotificationPermission {
    fun outcome(granted: Boolean, error: Boolean): String {
        if (error) {
            return "failed"
        }
        if (granted) {
            return "granted"
        }
        return "denied"
    }
}

object SyncDecision {
    fun isLoginExpired(httpStatus: Int?, failure: String?): Boolean {
        if (failure == "authRequired") {
            return true
        }
        if (httpStatus == 200 || httpStatus == 401) {
            return true
        }
        if (httpStatus != null && httpStatus >= 300 && httpStatus < 400) {
            return true
        }
        return false
    }

    fun classify(currentScope: String?, isRecording: Boolean, httpStatus: Int?,
                 failure: String?, derivedScope: String?): String {
        if (derivedScope != null) {
            if (currentScope == derivedScope) {
                return "keepActive"
            }
            return "bindNew"
        }
        var recordingForAccount = isRecording && currentScope != null
        if (isLoginExpired(httpStatus, failure)) {
            if (recordingForAccount) {
                return "keepRecordingLoginExpired"
            }
            return "resetAndStop"
        }
        if (httpStatus == 403 || httpStatus == 407) {
            return "resetAndStop"
        }
        if (failure == "authRequired") {
            return "resetAndStop"
        }
        if (failure == "certificate") {
            if (recordingForAccount) {
                return "keepActiveCertificateError"
            }
            return "resetAndStop"
        }
        if (failure == "network" || failure == "noResponse") {
            if (recordingForAccount) {
                return "keepActive"
            }
            return "resetAndStop"
        }
        if (failure == "serverError") {
            if (recordingForAccount && httpStatus != null && (httpStatus >= 500 || httpStatus == 429)) {
                return "keepActive"
            }
            return "resetAndStop"
        }
        if (httpStatus != null && (httpStatus >= 500 || httpStatus == 429)) {
            if (recordingForAccount) {
                return "keepActive"
            }
        }
        return "resetAndStop"
    }
}

object RecordingPermission {
    fun fallback(granted: Boolean): String {
        if (granted) {
            return "ready"
        }
        return "permission_denied"
    }
}

object Navigation {
    fun isWebLogout(url: String, method: String, origin: AllowedOrigin.Origin, isMainFrame: Boolean): Boolean {
        var loc = AllowedOrigin.splitUrl(url)
        if (!isMainFrame || loc == null || loc.scheme != origin.scheme
            || loc.host != origin.host || loc.port != origin.port) {
            return false
        }
        if (loc.path == "/cdn-cgi/access/logout") {
            return true
        }
        if (loc.path == "/logout" && method == "POST") {
            return true
        }
        return false
    }

    fun decide(url: String, method: String, origin: AllowedOrigin.Origin, isMainFrame: Boolean,
               allowDebugLoopback: Boolean = false): String {
        var loc = AllowedOrigin.splitUrl(url)
        if (loc == null || !OriginPolicy.isAllowed(loc.scheme, loc.host, allowDebugLoopback)) {
            return "cancel"
        }
        val sameOrigin = loc.scheme == origin.scheme && loc.host == origin.host && loc.port == origin.port
        if (loc.scheme == "http" && !sameOrigin) {
            return "cancel"
        }
        if (isWebLogout(url, method, origin, isMainFrame)) {
            return "logoutReset"
        }
        if (sameOrigin && isMainFrame) {
            return "allowWithBridge"
        }
        return "allowWithoutBridge"
    }
}

object CookieMatch {
    fun survivesLogout(name: String, secure: Boolean? = null): Boolean {
        return (name == "rm_device" && secure != true) || (name == "__Host-rm_device" && secure != false)
    }

    fun matchesDomain(cookieDomain: String, originHost: String): Boolean {
        var host = originHost.lowercase()
        var raw = cookieDomain.trim().lowercase()
        if (raw.length == 0) {
            return false
        }
        if (raw.startsWith(".")) {
            var suffix = raw.substring(1)
            if (suffix.length == 0) {
                return false
            }
            return host == suffix || host.endsWith("." + suffix)
        }
        return host == raw
    }

    fun matchesPath(cookiePath: String, requestPath: String): Boolean {
        var cPath = cookiePath
        var rPath = requestPath
        if (cPath.length == 0) {
            cPath = "/"
        }
        if (rPath.length == 0) {
            rPath = "/"
        }
        if (cPath == rPath) {
            return true
        }
        if (!rPath.startsWith(cPath)) {
            return false
        }
        if (cPath.endsWith("/")) {
            return true
        }
        var next = rPath[cPath.length]
        return next == '/'
    }

    fun matches(domain: String, path: String, origin: AllowedOrigin.Origin, requestPath: String): Boolean {
        return matchesDomain(domain, origin.host) && matchesPath(path, requestPath)
    }
}

class NotificationRoutes(private val onRemove: (List<String>) -> Unit) {
    data class Entry(val id: String, val sessionId: String?, var tapped: Boolean, val scope: String)

    private var entries: MutableList<Entry> = mutableListOf()
    private var boundScope: String? = null
    private var access: String = "open"
    private var expiredScope: String? = null
    private var generation: Int = 0

    fun pageReplaced() {
        generation++
        boundScope = null
        access = "open"
    }

    fun revoke(recoveringScope: String? = null) {
        this.clear()
        if (recoveringScope != null && (access == "open" || access == "expired" && expiredScope == recoveringScope)) {
            expiredScope = recoveringScope
            access = "expired"
        } else {
            access = "revoked"
            expiredScope = null
        }
    }

    fun sync(syncGeneration: Int, verified: String?, recordingScope: String?, status: Int?, failure: String?) {
        if (syncGeneration != generation) {
            return
        }
        if (verified != null) {
            bind(verified)
        } else if (SyncDecision.isLoginExpired(status, failure)) {
            revoke(recordingScope)
        } else if (status == 403 || status == 407) {
            revoke(null)
        }
    }

    fun bind(scope: String) {
        if (access != "open" && !(access == "expired" && expiredScope == scope)) {
            access = "revoked"
            expiredScope = null
            return
        }
        access = "open"
        expiredScope = null
        for (entry in entries) {
            if (entry.scope != scope) {
                clear()
                break
            }
        }
        boundScope = scope
    }

    fun isBound(scope: String): Boolean {
        return boundScope == scope
    }

    fun currentGeneration(): Int {
        return generation
    }

    fun restore(saved: List<Entry>) {
        boundScope = null
        entries = mutableListOf()
        for (entry in saved) {
            entries.add(entry)
        }
    }

    fun entriesSnapshot(): List<Entry> {
        return entries
    }

    fun clear() {
        generation++
        var ids = mutableListOf<String>()
        var i = 0
        while (i < entries.size) {
            ids.add(entries[i].id)
            i++
        }
        boundScope = null
        entries = mutableListOf()
        if (ids.size > 0) {
            onRemove(ids)
        }
    }

    fun register(sessionId: String?, uuid: String): String? {
        val scope = boundScope
        if (scope == null) {
            return null
        }
        var id = "realminute." + uuid
        entries.add(Entry(id, sessionId, false, scope))
        return id
    }

    fun contains(id: String): Boolean {
        var i = 0
        while (i < entries.size) {
            if (entries[i].id == id) {
                return true
            }
            i++
        }
        return false
    }

    fun complete(id: String, success: Boolean): Boolean {
        if (success && contains(id)) {
            return true
        }
        var i = 0
        while (i < entries.size) {
            if (entries[i].id == id) {
                entries.removeAt(i)
                break
            }
            i++
        }
        onRemove(listOf(id))
        return false
    }

    fun tap(id: String, action: String): Boolean {
        if (action != "default") {
            return false
        }
        var i = 0
        while (i < entries.size) {
            if (entries[i].id == id && !entries[i].tapped) {
                var entry = entries.removeAt(i)
                entry.tapped = true
                if (entry.sessionId != null) {
                    entries.add(entry)
                }
                onRemove(listOf(id))
                return entry.sessionId != null
            }
            i++
        }
        return false
    }

    fun hasPendingTap(): Boolean {
        var i = 0
        while (i < entries.size) {
            if (entries[i].tapped) {
                return true
            }
            i++
        }
        return false
    }

    fun next(scope: String): Entry? {
        if (boundScope != scope) {
            return null
        }
        var i = 0
        while (i < entries.size) {
            if (entries[i].tapped) {
                return entries[i]
            }
            i++
        }
        return null
    }

    fun consume(id: String, scope: String): Boolean {
        var entry = next(scope)
        if (entry == null || entry.id != id) {
            return false
        }
        var i = 0
        while (i < entries.size) {
            if (entries[i].id == id) {
                entries.removeAt(i)
                break
            }
            i++
        }
        onRemove(listOf(id))
        return true
    }
}

class RecordingHandoff {
    private var pageGeneration: Int = 0
    private var pageShowingRecording: Int? = null
    private var undeliveredResult: Map<String, Any>? = null

    fun pageReplaced() {
        pageGeneration++
    }

    fun shownOnCurrentPage() {
        pageShowingRecording = pageGeneration
    }

    fun showingOnCurrentPage(): Boolean {
        return pageShowingRecording == pageGeneration
    }

    fun ended(result: Map<String, Any>) {
        if (pageShowingRecording != pageGeneration) {
            undeliveredResult = result
        } else {
            undeliveredResult = null
        }
        pageShowingRecording = null
    }

    fun handOver(recording: Map<String, Any>?): Map<String, Any> {
        var payload = mutableMapOf<String, Any>()
        payload["ok"] = true
        payload["active"] = (recording != null)
        if (recording != null) {
            pageShowingRecording = pageGeneration
            var keys = listOf("state", "interrupted", "startedAt", "micSilent", "recordingKey", "preparedSessionId")
            var i = 0
            while (i < keys.size) {
                var key = keys[i]
                if (recording.containsKey(key)) {
                    payload[key] = recording[key] as Any
                }
                i++
            }
        } else if (undeliveredResult != null) {
            payload["finished"] = undeliveredResult as Any
        }
        undeliveredResult = null
        return payload
    }

    fun forget() {
        pageShowingRecording = null
        undeliveredResult = null
    }
}

class SignInPrompt {
    private var pending: Boolean = false

    fun expired(isRecording: Boolean, askedByUser: Boolean): Boolean {
        var offer = !isRecording && (askedByUser || !pending)
        pending = true
        return offer
    }

    fun recordingStopped(): Boolean {
        return pending
    }

    fun signedIn() {
        pending = false
    }
}

object RecordingResult {
    fun outcome(discard: Boolean, deleted: Boolean, hasAudio: Boolean, failed: Boolean): String {
        if (discard) {
            if (deleted) {
                return "discarded"
            }
            return "discard_failed"
        }
        if (!hasAudio) {
            return "empty_recording"
        }
        if (failed) {
            return "partial"
        }
        return "saved"
    }
}

object LocalUpload {
    data class Row(val key: String, val scope: String, val origin: String, val date: String,
                   val bytes: Int, var confirmedSeq: Int, val totalChunks: Int, var sessionId: String?,
                   var status: String, var blockedReason: String?, val discard: Boolean,
                   val partial: Boolean, val webFinish: Boolean)

    fun isKey(value: String): Boolean {
        return BridgeRequest.isHex(value, 32)
    }

    fun rowMap(row: Row): Map<String, Any> {
        var result: MutableMap<String, Any> = mutableMapOf()
        result["key"] = row.key
        result["date"] = row.date
        result["bytes"] = row.bytes
        result["status"] = row.status
        result["sent"] = row.status == "sent"
        result["partial"] = row.partial
        if (row.sessionId != null) {
            result["sessionId"] = row.sessionId as Any
        }
        if (row.blockedReason != null) {
            result["blockedReason"] = row.blockedReason as Any
        }
        return result
    }
}

object UploadDecision {
    fun allowedPaths(): List<String> {
        return listOf("/api/meetings/device-profile", "/auth/session", "/api/meetings/start",
            "/api/meetings/chunk", "/api/meetings/session", "/api/meetings/stop")
    }

    fun isAllowedPath(path: String): Boolean {
        var paths = allowedPaths()
        var i = 0
        while (i < paths.size) {
            if (paths[i] == path) {
                return true
            }
            i++
        }
        return false
    }

    fun canSend(recordedScope: String, recordedOrigin: String,
                boundScope: String?, boundOrigin: String?, epochMatches: Boolean): Boolean {
        if (!epochMatches) {
            return false
        }
        if (boundScope == null || boundOrigin == null) {
            return false
        }
        return recordedScope == boundScope && recordedOrigin == boundOrigin
    }

    fun outcome(status: Int?, block: String?): String {
        if (status == 200) {
            return "advance"
        }
        if (status == 401 || (status != null && status >= 300 && status < 400)) {
            return "login"
        }
        if (status == 403 || status == 407) {
            if (block == "csrf-stale") {
                return "renew"
            }
            return "blocked"
        }
        if (status == 409 && block == "chunk-gap") {
            return "gap"
        }
        if (status == 410) {
            return "blocked"
        }
        return "retry"
    }
}

class UploadQueue(private val onRemove: (String) -> Unit) {
    private var rows: MutableList<LocalUpload.Row> = mutableListOf()
    private var activeKey: String? = null
    private var activeScope: String? = null
    private var activeOrigin: String? = null
    private var generation: Int = 0

    fun currentGeneration(): Int {
        return generation
    }

    fun revoke(): Int {
        generation++
        activeKey = null
        activeScope = null
        activeOrigin = null
        var count = rows.size
        rows = mutableListOf()
        return count
    }

    fun add(row: LocalUpload.Row): Boolean {
        if (!LocalUpload.isKey(row.key)) {
            return false
        }
        if (!AccountScope.isPrincipal(row.scope)) {
            return false
        }
        if (row.origin.length == 0) {
            return false
        }
        if (find(row.key, row.scope, row.origin) != null) {
            return false
        }
        rows.add(row)
        return true
    }

    fun find(key: String, scope: String, origin: String): LocalUpload.Row? {
        if (!LocalUpload.isKey(key)) {
            return null
        }
        var i = 0
        while (i < rows.size) {
            var row = rows[i]
            if (row.key == key && row.scope == scope && row.origin == origin) {
                return row
            }
            i++
        }
        return null
    }

    fun visible(scope: String, origin: String): List<Map<String, Any>> {
        var out: MutableList<Map<String, Any>> = mutableListOf()
        var i = 0
        while (i < rows.size) {
            var row = rows[i]
            if (row.scope == scope && row.origin == origin) {
                out.add(LocalUpload.rowMap(row))
            }
            i++
        }
        return out
    }

    fun pending(scope: String, origin: String): List<LocalUpload.Row> {
        var out: MutableList<LocalUpload.Row> = mutableListOf()
        var i = 0
        while (i < rows.size) {
            var row = rows[i]
            if (row.scope == scope && row.origin == origin &&
                (row.status == "ready" || row.status == "retrying")) {
                out.add(row)
            }
            i++
        }
        return out
    }

    fun begin(key: String, scope: String, origin: String): Boolean {
        var row = find(key, scope, origin)
        if (row == null || row.status == "sent" || row.status == "discarded") {
            return false
        }
        if (activeKey != null && activeKey != key) {
            return false
        }
        activeKey = key
        activeScope = scope
        activeOrigin = origin
        row.status = "uploading"
        return true
    }

    fun activeRecord(): LocalUpload.Row? {
        if (activeKey == null || activeScope == null || activeOrigin == null) {
            return null
        }
        return find(activeKey as String, activeScope as String, activeOrigin as String)
    }

    fun progress(key: String, scope: String, origin: String, confirmedSeq: Int, sessionId: String?): Boolean {
        var row = find(key, scope, origin)
        if (row == null) {
            return false
        }
        if (confirmedSeq > row.confirmedSeq) {
            row.confirmedSeq = confirmedSeq
        }
        if (sessionId != null) {
            row.sessionId = sessionId
        }
        return true
    }

    fun finish(key: String, scope: String, origin: String, status: String, reason: String?): Boolean {
        var row = find(key, scope, origin)
        if (row == null || row.status == "sent" || row.status == "discarded") {
            return false
        }
        row.status = status
        row.blockedReason = reason
        if (activeKey == key) {
            activeKey = null
            activeScope = null
            activeOrigin = null
        }
        return true
    }

    fun retry(key: String, scope: String, origin: String): Boolean {
        var row = find(key, scope, origin)
        if (row == null || row.status == "uploading" || row.status == "sent" || row.status == "discarded") {
            return false
        }
        row.status = "ready"
        row.blockedReason = null
        return true
    }

    fun delete(key: String, scope: String, origin: String): Boolean {
        var row = find(key, scope, origin)
        if (row == null) {
            return false
        }
        var i = 0
        while (i < rows.size) {
            if (rows[i].key == key) {
                rows.removeAt(i)
                break
            }
            i++
        }
        if (activeKey == key) {
            activeKey = null
            activeScope = null
            activeOrigin = null
        }
        onRemove(key)
        return true
    }

    fun claim(key: String, scope: String, origin: String): Map<String, Any> {
        var row = find(key, scope, origin)
        var out = mutableMapOf<String, Any>()
        out["ok"] = true
        if (row == null) {
            out["state"] = "missing"
            return out
        }
        if (row.discard) {
            out["state"] = "discarded"
            return out
        }
        if (row.status == "blocked") {
            out["state"] = "blocked"
            if (row.blockedReason != null) {
                out["message"] = row.blockedReason as Any
            }
            return out
        }
        if (row.status == "sent" && row.sessionId != null) {
            out["state"] = "uploaded"
            out["sessionId"] = row.sessionId as Any
            out["chunkTotal"] = row.totalChunks
            return out
        }
        if (activeKey == key && activeScope == scope && activeOrigin == origin) {
            out["waiting"] = false
        } else {
            out["waiting"] = true
        }
        out["state"] = "uploading"
        return out
    }
}
