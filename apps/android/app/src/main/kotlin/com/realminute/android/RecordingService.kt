package com.realminute.android

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.SystemClock
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID

private typealias RecordingReply = (Map<String, Any>) -> Unit

class RecordingService : Service() {
    private class Session(val origin: String, val scope: String, val deadline: Long,
                          val started: RecordingReply, var ended: RecordingReply) {
        val key = UUID.randomUUID().toString().replace("-", "")
        var startedAt = 0L
        @Volatile var stopRequested = false
        var discard = false
    }

    companion object {
        private const val CHANNEL_ID = "realminute.recording"
        private const val EXTRA_KEY = "realminute.recording.key"
        private var session: Session? = null

        fun busy(): Boolean = session != null

        fun start(context: Context, origin: String, scope: String, deadline: Long,
                  started: RecordingReply, ended: RecordingReply) {
            if (session != null) {
                started(mapOf("ok" to false, "error" to "already_recording"))
                return
            }
            val current = Session(origin, scope, deadline, started, ended)
            session = current
            try {
                context.startForegroundService(Intent(context, RecordingService::class.java).putExtra(EXTRA_KEY, current.key))
            } catch (_: Exception) {
                session = null
                started(mapOf("ok" to false, "error" to "audio_unavailable"))
            }
        }

        fun stop(scope: String, discard: Boolean, reply: RecordingReply? = null) {
            val current = session
            if (current == null || scope != current.scope || current.stopRequested) {
                reply?.invoke(mapOf("ok" to false, "error" to "not_recording"))
                return
            }
            if (reply != null) current.ended = reply
            current.discard = discard
            current.stopRequested = true
        }

        fun snapshot(scope: String): Map<String, Any>? {
            val current = session ?: return null
            if (current.scope != scope || current.startedAt == 0L || current.stopRequested) return null
            return mapOf("state" to "recording", "interrupted" to false, "startedAt" to current.startedAt,
                "micSilent" to false, "recordingKey" to current.key)
        }
    }

    private var running: Session? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val current = session
        if (current == null || current.key != intent?.getStringExtra(EXTRA_KEY) || running != null) {
            if (running == null) stopSelf(startId)
            return START_NOT_STICKY
        }
        if (current.stopRequested || SystemClock.elapsedRealtime() >= current.deadline ||
            !AccountScope.isPrincipal(current.scope) ||
            checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            failStart(current, "permission_denied")
            return START_NOT_STICKY
        }
        try {
            val channel = NotificationChannel(CHANNEL_ID,
                getString(R.string.recording_channel), NotificationManager.IMPORTANCE_LOW)
            getSystemService(NotificationManager::class.java)?.createNotificationChannel(channel)
            startForeground(1, foregroundNotification())
            begin(current)
        } catch (_: Exception) {
            failStart(current, "audio_unavailable")
        }
        return START_NOT_STICKY
    }

    private fun failStart(current: Session, error: String) {
        session = null
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
        current.started(mapOf("ok" to false, "error" to error))
    }

    private fun foregroundNotification(): Notification {
        val pending = PendingIntent.getActivity(this, 0,
            Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP),
            PendingIntent.FLAG_IMMUTABLE)
        return Notification.Builder(this, CHANNEL_ID)
            .setContentTitle(getString(R.string.app_name))
            .setContentText(getString(R.string.recording_active))
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentIntent(pending)
            .setOngoing(true)
            .build()
    }

    private fun begin(current: Session) {
        val rate = 16000
        val channel = AudioFormat.CHANNEL_IN_MONO
        val encoding = AudioFormat.ENCODING_PCM_16BIT
        val min = AudioRecord.getMinBufferSize(rate, channel, encoding)
        check(min > 0)
        val record = AudioRecord(MediaRecorder.AudioSource.MIC, rate, channel, encoding, min * 2)
        val folder = File(File(filesDir, "recordings"), current.scope)
        val file = File(folder, "${current.key}.raw")
        val sidecar = File(folder, "${current.key}.upload")
        val stream = try {
            check(folder.mkdirs() || folder.isDirectory)
            check(file.createNewFile())
            FileOutputStream(file)
        } catch (_: Exception) {
            record.release()
            failStart(current, "storage_unavailable")
            return
        }
        writeSidecar(sidecar, current, 0, false)
        try {
            record.startRecording()
            check(record.recordingState == AudioRecord.RECORDSTATE_RECORDING)
            Thread { capture(current, record, stream, file, sidecar, min) }.start()
        } catch (error: Exception) {
            record.release()
            stream.close()
            throw error
        }
        running = current
        current.startedAt = System.currentTimeMillis()
        current.started(mapOf("ok" to true, "backgroundSupported" to true, "recordingKey" to current.key))
    }

    private fun capture(current: Session, record: AudioRecord, stream: FileOutputStream,
                        file: File, sidecar: File, size: Int) {
        var failed = false
        try {
            stream.use {
                val bytes = ByteArray(size)
                while (!current.stopRequested) {
                    val read = record.read(bytes, 0, bytes.size)
                    if (read <= 0) {
                        failed = true
                        break
                    }
                    it.write(bytes, 0, read)
                }
                it.fd.sync()
            }
        } catch (_: Exception) {
            failed = true
        } finally {
            record.release()
        }
        Handler(Looper.getMainLooper()).post {
            val hasAudio = file.length() > 0
            val deleted = current.discard && file.delete()
            val result = RecordingResult.outcome(current.discard, deleted, hasAudio, failed)
            val payload = mutableMapOf<String, Any>("recordingKey" to current.key, "saved" to (result == "saved"),
                "ok" to (result == "saved" || result == "discarded"), "partial" to (result == "partial"))
            if (payload["ok"] != true) payload["error"] = result
            running = null
            if (session === current) session = null
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            if (deleted) {
                sidecar.delete()
            } else if (result == "saved" || result == "partial") {
                writeSidecar(sidecar, current, file.length(), true, failed)
                UploadService.wake(current.origin, current.scope)
            }
            current.ended(payload)
        }
    }

    private fun writeSidecar(file: File, current: Session, bytes: Long, finalized: Boolean, partial: Boolean = false) {
        val stamp = if (current.startedAt > 0L) current.startedAt else System.currentTimeMillis()
        val date = SimpleDateFormat("yyyy-MM-dd", Locale.US).format(Date(stamp))
        val json = JSONObject()
            .put("key", current.key)
            .put("scope", current.scope)
            .put("origin", current.origin)
            .put("date", date)
            .put("startedAt", stamp)
            .put("bytes", bytes)
            .put("finalized", finalized)
            .put("partial", partial)
        file.writeText(json.toString())
    }

    override fun onDestroy() {
        running?.stopRequested = true
        super.onDestroy()
    }
}
