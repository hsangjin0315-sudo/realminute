import base64
import hashlib
import http.client
import io
import json
import re
import secrets
import socket
import tempfile
import ssl
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import uuid
from urllib.parse import quote

import test_phone_web as phone_web
import test_personal_devices_segments as segments
import test_phone_resume_contract as resume
from realminute import accounts, vault, web
from realminute.fake_models import FakeReviewRunner
from realminute.phone_access import Approval
from realminute.solo import PhoneHandler
from test_restart_authoring_interrupted_768 import _quiet_server

PASSWORD = "synthetic-password-9"
DEVICES = "/api/personal-devices"


class DesktopPhones(unittest.TestCase):
    _web = phone_web.PhoneWebTests._web
    _exchange = phone_web.PhoneWebTests._exchange
    _cookie = phone_web.PhoneWebTests._cookie
    _pc_raw = phone_web.PhoneWebTests._pc_raw
    _pair_phone = segments.SegmentUploadLiveTests._pair_phone
    _phone_req = segments.SegmentUploadLiveTests._phone_req
    _restart = resume.PairingAndRecordingSurviveRestart._restart
    _sign_in = resume.PairingAndRecordingSurviveRestart._sign_in

    def _stop_server(self):
        if self.process.stdin.closed:
            return
        self.process.stdin.close()
        try:
            self.assertEqual(self.process.wait(timeout=15), 0)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            self.process.stdout.close()

    def create_admin(self):
        csrf = re.search(rb'data-logout-csrf="([^"]+)"', self._pc_raw("GET", "/")[2])[1].decode()
        status, _, _ = self._pc_raw("POST", "/api/access", {
            "action": "admin", "name": "Admin", "email": "admin@example.com", "password": PASSWORD},
            {"X-CSRF-Token": csrf})
        self.assertEqual(status, 200)

    def _pc_api(self, method, path, body=None, **headers):
        status, _, raw = self._pc_raw(method, path, body, {"X-CSRF-Token": self.csrf, **headers})
        return status, json.loads(raw) if raw else {}

    def invite(self, name, group="user"):
        status, data = self._pc_api("POST", "/auth/invites", {"groups": [group], "ttl_sec": 3600})
        self.assertEqual(status, 201)
        status, _, _ = self._pc_raw("POST", "/auth/signup", {
            "token": data["link"].split("token=")[1], "email": name + "@example.com",
            "name": name, "password": PASSWORD})
        self.assertEqual(status, 201)

    def login(self, name):
        status, headers, raw = self._pc_raw("POST", "/auth/login", {
            "email": name + "@example.com", "password": PASSWORD})
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.uid, self.csrf = payload["user"]["id"], payload["csrf"]
        session = next(c.split(";", 1)[0] for c in headers.get_all("Set-Cookie") if c.startswith("rm_session="))
        self.pc_cookie = self.app_cookie + "; " + session

    _meeting = phone_web.PhoneWebTests._meeting
    _stop = phone_web.PhoneWebTests._stop
    _revoke = phone_web.PhoneWebTests._revoke

    def line(self, cookie):
        line = phone_web.Socket(self, cookie)
        self.addCleanup(line.close)
        self.assertEqual(line.status, 101)
        hello = json.loads(line.messages(0.3)[0])
        self.assertEqual(hello["t"], "hello")
        return line, hello

    def closed(self, line):
        line.messages(0.5)
        self.assertFalse(line.sock.recv(1))

    def web_session(self, cookie, uid):
        status, _, raw = self._web("GET", "/auth/session", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["user"], uid)
        return {"X-CSRF-Token": json.loads(raw)["csrf"]}

    def rows(self, cookie):
        status, _, raw = self._web("GET", "/api/meetings/sessions", cookie=cookie)
        self.assertEqual(status, 200)
        return {row["session_id"] for row in json.loads(raw)["sessions"]}

    def issue(self):
        status, data = self._pc_api("POST", DEVICES, {"action": "pair"})
        self.assertEqual(status, 200)
        return data["code"]

    def consume(self, code, key):
        return self._phone_req("POST", "/mobile/pair", {
            "code": code, "device_pub": segments.pub_spki_hex(key)})[0]


