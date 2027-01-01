from __future__ import annotations

import asyncio
import base64
import http.client
import json
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from datetime import timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.request import Request
from unittest import mock

from realminute import access, live, reference_consent, source_tools, teamserver, web
from realminute.recording import RecordingServer


def _ws_key() -> str:
    return base64.b64encode(b"0123456789abcdef").decode("ascii")


def _wait_socket_closed(sock: socket.socket, timeout: float = 3.0) -> bool:
    sock.settimeout(timeout)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data = sock.recv(4096)
        except OSError:
            return False
        if not data:
            return False
        idx = 0
        while idx < len(data):
            byte0 = data[idx]
            if (byte0 & 0x0F) == 0x8:
                return True
            if idx + 1 >= len(data):
                break
            length = data[idx + 1] & 0x7F
            header_len = 2
            if length == 126:
                if idx + 4 > len(data):
                    break
                length = int.from_bytes(data[idx + 2:idx + 4], "big")
                header_len = 4
            elif length == 127:
                if idx + 10 > len(data):
                    break
                length = int.from_bytes(data[idx + 2:idx + 10], "big")
                header_len = 10
            idx += header_len + length
    return False


class TeamServerLocalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        (self.dist / "meetings-app.js").write_text("// synthetic build", encoding="utf-8")
        (self.dist / "meetings-app.css").write_text("body{}", encoding="utf-8")
        (self.dist / "caption-processor.js").write_text("// synthetic processor", encoding="utf-8")
        self.rec_dir = self.root / "recordings"
        for name in ("_IDENTITY", "meeting_photos", "meet_markdown_render", "meet_security", "_ACCESS", "_ACCESS_ADMINS", "_APPROVERS", "_INACTIVE"):
            patch = mock.patch.object(web, name, getattr(web, name))
            patch.start()
            self.addCleanup(patch.stop)
        backend = RecordingServer("127.0.0.1", 0, self.rec_dir, bind=False)
        patch = mock.patch.object(web, "_MEET_BACKEND", backend)
        patch.start()
        self.addCleanup(patch.stop)

    MAIL = {"REALMINUTE_SMTP_HOST": "mail.example.com", "REALMINUTE_MAIL_FROM": "no-reply@example.com",
            "REALMINUTE_PUBLIC_URL": "https://minutes.example.com"}

    def _start_server(self, *, trust_proxy: bool = False, allow_web_setup: bool = False, mail: dict | None = None):
        env = {
            "REALMINUTE_AUTH_MODE": "local",
            "REALMINUTE_DATA_DIR": str(self.rec_dir),
            "MINUTES_RECORDINGS_DIR": str(self.rec_dir),
            "REALMINUTE_WEB_DIR": str(self.dist),
            "REALMINUTE_ADMIN_GROUPS": "admin",
            "REALMINUTE_TRUST_PROXY": "1" if trust_proxy else "0",
            "REALMINUTE_ALLOW_WEB_SETUP": "1" if allow_web_setup else "0",
            **(mail or {}),
        }
        settings = teamserver.settings_from(env)
        server = teamserver.build_server(settings, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.account_store.close)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _req(self, port: int, method: str, path: str, *, body: bytes | None = None,
             origin: str | None = None, cookie: str = "", headers=()):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.putrequest(method, path)
        if origin is not None:
            conn.putheader("Origin", origin)
        if cookie:
            conn.putheader("Cookie", cookie)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        for k, v in headers:
            conn.putheader(k, v)
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", "replace")
        hdrs = resp.headers
        conn.close()
        return resp.status, data, hdrs

    def _json_post(self, port: int, path: str, payload: dict, *, cookie: str = "", csrf: str = "",
                   origin: str | None = None, headers=()):
        if origin is None:
            origin = f"http://127.0.0.1:{port}"
        hdrs = [("Content-Type", "application/json"), ("Accept", "application/json"), *headers]
        if csrf:
            hdrs.append(("X-CSRF-Token", csrf))
        return self._req(port, "POST", path, body=json.dumps(payload).encode("utf-8"),
                         origin=origin, cookie=cookie, headers=hdrs)

    def test_login_uses_the_normalized_email_length(self):
        server = self._start_server()
        password = "SyntheticStrongPassword1!"
        suffix = "@example.com"
        address = "é" * (254 - len(suffix)) + suffix
        server.account_store.bootstrap_admin(address, "Demo admin", password)
        same_address = "  " + address.replace("é", "e\u0301") + "  "
        status, _, _ = self._json_post(server.server_port, "/auth/login", {"email": same_address, "password": password})
        self.assertEqual(status, 200)
        status, _, _ = self._json_post(server.server_port, "/auth/login", {"email": f"a{address}", "password": password})
        self.assertEqual(status, 401)

    def test_a_wrong_current_password_is_not_an_ended_session(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Demo admin", "SyntheticStrongPassword1!")
        port = server.server_port
        cookie, csrf, _, _ = self._login(port, "admin@example.com", "SyntheticStrongPassword1!")
        payload = {"current_password": "WrongSyntheticPassword1!", "new_password": "ReplacedSyntheticPassword2!"}
        status, _, _ = self._json_post(port, "/auth/password", payload, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 403)
        self.assertEqual(self._req(port, "GET", "/auth/session", cookie=cookie)[0], 200)

    PASSWORD, CHANGED = "SyntheticStrongPassword1!", "ReplacedSyntheticPassword2!"

    def _team(self, **kwargs):
        server = self._start_server(**kwargs)
        store = server.account_store
        admin = store.bootstrap_admin("admin@example.com", "Admin", self.PASSWORD)
        _, invite = store.create_invite(admin["id"], groups=["user"])
        member = store.signup_with_invite(invite, "member@example.com", "Member", self.PASSWORD)
        return server, admin, member

    def test_wrong_current_passwords_are_limited_like_sign_in(self):
        server, _, _ = self._team()
        port = server.server_port
        cookie, csrf, _, _ = self._login(port, "member@example.com", self.PASSWORD)
        other, other_csrf, _, _ = self._login(port, "admin@example.com", self.PASSWORD)

        def change(current, new=self.CHANGED, cookie=cookie, csrf=csrf):
            return self._json_post(port, "/auth/password", {"current_password": current, "new_password": new},
                                   cookie=cookie, csrf=csrf)

        self.assertEqual([change(self.PASSWORD, "short")[0] for _ in range(6)], [400] * 6)
        self.assertEqual([change("wrong")[0] for _ in range(5)], [403] * 5)
        status, _, headers = change(self.PASSWORD)
        self.assertEqual(status, 429)
        self.assertGreater(int(headers["Retry-After"]), 0)
        self.assertIsNotNone(server.account_store.authenticate("member@example.com", self.PASSWORD))
        self.assertEqual(change(self.PASSWORD, cookie=other, csrf=other_csrf)[0], 200)

    def test_a_correct_password_change_clears_its_failed_attempts(self):
        server, _, _ = self._team()
        port = server.server_port
        current, new = self.PASSWORD, self.CHANGED
        for _ in range(2):
            cookie, csrf, _, _ = self._login(port, "member@example.com", current)
            for attempt, expected in [("wrong", 403)] * 4 + [(current, 200)]:
                status, raw, _ = self._json_post(port, "/auth/password",
                                                 {"current_password": attempt, "new_password": new}, cookie=cookie, csrf=csrf)
                self.assertEqual(status, expected, raw)
            current, new = new, current

    def test_pages_carry_a_content_policy_and_no_server_version(self):
        server = self._start_server()
        cases = (("", ""), ("https://intake.example.com/base", "; connect-src 'self' https://intake.example.com"),
                 ("http://127.0.0.1:8787", "; connect-src 'self' http://127.0.0.1:8787"),
                 ("https://intake.example.com; script-src *", ""), ("https://a.example.com https://b.example.com", ""),
                 ("javascript:alert(1)", ""), ("https://[bad", ""))
        for url, extra in cases:
            with self.subTest(url), mock.patch.dict("os.environ", {"MINUTES_INTAKE_URL": url}):
                status, _, headers = self._req(server.server_port, "GET", "/login")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Security-Policy"], teamserver.PAGE_CSP + "; form-action 'self'" + extra)
        self.assertIn("script-src 'self' 'wasm-unsafe-eval'", teamserver.PAGE_CSP)
        self.assertIn("frame-ancestors 'none'", teamserver.PAGE_CSP)
        self.assertEqual(headers["Server"], "RealMinute")

    def _mailbox(self, *, wait_for=None, error=None):
        sent = []

        class Client:
            def __init__(self, host, port, **kwargs):
                sent.append(("open", type(self).__name__, host, port, kwargs["timeout"]))

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def starttls(self, *, context):
                sent.append(("starttls", context.check_hostname))

            def login(self, user, password):
                sent.append(("login", user))

            def send_message(self, message):
                if wait_for is not None:
                    wait_for.wait(5)
                if error is not None:
                    raise error
                sent.append(("mail", message["To"], message.get_content()))

        for name in ("SMTP", "SMTP_SSL"):
            patch = mock.patch.object(teamserver.smtplib, name, type(name, (Client,), {}))
            patch.start()
            self.addCleanup(patch.stop)
        return sent

    def _until(self, ready):
        deadline = time.monotonic() + 5
        while not ready():
            self.assertLess(time.monotonic(), deadline, "nothing happened in time")
            time.sleep(0.01)

    def _mail_records(self):
        month = f"{datetime.now(timezone.utc):%Y-%m}"
        return [(e["session_id"], e["result"]) for e in access.read_audit(self.rec_dir, month)[0]
                if e["action"] == "auth/reset/mail"]

    def _mails(self, sent):
        return [entry for entry in sent if entry[0] == "mail"]

    def test_a_forgotten_password_is_reset_from_the_accounts_own_mailbox(self):
        sent = self._mailbox()
        server, _, member = self._team(mail=self.MAIL)
        port = server.server_port
        cookie, _, _, _ = self._login(port, "member@example.com", self.PASSWORD)
        ws = self._open_ws(port, cookie)
        self.addCleanup(ws.close)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/auth/forgot", json.dumps({"email": " MEMBER@example.com "}), {
            "Host": "other.example.com", "Origin": "http://other.example.com", "Content-Type": "application/json"})
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()
        self._until(self._mail_records)
        self.assertEqual(sent[0][:4], ("open", "SMTP_SSL", "mail.example.com", 465))
        (_, to, text), = self._mails(sent)
        self.assertEqual(to, "member@example.com")
        link = re.search(r"https://\S+", text).group()
        self.assertTrue(link.startswith("https://minutes.example.com/reset#token="), link)
        self.assertEqual(self._mail_records(), [(member["id"], "ok")])
        log = "".join(path.read_text(encoding="utf-8") for path in (self.rec_dir / "_audit").iterdir())
        token = link.split("#token=", 1)[1]
        self.assertNotIn(token, log)
        self.assertNotIn("member@example.com", log)
        body = {"token": token, "password": self.CHANGED}
        self.assertEqual([self._json_post(port, "/auth/reset", body)[0] for _ in range(2)], [200, 400])
        self.assertTrue(_wait_socket_closed(ws))
        self._login(port, "member@example.com", self.CHANGED)

    def test_the_answer_tells_nothing_about_the_account_and_does_not_wait_for_the_mail(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        sent = self._mailbox(wait_for=gate)
        server, admin, member = self._team(mail=self.MAIL)
        server.account_store.suspend_user(admin["id"], member["id"])
        answers = []
        for email in ("admin@example.com", "member@example.com", "nobody@example.com", "a@example.com, b@example.com"):
            status, raw, headers = self._json_post(server.server_port, "/auth/forgot", {"email": email})
            answers.append((status, raw, [item for item in headers.items() if item[0] != "Date"]))
        self.assertEqual(answers, [answers[0]] * 4)
        self.assertEqual((answers[0][0], self._mails(sent)), (200, []))
        gate.set()
        self._until(self._mail_records)
        self.assertEqual([mail[1] for mail in self._mails(sent)], ["admin@example.com"])

    def test_reset_requests_from_one_address_are_limited_whoever_they_name(self):
        self._mailbox()
        for name in ("admin", "nobody"):
            with self.subTest(name):
                server = self._start_server(mail=self.MAIL)
                if not server.account_store.user_count():
                    server.account_store.bootstrap_admin("admin@example.com", "Admin", self.PASSWORD)
                statuses = [self._json_post(server.server_port, "/auth/forgot", {"email": f"{name}@example.com"})[0]
                            for _ in range(6)]
                self.assertEqual(statuses, [200] * 5 + [429])
                self._until(self._mail_records)

    def test_a_mail_that_was_not_sent_leaves_no_link_and_can_be_asked_for_again(self):
        self._mailbox(error=OSError("synthetic member@example.com"))
        server, _, member = self._team(mail=self.MAIL)
        with self.assertLogs(teamserver.__name__, "WARNING") as logs:
            for count in (1, 2):
                self.assertEqual(self._json_post(server.server_port, "/auth/forgot", {"email": "member@example.com"})[0], 200)
                self._until(lambda: len(self._mail_records()) == count)
        self.assertEqual(self._mail_records(), [(member["id"], "failed")] * 2)
        self.assertNotIn("member@example.com", "".join(logs.output))

    def test_mail_goes_to_one_address_over_tls_only(self):
        sent = self._mailbox()
        mail = teamserver.settings_from({
            **self.MAIL, "REALMINUTE_AUTH_MODE": "local", "REALMINUTE_DATA_DIR": str(self.rec_dir),
            "REALMINUTE_WEB_DIR": str(self.dist), "REALMINUTE_SMTP_PORT": "587",
            "REALMINUTE_SMTP_USER": "demo", "REALMINUTE_SMTP_PASSWORD": "synthetic"})["mail"]
        for bad in ("a@example.com, b@example.com", "a@example.com\nBcc: b@example.com"):
            with self.subTest(bad), self.assertRaises(Exception):
                teamserver._send_reset_mail(mail, bad, "synthetic-token")
        self.assertEqual(sent, [])
        teamserver._send_reset_mail(mail, "a@example.com", "synthetic-token")
        self.assertEqual([entry[0] for entry in sent], ["open", "starttls", "login", "mail"])
        self.assertTrue(sent[1][1])
        sent.clear()
        with mock.patch.object(teamserver.smtplib.SMTP, "starttls", side_effect=teamserver.smtplib.SMTPNotSupportedError):
            with self.assertRaises(teamserver.smtplib.SMTPNotSupportedError):
                teamserver._send_reset_mail(mail, "a@example.com", "synthetic-token")
        self.assertEqual(self._mails(sent), [])

    def test_half_a_mail_setting_stops_the_start(self):
        base = {"REALMINUTE_AUTH_MODE": "local", "REALMINUTE_DATA_DIR": str(self.rec_dir),
                "REALMINUTE_WEB_DIR": str(self.dist)}
        self.assertIsNone(teamserver.settings_from(base)["mail"])
        for change in ({"REALMINUTE_MAIL_FROM": ""}, {"REALMINUTE_MAIL_FROM": "a@example.com, b@example.com"},
                       {"REALMINUTE_PUBLIC_URL": ""}, {"REALMINUTE_PUBLIC_URL": "http://minutes.example.com"},
                       {"REALMINUTE_PUBLIC_URL": "https://minutes.example.com/path"}, {"REALMINUTE_SMTP_PORT": "mail"}):
            with self.subTest(change), self.assertRaises(ValueError):
                teamserver.settings_from({**base, **self.MAIL, **change})

    def test_a_server_without_mail_offers_no_reset_page_and_administrators_get_no_link(self):
        server, _, member = self._team()
        port = server.server_port
        self.assertEqual(self._req(port, "GET", "/forgot")[0], 404)
        self.assertEqual(self._json_post(port, "/auth/forgot", {"email": "member@example.com"})[0], 404)
        self.assertIn('data-reset=""', self._req(port, "GET", "/login")[1])
        cookie, csrf, _, _ = self._login(port, "admin@example.com", self.PASSWORD)
        status, raw, _ = self._json_post(port, f"/auth/users/{member['id']}/reset-code", {}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 404)
        self.assertNotIn("token", raw)

    def test_a_server_with_mail_offers_the_request_page(self):
        port = self._start_server(mail=self.MAIL).server_port
        for path in ("login", "signup", "reset", "forgot"):
            status, page, _ = self._req(port, "GET", f"/{path}")
            self.assertEqual(status, 200)
            self.assertIn(f'data-auth-screen="{path}"', page)
            self.assertIn('data-reset="mail"', page)

    def test_page_requests_follow_the_current_session_account(self):
        handler = teamserver.TeamHandler.__new__(teamserver.TeamHandler)
        handler.headers = {"X-RealMinute-Page-User": "demo%3Aowner"}
        for account, allowed in ((None, False), ({"id": "demo:other"}, False), ({"id": "demo:owner"}, True)):
            with self.subTest(account=account), mock.patch.object(handler, "_current_identity", return_value=account), \
                    mock.patch.object(handler, "_write_json") as reply:
                self.assertEqual(handler._signed_in(), account if allowed else None)
                if allowed:
                    reply.assert_not_called()
                else:
                    self.assertEqual(reply.call_args.args[0], 401)

    def test_account_screen_roles_grant_the_configured_groups(self):
        env = {
            "REALMINUTE_AUTH_MODE": "local",
            "MINUTES_RECORDINGS_DIR": str(self.rec_dir),
            "REALMINUTE_WEB_DIR": str(self.dist),
            "REALMINUTE_ADMIN_GROUPS": "ops",
            "REALMINUTE_APPROVER_GROUPS": "leads",
        }
        server = teamserver.build_server(teamserver.settings_from(env), "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.account_store.close)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_port
        password = "SyntheticStrongPassword1!"
        server.account_store.bootstrap_admin("admin@example.com", "Admin", password)
        cookie, csrf, _, _ = self._login(port, "admin@example.com", password)

        for role in ("admin", "approver"):
            _, raw, _ = self._json_post(port, "/auth/invites", {"groups": [role]}, cookie=cookie, csrf=csrf)
            made = json.loads(raw)
            self.assertEqual(made["invite"]["groups"], [role])
            status, _, _ = self._json_post(port, "/auth/signup", {
                "token": made["link"].split("#token=", 1)[1], "email": f"{role}-2@example.com",
                "name": role, "password": password,
            })
            self.assertEqual(status, 201)

        second, _, _, _ = self._login(port, "admin-2@example.com", password)
        status, page, _ = self._req(port, "GET", "/", cookie=second)
        self.assertIn('data-admin="1"', page)
        status, raw, _ = self._req(port, "GET", "/auth/users", cookie=second)
        self.assertEqual(status, 200)
        roles = {user["email"]: user["groups"] for user in json.loads(raw)["users"]}
        self.assertEqual(roles["admin-2@example.com"], ["admin"])
        self.assertEqual(roles["approver-2@example.com"], ["approver"])
        held = {user["email"]: user["groups"] for user in server.account_store.list_users()}
        self.assertEqual(held["admin-2@example.com"], ["ops"])
        self.assertEqual(held["approver-2@example.com"], ["leads"])

    def test_approver_invite_never_grants_the_admin_group(self):
        env = {
            "REALMINUTE_AUTH_MODE": "local",
            "MINUTES_RECORDINGS_DIR": str(self.rec_dir),
            "REALMINUTE_WEB_DIR": str(self.dist),
        }
        password = "SyntheticStrongPassword1!"
        for approvers, granted in (("admin", None), ("admin,leads", ["leads"])):
            with self.subTest(approvers=approvers):
                settings = teamserver.settings_from({**env, "REALMINUTE_APPROVER_GROUPS": approvers})
                server = teamserver.build_server(settings, "127.0.0.1", 0)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.addCleanup(server.account_store.close)
                self.addCleanup(server.server_close)
                self.addCleanup(server.shutdown)
                port = server.server_port
                if server.account_store.user_count() == 0:
                    server.account_store.bootstrap_admin("admin@example.com", "Admin", password)
                cookie, csrf, _, _ = self._login(port, "admin@example.com", password)
                status, raw, _ = self._json_post(
                    port, "/auth/invites", {"groups": ["approver"]}, cookie=cookie, csrf=csrf)
                if granted is None:
                    self.assertEqual(status, 400, raw)
                    self.assertIn("승인자", json.loads(raw)["error"])
                    self.assertEqual(server.account_store.list_invites(), [])
                else:
                    self.assertEqual(status, 201, raw)
                    self.assertEqual(server.account_store.list_invites()[0]["groups"], granted)

    def _login(self, port: int, email: str, password: str, *, headers=()):
        status, data, hdrs = self._json_post(
            port, "/auth/login", {"email": email, "password": password}, headers=headers
        )
        self.assertEqual(status, 200, data)
        cookie = hdrs.get("Set-Cookie", "").split(";", 1)[0]
        parsed = json.loads(data)
        return cookie, parsed["csrf"], parsed["user"], hdrs

    def _open_ws(self, port: int, cookie: str) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        req = (
            f"GET /api/meetings/ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Origin: http://127.0.0.1:{port}\r\n"
            f"Cookie: {cookie}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {_ws_key()}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise AssertionError("WS handshake closed early")
            buf += chunk
        self.assertIn(b"101 Switching Protocols", buf)
        return sock

    def test_a_signed_in_editor_saves_and_reviews_the_shared_minutes(self):
        from realminute.job import save_user_edit_version
        from test_live import client_frame, read_server_frame
        from test_recording import VALID_MINUTES_A

        patch = mock.patch.object(live, "HUB", live.Hub())
        patch.start()
        self.addCleanup(patch.stop)
        server = self._start_server()
        port = server.server_port
        password = "SyntheticStrongPassword1!"
        server.account_store.bootstrap_admin("admin@example.com", "Admin", password)
        cookie, csrf, user, _ = self._login(port, "admin@example.com", password)
        session = web._MEET_BACKEND.session_manager.create_session(
            title="Demo shared save", agenda="Review synthetic output", meeting_purpose="cooperation")
        session.stop(duration_seconds=60.0)
        session.minutes_current_version = save_user_edit_version(session.session_dir, VALID_MINUTES_A, {
            "version": 0, "meeting_purpose": "cooperation", "meeting_purpose_mode": "manual"})["version"]
        session.owner = user["id"]
        session._save_metadata()
        sid = session.session_id

        sock = self._open_ws(port, cookie)
        self.addCleanup(sock.close)
        reader = sock.makefile("rb")
        self.addCleanup(reader.close)

        def recv(want):
            while True:
                op, data = read_server_frame(reader)
                if op == 0x1 and json.loads(data).get("t") == want:
                    return json.loads(data)

        screen = recv("hello")["me"]["screen"]
        sock.sendall(client_frame(0x1, json.dumps({"t": "edit.join", "sid": sid, "join": "join-1"}).encode()))
        admission = {"room": recv("edit.state")["room"], "join": "join-1", "screen": screen}
        headers = [("X-Requested-With", "XMLHttpRequest")]

        status, raw, _ = self._json_post(
            port, "/api/meetings/minutes/restore-shared",
            {"session_id": sid, "admission": admission, "review": True, "next_seq": 0},
            cookie=cookie, csrf=csrf, headers=headers)
        self.assertEqual(status, 200, raw)
        edited = VALID_MINUTES_A.replace("A 결정", "A 결정(edited)", 1)
        status, raw, _ = self._json_post(
            port, "/api/meetings/minutes/edit",
            {"session_id": sid, "base_version": 1, "minutes": edited, "shared_edit": True,
             "screen_id": screen, "admission": admission},
            cookie=cookie, csrf=csrf, headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["version"], 2)

        status, raw, _ = self._req(
            port, "GET", f"/api/meetings/wiki/status?session_id={sid}&version=2", cookie=cookie)
        self.assertEqual((status, json.loads(raw).get("block")), (503, "wiki-unconnected"), raw)
        status, raw, _ = self._json_post(
            port, "/api/meetings/minutes/preview", {"session_id": sid, "minutes": "## 결정\n<b>x</b>"},
            cookie=cookie, csrf=csrf, headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["html"], "<h2>결정</h2><p>&lt;b&gt;x&lt;/b&gt;</p>")

    def test_before_and_after_sign_in_path_table(self):
        public = ("meetings-app.js", "meetings-app.css", "meetings-font-abc.woff2")
        private = ("caption-processor.js", "meetings-app.wasm", "other.js", "notes.md", "meetings-font-abc.js")
        for name in (*public, *private):
            (self.dist / name).write_text("synthetic", encoding="utf-8")
        (self.root / "secret.js").write_text("synthetic", encoding="utf-8")
        server = self._start_server(allow_web_setup=True)
        port = server.server_port
        password = "SyntheticStrongPassword1!"

        def status(method, path, **kw):
            return self._req(port, method, path, **kw)[0]

        self.assertEqual(status("GET", "/setup"), 200)
        server.account_store.bootstrap_admin("admin@example.com", "Admin", password)
        cookie, _, _, _ = self._login(port, "admin@example.com", password)

        screens = {"/login": "login", "/signup": "signup", "/reset": "reset"}
        for path, screen in screens.items():
            for jar in ("", cookie):
                code, page, headers = self._req(port, "GET", path, cookie=jar)
                self.assertEqual(code, 200, path)
                self.assertIn(f'data-auth-screen="{screen}"', page)
                self.assertNotIn("/static/app/", page)
                self.assertNotIn("admin@example.com", page)
                self.assertIn("no-store", headers["Cache-Control"])
        self.assertEqual(status("GET", "/setup"), 404)
        _, page, _ = self._req(port, "GET", "/login?next=%22%3E%3Cscript%3E")
        self.assertNotIn("<script>", page)

        for name in public:
            self.assertEqual(status("GET", f"/auth/static/{name}"), 200, name)
        for name in (*private, "", "../secret.js", "%2e%2e/secret.js", "a/meetings-app.js"):
            self.assertEqual(status("GET", f"/auth/static/{name}"), 404, name)
        for name in (*public, *private):
            self.assertEqual(status("GET", f"/static/app/{name}"), 401, name)
        for name in public:
            self.assertEqual(status("GET", f"/static/app/{name}", cookie=cookie), 200, name)

        source = Path(web.__file__).read_text(encoding="utf-8")
        routes = sorted(set(re.findall(r'"(/api/meetings/[A-Za-z0-9_./-]*)', source)))
        self.assertGreater(len(routes), 40)
        routes += ["/", "/meetings", "/auth/session", "/auth/users", "/auth/invites",
                   "/auth/invites/x", "/auth/users/x/delete", "/auth/password", "/auth/logout-all"]
        same_origin = f"http://127.0.0.1:{port}"
        for path in routes:
            for method in ("GET", "POST", "DELETE"):
                with self.subTest(method=method, path=path):
                    code = status(method, path, origin=same_origin, body=None if method == "GET" else b"{}",
                                  headers=[("Content-Type", "application/json"),
                                           ("X-Requested-With", "XMLHttpRequest")])
                    self.assertIn(code, (401, 403, 404))
        for path in ("/auth/session", "/api/meetings/sessions", "/"):
            self.assertEqual(status("GET", path, cookie=cookie), 200, path)

    def test_invalid_auth_mode_rejected(self):
        for bad in ("hybrid", "unknown"):
            with self.assertRaises(ValueError):
                teamserver.settings_from({
                    "REALMINUTE_AUTH_MODE": bad,
                    "REALMINUTE_WEB_DIR": str(self.dist),
                    "REALMINUTE_DATA_DIR": str(self.rec_dir),
                })
            with mock.patch.dict("os.environ", {
                "REALMINUTE_AUTH_MODE": bad,
                "REALMINUTE_WEB_DIR": str(self.dist),
                "REALMINUTE_DATA_DIR": str(self.rec_dir),
            }):
                self.assertEqual(teamserver.main(["--port", "0"]), 2)

    def test_local_starts_without_secret_healthz_and_static_401(self):
        server = self._start_server()
        port = server.server_port
        status, raw, _ = self._req(port, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"ok": True})
        status, _, _ = self._req(port, "GET", "/static/app/meetings-app.js")
        self.assertEqual(status, 401)
        status, page, _ = self._req(port, "GET", "/login")
        self.assertEqual(status, 200)
        self.assertNotIn("/static/app/", page)

    def test_origin_required_and_untrusted_forwarded_proto_ignored(self):
        server = self._start_server(trust_proxy=False)
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port

        status, _, _ = self._req(
            port, "POST", "/auth/login",
            body=json.dumps({"email": "admin@example.com", "password": "AdminStrongPassword1!"}).encode(),
            origin=None,
            headers=[("Content-Type", "application/json")],
        )
        self.assertEqual(status, 403)

        status, _, hdrs = self._json_post(
            port, "/auth/login",
            {"email": "admin@example.com", "password": "AdminStrongPassword1!"},
            headers=[("X-Forwarded-Proto", "https")],
        )
        self.assertEqual(status, 200)
        set_cookie = hdrs.get("Set-Cookie", "")
        self.assertTrue(set_cookie.startswith("rm_session="))
        self.assertNotIn("__Host-rm_session=", set_cookie)

    def test_rolling_session_https_cookie_and_absolute_limit(self):
        server, admin, _ = self._team(trust_proxy=True)
        port = server.server_port
        proxy = [("X-Forwarded-Proto", "https")]
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with mock.patch("realminute.accounts._now_utc", return_value=start) as clock:
            status, data, headers = self._json_post(
                port, "/auth/login", {"email": admin["email"], "password": self.PASSWORD},
                origin=f"https://127.0.0.1:{port}", headers=proxy)
            self.assertEqual(status, 200)
            cookie = headers["Set-Cookie"].split(";")[0]
            self.assertTrue(cookie.startswith("__Host-rm_session="))
            for part in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={90 * 86400}"):
                self.assertIn(part, headers["Set-Cookie"].split("; "))
            token = cookie.split("=", 1)[1]
            initial = server.account_store.resolve_session(token)[1]
            self.assertEqual(datetime.fromisoformat(initial["expires_at"]), start + timedelta(days=14))
            for day in (13, 26, 39, 52, 65, 78, 89):
                clock.return_value = start + timedelta(days=day)
                status, body, headers = self._req(port, "GET", "/auth/session", cookie=cookie, headers=proxy)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["csrf"], json.loads(data)["csrf"])
                remaining = min(14, 90 - day)
                self.assertNotIn("Set-Cookie", headers)
                session = server.account_store.resolve_session(token)[1]
                self.assertEqual(datetime.fromisoformat(session["created_at"]), start)
                self.assertEqual(datetime.fromisoformat(session["expires_at"]), start + timedelta(days=day + remaining))
            clock.return_value = start + timedelta(days=90)
            status, _, headers = self._req(port, "GET", "/auth/session", cookie=cookie, headers=proxy)
            self.assertEqual(status, 401)
            self.assertNotIn("Set-Cookie", headers)

    def test_rolling_session_idle_and_revoked_tokens_stay_invalid(self):
        server, admin, _ = self._team()
        store = server.account_store
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with mock.patch("realminute.accounts._now_utc", return_value=start) as clock:
            for action in ("idle", "logout", "revoke", "all"):
                clock.return_value = start
                session, token = store.create_session(admin)
                cookie = f"rm_session={token}"
                port = server.server_port
                if action == "idle":
                    clock.return_value += timedelta(days=14)
                else:
                    self.assertEqual(self._req(port, "GET", "/auth/session", cookie=cookie)[0], 200)
                    if action == "logout":
                        self._json_post(port, "/logout", {"csrf": session["csrf_token"]}, cookie=cookie)
                    elif action == "revoke":
                        store.revoke_session(token)
                    else:
                        store.revoke_all_sessions(admin["id"])
                status, _, headers = self._req(port, "GET", "/auth/session", cookie=cookie)
                self.assertEqual(status, 401, action)
                self.assertNotIn("Set-Cookie", headers)

    def test_rolling_session_late_response_cannot_restore_revoked_login(self):
        server, admin, _ = self._team()
        store = server.account_store
        _, token = store.create_session(admin)
        cookie = f"rm_session={token}"
        ready, release = threading.Event(), threading.Event()
        handler = server.RequestHandlerClass
        write = handler._write_json
        responses = []

        def delayed_write(request, *args, **kwargs):
            ready.set()
            release.wait(5)
            return write(request, *args, **kwargs)

        def refresh():
            responses.append(self._req(server.server_port, "GET", "/auth/session", cookie=cookie))

        with mock.patch.object(handler, "_write_json", delayed_write):
            thread = threading.Thread(target=refresh)
            thread.start()
            try:
                self.assertTrue(ready.wait(5))
                self.assertIsNotNone(store.revoke_session(token))
            finally:
                release.set()
                thread.join(10)
        self.assertEqual(responses[0][0], 200)
        self.assertNotIn("Set-Cookie", responses[0][2])
        self.assertEqual(self._req(server.server_port, "GET", "/auth/session", cookie=cookie)[0], 401)

    def test_rolling_session_late_response_preserves_switched_browser_account(self):
        server, admin, member = self._team(trust_proxy=True)
        port = server.server_port
        origin = f"https://127.0.0.1:{port}"
        proxy = [("X-Forwarded-Proto", "https")]
        jar = CookieJar()

        def cookie():
            request = Request(origin + "/auth/session")
            jar.add_cookie_header(request)
            return request.get_header("Cookie", "")

        def receive(headers, path):
            response = mock.Mock()
            response.info.return_value = headers
            jar.extract_cookies(response, Request(origin + path))

        def login(user):
            status, _, headers = self._json_post(port, "/auth/login", {
                "email": user["email"], "password": self.PASSWORD},
                cookie=cookie(), origin=origin, headers=proxy)
            self.assertEqual(status, 200)
            receive(headers, "/auth/login")

        login(admin)
        old = cookie()
        ready, release = threading.Event(), threading.Event()
        handler = server.RequestHandlerClass
        write = handler._write_json
        responses = []

        def delayed_write(request, *args, **kwargs):
            if request.path == "/auth/session":
                ready.set()
                release.wait(10)
            return write(request, *args, **kwargs)

        def refresh():
            responses.append(self._req(port, "GET", "/auth/session", cookie=old, headers=proxy))

        with mock.patch.object(handler, "_write_json", delayed_write):
            thread = threading.Thread(target=refresh)
            thread.start()
            try:
                self.assertTrue(ready.wait(5))
                login(member)
                self.assertTrue(thread.is_alive())
            finally:
                release.set()
                thread.join(10)
        self.assertEqual(responses[0][0], 200)
        receive(responses[0][2], "/auth/session")
        self.assertEqual(self._req(port, "GET", "/auth/session", cookie=old, headers=proxy)[0], 401)
        status, data, _ = self._req(port, "GET", "/auth/session", cookie=cookie(), headers=proxy)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["user"], member["id"])

    def test_rolling_session_switch_only_ends_replaced_login(self):
        server, admin, member = self._team()
        port = server.server_port
        old, _, _, _ = self._login(port, admin["email"], self.PASSWORD)
        other, _, _, _ = self._login(port, admin["email"], self.PASSWORD)
        for password, expected in (("wrong", 401), (self.PASSWORD, 200)):
            status, _, headers = self._json_post(port, "/auth/login", {
                "email": member["email"], "password": password}, cookie=old)
            self.assertEqual(status, expected)
            self.assertEqual(self._req(port, "GET", "/auth/session", cookie=old)[0],
                             401 if status == 200 else 200)
        new = headers["Set-Cookie"].split(";")[0]
        for cookie, user in ((new, member), (other, admin)):
            status, body, _ = self._req(port, "GET", "/auth/session", cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["user"], user["id"])

    def test_trusted_proxy_https_sets_host_secure_cookie(self):
        server = self._start_server(trust_proxy=True)
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        status, _, hdrs = self._json_post(
            port, "/auth/login",
            {"email": "admin@example.com", "password": "AdminStrongPassword1!"},
            origin=f"https://127.0.0.1:{port}",
            headers=[("X-Forwarded-Proto", "https")],
        )
        self.assertEqual(status, 200)
        cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("__Host-rm_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_login_rate_limit_returns_429_immediately(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        for _ in range(5):
            status, _, _ = self._json_post(port, "/auth/login", {"email": "admin@example.com", "password": "wrong"})
            self.assertEqual(status, 401)
        start = time.monotonic()
        status, _, hdrs = self._json_post(port, "/auth/login", {"email": "admin@example.com", "password": "wrong"})
        self.assertEqual(status, 429)
        self.assertTrue(int(hdrs.get("Retry-After", "0")) > 0)
        self.assertLess(time.monotonic() - start, 1.0)

    def _device_cookie(self, headers) -> str:
        return next(v.split(";", 1)[0] for v in headers.get_all("Set-Cookie") if v.startswith("rm_device="))

    def test_failures_from_a_shared_address_do_not_lock_out_a_signed_in_browser(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        good = {"email": "admin@example.com", "password": "AdminStrongPassword1!"}
        status, _, hdrs = self._json_post(port, "/auth/login", good)
        self.assertEqual(status, 200)
        device = self._device_cookie(hdrs)
        for _ in range(5):
            self._json_post(port, "/auth/login", {"email": "admin@example.com", "password": "wrong"})

        self.assertEqual(self._json_post(port, "/auth/login", good)[0], 429)
        forged = device[:-1] + ("0" if device[-1] != "0" else "1")
        self.assertEqual(self._json_post(port, "/auth/login", good, cookie=forged)[0], 429)
        self.assertEqual(self._json_post(port, "/auth/login", good, cookie=device)[0], 200)

    def test_known_browser_cannot_guess_without_limit(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        _, _, hdrs = self._json_post(port, "/auth/login",
                                     {"email": "admin@example.com", "password": "AdminStrongPassword1!"})
        device = self._device_cookie(hdrs)
        wrong = {"email": "admin@example.com", "password": "wrong"}
        statuses = [self._json_post(port, "/auth/login", wrong, cookie=device)[0] for _ in range(6)]
        self.assertEqual(statuses, [401] * 5 + [429])

    def test_device_cookie_of_one_account_does_not_bypass_another(self):
        server = self._start_server()
        admin = server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        _, invite = server.account_store.create_invite(admin["id"], groups=["user"])
        server.account_store.signup_with_invite(invite, "m@example.com", "Member", "MemberStrongPass1!")
        port = server.server_port
        _, _, hdrs = self._json_post(port, "/auth/login",
                                     {"email": "m@example.com", "password": "MemberStrongPass1!"})
        member_device = self._device_cookie(hdrs)
        for _ in range(5):
            self._json_post(port, "/auth/login", {"email": "admin@example.com", "password": "wrong"})
        status, _, _ = self._json_post(
            port, "/auth/login", {"email": "admin@example.com", "password": "wrong"}, cookie=member_device)
        self.assertEqual(status, 429)

    def test_password_change_voids_the_device_cookie(self):
        server = self._start_server()
        admin = server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        _, _, hdrs = self._json_post(port, "/auth/login",
                                     {"email": "admin@example.com", "password": "AdminStrongPassword1!"})
        device = self._device_cookie(hdrs)
        server.account_store.reset_password_cli(admin["id"], "AdminNewStrongPassword2!")
        for _ in range(5):
            self._json_post(port, "/auth/login", {"email": "admin@example.com", "password": "wrong"})
        status, _, _ = self._json_post(
            port, "/auth/login", {"email": "admin@example.com", "password": "AdminNewStrongPassword2!"},
            cookie=device)
        self.assertEqual(status, 429)

    def _fail_five_times(self, port: int, email: str) -> None:
        for _ in range(5):
            self._json_post(port, "/auth/login", {"email": email, "password": "wrong"})

    def test_the_browser_that_changed_its_password_is_not_locked_out(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        status, raw, hdrs = self._json_post(
            port, "/auth/login", {"email": "admin@example.com", "password": "AdminStrongPassword1!"})
        self.assertEqual(status, 200)
        session = hdrs.get_all("Set-Cookie")[0].split(";", 1)[0]
        status, raw, hdrs = self._json_post(
            port, "/auth/password",
            {"current_password": "AdminStrongPassword1!", "new_password": "AdminNewStrongPassword2!"},
            cookie=f"{session}; {self._device_cookie(hdrs)}", csrf=json.loads(raw)["csrf"])
        self.assertEqual(status, 200, raw)
        device = self._device_cookie(hdrs)
        self._fail_five_times(port, "admin@example.com")
        good = {"email": "admin@example.com", "password": "AdminNewStrongPassword2!"}
        self.assertEqual(self._json_post(port, "/auth/login", good)[0], 429)
        self.assertEqual(self._json_post(port, "/auth/login", good, cookie=device)[0], 200)

    def test_the_browser_that_reset_its_password_is_not_locked_out(self):
        server = self._start_server()
        admin = server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        _, token = server.account_store.create_reset_token(admin["id"], admin["id"])
        port = server.server_port
        status, raw, hdrs = self._json_post(
            port, "/auth/reset", {"token": token, "password": "AdminNewStrongPassword2!"})
        self.assertEqual(status, 200, raw)
        device = self._device_cookie(hdrs)
        self._fail_five_times(port, "admin@example.com")
        status, _, _ = self._json_post(
            port, "/auth/login", {"email": "admin@example.com", "password": "AdminNewStrongPassword2!"},
            cookie=device)
        self.assertEqual(status, 200)

    def test_one_browser_stays_known_to_each_account_that_signed_in_on_it(self):
        server = self._start_server()
        admin = server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        _, invite = server.account_store.create_invite(admin["id"], groups=["user"])
        server.account_store.signup_with_invite(invite, "m@example.com", "Member", "MemberStrongPass1!")
        port = server.server_port
        accounts = [("admin@example.com", "AdminStrongPassword1!"), ("m@example.com", "MemberStrongPass1!")]
        device = ""
        for email, password in accounts + accounts:
            status, _, hdrs = self._json_post(
                port, "/auth/login", {"email": email, "password": password}, cookie=device)
            self.assertEqual(status, 200)
            device = self._device_cookie(hdrs)
        self.assertEqual(len(device.split("~")), 2)
        for email, password in accounts:
            self._fail_five_times(port, email)
            status, _, _ = self._json_post(
                port, "/auth/login", {"email": email, "password": password}, cookie=device)
            self.assertEqual(status, 200, email)

    def _local_env(self, **extra):
        return {
            "REALMINUTE_AUTH_MODE": "local",
            "REALMINUTE_DATA_DIR": str(self.root / "bind"),
            "REALMINUTE_WEB_DIR": str(self.dist),
            **extra,
        }

    def test_local_mode_refuses_a_non_loopback_bind_without_the_opt_in(self):
        for trust_proxy in ("0", "1"):
            settings = teamserver.settings_from(self._local_env(REALMINUTE_TRUST_PROXY=trust_proxy))
            for host in ("0.0.0.0", ""):
                with self.assertRaisesRegex(ValueError, "REALMINUTE_ALLOW_PLAIN_HTTP"):
                    teamserver.build_server(settings, host, 0)

    def test_local_mode_opens_a_non_loopback_bind_with_the_opt_in(self):
        settings = teamserver.settings_from(self._local_env(REALMINUTE_ALLOW_PLAIN_HTTP="1"))
        server = teamserver.build_server(settings, "0.0.0.0", 0)
        self.addCleanup(server.account_store.close)
        self.addCleanup(server.server_close)
        self.assertEqual(server.server_address[0], "0.0.0.0")

    def test_proxy_mode_bind_needs_no_opt_in(self):
        settings = teamserver.settings_from({
            "REALMINUTE_PROXY_SECRET": "synthetic-proxy-secret-for-tests-only",
            "REALMINUTE_WEB_DIR": str(self.dist),
        })
        server = teamserver.build_server(settings, "0.0.0.0", 0)
        self.addCleanup(server.server_close)
        self.assertEqual(server.server_address[0], "0.0.0.0")

    def test_two_sessions_have_distinct_csrf_tokens(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        cookie1, csrf1, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")
        cookie2, csrf2, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")
        self.assertNotEqual(csrf1, csrf2)
        status, _, _ = self._json_post(port, "/logout", {"csrf": csrf2}, cookie=cookie1)
        self.assertEqual(status, 403)
        status, _, _ = self._json_post(port, "/logout", {"csrf": csrf1}, cookie=cookie1)
        self.assertEqual(status, 303)

    def test_suspended_and_deleted_members_are_reported_inactive(self):
        server = self._start_server()
        store = server.account_store
        admin = store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        ids = {}
        for name, group in (("kept", "user"), ("paused", "user"), ("gone", "user"), ("visitor", "guest")):
            _, invite = store.create_invite(admin["id"], groups=[group])
            ids[name] = store.signup_with_invite(invite, f"{name}@example.com", name, "MemberStrongPass1!")["id"]
        store.suspend_user(admin["id"], ids["paused"])
        store.suspend_user(admin["id"], ids["visitor"])
        store.delete_user(admin["id"], ids["gone"])
        self.assertEqual(set(web._INACTIVE()), {ids["paused"], ids["gone"]})
        self.assertEqual(web._NAMES()[ids["kept"]], "kept")
        store.reactivate_user(admin["id"], ids["paused"])
        self.assertEqual(set(web._INACTIVE()), {ids["gone"]})

    def test_suspending_or_deleting_a_member_ends_the_source_tools_already_running(self):
        server = self._start_server()
        store, port = server.account_store, server.server_port
        admin = store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        cookie, csrf, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")
        command = json.dumps([sys.executable, "-c", "pass"])

        class Upstream:
            supports_find_by_date = False

            async def search(self, query, limit=4):
                self.during()
                return [{"id": "d1", "title": "합성 자료", "snippet": "합성 내용"}]

        def search(ticket, during=lambda: None):
            upstream = Upstream()
            upstream.during = during
            session = source_tools.SourceToolSession(ticket, upstream=upstream)
            return asyncio.run(session.call("search", query="일정"))["status"]

        for action in ("suspend", "delete"):
            with self.subTest(action=action):
                people = []
                for name in ("target", "other"):
                    _, invite = store.create_invite(admin["id"], groups=["user"])
                    people.append(store.signup_with_invite(
                        invite, f"{action}-{name}@example.com", name, "MemberStrongPass1!")["id"])
                proofs = [reference_consent.make_proof(uid, ["opencode"], "once") for uid in people]
                tickets = [reference_consent.issue_ticket(self.rec_dir, proof, place="opencode", command=command)
                           for proof in proofs]
                self.assertEqual([search(ticket) for ticket in tickets], ["ok", "ok"])

                def end_account():
                    status, raw, _ = self._json_post(port, f"/auth/users/{people[0]}/{action}", {},
                                                     cookie=cookie, csrf=csrf)
                    self.assertEqual(status, 200, raw)

                with mock.patch.object(access, "_inactive", tuple):
                    self.assertEqual(search(tickets[0], end_account), "denied")
                    self.assertEqual([search(ticket) for ticket in tickets], ["denied", "ok"])
                self.assertIsNone(reference_consent.issue_ticket(self.rec_dir, proofs[0], place="opencode", command=command))

    def test_active_ws_closed_on_logout_reset_suspend_and_delete(self):
        server = self._start_server()
        admin = server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        _, inv = server.account_store.create_invite(admin["id"], groups=["user"])
        member = server.account_store.signup_with_invite(inv, "m@example.com", "Member", "MemberStrongPass1!")
        port = server.server_port
        admin_cookie, admin_csrf, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")

        c, csrf, _, _ = self._login(port, "m@example.com", "MemberStrongPass1!")
        ws = self._open_ws(port, c)
        self.addCleanup(ws.close)
        status, _, _ = self._json_post(port, "/logout", {"csrf": csrf}, cookie=c)
        self.assertEqual(status, 303)
        self.assertTrue(_wait_socket_closed(ws))

        c, csrf, _, _ = self._login(port, "m@example.com", "MemberStrongPass1!")
        ws = self._open_ws(port, c)
        self.addCleanup(ws.close)
        status, _, _ = self._json_post(port, "/auth/logout-all", {}, cookie=c, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertTrue(_wait_socket_closed(ws))

        c, _, _, _ = self._login(port, "m@example.com", "MemberStrongPass1!")
        ws = self._open_ws(port, c)
        self.addCleanup(ws.close)
        _, _, reset_token = server.account_store.request_reset("m@example.com")
        status, raw, _ = self._json_post(port, "/auth/reset",
                                         {"token": reset_token, "password": "MemberNewStrongPass2!"})
        self.assertEqual(status, 200, raw)
        self.assertTrue(_wait_socket_closed(ws))

        c, _, _, _ = self._login(port, "m@example.com", "MemberNewStrongPass2!")
        ws = self._open_ws(port, c)
        self.addCleanup(ws.close)
        status, _, _ = self._json_post(port, f"/auth/users/{member['id']}/suspend", {},
                                       cookie=admin_cookie, csrf=admin_csrf)
        self.assertEqual(status, 200)
        self.assertTrue(_wait_socket_closed(ws))

        status, _, _ = self._json_post(port, f"/auth/users/{member['id']}/reactivate", {},
                                       cookie=admin_cookie, csrf=admin_csrf)
        self.assertEqual(status, 200)
        c, _, _, _ = self._login(port, "m@example.com", "MemberNewStrongPass2!")
        ws = self._open_ws(port, c)
        self.addCleanup(ws.close)
        status, _, _ = self._json_post(port, f"/auth/users/{member['id']}/delete", {},
                                       cookie=admin_cookie, csrf=admin_csrf)
        self.assertEqual(status, 200)
        self.assertTrue(_wait_socket_closed(ws))

    def test_setup_returns_404_after_completion(self):
        server = self._start_server(allow_web_setup=True)
        _, setup_token = server.account_store.issue_setup_token()
        port = server.server_port
        self.assertEqual(self._req(port, "GET", "/setup")[0], 200)
        status, raw, _ = self._json_post(port, "/auth/setup", {
            "token": setup_token,
            "email": "first@example.com",
            "name": "First Admin",
            "password": "FirstAdminStrongPass1!",
        })
        self.assertEqual(status, 201, raw)
        self.assertEqual(self._req(port, "GET", "/setup")[0], 404)
        status, _, _ = self._json_post(port, "/auth/setup", {
            "token": setup_token,
            "email": "second@example.com",
            "name": "Second Admin",
            "password": "SecondAdminStrongPass1!",
        })
        self.assertEqual(status, 404)

    def test_proxy_mode_admin_cannot_read_other_users_meeting_body(self):
        secret = "synthetic-proxy-secret-for-tests-only"
        settings = teamserver.settings_from({
            "REALMINUTE_PROXY_SECRET": secret,
            "REALMINUTE_WEB_DIR": str(self.dist),
            "REALMINUTE_ADMIN_GROUPS": "admin",
        })
        server = teamserver.build_server(settings, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_port

        status, raw, _ = self._req(
            port, "POST", "/api/meetings/start",
            body=json.dumps({"prepare": True, "title": "Private", "time_zone": "Asia/Seoul"}).encode(),
            headers=[
                ("X-Requested-With", "XMLHttpRequest"),
                ("X-RealMinute-Proxy-Secret", secret),
                ("X-Auth-Request-User", "owner"),
                ("X-Auth-Request-Email", "owner@example.com"),
            ],
        )
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session_id"]

        status, _, _ = self._req(
            port, "GET", f"/api/meetings/session?id={sid}",
            headers=[
                ("X-RealMinute-Proxy-Secret", secret),
                ("X-Auth-Request-User", "admin-user"),
                ("X-Auth-Request-Email", "admin@example.com"),
                ("X-Auth-Request-Groups", "admin"),
            ],
        )
        self.assertIn(status, (403, 404))

    def test_invites_signup_enumeration_password_users_and_url_encoded_id(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        admin_cookie, admin_csrf, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")

        status, raw, _ = self._json_post(port, "/auth/invites", {"groups": ["user"]},
                                         cookie=admin_cookie, csrf=admin_csrf)
        self.assertEqual(status, 201, raw)
        inv = json.loads(raw)
        inv_id = inv["invite"]["id"]
        inv_token = inv["link"].split("#token=", 1)[1]

        status, raw, _ = self._req(port, "GET", "/auth/invites", cookie=admin_cookie)
        self.assertEqual(status, 200)
        self.assertTrue(any(item["id"] == inv_id for item in json.loads(raw)["invites"]))

        status, dup_raw, _ = self._json_post(port, "/auth/signup", {
            "token": inv_token, "email": "admin@example.com", "name": "Dup", "password": "DupStrongPassword1!",
        })
        status_bad, bad_raw, _ = self._json_post(port, "/auth/signup", {
            "token": "invalid-token", "email": "nobody@example.com", "name": "Bad", "password": "BadStrongPassword1!",
        })
        self.assertEqual(status, 400)
        self.assertEqual(status_bad, 400)
        self.assertEqual(json.loads(dup_raw)["error"], json.loads(bad_raw)["error"])

        status, raw, _ = self._json_post(port, "/auth/signup", {
            "token": inv_token, "email": "newuser@example.com", "name": "New User", "password": "NewUserStrongPass1!",
        })
        self.assertEqual(status, 201, raw)
        new_uid = json.loads(raw)["user"]["id"]

        _, del_raw, _ = self._json_post(port, "/auth/invites", {}, cookie=admin_cookie, csrf=admin_csrf)
        del_id = json.loads(del_raw)["invite"]["id"]
        status, _, _ = self._req(
            port, "DELETE", f"/auth/invites/{del_id}",
            origin=f"http://127.0.0.1:{port}", cookie=admin_cookie,
            headers=[("X-CSRF-Token", admin_csrf)],
        )
        self.assertEqual(status, 200)

        user_cookie, user_csrf, _, _ = self._login(port, "newuser@example.com", "NewUserStrongPass1!")
        self.assertEqual(self._req(port, "GET", "/auth/users", cookie=user_cookie)[0], 403)
        self.assertEqual(self._req(port, "GET", "/auth/invites", cookie=user_cookie)[0], 403)
        self.assertEqual(self._json_post(port, "/auth/invites", {}, cookie=user_cookie, csrf=user_csrf)[0], 403)

        status, raw, _ = self._req(port, "GET", "/auth/users", cookie=admin_cookie)
        self.assertEqual(status, 200)
        self.assertTrue(any(u["id"] == new_uid for u in json.loads(raw)["users"]))

        encoded_uid = new_uid.replace(":", "%3A")
        status, _, _ = self._json_post(port, f"/auth/users/{encoded_uid}/suspend", {},
                                       cookie=admin_cookie, csrf=admin_csrf)
        self.assertEqual(status, 200)
        status, _, _ = self._json_post(port, f"/auth/users/{encoded_uid}/reactivate", {},
                                       cookie=admin_cookie, csrf=admin_csrf)
        self.assertEqual(status, 200)

        user_cookie, user_csrf, _, _ = self._login(port, "newuser@example.com", "NewUserStrongPass1!")
        status, _, _ = self._json_post(port, "/auth/password", {
            "current_password": "NewUserStrongPass1!", "new_password": "ChangedStrongPass2!",
        }, cookie=user_cookie, csrf=user_csrf)
        self.assertEqual(status, 200)
        self.assertEqual(self._req(port, "GET", "/api/meetings/sessions", cookie=user_cookie)[0], 401)

    def test_xff_rightmost_cookie_strict_https_and_duplicate_headers(self):
        server = self._start_server(trust_proxy=True)
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port

        for i in range(5):
            status, _, _ = self._json_post(
                port, "/auth/login", {"email": "admin@example.com", "password": "wrong"},
                origin=f"https://127.0.0.1:{port}",
                headers=[("X-Forwarded-Proto", "https"), ("X-Forwarded-For", f"203.0.113.{i}, 198.51.100.7")],
            )
            self.assertEqual(status, 401)
        status, _, _ = self._json_post(
            port, "/auth/login", {"email": "admin@example.com", "password": "wrong"},
            origin=f"https://127.0.0.1:{port}",
            headers=[("X-Forwarded-Proto", "https"), ("X-Forwarded-For", "203.0.113.99, 198.51.100.7")],
        )
        self.assertEqual(status, 429)

        status, _, _ = self._json_post(
            port, "/auth/login", {"email": "admin@example.com", "password": "AdminStrongPassword1!"},
            origin=f"https://127.0.0.1:{port}",
            headers=[("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "http")],
        )
        self.assertEqual(status, 403)

        _, raw_tok = server.account_store.create_session(server.account_store.list_users()[0])
        status, _, _ = self._req(
            port, "GET", "/api/meetings/sessions",
            cookie=f"rm_session={raw_tok}",
            headers=[("X-Forwarded-Proto", "https")],
        )
        self.assertEqual(status, 401)

    def test_safe_next_body_errors_and_ws_caption_stream_isolation(self):
        self.assertEqual(teamserver._safe_next("/\\evil.com"), "/")
        self.assertEqual(teamserver._safe_next("/ok\r\nHeader: x"), "/")
        self.assertEqual(teamserver._safe_next("/meetings?tab=1"), "/meetings?tab=1")

        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        origin = f"http://127.0.0.1:{port}"

        status, _, _ = self._req(
            port, "POST", "/auth/login", body=b"{broken", origin=origin,
            headers=[("Content-Type", "application/json")],
        )
        self.assertEqual(status, 400)
        status, _, _ = self._req(
            port, "POST", "/auth/login", body=b"x" * (65 * 1024), origin=origin,
            headers=[("Content-Type", "application/json")],
        )
        self.assertEqual(status, 413)
        status, _, _ = self._req(
            port, "POST", "/auth/login", body=b"0\r\n\r\n", origin=origin,
            headers=[("Content-Type", "application/json"), ("Transfer-Encoding", "chunked")],
        )
        self.assertEqual(status, 400)

        from realminute import live
        cookie1, _, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")
        cookie2, _, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")
        ws1 = self._open_ws(port, cookie1)
        ws2 = self._open_ws(port, cookie2)
        self.addCleanup(ws1.close)
        self.addCleanup(ws2.close)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with live.HUB.lock:
                conns = list(live.HUB.conns)
            if len(conns) >= 2:
                break
            time.sleep(0.02)
        self.assertGreaterEqual(len(conns), 2)
        self.assertIsNotNone(conns[0].caption_stream)
        self.assertIsNotNone(conns[1].caption_stream)
        ws2.close()
        time.sleep(0.2)
        self.assertIsNotNone(conns[0].caption_stream)

    def test_short_xff_falls_back_to_socket_ip_and_duplicate_headers_rejected(self):
        env = {
            "REALMINUTE_AUTH_MODE": "local",
            "REALMINUTE_DATA_DIR": str(self.root / "xff"),
            "REALMINUTE_WEB_DIR": str(self.dist),
            "REALMINUTE_TRUST_PROXY": "1",
            "REALMINUTE_TRUST_PROXY_HOPS": "2",
        }
        settings = teamserver.settings_from(env)
        server = teamserver.build_server(settings, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_port

        class _FakeHandler:
            client_address = ("198.51.100.7", 40000)

            def __init__(self, xff_values):
                self.headers = type("_H", (), {
                    "get_all": lambda _self, name: xff_values if name == "X-Forwarded-For" else [],
                })()

        self.assertEqual(teamserver._client_ip(_FakeHandler(["203.0.113.99"]), True, hops=2), "198.51.100.7")
        self.assertEqual(teamserver._client_ip(_FakeHandler(["10.0.0.1, 203.0.113.10, 10.0.0.2"]), True, hops=2),
                         "203.0.113.10")

        for extra_headers in (
            f"X-Forwarded-For: 203.0.113.1\r\nX-Forwarded-For: 203.0.113.2\r\n",
            "Content-Length: 2\r\nContent-Length: 2\r\n",
            "Transfer-Encoding: chunked\r\nTransfer-Encoding: identity\r\n",
        ):
            raw = (
                f"POST /auth/login HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Origin: http://127.0.0.1:{port}\r\n"
                "Content-Type: application/json\r\n"
                f"{extra_headers}"
                "Connection: close\r\n\r\n{}"
            ).encode("latin-1")
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(raw)
                resp = b""
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    resp += chunk
            self.assertTrue(resp.startswith(b"HTTP/1.0 400 ") or resp.startswith(b"HTTP/1.1 400 "),
                            f"Expected 400 for {extra_headers!r}, got {resp[:40]!r}")

    def test_stale_csrf_is_marked_and_the_session_hands_out_the_current_token(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        origin = f"http://127.0.0.1:{port}"
        _, old_csrf, user, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")
        cookie, csrf, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")

        def upload(token: str, sent_cookie: str, *, xhr: bool = True, size: int = 8 * 1024 * 1024):
            headers = [("Content-Type", "application/octet-stream"), ("X-CSRF-Token", token)]
            if xhr:
                headers.append(("X-Requested-With", "XMLHttpRequest"))
            return self._req(port, "POST", "/api/meetings/chunk?session_id=missing&seq=1",
                             body=b"a" * size, cookie=sent_cookie, origin=origin, headers=headers)

        status, raw, _ = upload(old_csrf, cookie)
        self.assertEqual((status, json.loads(raw).get("block")), (403, "csrf-stale"), raw)
        status, raw, _ = upload(csrf, cookie, xhr=False, size=1)
        self.assertEqual((status, json.loads(raw).get("block")), (403, None), raw)
        self.assertEqual(upload(old_csrf, "", size=1)[0], 401)

        status, raw, _ = self._json_post(port, "/auth/logout-all", {}, cookie=cookie, csrf=old_csrf)
        self.assertEqual((status, json.loads(raw).get("block")), (403, "csrf-stale"), raw)

        status, raw, headers = self._req(port, "GET", "/auth/session", cookie=cookie)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw), {"ok": True, "user": user["id"], "csrf": csrf})
        self.assertIn("no-store", headers.get("Cache-Control"))
        self.assertEqual(self._req(port, "GET", "/auth/session")[0], 401)
        _, page, _ = self._req(port, "GET", "/", cookie=cookie)
        self.assertIn(f'data-user-id="{user["id"]}"', page)

    def test_meetings_csrf_enforced_and_html_login_redirect_and_auth_pages(self):
        server = self._start_server()
        server.account_store.bootstrap_admin("admin@example.com", "Admin", "AdminStrongPassword1!")
        port = server.server_port
        origin = f"http://127.0.0.1:{port}"

        status, _, headers = self._req(port, "GET", "/", headers=[("Accept", "text/html")])
        self.assertEqual(status, 303)
        self.assertEqual(dict(headers).get("Location"), "/login?next=/")

        status, _, _ = self._req(port, "GET", "/", headers=[("Accept", "application/json")])
        self.assertEqual(status, 401)

        status, _, _ = self._req(port, "GET", "/static/app/meetings-app.js", headers=[("Accept", "text/html")])
        self.assertEqual(status, 401)

        for path in ("/login", "/signup", "/reset"):
            status, body, _ = self._req(port, "GET", path)
            self.assertEqual(status, 200)
            text = body if isinstance(body, str) else body.decode("utf-8")
            self.assertNotIn("/static/app/", text)
            self.assertIn(f'data-auth-screen="{path[1:]}"', text)

        cookie, csrf, _, _ = self._login(port, "admin@example.com", "AdminStrongPassword1!")
        status, admin_html, _ = self._req(port, "GET", "/", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('data-admin="1"', admin_html)
        self.assertIn('data-auth-mode="local"', admin_html)

        _, inv_raw, _ = self._json_post(port, "/auth/invites", {"groups": ["user"]}, cookie=cookie, csrf=csrf)
        inv_token = json.loads(inv_raw)["link"].split("#token=", 1)[1]
        status, _, _ = self._json_post(port, "/auth/signup", {
            "token": inv_token,
            "email": "member@example.com",
            "name": "Member",
            "password": "MemberStrongPassword1!",
        })
        self.assertEqual(status, 201)
        member_cookie, member_csrf, _, _ = self._login(port, "member@example.com", "MemberStrongPassword1!")
        status, member_html, _ = self._req(port, "GET", "/", cookie=member_cookie)
        self.assertEqual(status, 200)
        self.assertIn('data-admin="0"', member_html)
        self.assertEqual(self._req(port, "GET", "/auth/users", cookie=member_cookie)[0], 403)
        self.assertEqual(self._req(port, "GET", "/auth/invites", cookie=member_cookie)[0], 403)
        self.assertEqual(self._json_post(port, "/auth/invites", {"groups": ["user"]},
                                         cookie=member_cookie, csrf=member_csrf)[0], 403)
        status, _, _ = self._req(
            port, "POST", "/api/meetings/start",
            body=json.dumps({"prepare": True, "title": "No CSRF", "time_zone": "Asia/Seoul"}).encode(),
            cookie=cookie, origin=origin,
            headers=[("Content-Type", "application/json"), ("X-Requested-With", "XMLHttpRequest")],
        )
        self.assertEqual(status, 403)

        status, _, _ = self._req(
            port, "POST", "/api/meetings/start",
            body=json.dumps({"prepare": True, "title": "Wrong CSRF", "time_zone": "Asia/Seoul"}).encode(),
            cookie=cookie, origin=origin,
            headers=[("Content-Type", "application/json"), ("X-Requested-With", "XMLHttpRequest"),
                     ("X-CSRF-Token", "wrong-token")],
        )
        self.assertEqual(status, 403)

        status, raw, _ = self._req(
            port, "POST", "/api/meetings/start",
            body=json.dumps({"prepare": True, "title": "Valid CSRF", "time_zone": "Asia/Seoul"}).encode(),
            cookie=cookie, origin=origin,
            headers=[("Content-Type", "application/json"), ("X-Requested-With", "XMLHttpRequest"),
                     ("X-CSRF-Token", csrf)],
        )
        self.assertEqual(status, 200, raw)

        status, _, headers = self._req(
            port, "POST", "/logout", body=b"", origin=origin,
            headers=[("Content-Type", "application/x-www-form-urlencoded")],
        )
        self.assertEqual(status, 303)
        self.assertEqual(dict(headers).get("Location"), "/login")

        status, _, _ = self._req(
            port, "POST", "/logout", body=b"", origin="https://evil.example",
            headers=[("Content-Type", "application/x-www-form-urlencoded")],
        )
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
