import base64
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import quote

import test_personal_devices_rm2 as rm2
import test_personal_devices_segments as segments
import test_phone_resume_contract as resume
from realminute import access, fileio, vault
from realminute.job import JobStore
from realminute.personal_devices import PersonalDevices
from realminute.solo import PhoneHandler
from realminute.solo_phone import _WEB_GET, _WEB_POST

HOST = segments.PHONE_HOST
SECRET_TITLE = "PC에만 두는 가상 회의"
OPEN_TITLE = "휴대폰에 보이는 가상 회의"


class Socket:
    def __init__(self, test, cookie):
        raw = socket.create_connection(("127.0.0.1", test.phone_port), timeout=10)
        self.sock = ssl._create_unverified_context().wrap_socket(raw)
        host = f"{HOST}:{test.phone_port}"
        self.sock.sendall((
            f"GET /api/meetings/ws HTTP/1.1\r\nHost: {host}\r\nOrigin: https://{host}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\n"
            f"Cookie: {cookie}\r\n\r\n").encode())
        self.buffer = b""
        head = self._take(b"\r\n\r\n")
        self.status = int(head.split()[1])

    def _take(self, until):
        while (len(self.buffer) < until) if isinstance(until, int) else (until not in self.buffer):
            data = self.sock.recv(65536)
            if not data:
                raise EOFError
            self.buffer += data
        size = until if isinstance(until, int) else self.buffer.index(until) + len(until)
        taken, self.buffer = self.buffer[:size], self.buffer[size:]
        return taken

    def messages(self, seconds=1.5):
        found = []
        self.sock.settimeout(seconds)
        try:
            while True:
                head = self._take(2)
                size = head[1] & 0x7F
                if size > 125:
                    size = struct.unpack(">H" if size == 126 else ">Q", self._take(2 if size == 126 else 8))[0]
                payload = self._take(size)
                if head[0] & 0x0F == 1:
                    found.append(json.dumps(json.loads(payload), ensure_ascii=False))
        except (EOFError, OSError):
            return found

    def close(self):
        self.sock.close()


def readable(raw):
    try:
        return json.dumps(json.loads(raw), ensure_ascii=False)
    except ValueError:
        return raw.decode("utf-8", "replace")


