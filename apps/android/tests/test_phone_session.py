#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import itertools
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import test_upload_transport as transport

PRINCIPAL = hashlib.sha256(b"demo").hexdigest()
OTHER = "b" * 64
PROFILE, SESSION = "/api/meetings/device-profile", "/auth/session"
START, RECEIPTS, CHUNK, STOP = (f"/api/meetings/{name}" for name in ("start", "session", "chunk", "stop"))
JSON_JAR = os.environ.get("ANDROID_JSON_JAR")

COOKIES = {"local": "rm_session=demo", "phone": "rm_phone=demo", "none": ""}
SESSIONS = {
    "csrf": (200, {"ok": True, "user": "demo", "csrf": "1"}),
    "user": (200, {"ok": True, "user": "demo"}),
    "404": (404, {"ok": False}),
    "401": (401, {"ok": False}),
}
PROFILES = {
    "owner": (200, {"principal": PRINCIPAL}),
    "other": (200, {"principal": OTHER}),
    "404": (404, {"ok": False}),
}

DECISIONS = {
    ("local", "csrf", False): ("completed", 3, True, "R7"),
    ("local", "csrf", True): ("completed", 4, True, "R7"),
    ("local", "user", False): ("blocked", 0, False, "R5"),
    ("local", "user", True): ("blocked", 0, False, "R5"),
    ("local", "404", False): ("retrying", 0, False, "R3"),
    ("local", "404", True): ("retrying", 0, False, "R3"),
    ("local", "401", False): ("login", 0, False, "R3"),
    ("local", "401", True): ("login", 0, False, "R3"),
    ("none", "csrf", False): ("completed", 3, True, "R7"),
    ("none", "csrf", True): ("completed", 4, True, "R7"),
    ("none", "user", False): ("completed", 3, False, "R8"),
    ("none", "user", True): ("blocked", 1, False, "R6"),
    ("none", "404", False): ("retrying", 0, False, "R3"),
    ("none", "404", True): ("retrying", 0, False, "R3"),
    ("none", "401", False): ("login", 0, False, "R3"),
    ("none", "401", True): ("login", 0, False, "R3"),
    ("phone", "csrf", False): ("completed", 3, True, "R7"),
    ("phone", "csrf", True): ("completed", 4, True, "R7"),
    ("phone", "user", False): ("blocked", 0, False, "R5"),
    ("phone", "user", True): ("blocked", 0, False, "R5"),
    ("phone", "404", False): ("completed", 3, False, "R4"),
    ("phone", "404", True): ("completed", 4, False, "R4"),
    ("phone", "401", False): ("login", 0, False, "R3"),
    ("phone", "401", True): ("login", 0, False, "R3"),
}
PROFILE_DECISIONS = {"other": ("blocked", 0, False, "R1"), "404": ("retrying", 0, False, "R2")}
COMBOS = tuple(itertools.product(COOKIES, SESSIONS, PROFILES, (False, True)))
TABLE = {
    (cookie, session, profile, renewed):
    (DECISIONS[(cookie, session, renewed)] if profile == "owner" else PROFILE_DECISIONS[profile])
    for cookie, session, profile, renewed in COMBOS
}


class Server(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_request(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        code, result = self.server.respond(self.command, self.path.split("?")[0], self.headers, body)
        data = json.dumps(result).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = handle_request


@unittest.skipUnless(JSON_JAR, "set ANDROID_JSON_JAR and put kotlinc and java on PATH")
class PhoneSessionDecisionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        transport.UploadTransportTest.setUpClass()
        cls.jar = transport.UploadTransportTest.jar

    def upload(self, cookie, session, profile, renewed):
        self.posts = []
        self.trace = []
        self.sessions = 0
        stale_used = False
        session_code, session_body = SESSIONS[session]
        profile_code, profile_body = PROFILES[profile]

        def respond(method, path, headers, body):
            token = headers.get("X-CSRF-Token")
            self.trace.append((path, token))
            if path == PROFILE:
                return profile_code, dict(profile_body)
            if path == SESSION:
                self.sessions += 1
                reply = dict(session_body)
                if reply.get("csrf"):
                    reply["csrf"] = str(self.sessions)
                return session_code, reply
            if method == "POST":
                self.posts.append((path, token, body))
                nonlocal stale_used
                if renewed and not stale_used and path == START:
                    stale_used = True
                    return 403, {"block": "csrf-stale"}
                expected = str(self.sessions) if session == "csrf" else None
                if expected is None and token is not None:
                    return 403, {"block": "permission"}
                if expected is not None and token != expected:
                    return 403, {"block": "csrf-stale"}
            if path == START:
                return 200, {"session_id": "demo"}
            if path == RECEIPTS:
                return 200, {"receipts": {}}
            if path == STOP:
                return 200, {"ok": True}
            return 200, {"ok": True}

        with tempfile.TemporaryDirectory() as root, HTTPServer(("127.0.0.1", 0), Server) as server:
            cookie_file = Path(root) / "cookie"
            cookie_file.write_text(COOKIES[cookie])
            server.respond = respond
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            try:
                result = subprocess.run(
                    ["java", "-cp", f"{self.jar}{os.pathsep}{JSON_JAR}",
                     "com.realminute.android.MainKt", f"http://127.0.0.1:{server.server_port}", PRINCIPAL],
                    cwd=root, stdout=subprocess.PIPE, text=True, check=True, timeout=10)
            finally:
                server.shutdown()
                thread.join()
        return result.stdout.strip()

    def test_decision_table_covers_every_combination_without_blanks(self):
        self.assertEqual(len(COMBOS), 72)
        self.assertEqual(len(TABLE), len(COMBOS))
        self.assertTrue(all(all(cell is not None for cell in row) for row in TABLE.values()))
        for cookie, session, profile, renewed in COMBOS:
            state, posts, token, rule = TABLE[(cookie, session, profile, renewed)]
            with self.subTest(cookie=cookie, session=session, profile=profile, renewed=renewed):
                self.assertTrue(rule.startswith("R"))
                self.assertFalse(profile != "owner" and state == "completed", rule)
                self.assertFalse(session == "404" and cookie != "phone" and state == "completed", rule)
                self.assertFalse(session == "401" and state == "completed", rule)
                self.assertFalse(token and session != "csrf", rule)
                self.assertFalse(state == "completed" and profile == "owner" and session == "404"
                                 and cookie == "phone" and token, rule)

    def test_kotlin_upload_matches_the_full_session_decision_table(self):
        for combo in COMBOS:
            cookie, session, profile, renewed = combo
            state, posts, token, rule = TABLE[combo]
            with self.subTest(cookie=cookie, session=session, profile=profile, renewed=renewed, rule=rule):
                observed = self.upload(cookie, session, profile, renewed)
                self.assertEqual(observed, state, self.trace)
                self.assertEqual(len(self.posts), posts, self.trace)
                self.assertEqual(any(t is not None for _, t, _ in self.posts), token, self.trace)


if __name__ == "__main__":
    unittest.main()
