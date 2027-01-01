from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import socket
import sqlite3
import threading
import unittest
from unittest import mock

import test_access_projects
import test_teamserver_local
from realminute import accounts, live, meeting_info, teamserver, web
from realminute.job import save_user_edit_version
from test_live import client_frame, read_server_frame
from test_recording import VALID_MINUTES_A

PASSWORD = "SyntheticStrongPassword1!"
ADMIN_EMAIL = "admin@example.com"


class SignInAttackTest(unittest.TestCase):
    setUp_base = test_teamserver_local.TeamServerLocalTest.setUp
    _start_server = test_teamserver_local.TeamServerLocalTest._start_server
    _req = test_teamserver_local.TeamServerLocalTest._req
    _json_post = test_teamserver_local.TeamServerLocalTest._json_post
    _login = test_teamserver_local.TeamServerLocalTest._login

    def setUp(self):
        self.setUp_base()
        patch = mock.patch.object(live, "HUB", live.Hub())
        patch.start()
        self.addCleanup(patch.stop)

    def _signed_in_server(self):
        server = self._start_server()
        server.account_store.bootstrap_admin(ADMIN_EMAIL, "Admin", PASSWORD)
        cookie, csrf, user, _ = self._login(server.server_port, ADMIN_EMAIL, PASSWORD)
        return server, cookie, csrf, user

    def _meeting(self, owner: str) -> str:
        session = web._MEET_BACKEND.session_manager.create_session(
            title="Demo shared save", agenda="Review synthetic output", meeting_purpose="cooperation")
        session.stop(duration_seconds=60.0)
        session.minutes_current_version = save_user_edit_version(session.session_dir, VALID_MINUTES_A, {
            "version": 0, "meeting_purpose": "cooperation", "meeting_purpose_mode": "manual"})["version"]
        session.owner = owner
        session._save_metadata()
        return session.session_id

    def _live(self, port: int, cookie: str):
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall((
            f"GET /api/meetings/ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: http://127.0.0.1:{port}\r\n"
            f"Cookie: {cookie}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\nSec-WebSocket-Version: 13\r\n\r\n").encode("ascii"))
        reader = sock.makefile("rb")
        self.addCleanup(reader.close)
        self.assertIn(b"101", reader.readline())
        while reader.readline() not in (b"\r\n", b""):
            pass
        self.assertEqual(self._next(reader)["t"], "hello")
        return sock, reader

    def _next(self, reader, *, pings: int = 0):
        seen = 0
        while True:
            try:
                opcode, payload = read_server_frame(reader)
            except (ValueError, ConnectionError):
                return None
            if opcode == 0x8:
                return None
            if opcode == 0x1:
                return json.loads(payload)
            seen += 1
            if pings and seen >= pings:
                return "ping"

    def _join(self, sock, reader, sid: str):
        sock.sendall(client_frame(0x1, json.dumps({"t": "edit.join", "sid": sid, "join": "join-1"}).encode()))
        while True:
            message = self._next(reader)
            if message is None or message["t"] in ("edit.state", "error"):
                return message

    def test_s2_a_command_after_a_cli_password_reset_closes_the_socket(self):
        server, cookie, _, user = self._signed_in_server()
        sid = self._meeting(user["id"])
        sock, reader = self._live(server.server_port, cookie)
        other_process = accounts.AccountStore(server.account_store.auth_dir)
        self.addCleanup(other_process.close)
        other_process.reset_password_cli(ADMIN_EMAIL, "ReplacedSyntheticPassword2!")
        self.assertIsNone(self._join(sock, reader, sid))

    def test_s2_an_idle_socket_closes_when_its_session_expires(self):
        patch = mock.patch.object(live, "PING_SEC", 0.05)
        patch.start()
        self.addCleanup(patch.stop)
        server, cookie, _, user = self._signed_in_server()
        sid = self._meeting(user["id"])
        sock, reader = self._live(server.server_port, cookie)
        self.assertEqual(self._join(sock, reader, sid)["t"], "edit.state")
        kept = 0
        while kept < 3:
            message = self._next(reader, pings=1)
            self.assertIsNotNone(message, "a live session was closed")
            kept += message == "ping"
        with contextlib.closing(sqlite3.connect(server.account_store.db_path, timeout=5)) as db, db:
            db.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
        message = self._next(reader, pings=40)
        while isinstance(message, dict):
            message = self._next(reader, pings=40)
        self.assertIsNone(message)

    def test_s5_only_issued_device_entries_are_echoed(self):
        server, session, csrf, _ = self._signed_in_server()
        port = server.server_port
        kept = "A" * 22 + "." + "0" * 64
        attack = f'rm_device="bad\\073 Path=/~x; Domain=evil.example~{kept}"'
        line_break = f'rm_device="bad\\015\\012Set-Cookie: rm_session=evil~{kept}"'

        def echoed(path, payload, cookie, *, entries=2, **extra):
            status, raw, headers = self._json_post(port, path, payload, cookie=cookie, **extra)
            self.assertEqual(status, 200, raw)
            device = [v for v in headers.get_all("Set-Cookie") if v.startswith("rm_device=")]
            self.assertEqual(len(device), 1, headers.items())
            for bad in ("evil", "Domain=", "\r", "\n", "bad"):
                self.assertNotIn(bad, device[0])
            sent = device[0].split(";", 1)[0].removeprefix("rm_device=").split("~")
            self.assertEqual(len(sent), entries, device[0])
            self.assertEqual(kept in sent, entries == 2, device[0])

        echoed("/auth/login", {"email": ADMIN_EMAIL, "password": PASSWORD}, attack)
        # Newer Pythons drop the whole header for a line break, older ones decode it.
        status, _, headers = self._json_post(
            port, "/auth/login", {"email": ADMIN_EMAIL, "password": PASSWORD}, cookie=line_break)
        self.assertEqual(status, 200)
        self.assertNotIn("evil", str(headers))
        echoed("/auth/password", {"current_password": PASSWORD, "new_password": "ReplacedSyntheticPassword2!"},
               f"{session}; {attack}", csrf=csrf)
        store = server.account_store
        uid = store.list_users()[0]["id"]
        _, token = store.create_reset_token(uid, uid)
        echoed("/auth/reset", {"token": token, "password": "ThirdSyntheticPassword3!"}, attack)

        status, _, headers = self._json_post(
            port, "/auth/login", {"email": ADMIN_EMAIL, "password": "ThirdSyntheticPassword3!"},
            cookie=f"rm_device={kept}", headers=[("Cookie", f"rm_device={'B' * 22}.{'1' * 64}")])
        self.assertEqual(status, 200)
        device = next(v for v in headers.get_all("Set-Cookie") if v.startswith("rm_device="))
        self.assertNotIn("~", device)

        for value in ("a\r\nb", "a; Path=/", "a b", "a\x7f"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                teamserver._set_cookie_header(value, secure=False, max_age=1)

    def test_s6_oversized_emails_do_not_grow_the_limiter(self):
        server, _, _, _ = self._signed_in_server()
        port = server.server_port
        limiter = server.RequestHandlerClass.pair_limiter

        def attempt(email):
            return self._json_post(port, "/auth/login", {"email": email, "password": "wrong"})[0]

        with mock.patch.object(server.account_store, "authenticate", side_effect=AssertionError("looked up")):
            for n in range(20):
                self.assertEqual(attempt(f"{n}{'a' * 60_000}@example.com"), 401)
            same = "b" * 60_000 + "@example.com"
            self.assertEqual([attempt(same) for _ in range(6)], [401] * 5 + [429])
        self.assertEqual(len(limiter._entries), 21)
        self.assertLessEqual(max(map(len, limiter._entries)), 128)
        self._login(port, ADMIN_EMAIL, PASSWORD)

    def test_s6_a_long_key_still_limits_and_resets(self):
        limiter = accounts.RateLimiter(max_failures=2, backoffs=(30,))
        key = "login:" + "x" * 60_000 + "\ud800"
        limiter.record_failure_retry_after_sec(key, now=0)
        limiter.record_failure_retry_after_sec(key, now=0)
        self.assertEqual(limiter.retry_after_sec(key, now=0), 30)
        self.assertEqual(limiter.retry_after_sec(key + "y", now=0), 0)
        self.assertLessEqual(max(map(len, limiter._entries)), 128)
        limiter.reset(key)
        self.assertEqual(limiter.retry_after_sec(key, now=0), 0)

    def test_b11_the_setup_token_goes_to_a_private_file_and_not_to_the_log(self):
        env = {
            "REALMINUTE_AUTH_MODE": "local",
            "REALMINUTE_DATA_DIR": str(self.rec_dir),
            "MINUTES_RECORDINGS_DIR": str(self.rec_dir),
            "REALMINUTE_WEB_DIR": str(self.dist),
            "REALMINUTE_ALLOW_WEB_SETUP": "1",
        }
        out = io.StringIO()
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        with mock.patch.dict(os.environ, env), mock.patch.object(teamserver._Server, "serve_forever"), \
                mock.patch.object(signal, "signal"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(teamserver.main(["--port", "0"]), 0)
        link = self.rec_dir / "_auth" / "setup-link.txt"
        token = link.read_text(encoding="utf-8").strip().removeprefix("/setup#token=")
        self.assertGreater(len(token), 30)
        self.assertNotIn(token, out.getvalue())
        self.assertIn(str(link), out.getvalue())
        if os.name != "nt":
            self.assertEqual(link.stat().st_mode & 0o777, 0o600)

        server = self._start_server(allow_web_setup=True)
        status, raw, _ = self._json_post(server.server_port, "/auth/setup", {
            "token": token, "email": ADMIN_EMAIL, "name": "Admin", "password": PASSWORD})
        self.assertEqual(status, 201, raw)
        self.assertFalse(link.exists())

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_b2_teamserver_main_keeps_new_files_private(self):
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        with mock.patch.dict(os.environ, {"REALMINUTE_PROXY_SECRET": ""}), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(teamserver.main(["--port", "0"]), 2)
        self.assertEqual(os.umask(0o022), 0o077)


class UndoProjectRaceTest(unittest.TestCase):
    Base = test_access_projects.ProjectAccessTest
    setUp_access = Base.setUp
    setUp_base = Base.setUp_base
    request, prepare, grant, root = Base.request, Base.prepare, Base.grant, Base.root
    post, project, projects = Base.post, Base.project, Base.projects

    def setUp(self):
        self.setUp_access()
        minutes = self.session.session_dir / "minutes"
        (minutes / "v1" / "minutes.md").write_text(VALID_MINUTES_A, encoding="utf-8")
        (minutes / "index.json").write_text(json.dumps({"current_version": 1, "versions": [{
            "version": 1, "meeting_purpose": "cooperation", "meeting_purpose_mode": "manual"}]}), encoding="utf-8")
        self.change = meeting_info.record_changes(self.session, [("project", "", "alpha")], by="ai", version=1)[0]
        self.session.project, self.session.project_source, self.session.project_id = "alpha", "etc", ""
        self.session.owner = test_access_projects.MINHO
        self.session.prepared_by = {"id": test_access_projects.SEOJIN, "name": "Seojin"}
        self.session._save_metadata()

    def undo(self, user):
        return self.post(user, "/api/meetings/info/undo", {"change_id": self.change["id"], "direction": "undo"})

    def manager_moves_into_project(self):
        with self.session._lock:
            self.session.project_source, self.session.project_id = "fixed", "alpha"
            self.session._save_metadata()

    def after_check(self, call: int, then):
        check = web.MeetingsHandlerMixin._meet_deny_project_change
        calls = []

        def checked(handler, backend, session, info):
            refused = check(handler, backend, session, info)
            calls.append(refused)
            if len(calls) == call:
                then()
            return refused

        patch = mock.patch.object(web.MeetingsHandlerMixin, "_meet_deny_project_change", checked)
        patch.start()
        self.addCleanup(patch.stop)
        return calls

    def test_s4_a_move_after_the_first_check_refuses_the_editor(self):
        self.after_check(1, self.manager_moves_into_project)
        status, reply = self.undo("minho")
        self.assertEqual(status, 403, reply)
        self.assertEqual(reply["error"], "이 회의의 프로젝트를 바꿀 권한이 없습니다.")
        self.assertEqual((self.session.project_source, self.session.project_id), ("fixed", "alpha"))
        self.assertEqual(self.session.project_history, [])
        status, reply = self.undo("seojin")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.session.project_id, "")

    def test_s4_a_move_cannot_land_between_the_locked_check_and_the_write(self):
        mover = threading.Thread(target=self.manager_moves_into_project)

        def move():
            mover.start()
            mover.join(1)

        calls = self.after_check(2, move)
        status, reply = self.undo("minho")
        self.assertEqual(status, 200, reply)
        self.assertEqual(len(calls), 2, "permission was not judged again at write time")
        mover.join(5)
        self.assertEqual((self.session.project_source, self.session.project_id), ("fixed", "alpha"))


if __name__ == "__main__":
    unittest.main()