class AccountPhoneTests(DesktopPhones):
    def setUp(self):
        segments.SegmentUploadLiveTests.setUp(self)
        self.create_admin()
        self._restart()
        self.app_cookie = self.pc_cookie
        self.login("admin")
        self.admin_id = self.uid
        self.invite("alpha")
        self.login("alpha")
        self.alpha = self.uid

    def test_replacement_ends_only_the_old_window(self):
        old = self.pc_cookie
        pc = socket.create_connection(("127.0.0.1", self.pc_port), timeout=5)
        self.addCleanup(pc.close)
        host = f"127.0.0.1:{self.pc_port}"
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        pc.sendall((f"GET /api/meetings/ws HTTP/1.1\r\nHost: {host}\r\nOrigin: http://{host}\r\n"
                    f"Cookie: {old}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n").encode())
        self.assertEqual(pc.recv(12), b"HTTP/1.1 101")
        status, headers, _ = self._pc_raw("POST", "/auth/login", {
            "email": "alpha@example.com", "password": PASSWORD}, {"Cookie": ""})
        self.assertEqual(status, 200)
        separate = headers.get_all("Set-Cookie")[0].split(";", 1)[0]
        self.assertEqual(self._pc_raw("GET", DEVICES, headers={"Cookie": separate})[0], 404)
        self.assertEqual(self._pc_raw("POST", "/auth/login", {
            "email": "admin@example.com", "password": "wrong"})[0], 401)
        self.assertEqual(self._pc_api("GET", "/auth/session")[0], 200)
        self.login("admin")
        while pc.recv(4096):
            pass
        self.assertEqual(self._pc_raw("GET", "/auth/session", headers={"Cookie": old})[0], 401)
        self.assertEqual(self._pc_raw("GET", "/auth/session", headers={"Cookie": separate})[0], 200)
        self.assertEqual(self._pc_api("GET", "/auth/session")[1]["user"], self.admin_id)

    def test_first_approval_survives_switch(self):
        self.assertEqual(self._pc_api("GET", DEVICES)[0], 200)
        self.assertEqual(self._pc_api("POST", DEVICES, {"action": "pair"}, **{"X-CSRF-Token": ""})[0], 403)
        self.assertEqual(self._pc_api("POST", DEVICES, {"action": "pair"},
                                      **{"X-RealMinute-Page-User": self.admin_id})[0], 401)
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        self.login("admin")
        status, _, raw = self._web("GET", "/auth/session", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["user"], self.alpha)

    def test_pending_session_logout_and_other_devices(self):
        first, spare = self._pair_phone(), self._pair_phone()
        cookie, other = self._cookie(first), self._cookie(spare)
        pending = self.issue()
        self.assertEqual(self._pc_api("POST", "/logout", {"csrf": self.csrf})[0], 303)
        self.assertEqual(self.consume(pending, segments.ec.generate_private_key(segments.ec.SECP256R1())), 403)
        self.web_session(cookie, self.alpha)
        self.login("alpha")
        pending = self.issue()
        self.login("admin")
        self.assertEqual(self.consume(pending, segments.ec.generate_private_key(segments.ec.SECP256R1())), 403)
        self.assertEqual(self._pc_api("GET", DEVICES)[1]["devices"], [])
        self.assertEqual(self._pc_api("POST", DEVICES, {"action": "revoke", "device_id": first["device_id"]})[0], 404)
        self.assertEqual(self.consume(self.issue(), first["priv"]), 409)
        admin = self._pair_phone()
        admin_cookie = self._cookie(admin)
        self.login("alpha")
        line, _ = self.line(cookie)
        self._revoke(first)
        self.closed(line)
        self.assertEqual(self._exchange(first)[0], 401)
        self.web_session(other, self.alpha)
        self.web_session(admin_cookie, self.admin_id)
        self._restart()
        self.assertEqual(self._exchange(first)[0], 401)
        self.assertEqual(self._web("GET", "/", cookie=other)[0], 401)
        for phone, uid in ((spare, self.alpha), (admin, self.admin_id)):
            _, phone["token"] = self._sign_in(phone)
            self.web_session(self._cookie(phone), uid)

    def test_window_switch_preserves_only_approved_meetings_and_socket_generation(self):
        sid = self._meeting("First")
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        line, hello = self.line(cookie)
        self.assertEqual(hello["me"]["id"], self.alpha)
        self.assertIn(sid, {s["session_id"] for s in hello["sessions"]})
        headers = self.web_session(cookie, self.alpha)
        self.assertIn(f'data-user-id="{self.alpha}"'.encode(), self._web("GET", "/", cookie=cookie)[2])
        self.login("admin")
        private = self._meeting("Other")
        self.assertEqual(self.rows(cookie), {sid})
        self.assertEqual(self._web("GET", "/auth/session", cookie=cookie,
                                   headers={"X-RealMinute-Page-User": self.uid})[0], 401)
        for target, sent, expected in ((private, headers, 404), (sid, {}, 403), (sid, headers, 200)):
            self.assertEqual(self._web("POST", "/api/meetings/memo", cookie=cookie, headers=sent,
                                       body={"session_id": target, "memo": "Synthetic memo"})[0], expected)
        self.assertNotIn(private, "".join(line.messages(0.3)))
        self.login("alpha")
        self._stop(sid)
        self.assertIn(sid, "".join(line.messages(0.4)))
        newer = self._cookie(phone)
        self.closed(line)
        self.assertEqual(self._web("GET", "/", cookie=cookie)[0], 401)
        self.assertEqual(self.rows(newer), {sid})
        self.assertEqual(self.line(newer)[1]["me"]["id"], self.alpha)

    def test_view_limit_and_revocation_reach_live_and_reopened_screens(self):
        sid = self._meeting("Shared")
        self.login("admin")

        def grant(target, role):
            status, reply = self._pc_api("POST", "/api/meetings/access", {
                "session_id": target, "user": self.uid, "role": role})
            self.assertEqual(status, 200, reply)

        grant(sid, "viewer")
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        line, hello = self.line(cookie)
        self.assertIn(sid, {s["session_id"] for s in hello["sessions"]})
        grant(sid, "editor")
        later = self._meeting("Later")
        self.assertEqual(self.rows(cookie), {sid})
        headers = self.web_session(cookie, self.uid)
        self.assertEqual(self._web("POST", "/api/meetings/memo", cookie=cookie, headers=headers,
                                   body={"session_id": sid, "memo": "No edit"})[0], 403)
        self.assertEqual(self._web("GET", "/api/meetings/audio?session_id=" + sid, cookie=cookie)[0], 403)
        self.login("alpha")
        control, _ = self.line(self._cookie(self._pair_phone()))
        self.login("admin")
        grant(sid, None)
        self.assertEqual(self.rows(cookie), set())
        self.assertNotIn(later, "".join(line.messages(0.3)))
        self.login("alpha")
        self._stop(sid)
        self.assertNotIn(sid, "".join(line.messages(0.4)))
        self.assertEqual(self.rows(self._cookie(phone)), set())
        self.assertIn(sid, "".join(control.messages(0.3)))

    def test_suspension_and_deletion_never_transfer_a_registration(self):
        first, second = self._pair_phone(), self._pair_phone()
        line, _ = self.line(self._cookie(first))
        self.login("admin")
        admin_phone = self._pair_phone()
        admin = self._cookie(admin_phone)

        def change(action):
            self.assertEqual(self._pc_api("POST", f"/auth/users/{self.alpha}/{action}", {})[0], 200)
            self.web_session(admin, self.admin_id)

        change("suspend")
        self.closed(line)
        change("reactivate")
        for phone in (first, second):
            self.assertEqual(self._exchange(phone)[0], 401)
        self.login("alpha")
        replacement = self._pair_phone()
        self.login("admin")
        change("delete")
        self.invite("alpha")
        self.login("alpha")
        self.assertNotEqual(self.uid, self.alpha)
        self.assertEqual(self._exchange(replacement)[0], 401)
        self.assertEqual(self._pc_api("GET", DEVICES)[1]["devices"], [])
        self.web_session(admin, self.admin_id)

    def test_guest_receipts_follow_only_the_originating_phone_across_restart(self):
        self.login("admin")
        self.invite("visitor", "guest")
        admin = self._pair_phone()
        self.login("visitor")
        guest = self._pair_phone()
        cookie = self._cookie(guest)
        key = secrets.token_hex(16)
        start = {"recording_key": key, "mime_type": "audio/wav"}

        def mobile(phone, path, body=None, mime="application/json"):
            return self._phone_req("GET" if body is None else "POST", "/mobile/recording/" + path, body, mime,
                                   token=phone["token"], device_id=phone["device_id"])

        status, reply = mobile(guest, "start", start)
        self.assertEqual(status, 200, reply)
        sid = reply["session_id"]
        receipt = f"receipts?session_id={quote(sid)}&recording_key={key}"
        chunk, waiting = segments.slice_chunks(segments.make_pcm_seconds(2))
        query = f"chunks?session_id={quote(sid)}&recording_key={key}&first_seq=0&sizes={len(chunk)}"
        self.assertEqual(mobile(guest, query, chunk, "application/octet-stream")[0], 200)
        before = mobile(guest, receipt)
        self.assertEqual(before[0], 200)
        self.assertEqual(set(before[1]["receipts"]), {"0"})
        self.assertEqual(before[1]["receipts"]["0"]["sha"], hashlib.sha256(chunk).hexdigest())
        self.assertEqual(self.rows(cookie), set())
        self.assertEqual(self.line(cookie)[1]["sessions"], [])
        self.assertEqual(self._web("GET", "/api/meetings/session?session_id=" + quote(sid), cookie=cookie)[0], 404)
        for session in (cookie, self._cookie(admin)):
            for method in ("GET", "POST", "DELETE"):
                self.assertEqual(self._web(method, "/api/ai-keys", cookie=session)[0], 404)
        self.login("admin")
        self.assertEqual(mobile(admin, receipt)[0], 404)
        self.assertEqual(mobile(guest, receipt), before)
        self.assertEqual(mobile(admin, query, chunk, "application/octet-stream")[0], 404)
        self.assertNotEqual(mobile(admin, "start", start)[1]["session_id"], sid)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.phone_port = probe.getsockname()[1]
        args = self.process.args
        args[args.index("--device-listener") + 2] = str(self.phone_port)
        self._restart()
        _, guest["token"] = self._sign_in(guest)
        self.assertEqual(mobile(guest, "start", start)[1]["session_id"], sid)
        self.assertEqual(mobile(guest, receipt), before)
        self.assertTrue(mobile(guest, query, chunk, "application/octet-stream")[1]["dedup"])
        next_chunk = f"chunks?session_id={quote(sid)}&recording_key={key}&first_seq=1&sizes={len(waiting)}"
        self.assertEqual(mobile(guest, next_chunk, waiting, "application/octet-stream")[0], 200)
        status, stopped = mobile(guest, "stop", {"session_id": sid, "recording_key": key, "chunk_total": 2})
        self.assertEqual(status, 200, stopped)
        received = mobile(guest, receipt)[1]
        self.assertTrue(received["complete"])
        self.assertEqual(set(received["receipts"]), {"0", "1"})
        self.assertEqual(received["receipts"]["1"]["sha"], hashlib.sha256(waiting).hexdigest())
        self.app_cookie = self.pc_cookie
        self.login("visitor")
        audio = self.work / "data" / "recordings" / sid / "audio.wav"
        preserved = hashlib.sha256(audio.read_bytes()).digest()
        self._revoke(guest)
        self.assertEqual(mobile(guest, receipt)[0], 401)
        self.assertEqual(hashlib.sha256(audio.read_bytes()).digest(), preserved)

    def test_mobile_upload_keys_are_private_to_one_device(self):
        first, second = self._pair_phone(), self._pair_phone()
        self.login("admin")
        third = self._pair_phone()
        key = str(uuid.uuid4())
        audio = segments.wav_header_unknown_len() + segments.make_pcm_seconds(2)
        accepted = set()
        for phone in first, second, third:
            auth = {"device_id": phone["device_id"], "token": phone["token"]}
            check = "/mobile/upload-status?upload_key=" + key
            self.assertEqual(self._phone_req("GET", check, **auth)[1]["reason"], "not_found")
            status, reply = self._phone_req("POST", f"/mobile/upload?upload_key={key}&mime_type=audio/wav",
                                            audio, "application/octet-stream", **auth)
            self.assertEqual(status, 200, reply)
            self.assertNotIn(reply["session_id"], accepted)
            accepted.add(reply["session_id"])
            self.assertEqual(self._phone_req("GET", check, **auth)[1]["session_id"], reply["session_id"])
            self.assertEqual(self.rows(self._cookie(phone)), {reply["session_id"]})

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.phone_port = probe.getsockname()[1]
        args = self.process.args
        args[args.index("--device-listener") + 2] = str(self.phone_port)
        self._restart()
        repeated = set()
        for phone in first, second, third:
            _, token = self._sign_in(phone)
            auth = {"device_id": phone["device_id"], "token": token}
            original = self._phone_req("GET", check, **auth)[1]["session_id"]
            status, reply = self._phone_req("POST", f"/mobile/upload?upload_key={key}&mime_type=audio/wav",
                                            audio, "application/octet-stream", **auth)
            self.assertEqual(status, 200, reply)
            self.assertTrue(reply["deduplicated"])
            self.assertEqual(reply["session_id"], original)
            repeated.add(original)
        self.assertEqual(repeated, accepted)

    def test_code_cannot_pick_up_new_access_or_keep_withdrawn_access(self):
        denied = self._meeting("First")
        added = self._meeting("Second")
        self.login("admin")

        def grant(sid, role):
            self.assertEqual(self._pc_api("POST", "/api/meetings/access", {
                "session_id": sid, "user": self.uid, "role": role})[0], 200)

        grant(denied, "viewer")
        code = self.issue()
        grant(denied, None)
        grant(added, "editor")
        key = segments.ec.generate_private_key(segments.ec.SECP256R1())
        status, paired = self._phone_req("POST", "/mobile/pair", {
            "code": code, "device_pub": segments.pub_spki_hex(key)})
        self.assertEqual(status, 200)
        self.assertEqual(self.consume(code, key), 403)
        cookie = self._cookie({"token": paired["session_token"], "device_id": paired["device_id"]})
        grant(denied, "viewer")
        self.assertEqual(self.rows(cookie), set())
        self.assertEqual(self.rows(self._cookie(self._pair_phone())), {denied, added})

    def test_revoke_during_web_body_keeps_meeting(self):
        sid = self._meeting("Before")
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        csrf = self.web_session(cookie, self.alpha)["X-CSRF-Token"]
        folder = self.work / "data" / "recordings" / sid

        def snapshot():
            return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest() for p in folder.rglob("*")
                    if p.is_file() and p.suffix != ".lock"}

        before = snapshot()
        conn = http.client.HTTPSConnection("127.0.0.1", self.phone_port, timeout=10,
                                           context=ssl._create_unverified_context())
        self.addCleanup(conn.close)
        body = json.dumps({"session_id": sid, "memo": "After"}).encode()
        host = f"{phone_web.HOST}:{self.phone_port}"
        conn.putrequest("POST", "/api/meetings/memo", skip_host=True)
        for name, value in {"Host": host, "Origin": "https://" + host, "Cookie": cookie, "X-CSRF-Token": csrf,
                            "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json",
                            "Content-Length": str(len(body))}.items():
            conn.putheader(name, value)
        conn.endheaders(body[:-1])
        time.sleep(0.2)
        self._revoke(phone)
        conn.send(body[-1:])
        self.assertEqual(conn.getresponse().status, 401)
        self.assertEqual(snapshot(), before)