class PhoneWebTests(unittest.TestCase):
    setUp = segments.SegmentUploadLiveTests.setUp
    _stop_server = segments.SegmentUploadLiveTests._stop_server
    _pc_api = segments.SegmentUploadLiveTests._pc_api
    _phone_req = segments.SegmentUploadLiveTests._phone_req
    _pair_phone = segments.SegmentUploadLiveTests._pair_phone
    _restart = resume.PairingAndRecordingSurviveRestart._restart

    def _web(self, method, path, *, cookie="", body=None, headers=None, xhr=True):
        conn = http.client.HTTPSConnection(
            "127.0.0.1", self.phone_port, timeout=15, context=ssl._create_unverified_context())
        host = f"{HOST}:{self.phone_port}"
        sent = {"Host": host, "Origin": f"https://{host}", "Cookie": cookie, **(headers or {})}
        if xhr:
            sent["X-Requested-With"] = "XMLHttpRequest"
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            sent.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=body, headers=sent)
        reply = conn.getresponse()
        raw = reply.read()
        conn.close()
        return reply.status, reply.headers, raw

    def _exchange(self, phone, **changes):
        headers = {"Authorization": f"Bearer {changes.get('token', phone['token'])}",
                   "X-Device-Id": changes.get("device_id", phone["device_id"])}
        return self._web("POST", "/mobile/web/session", headers=headers, xhr=changes.get("xhr", True))

    def _cookie(self, phone):
        status, headers, body = self._exchange(phone)
        self.assertEqual(status, 200, body)
        flags = headers["Set-Cookie"]
        for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, flags)
        return flags.split(";", 1)[0]

    def _meeting(self, title):
        status, started = self._pc_api("POST", "/api/meetings/start", {"title": title, "mime_type": "audio/webm"})
        self.assertEqual(status, 200, started)
        sid = started["session_id"]
        self._pc_api("POST", "/api/meetings/memo", {"session_id": sid, "memo": f"{title}의 메모"})
        return sid

    def _stop(self, sid):
        status, reply = self._pc_api("POST", "/api/meetings/stop", {"session_id": sid, "chunk_total": 0})
        self.assertEqual(status, 200, reply)

    def _keep_on_pc(self, sid):
        status, reply = self._pc_api(
            "POST", "/api/personal-devices", {"action": "visibility", "session_id": sid, "pc_only": True})
        self.assertEqual(status, 200, reply)

    def _revoke(self, phone):
        status, reply = self._pc_api(
            "POST", "/api/personal-devices", {"action": "revoke", "device_id": phone["device_id"]})
        self.assertEqual(status, 200, reply)

    def _screen(self, cookie):
        return [self._web("GET", path, cookie=cookie)[0] for path in ("/", "/api/meetings/sessions")]

    def _pc_raw(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.pc_port, timeout=15)
        host = f"127.0.0.1:{self.pc_port}"
        sent = {"Host": host, "Origin": f"http://{host}", "Cookie": self.pc_cookie,
                "X-Requested-With": "XMLHttpRequest", **(headers or {})}
        if body is not None:
            body = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=sent)
        reply = conn.getresponse()
        raw = reply.read()
        conn.close()
        return reply.status, reply.headers, raw

    def _uploaded(self, title):
        status, reply = self._pc_api(
            "POST", f"/api/meetings/upload?title={quote(title)}&mime_type=audio/wav",
            {"audio_b64": base64.b64encode(
                segments.wav_header_unknown_len() + segments.make_pcm_seconds(1)).decode()})
        self.assertEqual(status, 200, reply)
        return reply["session_id"]

    def test_the_phone_reads_what_the_pc_reads_until_the_meeting_is_kept_on_the_pc(self):
        sid = self._uploaded(OPEN_TITLE)
        folder = self.work / "data" / "recordings" / sid
        (folder / "minutes" / "v1").mkdir(parents=True)
        (folder / "minutes" / "v1" / "minutes.md").write_text("# 가상 회의록\n", encoding="utf-8")
        (folder / "minutes" / "index.json").write_text('{"current_version": 1}')
        (folder / "transcription_bundle.json").write_text(json.dumps(
            {"segments": [{"speaker": "spk_0", "start": 0, "end": 1, "text": "가상 발언"}]}))
        (folder / "meeting_input_bundle.md").write_text("가상 녹취", encoding="utf-8")
        (folder / "chat").mkdir(exist_ok=True)
        (folder / "chat" / "messages.jsonl").write_text(
            json.dumps({"role": "user", "text": "가상 질문", "ts": "2026-01-01T00:00:00Z"}) + "\n")
        store = JobStore(self.work / "data" / "recordings" / "_jobs")
        store.create("job-reads", sid, "minutes", {})
        store.update("job-reads", stage="awaiting_answer")
        cookie = self._cookie(self._pair_phone())
        paths = [f"/api/meetings/{name}?session_id={quote(sid)}" for name in (
            "minutes/html", "transcript/segments", "transcript/download", "audio", "compare", "chat", "pending")]
        for path in paths:
            with self.subTest(path=path):
                pc = self._pc_raw("GET", path)
                phone = self._web("GET", path, cookie=cookie)
                self.assertEqual(pc[0], 200, pc[2])
                self.assertEqual((phone[0], phone[2]), (pc[0], pc[2]))
        ranged = self._web("GET", paths[3], cookie=cookie, headers={"Range": "bytes=4-7"})
        self.assertEqual((ranged[0], len(ranged[2])), (206, 4))

        self._keep_on_pc(sid)
        for path in paths:
            with self.subTest(kept=path):
                status, _, body = self._web("GET", path, cookie=cookie)
                self.assertEqual(status, 404, body)
                self.assertEqual(json.loads(body)["error"], "녹음 세션을 찾을 수 없습니다.")

    def test_a_phone_cannot_name_a_file_on_the_pc(self):
        sid = self._uploaded(OPEN_TITLE)
        cookie = self._cookie(self._pair_phone())
        note = self.work / "note.txt"
        note.write_text("가상 자료", encoding="utf-8")
        named = {"extra_paths": [str(note)], "extra_paths_note": "가상 설명"}
        requests = (
            ("/api/meetings/upload?title=x&mime_type=audio/wav",
             {"audio_b64": base64.b64encode(segments.wav_header_unknown_len() + bytes(32000)).decode(), **named}),
            ("/api/meetings/transcribe", {"session_id": sid, **named}),
        )
        for path, body in requests:
            with self.subTest(path=path.split("?")[0]):
                before = self._everything_stored()
                status, _, raw = self._web("POST", path, cookie=cookie, body=body)
                self.assertEqual(status, 400, raw)
                self.assertIn("파일 경로", json.loads(raw)["error"])
                self.assertEqual(self._everything_stored(), before)
        for path, body in requests:
            with self.subTest(pc=path.split("?")[0]):
                status, reply = self._pc_api("POST", path, body)
                self.assertIn(status, (200, 202), reply)
                stored = self.work / "data" / "recordings" / reply.get("session_id", sid) / "inputs"
                self.assertIn(str(note), json.loads((stored / "extra_paths.json").read_text())["paths"])

    def _page_offers_the_phone(self):
        status, _, page = self._pc_raw("GET", "/")
        self.assertEqual(status, 200)
        return b"data-phone-link" in page

    def _assert_no_direct_connection(self, phone, cookie):
        for attempt in (lambda: self._screen(cookie), lambda: self._exchange(phone),
                        lambda: self._phone_req("POST", "/mobile/pair", {"code": "0"})):
            with self.assertRaises(ConnectionRefusedError):
                attempt()
        for action in ("qr", "pair"):
            status, reply = self._pc_api("POST", "/api/personal-devices", {"action": action})
            self.assertEqual(status, 403, reply)
        self.assertFalse(self._page_offers_the_phone())

    def test_a_shared_pc_refuses_the_direct_listener_even_to_a_paired_phone(self):
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        self.process.args.append("--shared-pc")
        self._restart()
        self._assert_no_direct_connection(phone, cookie)

    def test_a_shared_pc_starts_no_automatic_listener_even_when_one_was_left_on(self):
        args = self.process.args
        python, script, rest = args[0], args[1], args[2:args.index("--device-listener")]
        loopback_network = (
            "import ipaddress, runpy, sys\n"
            f"sys.path.insert(0, {str(segments.ROOT / 'server' / 'src')!r})\n"
            "from realminute import phone_tls\n"
            "phone_tls.interfaces = lambda: []\n"
            "phone_tls.select = lambda rows: ipaddress.IPv4Interface('127.0.0.1/8')\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        args[:] = [python, "-c", loopback_network, script, *rest]
        for module in (segments, sys.modules[__name__]):
            name = "PHONE_HOST" if module is segments else "HOST"
            patched = mock.patch.object(module, name, "127.0.0.1")
            patched.start()
            self.addCleanup(patched.stop)
        self._restart()
        status, ticket = self._pc_api("POST", "/api/personal-devices", {"action": "qr"})
        self.assertEqual(status, 200, ticket)
        _, _, port, _, code, _ = ticket["qr"].split("|")
        self.phone_port = int(port)
        key = segments.ec.generate_private_key(segments.ec.SECP256R1())
        status, paired = self._phone_req("POST", "/mobile/pair", {"code": code, "device_pub": key.public_key().public_bytes(
            segments.serialization.Encoding.X962, segments.serialization.PublicFormat.UncompressedPoint).hex()})
        self.assertEqual(status, 200, paired)
        phone = {"device_id": paired["device_id"], "token": paired["session_token"]}
        cookie = self._cookie(phone)
        self.assertEqual(self._screen(cookie), [200, 200])
        self.assertTrue(self._page_offers_the_phone())

        args.append("--shared-pc")
        self._restart()
        self.assertTrue(vault.load(self.work / "data")["listener_enabled"])
        self._assert_no_direct_connection(phone, cookie)

    def test_a_paired_phone_opens_the_screen_and_writes(self):
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        status, headers, page = self._web("GET", "/", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"/meetings-app.js", page)
        for flag in (b"data-phone-link", b"data-onboarding", b"data-developer"):
            self.assertNotIn(flag, page)
        features = re.search(rb'data-features="([^"]*)"', page)[1].split()
        self.assertNotIn(b"backup", features)

        status, _, body = self._web("POST", "/api/meetings/start", cookie=cookie,
                                    body={"title": OPEN_TITLE, "mime_type": "audio/webm"})
        self.assertEqual(status, 200, body)
        sid = json.loads(body)["session_id"]
        status, _, body = self._web("POST", "/api/meetings/memo", cookie=cookie,
                                    body={"session_id": sid, "memo": "휴대폰에서 적은 메모"})
        self.assertEqual(status, 200, body)
        status, _, body = self._web("GET", f"/api/meetings/session?id={quote(sid)}", cookie=cookie)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["session"]["title"], OPEN_TITLE)
        status, _, body = self._web("GET", "/api/meetings/intake-key", cookie=cookie)
        self.assertEqual(json.loads(body), {"ok": True, "enabled": False})

    def test_no_cookie_a_pc_cookie_or_a_made_up_one_gets_nothing(self):
        phone = self._pair_phone()
        good = self._cookie(phone)
        self.assertEqual(self._screen(""), [404, 404])
        self.assertEqual(self._screen(self.pc_cookie), [404, 404])
        self.assertEqual(self._screen(f"rm_phone={phone['device_id']}.forged"), [401, 401])
        self.assertEqual(self._screen(f"rm_phone={phone['device_id']}.{phone['token']}"), [401, 401])
        self.assertEqual(self._screen(good), [200, 200])

    def test_only_the_device_itself_can_trade_its_token(self):
        first, second = self._pair_phone(), self._pair_phone()
        self.assertEqual(self._exchange(first, token=second["token"])[0], 401)
        self.assertEqual(self._exchange(first, token="forged")[0], 401)
        self.assertEqual(self._exchange(first, device_id="0" * 32)[0], 401)
        self.assertEqual(self._web("POST", "/mobile/web/session")[0], 401)
        self.assertEqual(self._exchange(first, xhr=False)[0], 403)
        cookie = self._cookie(second)
        moved = f"rm_phone={first['device_id']}.{cookie.partition('.')[2]}"
        self.assertEqual(self._screen(moved), [401, 401])

    def test_a_newer_web_session_replaces_the_older_one(self):
        phone = self._pair_phone()
        older, newer = self._cookie(phone), self._cookie(phone)
        self.assertEqual(self._screen(older), [401, 401])
        self.assertEqual(self._screen(newer), [200, 200])

    def test_revoking_one_phone_ends_its_screen_and_open_line_but_not_the_others(self):
        sid = self._meeting(OPEN_TITLE)
        first, second = self._pair_phone(), self._pair_phone()
        cookie, other = self._cookie(first), self._cookie(second)
        line, kept = Socket(self, cookie), Socket(self, other)
        self.addCleanup(line.close)
        self.addCleanup(kept.close)
        self.assertEqual((line.status, kept.status), (101, 101))
        line.messages(), kept.messages()

        self._revoke(first)

        self.assertEqual(self._screen(cookie), [401, 401])
        self.assertEqual(self._exchange(first)[0], 401)
        self.assertEqual(Socket(self, cookie).status, 401)
        self._stop(sid)
        self.assertNotIn(sid, "".join(line.messages()))
        self.assertIn(sid, "".join(kept.messages()))
        self.assertEqual(self._screen(other), [200, 200])

    def test_a_changed_pc_account_ends_the_screen(self):
        cookie = self._cookie(self._pair_phone())
        (self.work / "data" / "recording-scope").write_text(secrets.token_hex(32), encoding="ascii")
        self.assertEqual(self._screen(cookie), [401, 401])

    def test_turning_sign_in_on_closes_the_screen_at_once_and_after_restart(self):
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        conn = http.client.HTTPConnection("127.0.0.1", self.pc_port, timeout=10)
        host = f"127.0.0.1:{self.pc_port}"
        conn.request("GET", "/", headers={"Host": host, "Cookie": self.pc_cookie})
        csrf = re.search(rb'data-logout-csrf="([^"]+)"', conn.getresponse().read())[1].decode()
        conn.request("POST", "/api/access", body=json.dumps({
            "action": "admin", "email": "owner@example.com", "name": "가상 관리자",
            "password": "virtual-password-1"}), headers={
                "Host": host, "Origin": f"http://{host}", "Cookie": self.pc_cookie,
                "Content-Type": "application/json", "X-CSRF-Token": csrf})
        reply = conn.getresponse()
        self.assertEqual(reply.status, 200, reply.read())
        conn.close()

        self.assertEqual(self._screen(cookie), [503, 503])
        self.assertEqual(self._exchange(phone)[0], 503)

        self._restart()
        with self.assertRaises(ConnectionRefusedError):
            self._screen(cookie)

    def test_other_addresses_and_unsigned_writes_are_refused(self):
        cookie = self._cookie(self._pair_phone())
        for headers in ({"Host": "attacker.example"}, {"Origin": "https://attacker.example"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
                        {"X-Forwarded-Proto": "https"}):
            self.assertEqual(self._web("GET", "/", cookie=cookie, headers=headers)[0], 403, headers)
        status, _, _ = self._web("POST", "/api/meetings/start", cookie=cookie, xhr=False,
                                 body={"title": OPEN_TITLE, "mime_type": "audio/webm"})
        self.assertEqual(status, 403)

    def test_pc_settings_stay_closed(self):
        cookie = self._cookie(self._pair_phone())
        for path in ("/api/personal-devices", "/api/access", "/api/onboarding", "/api/authoring",
                     "/api/ai-keys", "/api/database", "/api/database/test", "/api/wiki-folder", "/api/ai-tools",
                     "/api/backup", "/api/backup/status", "/api/meetings/developer",
                     "/api/meetings/offline-worker.js", "/api/meetings/access", "/launch", "/login", "/healthz"):
            for method in ("GET", "POST"):
                status = self._web(method, path, cookie=cookie, body={} if method == "POST" else None)[0]
                self.assertEqual(status, 404, (method, path))
        status, _, _ = self._web("POST", "/api/meetings/authoring-choices", cookie=cookie, body={})
        self.assertEqual(status, 404)
        status, _, body = self._web("GET", "/api/meetings/authoring-choices", cookie=cookie)
        self.assertNotIn("settings", json.loads(body))

    def test_logging_out_ends_the_web_session(self):
        cookie = self._cookie(self._pair_phone())
        page = self._web("GET", "/", cookie=cookie)[2]
        csrf = re.search(rb'data-logout-csrf="([^"]+)"', page)[1].decode()
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        self.assertEqual(self._web("POST", "/logout", cookie=cookie, body=b"csrf=forged", headers=form)[0], 403)
        status, headers, _ = self._web("POST", "/logout", cookie=cookie, body=f"csrf={csrf}".encode(), headers=form)
        self.assertEqual(status, 303)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(self._screen(cookie), [401, 401])

    def test_highlights_on_pc_and_paired_web_share_only_visible_meetings(self):
        sid = self._meeting(OPEN_TITLE)
        self._stop(sid)
        path = self.work / "data" / "recordings" / sid / "transcription_bundle.json"
        fileio.write_session_text(path, json.dumps({"segments": [{"text": "일정 검토"}]}))
        cookie = self._cookie(self._pair_phone())
        read = f"/api/meetings/transcript/segments?session_id={quote(sid)}"
        route = "/api/meetings/transcript/highlight"
        body = {"session_id": sid, "index": 0, "highlight": True}
        self.assertGreaterEqual(self._web("POST", route, body=body)[0], 400)
        for device in ("pc", "phone"):
            for on in (True, False):
                with self.subTest(device=device, on=on):
                    body["highlight"] = on
                    if device == "pc":
                        status = self._pc_api("POST", route, body)[0]
                    else:
                        status = self._web("POST", route, cookie=cookie, body=body)[0]
                    self.assertEqual(status, 200)
                    expected = [0] if on else []
                    self.assertEqual(self._pc_api("GET", read)[1]["highlights"], expected)
                    self.assertEqual(json.loads(self._web("GET", read, cookie=cookie)[2])["highlights"], expected)
        body["highlight"] = True
        self.assertEqual(self._web("POST", route, cookie=cookie, body=body, xhr=False)[0], 403)
        self._keep_on_pc(sid)
        self.assertEqual(self._web("POST", route, cookie=cookie, body=body)[0], 404)
        self.assertEqual(self._pc_api("GET", read)[1]["highlights"], [])

    def test_a_meeting_kept_on_the_pc_never_reaches_the_phone(self):
        secret, shown = self._meeting(SECRET_TITLE), self._meeting(OPEN_TITLE)
        cookie = self._cookie(self._pair_phone())
        line = Socket(self, cookie)
        self.addCleanup(line.close)
        self.assertIn(secret, "".join(line.messages()))
        self._keep_on_pc(secret)

        def clean(reply, where):
            text = readable(reply[2])
            self.assertNotIn(SECRET_TITLE, text, where)
            return text

        for query in ("", "?limit=30", "?status=all&limit=30", "?q=" + quote("가상"), "?sort=date_asc"):
            reply = self._web("GET", "/api/meetings/sessions" + query, cookie=cookie)
            self.assertIn(OPEN_TITLE, clean(reply, query), query)
        for path in _WEB_GET - {"/api/meetings/ws", "/api/meetings/sessions"}:
            query = f"?session_id={quote(secret)}&id={quote(secret)}&track_id={quote(secret)}"
            clean(self._web("GET", path + query, cookie=cookie), path)
        facets = json.loads(self._web("GET", "/api/meetings/facets", cookie=cookie)[2])
        self.assertEqual((facets["projects"], facets["participants"], facets["kinds"]),
                         ([], [], {"project": 0, "ops": 0}))
        self.assertNotIn("presence", json.loads(self._web("GET", "/api/meetings/live", cookie=cookie)[2]))
        status, _, body = self._web("GET", f"/api/meetings/session?id={quote(secret)}&device_receipts=1", cookie=cookie)
        self.assertEqual(status, 404, body)
        for path in _WEB_POST:
            reply = self._web("POST", f"{path}?session_id={quote(secret)}", cookie=cookie,
                              body={"session_id": secret, "memo": "덮어쓰기", "title": "덮어쓰기"})
            clean(reply, path)
            if path != "/api/meetings/start":
                self.assertGreaterEqual(reply[0], 400, (path, reply[2]))
        clean(self._web("DELETE", f"/api/meetings/attachment?session_id={quote(secret)}&attachment_id=a",
                        cookie=cookie, body={"session_id": secret}), "delete attachment")

        fresh = Socket(self, cookie)
        self.addCleanup(fresh.close)
        hello = "".join(fresh.messages())
        self.assertIn(shown, hello)
        self.assertNotIn(secret, hello)
        self._stop(secret), self._stop(shown)
        heard = "".join(line.messages())
        self.assertIn(shown, heard)
        self.assertNotIn(secret, heard)
        status, listed = self._pc_api("GET", "/api/meetings/sessions")
        self.assertIn(SECRET_TITLE, [row["title"] for row in listed["sessions"]])

    def _revoked_mid_body(self, phone, path, cookie, body, content_type="application/json"):
        host = f"{HOST}:{self.phone_port}"
        sock = ssl._create_unverified_context().wrap_socket(
            socket.create_connection(("127.0.0.1", self.phone_port), timeout=20))
        self.addCleanup(sock.close)
        sock.sendall((
            f"POST {path} HTTP/1.1\r\nHost: {host}\r\nOrigin: https://{host}\r\nCookie: {cookie}\r\n"
            f"X-Requested-With: XMLHttpRequest\r\nContent-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body[:len(body) // 2])
        time.sleep(0.5)
        self._revoke(phone)
        sock.sendall(body[len(body) // 2:])
        reply = b""
        while b"\r\n" not in reply:
            data = sock.recv(65536)
            if not data:
                break
            reply += data
        return int(reply.split()[1])

    def _everything_stored(self):
        root = self.work / "data" / "recordings"
        return sorted((path.relative_to(root).as_posix(), path.read_bytes())
                      for path in root.rglob("*") if path.is_file() and path.suffix != ".lock")

    def test_a_revocation_while_the_body_arrives_stores_nothing(self):
        sid = self._meeting(OPEN_TITLE)
        marker = "해제 뒤에 도착한 글"
        for path, body, kind in (
                ("/api/meetings/memo", json.dumps({"session_id": sid, "memo": marker}).encode(), "application/json"),
                ("/api/meetings/start", json.dumps({"title": marker, "mime_type": "audio/webm"}).encode(),
                 "application/json"),
                (f"/api/meetings/upload?title=x&mime_type=audio/wav&upload_key={'0' * 8}-0000-4000-8000-{'0' * 12}",
                 marker.encode() * 100, "audio/wav"),
                (f"/api/meetings/attachment?session_id={quote(sid)}&filename=late.txt",
                 marker.encode() * 100, "application/octet-stream")):
            with self.subTest(path=path.split("?")[0]):
                phone = self._pair_phone()
                cookie = self._cookie(phone)
                before = self._everything_stored()
                self.assertEqual(self._revoked_mid_body(phone, path, cookie, body, kind), 401)
                self.assertEqual(self._everything_stored(), before)

    def test_start_cannot_reach_a_meeting_kept_on_the_pc(self):
        secret = self._meeting(SECRET_TITLE)
        status, prepared = self._pc_api("POST", "/api/meetings/start", {
            "title": SECRET_TITLE + " 준비", "prepare": True, "mime_type": "audio/webm"})
        self.assertEqual(status, 200, prepared)
        cookie = self._cookie(self._pair_phone())
        device_key = secrets.token_hex(16)
        principal = json.loads(self._web("GET", "/api/meetings/device-profile", cookie=cookie)[2])["principal"]
        body = {"title": OPEN_TITLE, "mime_type": "audio/webm", "device_recording_key": device_key,
                "device_principal": principal}
        status, _, raw = self._web("POST", "/api/meetings/start", cookie=cookie, body=body)
        self.assertEqual(status, 200, raw)
        bound = json.loads(raw)["session_id"]
        for sid in (secret, prepared["session_id"], bound):
            self._keep_on_pc(sid)

        again = self._web("POST", "/api/meetings/start", cookie=cookie, body=body)
        self.assertEqual(again[0], 404, again[2])
        before = self._everything_stored()
        spare = self._web("POST", "/api/meetings/start", cookie=cookie,
                          body={"backup_of": secret, "mime_type": "audio/webm"})
        self.assertEqual(spare[0], 404, spare[2])
        self.assertEqual(self._everything_stored(), before)
        adopted = self._web("POST", "/api/meetings/start", cookie=cookie, body={
            "title": OPEN_TITLE, "prepared_session_id": prepared["session_id"], "mime_type": "audio/webm"})
        self.assertNotIn(SECRET_TITLE, readable(adopted[2]))
        self.assertNotEqual(json.loads(adopted[2]).get("session_id"), prepared["session_id"])

    def test_an_answer_cannot_reach_a_job_of_a_meeting_kept_on_the_pc(self):
        secret = self._meeting(SECRET_TITLE)
        store = JobStore(self.work / "data" / "recordings" / "_jobs")
        store.create("job-asks", secret, "minutes", {})
        store.update("job-asks", stage="awaiting_answer")
        cookie = self._cookie(self._pair_phone())
        self._keep_on_pc(secret)
        status, _, raw = self._web("POST", "/api/meetings/answer", cookie=cookie, body={
            "job_id": "job-asks", "answers": [{"id": "q1", "answer": "덮어쓰기"}]})
        self.assertEqual(status, 404, raw)

    def test_a_job_of_a_meeting_kept_on_the_pc_stays_hidden(self):
        secret = self._meeting(SECRET_TITLE)
        cookie = self._cookie(self._pair_phone())
        job = JobStore(self.work / "data" / "recordings" / "_jobs").create("job-kept", secret, "minutes", {})
        path = f"/api/meetings/job?job_id={job['job_id']}"
        self.assertEqual(self._web("GET", path, cookie=cookie)[0], 200)
        self._keep_on_pc(secret)
        self.assertEqual(self._web("GET", path, cookie=cookie)[0], 404)

    def test_a_trashed_meeting_kept_on_the_pc_stays_in_the_pc_trash(self):
        secret = self._meeting(SECRET_TITLE)
        cookie = self._cookie(self._pair_phone())
        self._pc_api("POST", "/api/meetings/stop", {"session_id": secret, "chunk_total": 0})
        self._keep_on_pc(secret)
        status, reply = self._pc_api("POST", "/api/meetings/discard", {"session_id": secret})
        self.assertEqual(status, 200, reply)
        listed = self._web("GET", "/api/meetings/sessions?status=deleted", cookie=cookie)
        self.assertEqual(listed[0], 200)
        self.assertNotIn(SECRET_TITLE, readable(listed[2]))
        self.assertNotIn(secret, readable(listed[2]))
        for path in ("/api/meetings/restore", "/api/meetings/discard"):
            self.assertEqual(self._web("POST", path, cookie=cookie, body={"session_id": secret})[0], 404, path)
        status, trash = self._pc_api("GET", "/api/meetings/sessions?status=deleted")
        self.assertIn(secret, [row["session_id"] for row in trash["sessions"]])


class WebSessionLifetimeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = 1000
        self.devices = PersonalDevices(Path(folder.name), backend=None, clock=lambda: self.now)
        self.devices.set_listener_enabled(True)
        self.devices.leaf_cert_pin = "a" * 64
        self.device_id = "c" * 32
        self.token = secrets.token_urlsafe(32)
        self.devices.devices_state["devices"][self.device_id] = {
            "device_id": self.device_id, "account_scope": self.devices._current_account_scope(),
            "device_pub": segments.pub_spki_hex(segments.ec.generate_private_key(segments.ec.SECP256R1())),
            "revoked": False, "session_token_hash": self.devices._hash_token(self.token), "session_expires_at": 2000}
        self.devices._save_devices()
        self.addCleanup(self.devices.close)

    def _open(self):
        sent = {}

        def write(status, kind, body, headers):
            sent.update(status=status, **headers)

        handler = SimpleNamespace(
            headers={"Authorization": f"Bearer {self.token}", "X-Device-Id": self.device_id},
            _meet_write_allowed=lambda: True, _meet_write_bytes=write,
            _write_json=lambda status, payload: sent.update(status=status))
        self.devices.open_web_session(handler)
        value = sent.get("Set-Cookie", "").split(";")[0].partition("=")[2]
        return sent["status"], value

    def test_ends_with_the_device_session(self):
        status, value = self._open()
        self.assertEqual(status, 200)
        self.assertEqual(self.devices.web_session(value)[0], self.device_id)
        self.now = 2000
        self.assertIsNone(self.devices.web_session(value)[0])
        self.assertEqual(self._open()[0], 401)

    def test_ends_when_phone_link_is_turned_off_and_stays_ended(self):
        value = self._open()[1]
        self.devices.set_listener_enabled(False)
        self.devices.set_listener_enabled(True)
        self.assertIsNone(self.devices.web_session(value)[0])

    def test_is_refused_while_the_listener_is_off(self):
        value = self._open()[1]
        self.devices.listener = SimpleNamespace(close=lambda: None)
        self.devices.listener_enabled = False
        self.assertIsNone(self.devices.web_session(value)[0])

    def test_answers_while_another_thread_holds_the_device_lock(self):
        value = self._open()[1]
        held, release, answers = threading.Event(), threading.Event(), []

        def hold():
            with self.devices.lock:
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        self.addCleanup(holder.join)
        self.addCleanup(release.set)
        held.wait(5)
        asker = threading.Thread(target=lambda: answers.append(self.devices.web_session(value)[0]), daemon=True)
        asker.start()
        asker.join(5)
        self.assertEqual(answers, [self.device_id])

    def test_the_open_line_hides_a_spare_recording_of_a_meeting_kept_on_the_pc(self):
        self._open()
        spare = SimpleNamespace(backup_of="kept")
        backups = SimpleNamespace(get_session_for_write=lambda sid: spare if sid == "spare" else None)
        self.devices.private = {"kept"}
        handler = SimpleNamespace(web_device=self.device_id, app=SimpleNamespace(
            devices=self.devices, sign_in_pending=False, backend=SimpleNamespace(backup_manager=backups)))
        level = PhoneHandler._meet_live_scope(handler)["level"]
        self.assertEqual([level(sid) for sid in ("kept", "spare", "other")],
                         [access.NONE, access.NONE, access.MANAGE])

    def test_is_refused_when_the_device_store_is_unreadable(self):
        value = self._open()[1]
        self.devices.policy_ok = False
        self.assertEqual(self.devices.web_session(value)[2][0], 503)


if __name__ == "__main__":
    unittest.main()
