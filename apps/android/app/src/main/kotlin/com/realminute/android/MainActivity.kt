package com.realminute.android

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.http.SslError
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.PermissionRequest
import android.webkit.SslErrorHandler
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import javax.net.ssl.SSLException

class MainActivity : Activity() {
    companion object {
        private const val ORIGIN_PREF = "realminute.shell.serverOrigin"
        private const val REQ_NOTIFICATIONS = 41
        private const val REQ_RECORDING = 42
    }

    private val prefs by lazy { getSharedPreferences("realminute.shell", MODE_PRIVATE) }
    private val notificationBridge by lazy {
        NotificationBridge(this) { tag -> dispatchEvent("notificationOpened", mapOf("tag" to tag)) }
    }
    private var pageReply: JavaScriptReplyProxy? = null
    private var clearingCookies = false
    private var allowedOrigin: AllowedOrigin.Origin? = null
    private var webView: WebView? = null
    private var setupContainer: LinearLayout? = null
    private var originField: EditText? = null
    private var accountEpoch = 0
    private var pageGeneration = 0
    private var boundScope: String? = null
    private val handoff = RecordingHandoff()
    private val signInPrompt = SignInPrompt()
    private val uploads = UploadQueue { }
    private var pendingNotification: Pair<String, Int>? = null
    private data class Start(val id: String, val scope: String, val epoch: Int, val page: Int,
                             val deadline: Long = SystemClock.elapsedRealtime() + 14000)
    private var pendingRecording: Start? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT)
        }
        setContentView(root)
        val saved = prefs.getString(ORIGIN_PREF, null)
        val origin = saved?.let { AllowedOrigin.parse(it, OriginPolicy.allowDebugLoopback(BuildConfig.DEBUG)) }
        if (origin != null) {
            showWebView(origin)
            notificationBridge.receive(intent)
        } else {
            showServerSetup()
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        notificationBridge.receive(intent)
    }

    override fun onDestroy() {
        resetRecordingState()
        pageReply = null
        webView?.destroy()
        webView = null
        super.onDestroy()
    }

    private fun showServerSetup() {
        resetAccountState()
        webView?.destroy()
        webView = null
        val root = findViewById<ViewGroup>(android.R.id.content)
        root.removeAllViews()
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(32, 64, 32, 32)
        }
        setupContainer = container
        val label = TextView(this).apply {
            text = getString(R.string.server_setup_title)
            textSize = 20f
            setTextColor(Color.rgb(24, 28, 34))
        }
        val field = EditText(this).apply {
            hint = getString(R.string.server_setup_hint)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            textSize = 16f
            setSingleLine(true)
        }
        originField = field
        val button = Button(this).apply {
            text = getString(R.string.server_connect)
            textSize = 16f
            setOnClickListener { submitServerOrigin() }
        }
        container.addView(label)
        container.addView(field, LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT)
        container.addView(button)
        root.addView(container, LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT)
        prefs.getString(ORIGIN_PREF, null)?.let { field.setText(it) }
    }

    private fun submitServerOrigin() {
        val text = originField?.text?.toString()?.trim() ?: ""
        val origin = AllowedOrigin.parse(text, OriginPolicy.allowDebugLoopback(BuildConfig.DEBUG))
        if (origin == null) {
            Toast.makeText(this, R.string.server_invalid, Toast.LENGTH_SHORT).show()
            return
        }
        val previous = allowedOrigin
        if (clearingCookies) return
        fun connect() {
            prefs.edit().putString(ORIGIN_PREF, AllowedOrigin.url(origin)).apply()
            showWebView(origin)
        }
        if (previous != null && previous != origin) clearCookies(previous, ::connect) else connect()
    }

    private fun showWebView(origin: AllowedOrigin.Origin) {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) ||
            !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            setContentView(TextView(this).apply { setText(R.string.webview_update) })
            return
        }
        allowedOrigin = origin
        val root = findViewById<ViewGroup>(android.R.id.content)
        root.removeAllViews()
        setupContainer = null
        originField = null
        pageGeneration++
        handoff.pageReplaced()
        notificationBridge.pageReplaced()

        val wv = WebView(this).apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.setSupportZoom(false)
            settings.builtInZoomControls = false
            settings.displayZoomControls = false
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            overScrollMode = View.OVER_SCROLL_NEVER
            isNestedScrollingEnabled = false
            setBackgroundColor(Color.WHITE)
        }
        webView = wv
        val server = AllowedOrigin.url(origin)
        val origins = setOf(server)
        WebViewCompat.addWebMessageListener(wv, "realminuteNativeHost", origins) { view, message, source, main, proxy ->
            if (view === webView && main && AllowedOrigin.matchesUrl(origin, source.toString()) &&
                message.type == WebMessageCompat.TYPE_STRING && bridgeAllowed()) {
                pageReply = proxy
                message.data?.let { dispatchBridge(it) }
            }
        }
        WebViewCompat.addDocumentStartJavaScript(wv, BridgeShim.script(server), origins)
        wv.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView?, url: String?, favicon: android.graphics.Bitmap?) {
                super.onPageStarted(view, url, favicon)
                if (view !== webView) return
                pageReply = null
                pendingNotification = null
                pendingRecording = null
                pageGeneration++
                handoff.pageReplaced()
                notificationBridge.pageReplaced()
            }

            override fun shouldOverrideUrlLoading(view: WebView?, request: android.webkit.WebResourceRequest?): Boolean {
                if (view !== wv || request == null) return true
                val url = request.url.toString()
                val decision = Navigation.decide(url, request.method, origin, request.isForMainFrame,
                    OriginPolicy.allowDebugLoopback(BuildConfig.DEBUG))
                if (decision == "logoutReset") {
                    resetAccountState()
                }
                return decision == "cancel"
            }

            override fun onReceivedSslError(view: WebView?, handler: SslErrorHandler?, error: SslError?) {
                handler?.cancel()
            }
        }
        wv.webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(request: PermissionRequest?) {
                request?.deny()
            }

            override fun onGeolocationPermissionsShowPrompt(origin: String?,
                callback: android.webkit.GeolocationPermissions.Callback?) {
                callback?.invoke(origin, false, false)
            }
        }
        root.addView(wv, LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.MATCH_PARENT)
        wv.loadUrl(AllowedOrigin.url(origin) + "/")
    }

    private fun resetAccountState() {
        notificationBridge.revoke()
        resetRecordingState()
    }

    private fun resetRecordingState() {
        accountEpoch++
        signInPrompt.signedIn()
        boundScope?.let { RecordingService.stop(it, false) }
        UploadService.release()
        uploads.revoke()
        handoff.forget()
        boundScope = null
        pendingNotification = null
        pendingRecording = null
    }

    private fun bindUploads(scope: String, origin: AllowedOrigin.Origin, epoch: Int) {
        val server = AllowedOrigin.url(origin)
        UploadService.bind(this, server, scope, epoch, uploads) { event, payload ->
            runOnUiThread {
                if (accountEpoch == epoch && allowedOrigin == origin && boundScope == scope) {
                    dispatchEvent(event, payload)
                }
            }
        }
    }

    private fun clearCookies(origin: AllowedOrigin.Origin, complete: () -> Unit) {
        clearingCookies = true
        val manager = CookieManager.getInstance()
        val url = AllowedOrigin.url(origin)
        val secure = origin.scheme == "https"
        val attributes = if (secure) "Secure; HttpOnly; SameSite=Strict" else "HttpOnly; SameSite=Strict"
        val raw = manager.getCookie(url).orEmpty()
        val survivors = mutableListOf<String>()
        for (part in raw.split(";")) {
            val item = part.trim()
            val eq = item.indexOf('=')
            if (eq <= 0) continue
            val name = item.substring(0, eq).trim()
            if (CookieMatch.survivesLogout(name, secure)) survivors.add(item)
        }
        webView?.clearCache(true)
        webView?.clearFormData()
        manager.removeAllCookies {
            for (item in survivors) {
                manager.setCookie(url, "$item; Path=/; $attributes")
            }
            manager.flush()
            if (isDestroyed) return@removeAllCookies
            clearingCookies = false
            complete()
        }
    }

    private fun toMap(json: JSONObject): Map<String, Any?> {
        val result = mutableMapOf<String, Any?>()
        val keys = json.keys()
        while (keys.hasNext()) {
            val key = keys.next()
            result[key] = json.opt(key)
        }
        return result
    }

    private fun toJson(payload: Map<String, Any?>): String {
        val json = JSONObject()
        for ((key, value) in payload) {
            json.put(key, when (value) {
                null -> JSONObject.NULL
                is Map<*, *> -> JSONObject(value)
                is List<*> -> JSONArray(value)
                else -> value
            })
        }
        return json.toString()
    }

    private fun bridgeAllowed(): Boolean {
        val origin = allowedOrigin ?: return false
        val url = webView?.url ?: return false
        return !clearingCookies && AllowedOrigin.matchesUrl(origin, url)
    }

    private fun dispatchBridge(raw: String) {
        if (!bridgeAllowed()) return
        val body = try { JSONObject(raw) } catch (_: Exception) { return }
        val route = body.optJSONObject("route")
        if (route != null) {
            dispatchNotificationRoute(body.optInt("routeId"), route)
            return
        }
        val request = BridgeRequest.parse(toMap(body)) ?: return
        val expectedEpoch = accountEpoch
        val expectedOrigin = allowedOrigin ?: return
        when (request.action) {
            "getCapabilities" -> reply(request.id, mapOf(
                "ok" to true,
                "platform" to "android",
                "version" to "0.2",
                "features" to listOf("recording", "backgroundRecording", "serverSegmentUpload", "webFinish",
                    "recordingUploadQueue", "logout", "serverConfig", "recordingState", "recordingDiscard",
                    "localNotifications", "notificationRoutes"),
                "serverOrigin" to AllowedOrigin.url(expectedOrigin)
            ), expectedEpoch, expectedOrigin)
            "requestNotifications" -> {
                if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
                    val outcome = NotificationPermission.outcome(notificationBridge.granted(), false)
                    reply(request.id, mapOf("ok" to (outcome != "failed"), "granted" to (outcome == "granted")),
                        expectedEpoch, expectedOrigin)
                } else if (checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) {
                    reply(request.id, mapOf("ok" to true, "granted" to notificationBridge.granted()), expectedEpoch, expectedOrigin)
                } else {
                    pendingNotification = request.id to expectedEpoch
                    requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQ_NOTIFICATIONS)
                }
            }
            "showNotification" -> {
                val principal = body.optString("principal")
                val sid = if (body.has("sessionId") && !body.isNull("sessionId")) body.getString("sessionId") else null
                notificationBridge.show(body.getString("title"), body.getString("body"), body.getString("tag"),
                    sid, boundScope, principal, expectedOrigin) { posted ->
                    reply(request.id, mapOf("ok" to posted), expectedEpoch, expectedOrigin)
                }
            }
            "syncAccount" -> syncAccount(request.id, expectedEpoch, expectedOrigin)
            "clearAccount" -> {
                resetAccountState()
                reply(request.id, mapOf("ok" to true, "scoped" to false), accountEpoch, expectedOrigin)
            }
            "logout" -> {
                resetAccountState()
                clearCookies(expectedOrigin) {
                    reply(request.id, mapOf("ok" to true), accountEpoch, expectedOrigin)
                    webView?.loadUrl(AllowedOrigin.url(expectedOrigin) + "/")
                }
            }
            "openServerSettings" -> {
                reply(request.id, mapOf("ok" to true), expectedEpoch, expectedOrigin)
                if (RecordingService.busy()) {
                    AlertDialog.Builder(this)
                        .setMessage(R.string.server_change_message)
                        .setNegativeButton(android.R.string.cancel, null)
                        .setPositiveButton(android.R.string.ok) { _, _ -> showServerSetup() }
                        .show()
                } else {
                    showServerSetup()
                }
            }
            "startRecording" -> {
                val scope = boundScope
                if (scope == null || !notificationBridge.isBound(scope)) {
                    reply(request.id, mapOf("ok" to false, "error" to "account_scope_required"),
                        expectedEpoch, expectedOrigin)
                } else if (body.optBoolean("withSystemAudio") || pendingRecording != null) {
                    reply(request.id, mapOf("ok" to false, "error" to "unavailable"), expectedEpoch, expectedOrigin)
                } else {
                    val start = Start(request.id, scope, expectedEpoch, pageGeneration)
                    if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                        startRecording(start)
                    } else {
                        pendingRecording = start
                        requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_RECORDING)
                    }
                }
            }
            "stopRecording", "discardRecording" -> {
                val scope = boundScope
                val page = pageGeneration
                val discard = request.action == "discardRecording"
                if (scope == null || (!notificationBridge.isBound(scope) && (discard || !handoff.showingOnCurrentPage()))) {
                    reply(request.id, mapOf("ok" to false, "error" to "account_scope_required"),
                        expectedEpoch, expectedOrigin)
                    return
                }
                RecordingService.stop(scope, discard) { result ->
                    if (accountEpoch == expectedEpoch) {
                        handoff.ended(result)
                        if (page == pageGeneration) reply(request.id, result, expectedEpoch, expectedOrigin)
                    }
                }
            }
            "getRecordingState" -> {
                val scope = boundScope
                val result = if (scope != null && notificationBridge.isBound(scope)) {
                    handoff.handOver(RecordingService.snapshot(scope))
                } else {
                    mapOf("ok" to false, "error" to "account_scope_required")
                }
                reply(request.id, result, expectedEpoch, expectedOrigin)
            }
            "listRecordings" -> synchronized(UploadService) {
                val scope = boundScope
                val server = AllowedOrigin.url(expectedOrigin)
                val rows = if (scope != null && notificationBridge.isBound(scope)) {
                    uploads.visible(scope, server)
                } else {
                    listOf()
                }
                reply(request.id, if (scope != null && notificationBridge.isBound(scope)) {
                    mapOf("ok" to true, "rows" to rows)
                } else {
                    mapOf("ok" to false, "error" to "account_scope_required")
                }, expectedEpoch, expectedOrigin)
            }
            "claimRecording", "retryUpload", "deleteRecording" -> synchronized(UploadService) {
                val scope = boundScope
                val key = body.optString("key")
                val server = AllowedOrigin.url(expectedOrigin)
                if (scope == null || !notificationBridge.isBound(scope) ||
                    !UploadDecision.canSend(scope, server, scope, server, expectedEpoch == accountEpoch) ||
                    uploads.find(key, scope, server) == null) {
                    val result = if (request.action == "claimRecording") {
                        mapOf("ok" to true, "state" to "missing")
                    } else {
                        mapOf("ok" to false, "error" to "account_scope_required")
                    }
                    reply(request.id, result, expectedEpoch, expectedOrigin)
                    return
                }
                val handled = when (request.action) {
                    "claimRecording" -> uploads.claim(key, scope, server)
                    "retryUpload" -> {
                        val ok = uploads.retry(key, scope, server)
                        if (ok) UploadService.wake(server, scope)
                        mapOf("ok" to ok)
                    }
                    else -> {
                        val deleted = java.io.File(java.io.File(java.io.File(filesDir, "recordings"), scope),
                            "$key.raw").delete()
                        java.io.File(java.io.File(java.io.File(filesDir, "recordings"), scope),
                            "$key.upload").delete()
                        mapOf("ok" to uploads.delete(key, scope, server), "deleted" to deleted)
                    }
                }
                if (request.action == "claimRecording" && handled["state"] == "uploading" && handled["waiting"] == true) {
                    UploadService.wake(server, scope)
                }
                reply(request.id, handled, expectedEpoch, expectedOrigin)
            }
            else -> reply(request.id, mapOf("ok" to false, "error" to "unsupported"),
                expectedEpoch, expectedOrigin)
        }
    }

    private fun startRecording(start: Start) {
        val origin = allowedOrigin ?: return
        if (start.epoch != accountEpoch || start.page != pageGeneration || !bridgeAllowed() ||
            boundScope != start.scope || !notificationBridge.isBound(start.scope)) return
        RecordingService.start(this, AllowedOrigin.url(origin), start.scope, start.deadline, started = { result ->
            if (start.epoch == accountEpoch && start.page == pageGeneration) {
                if (result["ok"] == true) handoff.shownOnCurrentPage()
                reply(start.id, result, start.epoch, origin)
            }
        }, ended = { result ->
            if (start.epoch == accountEpoch) {
                handoff.ended(result)
                if (notificationBridge.isBound(start.scope)) dispatchEvent("recordingFinished", result)
            }
        })
    }

    private fun dispatchNotificationRoute(id: Int, body: JSONObject) {
        val origin = allowedOrigin ?: return
        val sender = pageReply ?: return
        val action = body.optString("action")
        val principal = body.optString("principal")
        val requestId = body.optString("requestId")
        val expired = body.optBoolean("expired")
        fun respond(value: Any?) {
            sender.postMessage(JSONObject().put("routeId", id).put("result", value ?: JSONObject.NULL).toString())
        }
        if (action != "next" && action != "confirm") {
            if (action == "clear" && !expired) resetRecordingState()
            if (action == "clear" && expired) {
                UploadService.release()
                uploads.revoke()
            }
            respond(notificationBridge.route(action, principal, requestId, origin, boundScope, expired))
            return
        }
        val generation = notificationBridge.currentGeneration()
        val epoch = accountEpoch
        Thread {
            val profile = queryProfile(origin)
            runOnUiThread {
                if (generation != notificationBridge.currentGeneration() || epoch != accountEpoch ||
                    origin != allowedOrigin || !bridgeAllowed()) {
                    respond(null)
                } else if (profile.scope == null || profile.scope != boundScope) {
                    if (profile.scope != null) {
                        notificationBridge.clearPrevious()
                        resetRecordingState()
                        respond(null)
                    } else if (profile.status == 403 || profile.status == 407) {
                        resetAccountState()
                        respond(null)
                    } else if (SyncDecision.isLoginExpired(profile.status, profile.failure)) {
                        UploadService.release()
                        uploads.revoke()
                        notificationBridge.revoke(boundScope)
                        respond("login_expired")
                    } else {
                        respond(null)
                    }
                } else {
                    respond(notificationBridge.route(action, principal, requestId, origin, profile.scope))
                }
            }
        }.start()
    }

    private fun syncAccount(requestId: String, epoch: Int, origin: AllowedOrigin.Origin) {
        val scope = boundScope
        val recording = RecordingService.busy()
        val uploadGeneration = synchronized(UploadService) { uploads.currentGeneration() }
        val generation = notificationBridge.currentGeneration()
        val page = pageGeneration
        Thread {
            val profile = queryProfile(origin)
            runOnUiThread {
                if (accountEpoch != epoch || allowedOrigin != origin || pageGeneration != page ||
                    generation != notificationBridge.currentGeneration() || !bridgeAllowed()) {
                    return@runOnUiThread
                }
                val derived = profile.scope
                val failure = profile.failure
                notificationBridge.sync(generation, derived, scope, profile.status, failure)
                if (derived != null && !notificationBridge.isBound(derived)) {
                    if (scope != derived) resetRecordingState()
                    reply(requestId, mapOf("ok" to false, "error" to "account_unverified"), accountEpoch, origin)
                    return@runOnUiThread
                }
                val decision = SyncDecision.classify(scope, recording, profile.status, failure, derived)
                when (decision) {
                    "keepActive" -> {
                        signInPrompt.signedIn()
                        if (derived != null) {
                            synchronized(UploadService) {
                                if (uploadGeneration != uploads.currentGeneration()) {
                                    reply(requestId, mapOf("ok" to false, "error" to "login_expired"), epoch, origin)
                                    return@runOnUiThread
                                }
                                boundScope = derived
                                bindUploads(derived, origin, epoch)
                            }
                            reply(requestId, mapOf("ok" to true, "scoped" to true, "preserved" to true),
                                epoch, origin)
                        } else {
                            reply(requestId, mapOf("ok" to false, "error" to "transient_network_error",
                                "preserved" to true), epoch, origin)
                        }
                    }
                    "keepActiveCertificateError" -> reply(requestId,
                        mapOf("ok" to false, "error" to "certificate_error", "preserved" to true), epoch, origin)
                    "keepRecordingLoginExpired" -> {
                        signInPrompt.expired(true, true)
                        UploadService.release()
                        uploads.revoke()
                        reply(requestId, mapOf("ok" to false, "error" to "login_expired", "preserved" to true),
                            epoch, origin)
                    }
                    "bindNew" -> {
                        resetRecordingState()
                        if (derived != null) {
                            boundScope = derived
                            bindUploads(derived, origin, accountEpoch)
                            reply(requestId, mapOf("ok" to true, "scoped" to true), accountEpoch, origin)
                        } else {
                            reply(requestId, mapOf("ok" to false, "error" to "account_unverified"),
                                accountEpoch, origin)
                        }
                    }
                    else -> {
                        resetRecordingState()
                        if (SyncDecision.isLoginExpired(profile.status, failure)
                            && signInPrompt.expired(false, true)) {
                            Toast.makeText(this, R.string.login_expired_notice, Toast.LENGTH_SHORT).show()
                        }
                        reply(requestId, mapOf("ok" to false, "error" to "account_unverified"),
                            accountEpoch, origin)
                    }
                }
            }
        }.start()
    }

    private data class Profile(val scope: String?, val status: Int?, val failure: String?)

    private fun queryProfile(origin: AllowedOrigin.Origin): Profile {
        val base = AllowedOrigin.url(origin)
        val endpoint = base + "/api/meetings/device-profile"
        var connection: HttpURLConnection? = null
        return try {
            val cookieHeader = CookieManager.getInstance().getCookie(endpoint)
            connection = URL(endpoint).openConnection() as HttpURLConnection
            connection.connectTimeout = 2000
            connection.readTimeout = 2500
            connection.useCaches = false
            connection.instanceFollowRedirects = false
            connection.requestMethod = "GET"
            connection.setRequestProperty("Accept", "application/json")
            connection.setRequestProperty("X-Requested-With", "XMLHttpRequest")
            connection.setRequestProperty("Origin", base)
            if (!cookieHeader.isNullOrEmpty()) connection.setRequestProperty("Cookie", cookieHeader)
            val status = connection.responseCode
            if (status != HttpURLConnection.HTTP_OK) return Profile(null, status, null)
            val location = connection.getHeaderField("Location")
            if (location != null && !AllowedOrigin.matchesUrl(origin, location)) {
                return Profile(null, status, "authRequired")
            }
            val stream = connection.inputStream ?: return Profile(null, status, null)
            val text = BufferedReader(InputStreamReader(stream, Charsets.UTF_8)).use { it.readText() }
            val principal = try { JSONObject(text).optString("principal", "") } catch (_: Exception) {
                return Profile(null, status, "authRequired")
            }
            Profile(AccountScope.derive(origin, principal) { NotificationBridge.sha256(it) }, status, null)
        } catch (error: SSLException) {
            Profile(null, null, "certificate")
        } catch (_: Exception) {
            Profile(null, null, "network")
        } finally {
            connection?.disconnect()
        }
    }

    private fun reply(id: String, payload: Map<String, Any?>, expectedEpoch: Int,
                      expectedOrigin: AllowedOrigin.Origin) {
        if (accountEpoch != expectedEpoch || allowedOrigin != expectedOrigin || !bridgeAllowed()) return
        val detail = JSONObject().put("id", id).put("payload", JSONObject(toJson(payload)))
        pageReply?.postMessage(detail.toString())
    }

    private fun dispatchEvent(event: String, payload: Map<String, Any?>) {
        if (!bridgeAllowed()) return
        val detail = JSONObject().put("event", event).put("payload", JSONObject(toJson(payload)))
        pageReply?.postMessage(detail.toString())
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>,
        grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        val granted = grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED
        val origin = allowedOrigin ?: return
        when (requestCode) {
            REQ_NOTIFICATIONS -> {
                val pending = pendingNotification ?: return
                pendingNotification = null
                val outcome = NotificationPermission.outcome(granted && notificationBridge.granted(), false)
                reply(pending.first, mapOf("ok" to (outcome != "failed"), "granted" to (outcome == "granted")),
                    pending.second, origin)
            }
            REQ_RECORDING -> {
                val pending = pendingRecording ?: return
                pendingRecording = null
                if (!granted) {
                    Toast.makeText(this, R.string.microphone_denied, Toast.LENGTH_SHORT).show()
                    reply(pending.id, mapOf("ok" to false, "error" to "permission_denied"),
                        pending.epoch, origin)
                    return
                }
                startRecording(pending)
            }
        }
    }
}