class TransitionTests(DesktopPhones):
    def test_sign_in_never_inherits_a_solo_phone_and_requires_a_fresh_code(self):
        segments.SegmentUploadLiveTests.setUp(self)
        self.csrf = ""
        sid = self._meeting("Retained")
        self._stop(sid)
        phone = self._pair_phone()
        cookie = self._cookie(phone)
        line, _ = self.line(cookie)
        pending = self.issue()
        before = (self.work / "data" / "recordings" / sid / "metadata.json").read_bytes()
        self.create_admin()
        self.closed(line)
        self.assertEqual(self._exchange(phone)[0], 503)
        self.assertEqual(self.consume(pending, phone["priv"]), 503)
        self.assertEqual(self._web("GET", "/", cookie=cookie)[0], 503)
        self._restart()
        self.app_cookie = self.pc_cookie
        self.login("admin")
        self.assertEqual(self._pc_api("GET", DEVICES)[1]["devices"], [])
        with self.assertRaises(ConnectionRefusedError):
            self._exchange(phone)
        code = self.issue()
        self.assertEqual(self._exchange(phone)[0], 401)
        self.assertEqual(self.consume(code, phone["priv"]), 200)
        self.assertEqual(self._exchange(phone)[0], 401)
        self.assertEqual((self.work / "data" / "recordings" / sid / "metadata.json").read_bytes(), before)

    def test_login_qr_on_an_isolated_loopback_interface(self):
        segments.SegmentUploadLiveTests.setUp(self)
        self.create_admin()
        args = self.process.args
        loopback = (
            "import ipaddress, runpy, sys\n"
            f"sys.path.insert(0, {str(segments.ROOT / 'server' / 'src')!r})\n"
            "from realminute import phone_tls, personal_devices\n"
            "phone_tls.interfaces = lambda: []\n"
            "phone_tls.select = lambda rows: ipaddress.IPv4Interface('127.0.0.1/8')\n"
            "personal_devices.PersonalDevices._advertise = lambda *args: None\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        args[:] = [args[0], "-c", loopback, *args[1:args.index("--device-listener")]]
        self._restart()
        self.app_cookie = self.pc_cookie
        self.login("admin")
        self.assertFalse(self._pc_api("GET", DEVICES)[1]["listener_running"])
        status, result = self._pc_api("POST", DEVICES, {"action": "qr"})
        self.assertEqual(status, 200)
        _, ip, port, _, code, _ = result["qr"].split("|")
        self.assertEqual(ip, "127.0.0.1")
        self.phone_port = int(port)
        with mock.patch.object(segments, "PHONE_HOST", ip), mock.patch.object(phone_web, "HOST", ip):
            self.assertEqual(self._phone_req("POST", "/mobile/pair/hello", {
                "client_nonce": secrets.token_hex(24)})[0], 200)
            key = segments.ec.generate_private_key(segments.ec.SECP256R1())
            status, paired = self._phone_req("POST", "/mobile/pair", {
                "code": code, "device_pub": segments.pub_spki_hex(key)})
            self.assertEqual(status, 200)
            cookie = self._cookie({"token": paired["session_token"], "device_id": paired["device_id"]})
            self.web_session(cookie, self.uid)


class PhoneInputTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.enterContext(mock.patch.dict("os.environ", {vault.HOME_ENV: folder.name}))
        self.enterContext(mock.patch.multiple(web, _ACCESS=True, _INACTIVE=lambda: (), _MEET_BACKEND=None))
        self.store = accounts.AccountStore(self.data / "accounts")
        self.addCleanup(self.store.close)
        admin = self.store.bootstrap_admin("admin@example.com", "Admin", PASSWORD)
        invite = self.store.create_invite(admin["id"], groups=["user"])[1]
        self.user = self.store.signup_with_invite(invite, "alpha@example.com", "Alpha", PASSWORD)
        self.open_server()
        self.devices.set_listener_enabled(True)
        self.devices.leaf_cert_pin = "a" * 64
        self.phone = self.pair()
        self.key = uuid.uuid4()
        self.parts = segments.slice_chunks(segments.make_pcm_seconds(2))
        self.audio = b"".join(self.parts)
        self.assertEqual(len(self.audio), 64044)

    def open_server(self):
        backend = _quiet_server(self.data / "recordings", authoring_runner=FakeReviewRunner())
        self.addCleanup(backend.shutdown)
        web._MEET_BACKEND = backend
        self.manager = backend.session_manager
        self.devices = phone_web.PersonalDevices(self.data, backend, accounts=self.store)
        self.addCleanup(self.devices.close)
        self.assertTrue(self.devices.policy_ok)

    def restart(self):
        self.devices.close()
        self.devices.backend.shutdown()
        self.open_server()

    def pair(self):
        grant = Approval.capture(self.manager, self.user, self.devices.private, self.store.admin_group)
        code = self.devices.issue_pairing_code(member=grant)["code"]
        key = segments.ec.generate_private_key(segments.ec.SECP256R1())
        status, result = self.request("pair", {"code": code, "device_pub": segments.pub_spki_hex(key)})
        self.assertEqual(status, 200)
        return result["device_id"], result["session_token"]

    def request(self, path, body=None, phone=None):
        handler = object.__new__(PhoneHandler)
        handler.app = SimpleNamespace(assets={}, devices=self.devices, backend=self.devices.backend,
                                      user="other", sign_in_pending=False)
        handler.server = SimpleNamespace(phone_host="demo.example")
        handler.command = "GET" if body is None else "POST"
        handler.path = "/mobile/" + path
        headers = handler.headers = http.client.HTTPMessage()
        headers["Host"] = handler.server.phone_host
        headers["X-Requested-With"] = "XMLHttpRequest"
        if path != "pair":
            device, token = phone or self.phone
            headers["Authorization"] = "Bearer " + token
            headers["X-Device-Id"] = device
        raw = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""
        headers["Content-Type"] = "application/octet-stream" if isinstance(body, bytes) else "application/json"
        headers["Content-Length"] = str(len(raw))
        handler.rfile = io.BytesIO(raw)
        replies = []
        handler._meet_write_bytes = lambda status, kind, data, *args: replies.append((status, json.loads(data)))
        handler._phone()
        self.assertEqual(len(replies), 1)
        return replies[0]

    def start(self, phone=None):
        return self.request("recording/start", {"recording_key": self.key.hex}, phone)

    def upload(self, phone=None):
        return self.request(f"upload?upload_key={self.key}&mime_type=audio/wav", self.audio, phone)

    def fail_registration(self, send):
        before = vault.load(self.data)
        with mock.patch.object(vault, "atomic_write_secret", side_effect=OSError):
            status, result = send()
        self.assertEqual((status, result["ok"], result["reason"]), (503, False, "device_store_unavailable"))
        self.assertNotIn("session_id", result)
        self.assertEqual(vault.load(self.data), before)
        self.assertEqual(self.manager.list_sessions(), [])

    def check_saved(self, sid):
        self.restart()
        self.assertEqual(list(self.manager.sessions), [sid])
        session = self.manager.get_session_for_write(sid)
        self.assertEqual(session.owner, self.user["id"])
        self.assertEqual(session.audio_path.read_bytes(), self.audio)
        state = vault.load(self.data)
        self.assertEqual(state["devices"][self.phone[0]]["approval"]["inputs"], [sid])
        self.assertEqual([row["session_id"] for row in state["uploads"].values()], [sid])
        self.assertEqual(self.request(f"upload-status?upload_key={self.key}")[1]["session_id"], sid)

    def test_disk_record_fault(self):
        self.fail_registration(self.start)
        status, result = self.start()
        self.assertEqual(status, 200)
        sid = result["session_id"]
        self.restart()
        self.assertEqual(self.start()[1]["session_id"], sid)
        params = f"session_id={quote(sid)}&recording_key={self.key.hex}"
        sizes = ",".join(str(len(part)) for part in self.parts)
        chunks = f"recording/chunks?{params}&first_seq=0&sizes={sizes}"
        self.assertEqual(self.request(chunks, self.audio)[0], 200)
        self.assertTrue(self.request(chunks, self.audio)[1]["dedup"])
        stop = {"session_id": sid, "recording_key": self.key.hex, "chunk_total": 2}
        self.assertEqual(self.request("recording/stop", stop)[0], 200)
        self.check_saved(sid)
        receipt = self.request(f"recording/receipts?{params}")[1]
        self.assertTrue(receipt["complete"])
        self.assertEqual(set(receipt["receipts"]), {"0", "1"})

    def test_disk_vault_fault(self):
        self.fail_registration(self.upload)
        self.restart()
        self.assertEqual(self.request(f"upload-status?upload_key={self.key}")[1]["reason"], "not_found")
        status, result = self.upload()
        self.assertEqual(status, 200)
        sid = result["session_id"]
        self.assertTrue(self.upload()[1]["deduplicated"])
        self.check_saved(sid)
        ledger = json.loads((self.manager.base_dir / "upload_keys.json").read_text())
        self.assertEqual(list(ledger.values()), [{"session_id": sid, "audio_sha": hashlib.sha256(self.audio).hexdigest()}])

    def test_interruption_after_vault_replace_before_first_metadata(self):
        save = vault.atomic_write_secret

        def interrupt(*args):
            save(*args)
            raise InterruptedError

        with mock.patch.object(vault, "atomic_write_secret", interrupt):
            self.assertEqual(self.upload()[0], 503)
        self.restart()
        self.assertEqual(self.manager.list_sessions(), [])
        self.check_saved(self.upload()[1]["session_id"])

    def test_upload_history_failure_reconciles_on_retry(self):
        save = vault.atomic_write_secret

        def fail_history(path, raw):
            if json.loads(raw)["uploads"]:
                raise OSError
            save(path, raw)

        with mock.patch.object(vault, "atomic_write_secret", fail_history):
            self.assertEqual(self.upload()[0], 503)
        self.assertEqual(vault.load(self.data)["uploads"], {})
        sid, = self.manager.sessions
        self.restart()
        self.assertEqual(self.request(f"upload-status?upload_key={self.key}")[1]["session_id"], sid)
        self.assertTrue(self.upload()[1]["deduplicated"])
        self.check_saved(sid)

    def test_final_ledger_failure_recovers_existing_audio(self):
        with mock.patch.object(PhoneHandler, "_meet_upload_key_record_or_fail", side_effect=OSError):
            self.assertEqual(self.upload()[0], 500)
        sid, = self.manager.sessions
        self.restart()
        self.assertEqual(self.request(f"upload-status?upload_key={self.key}")[1]["reason"], "not_found")
        self.assertEqual(self.upload()[0], 200)
        self.check_saved(sid)

    def test_ledger_failure_keeps_a_single_file_across_restarts(self):
        with mock.patch.object(PhoneHandler, "_meet_upload_key_record_or_fail", side_effect=OSError):
            self.assertEqual(self.upload()[0], 500)
        sid, = self.manager.sessions
        self.restart()
        row, = self.manager.list_sessions()
        self.assertEqual((row["bytes_written"], row["chunks_received"]), (len(self.audio), 1))
        self.assertEqual(self.upload()[1]["session_id"], sid)
        self.check_saved(sid)
        saved = self.manager.get_session_for_write(sid)
        self.assertTrue(saved.append_chunk_checked(self.parts[0], seq=0)["conflict"])
        self.assertEqual(saved.audio_path.read_bytes(), self.audio)

    def test_pending_upload_blocks_parts_until_same_file_restores_receipt(self):
        from realminute.recording import session

        write = session.atomic_write_json

        def interrupt(path, data, **kwargs):
            if path.name == "metadata.json" and data.get("chunk_mode") == "single":
                raise InterruptedError
            write(path, data, **kwargs)

        with mock.patch.object(session, "atomic_write_json", interrupt):
            self.assertEqual(self.upload()[0], 503)
        sid, = self.manager.sessions
        self.restart()
        saved = self.manager.get_session_for_write(sid)
        self.assertTrue(saved.append_chunk_checked(self.parts[0], seq=0)["conflict"])
        self.assertEqual(saved.audio_path.read_bytes(), self.audio)
        self.assertIsNone(self.request(f"upload-status?upload_key={self.key}")[1].get("session_id"))
        self.assertEqual(self.request(f"upload?upload_key={self.key}&mime_type=audio/wav", self.parts[0])[0], 409)
        self.assertEqual(vault.load(self.data)["uploads"], {})
        self.assertEqual(self.upload()[1]["session_id"], sid)
        self.check_saved(sid)
        saved = self.manager.get_session_for_write(sid)
        self.assertEqual((saved.chunk_mode, saved.bytes_written, saved.chunks_received), ("single", len(self.audio), 1))

    def test_upload_history_cannot_confirm_changed_audio(self):
        sid = self.upload()[1]["session_id"]
        saved = self.manager.get_session_for_write(sid)
        for changed in (self.parts[0], self.audio[:-1] + bytes([self.audio[-1] ^ 1]), b""):
            with self.subTest(length=len(changed)):
                saved.audio_path.write_bytes(changed)
                self.assertIsNone(self.request(f"upload-status?upload_key={self.key}")[1].get("session_id"))
                self.assertEqual(self.upload()[0], 409)
                if changed:
                    self.assertEqual(self.request(f"upload?upload_key={self.key}&mime_type=audio/wav", changed)[0], 409)
                self.assertEqual(saved.audio_path.read_bytes(), changed)

    def test_success_waits_for_a_verified_history_entry(self):
        record = PhoneHandler._meet_upload_key_record_or_fail

        def change_audio(handler, backend, key, entry):
            record(handler, backend, key, entry)
            saved = self.manager.get_session_for_write(entry["session_id"])
            saved.audio_path.write_bytes(self.parts[0])

        with mock.patch.object(PhoneHandler, "_meet_upload_key_record_or_fail", change_audio):
            status, result = self.upload()
        self.assertEqual(status, 503)
        self.assertNotIn("session_id", result)
        self.assertEqual(vault.load(self.data)["uploads"], {})
        self.restart()
        self.assertIsNone(self.request(f"upload-status?upload_key={self.key}")[1].get("session_id"))
        self.assertEqual(self.upload()[0], 409)

    def test_interrupted_first_metadata_does_not_duplicate_on_immediate_retry(self):
        from realminute.recording import session

        write = session.atomic_write_json

        def interrupted(path, data, **kwargs):
            write(path, data, **kwargs)
            if path.name == "metadata.json":
                raise InterruptedError

        with mock.patch.object(session, "atomic_write_json", interrupted):
            self.assertEqual(self.upload()[0], 503)
        self.check_saved(self.upload()[1]["session_id"])

    def test_upload_reservation_failure_keeps_the_key_even_when_cleanup_is_unavailable(self):
        with mock.patch.object(PhoneHandler, "_meet_upload_key_save_or_fail", side_effect=OSError), \
                mock.patch.object(self.manager, "delete_session", side_effect=OSError):
            status, result = self.upload()
        self.assertEqual(status, 503)
        self.assertTrue(result["retryable"])
        sid, = self.manager.sessions
        self.restart()
        self.assertEqual(self.upload()[1]["session_id"], sid)
        self.check_saved(sid)

    def test_approved_input_keeps_the_open_phone_session_after_retry(self):
        self.device_id, self.token = self.phone
        _, cookie = phone_web.WebSessionLifetimeTests._open(self)
        handler = object.__new__(PhoneHandler)
        handler.app = SimpleNamespace(devices=self.devices, sign_in_pending=False)
        device, _, refused = self.devices.web_session(cookie, handler)
        self.assertIsNone(refused)
        handler.web_device = device
        self.fail_registration(self.start)
        self.assertIsNone(handler._web_cut_off())
        sid = self.start()[1]["session_id"]
        self.assertIsNone(handler._web_cut_off())
        self.assertEqual(handler.approval.inputs, [sid])
        self.devices.revoke_device(device)
        self.assertEqual(handler._web_cut_off()[0], 401)
