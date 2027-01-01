import hashlib
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from test_upload_app_bridge import KOTLIN, UPLOADER


PRINCIPAL = hashlib.sha256(b"demo").hexdigest()
SESSION = "/auth/session"
PROFILE = "/api/meetings/device-profile"
RECEIPTS = "/api/meetings/session"
START, CHUNK, STOP = (f"/api/meetings/{name}" for name in ("start", "chunk", "stop"))
JSON_JAR = os.environ.get("ANDROID_JSON_JAR")


class Server(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_request(self):
        size = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(size)
        code, result = self.server.respond(self.path.split("?")[0], self.headers, body)
        data = json.dumps(result).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = handle_request


@unittest.skipUnless(JSON_JAR, "set ANDROID_JSON_JAR and put kotlinc and java on PATH")
class UploadTransportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "Context.kt").write_text("""package android.content
class Context(val filesDir: java.io.File) { val applicationContext get() = this }
""")
        (root / "CookieManager.kt").write_text("""package android.webkit
object CookieManager {
    fun getInstance() = this
    fun getCookie(url: String) = java.io.File("cookie").readText()
}
""")
        (root / "Main.kt").write_text("""package com.realminute.android
import java.io.File
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

object BuildConfig { const val DEBUG = true }
object NotificationBridge {
    fun sha256(s: String) = java.security.MessageDigest.getInstance("SHA-256")
        .digest(s.toByteArray()).joinToString("") { "%02x".format(it) }
}

fun main(args: Array<String>) {
    val origin = args[0]
    val scope = AccountScope.derive(AllowedOrigin.parse(origin, true)!!, args[1], NotificationBridge::sha256)!!
    val key = "a".repeat(32)
    val audio = File("recordings/$scope/$key.raw")
    audio.parentFile.mkdirs()
    audio.writeBytes(ByteArray(64))
    val queue = UploadQueue { error("unexpected delete") }
    check(queue.add(LocalUpload.Row(key, scope, origin, "2026-12-30", 64, 0, 1, null, "ready", null, false, false, true)))
    val events = LinkedBlockingQueue<String>()
    UploadService.bind(android.content.Context(File(".")), origin, scope, 1, queue) { _, event ->
        if (event["state"] != "uploading") events.add(event["state"] as String)
    }
    val state = events.poll(5, TimeUnit.SECONDS)
    UploadService.release()
    check(audio.length() == 64L)
    if (state == "login") check(queue.visible(scope, origin).isEmpty())
    println(state)
}
""")
        cls.jar = root / "upload.jar"
        subprocess.run(["kotlinc", *root.glob("*.kt"), KOTLIN / "BridgeContract.kt", UPLOADER,
                        "-cp", JSON_JAR, "-include-runtime", "-d", cls.jar], check=True)

    def upload(self, *, length=0, failure=None, at=CHUNK, receipts=0):
        self.posts = []
        self.sessions = 0
        self.trace = []
        proof = {"receipts": {str(i): {"sha": "a" * 64, "len": 32000} for i in range(receipts)}}

        def respond(path, headers, body):
            token = headers.get("X-CSRF-Token")
            self.trace.append((path, token))
            if path == PROFILE:
                return 200, {"principal": PRINCIPAL}
            if path == SESSION:
                self.sessions += 1
                if failure in ("switch", "logout"):
                    cookie.write_text("rm_session=other" if failure == "switch" else "")
                if failure == "user":
                    return 200, {"ok": True, "user": "other", "csrf": "1"}
                if failure in ("missing", "no-login"):
                    return 200, {"ok": True, "user": "demo"}
                if failure == "renew-login" and self.sessions == 2:
                    return 401, {}
                return 200, {"ok": True, "user": "demo", "csrf": str(self.sessions)}
            if path == RECEIPTS:
                return 200, proof
            self.posts.append((path, token, body))
            if path == at and failure == "login":
                return 401, {}
            if path == at and failure == "forbidden":
                return 403, {"block": "permission"}
            stale = failure == "stale" or failure in ("renew", "renew-login") and self.sessions == 1
            if not length and failure != "no-login" and (token != str(self.sessions) or path == at and stale):
                return 403, {"block": "csrf-stale"}
            if path == START:
                result = {"padding": "", "session_id": "demo"}
                result["padding"] = "x" * (length - len(json.dumps(result)))
                return 200, result
            if path == STOP and receipts:
                return 200, {"ok": True, "device_receipts": proof}
            return 200, {"ok": True}

        with tempfile.TemporaryDirectory() as root, HTTPServer(("127.0.0.1", 0), Server) as server:
            cookie = Path(root) / "cookie"
            cookie.write_text("" if failure == "no-login" else "rm_session=demo")
            server.respond = respond
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            try:
                result = subprocess.run(["java", "-cp", f"{self.jar}{os.pathsep}{JSON_JAR}",
                                         "com.realminute.android.MainKt", f"http://127.0.0.1:{server.server_port}",
                                         PRINCIPAL], cwd=root, stdout=subprocess.PIPE, text=True, check=True, timeout=10)
            finally:
                server.shutdown()
                thread.join()
        return result.stdout.strip()

    def test_team_server_requires_csrf_on_every_post(self):
        state = self.upload()
        self.assertEqual(state, "completed", f"403 csrf-stale without session token: {self.trace}")
        self.assertEqual([p[0:2] for p in self.posts], [(START, "1"), (CHUNK, "1"), (STOP, "1")])
        self.assertTrue(all(t is None for p, t in self.trace if p in (PROFILE, SESSION, RECEIPTS)))
        self.assertEqual(self.sessions, 1)

    def test_server_without_login_needs_no_token(self):
        self.assertEqual(self.upload(failure="no-login"), "completed")
        self.assertTrue(all(t is None for _, t in self.trace))

    def test_large_start_response_reaches_stop(self):
        for size in (10959, 12289, 256 * 1024):
            with self.subTest(size=size):
                self.assertEqual(self.upload(length=size), "completed", self.trace)
                self.assertEqual(self.posts[-1][0], STOP)
        self.assertEqual(self.upload(length=256 * 1024 + 1), "blocked")
        self.assertEqual(len(self.posts), 1)

    def test_four_hours_of_device_receipts_do_not_block_resume(self):
        self.assertEqual(self.upload(receipts=4 * 3600), "completed", self.trace)
        self.assertEqual(self.posts[-1][0], STOP)

    def test_one_renewal_replays_only_the_rejected_body(self):
        for path in (START, CHUNK, STOP):
            with self.subTest(path=path):
                self.assertEqual(self.upload(failure="renew", at=path), "completed")
                self.assertEqual(self.sessions, 2)
                self.assertEqual(len(self.posts), 4)
                first, second = [p for p in self.posts if p[0] == path]
                self.assertEqual((first[1], second[1]), ("1", "2"))
                self.assertEqual(first[2], second[2])

    def test_no_post_after_session_change_or_auth_failure(self):
        for failure, state, count in (("switch", "login", 0), ("logout", "login", 0),
                                      ("user", "login", 0), ("missing", "blocked", 0), ("login", "login", 2),
                                      ("forbidden", "blocked", 2), ("renew-login", "login", 2),
                                      ("stale", "blocked", 3)):
            with self.subTest(failure=failure):
                self.assertEqual(self.upload(failure=failure), state)
                self.assertEqual(len(self.posts), count)
                self.assertEqual(self.sessions, 2 if failure in ("renew-login", "stale") else 1)
