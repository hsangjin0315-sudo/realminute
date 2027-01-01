package com.realminute.android

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import org.json.JSONArray
import org.json.JSONObject
import java.security.MessageDigest
import java.util.UUID

class NotificationBridge(private val context: Context, private val onTap: (String) -> Unit) {
    companion object {
        const val CHANNEL_ID = "realminute.local"
        const val EXTRA_ID = "realminute.notification.id"
        const val EXTRA_TAG = "realminute.notification.tag"
        private const val PREFS = "realminute.notifications"

        fun sha256(text: String): String {
            val bytes = MessageDigest.getInstance("SHA-256").digest(text.toByteArray(Charsets.UTF_8))
            return bytes.joinToString("") { "%02x".format(it) }
        }
    }

    private val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    private val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    private val routes = NotificationRoutes { ids -> cancel(ids) }

    init {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(CHANNEL_ID,
                context.getString(R.string.notification_channel), NotificationManager.IMPORTANCE_DEFAULT)
            manager.createNotificationChannel(channel)
        }
        restore()
    }

    private fun restore() {
        val raw = prefs.getString("state", null) ?: return
        val saved = try { JSONObject(raw) } catch (_: Exception) { return }
        val scope = saved.optString("bound", "")
        val entries = mutableListOf<NotificationRoutes.Entry>()
        val array = saved.optJSONArray("entries") ?: return
        for (i in 0 until array.length()) {
            val row = array.optJSONObject(i) ?: continue
            val id = row.optString("id")
            val sid = row.optString("sessionId", "")
            val tapped = row.optBoolean("tapped", false)
            if (!id.startsWith("realminute.") || id.length <= "realminute.".length) continue
            if (sid.isNotEmpty() && !BridgeRequest.isValidDestination(sid)) continue
            if (tapped && sid.isEmpty()) continue
            entries.add(NotificationRoutes.Entry(id, sid.ifEmpty { null }, tapped, scope))
        }
        routes.restore(entries)
        if (!AccountScope.isPrincipal(scope)) {
            routes.clear()
            save()
        }
    }

    private fun save(): Boolean {
        val state = JSONObject()
        val entries = routes.entriesSnapshot()
        state.put("bound", entries.firstOrNull()?.scope)
        val array = JSONArray()
        for (entry in entries) {
            val row = JSONObject()
            row.put("id", entry.id)
            row.put("sessionId", entry.sessionId ?: "")
            row.put("tapped", entry.tapped)
            array.put(row)
        }
        state.put("entries", array)
        return prefs.edit().putString("state", state.toString()).commit()
    }

    private fun cancel(ids: List<String>) {
        val raw = prefs.getString("tags", "{}") ?: "{}"
        val tags = try { JSONObject(raw) } catch (_: Exception) { JSONObject() }
        for (id in ids) {
            val tag = tags.optString(id, "")
            if (tag.isEmpty()) {
                manager.cancel(id.hashCode())
            } else {
                manager.cancel(tag, id.hashCode())
            }
            tags.remove(id)
        }
        prefs.edit().putString("tags", tags.toString()).apply()
    }

    fun granted(): Boolean = manager.areNotificationsEnabled() &&
        manager.getNotificationChannel(CHANNEL_ID)?.importance != NotificationManager.IMPORTANCE_NONE

    fun clearPrevious() {
        routes.clear()
        save()
    }

    fun isBound(scope: String): Boolean = routes.isBound(scope)

    fun currentGeneration(): Int = routes.currentGeneration()

    fun revoke(recoveringScope: String? = null) {
        routes.revoke(recoveringScope)
        prefs.edit().remove("tags").apply()
        save()
    }

    fun pageReplaced() {
        routes.pageReplaced()
    }

    fun sync(generation: Int, verified: String?, recordingScope: String?, status: Int?, failure: String?) {
        routes.sync(generation, verified, recordingScope, status, failure)
        save()
    }

    fun show(title: String, body: String, tag: String, sessionId: String?,
             expectedScope: String?, principal: String?, origin: AllowedOrigin.Origin?,
             completion: (Boolean) -> Unit) {
        if (expectedScope == null || !routes.isBound(expectedScope) || principal == null || origin == null ||
            AccountScope.derive(origin, principal) { sha256(it) } != expectedScope) {
            completion(false)
            return
        }
        val id = routes.register(sessionId, UUID.randomUUID().toString()) ?: run {
            completion(false)
            return
        }
        if (!granted()) {
            routes.complete(id, false)
            save()
            completion(false)
            return
        }
        val tags = try { JSONObject(prefs.getString("tags", "{}") ?: "{}") } catch (_: Exception) { JSONObject() }
        tags.put(id, tag)
        prefs.edit().putString("tags", tags.toString()).apply()
        if (!save()) {
            routes.complete(id, false)
            save()
            completion(false)
            return
        }
        val intent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_ID, id)
            putExtra(EXTRA_TAG, tag)
        }
        val pending = PendingIntent.getActivity(context, id.hashCode(), intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val notification = Notification.Builder(context, CHANNEL_ID)
            .setContentTitle(title)
            .setContentText(body)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setAutoCancel(true)
            .setContentIntent(pending)
            .build()
        try {
            manager.notify(tag, id.hashCode(), notification)
            completion(true)
        } catch (_: Exception) {
            routes.complete(id, false)
            save()
            completion(false)
        }
    }

    fun receive(intent: Intent) {
        val id = intent.getStringExtra(EXTRA_ID) ?: return
        val tag = intent.getStringExtra(EXTRA_TAG) ?: return
        intent.removeExtra(EXTRA_ID)
        intent.removeExtra(EXTRA_TAG)
        val tags = try { JSONObject(prefs.getString("tags", "{}") ?: "{}") } catch (_: Exception) { return }
        if (tags.optString(id) != tag || !routes.contains(id)) return
        routes.tap(id, "default")
        save()
        onTap(tag)
    }

    fun route(action: String, principal: String?, requestId: String?, origin: AllowedOrigin.Origin?,
              verifiedScope: String?, expired: Boolean = false): Any? {
        if (action == "clear") {
            revoke(if (expired) verifiedScope else null)
            return true
        }
        if (action == "clearPrevious") {
            clearPrevious()
            return true
        }
        if (action == "pending") {
            return routes.hasPendingTap()
        }
        val bound = verifiedScope
        if (bound == null || !routes.isBound(bound) || principal == null || origin == null) {
            return null
        }
        if (AccountScope.derive(origin, principal) { sha256(it) } != bound) {
            return null
        }
        val entry = routes.next(bound) ?: return null
        val sid = entry.sessionId ?: return null
        if (action == "consume") {
            val consumed = requestId == entry.id && routes.consume(entry.id, bound)
            save()
            return consumed
        }
        if (action == "next") {
            return JSONObject().put("requestId", entry.id).put("sessionId", sid)
        }
        if (action == "confirm" && requestId == entry.id) {
            return true
        }
        return false
    }
}
