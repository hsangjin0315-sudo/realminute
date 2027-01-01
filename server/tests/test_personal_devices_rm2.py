import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server/src"))

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from realminute.personal_devices import (
    CHALLENGE_MAX_PENDING,
    CHALLENGE_RATE_LIMIT,
    PersonalDevices,
    RATE_LIMIT_MAX_BUCKETS,
    _challenge_digest,
)
from realminute.phone_tls import Listener, cert_pin_from_pem, disable_tls_resumption, identity as tls_identity

MOBILE_REPLY_KEYS = (
    "ok", "session_id", "job_id", "error", "reason", "deduplicated",
    "pc_id", "pc_identity_pub", "device_id", "account_scope",
    "session_token", "session_expires_at", "server_nonce", "server_sig", "leaf_cert_pin",
    "rows", "can_author", "scope", "stage", "version", "html", "text", "revision",
    "receipts", "complete", "status", "missing", "missing_ranges", "block",
    "bytes_written", "chunks_received", "expected_seq",
    "dedup", "conflict", "rejected", "recovered", "stopped",
)


def _gen_p256():
    priv = ec.generate_private_key(ec.SECP256R1())
    spki_hex = priv.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).hex()
    x963_hex = priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    ).hex()
    compressed_hex = priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.CompressedPoint,
    ).hex()
    return priv, spki_hex, x963_hex, compressed_hex


def _sign(priv, domain: str, *fields: str) -> str:
    digest = _challenge_digest(domain, *fields)
    return priv.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256()))).hex()


def _verify(spki_hex: str, sig_hex: str, domain: str, *fields: str) -> bool:
    pub = serialization.load_der_public_key(bytes.fromhex(spki_hex))
    digest = _challenge_digest(domain, *fields)
    pub.verify(bytes.fromhex(sig_hex), digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    return True


class _FakeSessionManager:
    def __init__(self, rows=None):
        self._rows = list(rows or [])

    def list_sessions(self, include_chunk_index=False):
        return list(self._rows)

    def get_session_for_write(self, sid):
        for row in self._rows:
            if row["session_id"] == sid:
                return SimpleNamespace(
                    session_id=sid,
                    backup_of=row.get("backup_of", ""),
                    status=row.get("status", "completed"),
                    upload_key=row.get("upload_key", ""),
                )
        return None


class _FakeBackend:
    def __init__(self, rows=None):
        self.session_manager = _FakeSessionManager(rows)


class _FakeHandler:
    def __init__(self, command="POST", body=None, headers=None, client_ip="127.0.0.1", origin_ok=True):
        self.command = command
        self._body = body
        self.headers = dict(headers or {})
        self.client_address = (client_ip, 50000)
        self._origin_ok = origin_ok
        self.mobile_reply = False
        self.status = None
        self.payload = None
        self.response_headers = {}

    def _meet_write_allowed(self):
        return self._origin_ok

    def _meet_read_json(self, _limit):
        return self._body

    def _write_json(self, status, payload):
        if self.mobile_reply:
            payload = {k: payload[k] for k in MOBILE_REPLY_KEYS if k in payload}
        self.status = status
        self.payload = payload

    def _err(self, status, message):
        self._write_json(status, {"ok": False, "error": message})

    def _meet_write_bytes(self, status, _ctype, data, headers=None):
        self.status = status
        self.payload = json.loads(data.decode("utf-8"))
        self.response_headers = dict(headers or {})


class _MutableMember:
    def __init__(self, target="owner-a"):
        self.target = target
        self.identifier = target
        self.local = True

    def active(self):
        return True


class _MutableMembership:
    def __init__(self, target="owner-a"):
        self.lock = threading.RLock()
        self.target = target

    def member(self, _handler):
        return _MutableMember(self.target)

    def require(self, member):
        if member is None or member.target != self.target:
            from realminute.personal_devices import AccountError
            raise AccountError(401, "account mismatch")

    def logout(self, _member):
        return None


class PersonalDevicesRM2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rm-u1u2-"))
        self.backend = _FakeBackend([
            {"session_id": "sess-pub", "title": "공개 회의", "meeting_date": "2026-12-23", "upload_key": "mobile-11111111-1111-1111-1111-111111111111"},
            {"session_id": "sess-priv", "title": "PC 전용 회의", "meeting_date": "2026-12-23", "upload_key": "mobile-22222222-2222-2222-2222-222222222222"},
        ])
        (self.tmp / "pc-only.json").write_text(json.dumps(["sess-priv"]), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pair_device(self, devices, priv, pub_hex):
        issued = devices.issue_pairing_code()
        client_nonce = secrets.token_hex(24)
        h = _FakeHandler(body={"code": issued["code"], "device_pub": pub_hex, "client_nonce": client_nonce})
        devices.pair(h)
        self.assertEqual(h.status, 200, h.payload)
        self.assertTrue(h.payload["ok"])
        self.assertEqual(hashlib.sha256(bytes.fromhex(h.payload["pc_identity_pub"])).hexdigest(), devices.pc_pin)
        _verify(
            h.payload["pc_identity_pub"],
            h.payload["server_sig"],
            "RM-PC-V2",
            h.payload["pc_id"],
            h.payload["account_scope"],
            client_nonce,
            h.payload["server_nonce"],
            h.payload["leaf_cert_pin"],
        )
        return h.payload

    def test_restart_preserves_device_and_reauths_with_new_leaf_cert(self):
        d1 = PersonalDevices(self.tmp, self.backend)
        d1.leaf_cert_pin = "a" * 64
        priv, _, x963_hex, _ = _gen_p256()
        paired = self._pair_device(d1, priv, x963_hex)
        device_id = paired["device_id"]
        pc_pin = d1.pc_pin
        d1.close()

        # Simulate PC restart with brand-new short-lived leaf TLS cert.
        d2 = PersonalDevices(self.tmp, self.backend)
        d2.leaf_cert_pin = "b" * 64
        self.assertEqual(d2.pc_pin, pc_pin)
        self.assertFalse(d2.devices_state["devices"][device_id]["revoked"])

        client_nonce = secrets.token_hex(24)
        ch = _FakeHandler(body={"device_id": device_id, "client_nonce": client_nonce})
        d2.auth_challenge(ch)
        self.assertEqual(ch.status, 200, ch.payload)
        self.assertEqual(ch.payload["leaf_cert_pin"], "b" * 64)
        _verify(
            ch.payload["pc_identity_pub"],
            ch.payload["server_sig"],
            "RM-PC-V2",
            ch.payload["pc_id"],
            ch.payload["account_scope"],
            client_nonce,
            ch.payload["server_nonce"],
            ch.payload["leaf_cert_pin"],
        )

        # Signature bound to old leaf cert pin must be rejected (MITM protection).
        bad_sig = _sign(
            priv, "RM-DEV-V2",
            ch.payload["pc_id"], device_id, ch.payload["account_scope"], ch.payload["server_nonce"], "a" * 64,
        )
        tk_bad = _FakeHandler(body={"device_id": device_id, "server_nonce": ch.payload["server_nonce"], "device_sig": bad_sig})
        d2.auth_token(tk_bad)
        self.assertEqual(tk_bad.status, 401)
        self.assertEqual(tk_bad.payload["reason"], "invalid_signature")

        # Reusing the same server_nonce must fail even with a valid signature.
        good_sig = _sign(
            priv, "RM-DEV-V2",
            ch.payload["pc_id"], device_id, ch.payload["account_scope"], ch.payload["server_nonce"], "b" * 64,
        )
        tk_replay = _FakeHandler(body={"device_id": device_id, "server_nonce": ch.payload["server_nonce"], "device_sig": good_sig})
        d2.auth_token(tk_replay)
        self.assertEqual(tk_replay.status, 401)
        self.assertEqual(tk_replay.payload["reason"], "invalid_nonce")

        # Fresh challenge + valid sig bound to new leaf cert succeeds.
        ch2 = _FakeHandler(body={"device_id": device_id, "client_nonce": secrets.token_hex(24)})
        d2.auth_challenge(ch2)
        self.assertEqual(ch2.status, 200)
        good_sig2 = _sign(
            priv, "RM-DEV-V2",
            ch2.payload["pc_id"], device_id, ch2.payload["account_scope"], ch2.payload["server_nonce"], "b" * 64,
        )
        tk_ok = _FakeHandler(body={"device_id": device_id, "server_nonce": ch2.payload["server_nonce"], "device_sig": good_sig2})
        d2.auth_token(tk_ok)
        self.assertEqual(tk_ok.status, 200, tk_ok.payload)
        self.assertEqual({r["id"]: r["pc_only"] for r in d2.rows(True)}, {"sess-pub": False, "sess-priv": True})

    def test_revoke_and_authenticated_logout(self):
        devices = PersonalDevices(self.tmp, self.backend)
        devices.leaf_cert_pin = "c" * 64
        p1, spki1, _, _ = _gen_p256()
        p2, spki2, _, _ = _gen_p256()
        d1 = self._pair_device(devices, p1, spki1)
        d2 = self._pair_device(devices, p2, spki2)

        # Unauthenticated logout rejected.
        unauth = _FakeHandler(body={"device_id": d1["device_id"]})
        devices.route(unauth, "/logout", {})
        self.assertEqual(unauth.status, 401)

        # Device 1 cannot revoke Device 2.
        cross = _FakeHandler(
            body={"device_id": d2["device_id"]},
            headers={"Authorization": f"Bearer {d1['session_token']}", "X-Device-Id": d1["device_id"]},
        )
        devices.route(cross, "/logout", {})
        self.assertEqual(cross.status, 403)
        self.assertFalse(devices.devices_state["devices"][d2["device_id"]]["revoked"])

        # Device 1 revokes itself with valid Bearer token.
        ok_out = _FakeHandler(
            body={},
            headers={"Authorization": f"Bearer {d1['session_token']}", "X-Device-Id": d1["device_id"]},
        )
        devices.route(ok_out, "/logout", {})
        self.assertEqual(ok_out.status, 200)

        # Revoked device cannot re-authenticate or use old token.
        ch = _FakeHandler(body={"device_id": d1["device_id"], "client_nonce": secrets.token_hex(24)})
        devices.auth_challenge(ch)
        self.assertEqual(ch.status, 401)
        self.assertEqual(ch.payload["reason"], "revoked")

        # Device 2 remains active and can revoke via RM-LOGOUT-V2 signature.
        ch2 = _FakeHandler(body={"device_id": d2["device_id"], "client_nonce": secrets.token_hex(24)})
        devices.auth_challenge(ch2)
        logout_sig = _sign(
            p2, "RM-LOGOUT-V2",
            ch2.payload["pc_id"], d2["device_id"], ch2.payload["account_scope"], ch2.payload["server_nonce"], "c" * 64,
        )
        sig_out = _FakeHandler(body={
            "device_id": d2["device_id"],
            "server_nonce": ch2.payload["server_nonce"],
            "device_sig": logout_sig,
        })
        devices.route(sig_out, "/logout", {})
        self.assertEqual(sig_out.status, 200)
        self.assertTrue(devices.devices_state["devices"][d2["device_id"]]["revoked"])

    def test_corrupt_and_symlink_store_fail_closed(self):
        devices = PersonalDevices(self.tmp, self.backend)
        devices.close()

        corrupt = "{not-valid-json"
        (devices.devices_path).write_text(corrupt, encoding="utf-8")
        d_bad = PersonalDevices(self.tmp, self.backend)
        self.assertFalse(d_bad.policy_ok)
        self.assertEqual(devices.devices_path.read_text(encoding="utf-8"), corrupt)
        h = _FakeHandler(body={"device_id": "a" * 32, "client_nonce": secrets.token_hex(24)})
        d_bad.auth_challenge(h)
        self.assertEqual(h.status, 503)

        sym_dir = Path(tempfile.mkdtemp(prefix="rm-sym-"))
        try:
            real_target = sym_dir / "target.json"
            real_target.write_text("{}", encoding="utf-8")
            vault_id = "a" * 32
            (sym_dir / "vault-id").write_text(vault_id + "\n", encoding="ascii")
            state_dir = sym_dir / vault_id
            state_dir.mkdir()
            (state_dir / "vault.json").symlink_to(real_target)
            with mock.patch.dict(os.environ, {"REALMINUTE_VAULT_HOME": str(sym_dir)}):
                d_sym = PersonalDevices(sym_dir, self.backend)
                self.assertFalse(d_sym.policy_ok)
                hm = _FakeHandler(command="GET")
                d_sym.manage(hm)
                self.assertEqual(hm.status, 503)
        finally:
            shutil.rmtree(sym_dir, ignore_errors=True)

    def test_validation_rm1_disabled_account_mismatch_and_limits(self):
        membership = _MutableMembership("owner-a")
        devices = PersonalDevices(self.tmp, self.backend, membership=membership)
        devices.leaf_cert_pin = "d" * 64
        priv, spki_hex, _, compressed_hex = _gen_p256()

        issued = devices.issue_pairing_code()
        rm1 = _FakeHandler(body={"code": issued["code"]})
        devices.pair(rm1)
        self.assertEqual(rm1.status, 403)
        self.assertEqual(rm1.payload["reason"], "legacy_rm1_disabled")

        # Compressed P-256 key rejected.
        bad_pub = _FakeHandler(body={"code": issued["code"], "device_pub": compressed_hex})
        devices.pair(bad_pub)
        self.assertEqual(bad_pub.status, 400)
        self.assertEqual(bad_pub.payload["reason"], "invalid_device_pub")

        # Valid pair succeeds; duplicate device_pub rejected.
        paired = self._pair_device(devices, priv, spki_hex)
        issued2 = devices.issue_pairing_code()
        dup = _FakeHandler(body={"code": issued2["code"], "device_pub": spki_hex})
        devices.pair(dup)
        self.assertEqual(dup.status, 409)
        self.assertEqual(dup.payload["reason"], "duplicate_device_pub")

        # Account scope mismatch rejected with 401.
        membership.target = "owner-b"
        mm = _FakeHandler(
            command="GET",
            headers={"Authorization": f"Bearer {paired['session_token']}", "X-Device-Id": paired["device_id"]},
        )
        devices.route(mm, "/recordings", {})
        self.assertEqual(mm.status, 401)
        self.assertEqual(mm.payload["reason"], "account_mismatch")
        membership.target = "owner-a"

        # Challenge capacity cap holds at most CHALLENGE_MAX_PENDING.
        for _ in range(CHALLENGE_MAX_PENDING + 10):
            devices._store_challenge(paired["device_id"], paired["account_scope"])
        self.assertLessEqual(len(devices._challenges), CHALLENGE_MAX_PENDING)

        # Rate limit triggers 429.
        last_status = 0
        for _ in range(CHALLENGE_RATE_LIMIT + 1):
            rh = _FakeHandler(body={"device_id": paired["device_id"], "client_nonce": secrets.token_hex(24)}, client_ip="10.0.0.5")
            devices.auth_challenge(rh)
            last_status = rh.status
        self.assertEqual(last_status, 429)

    def test_phone_tls_preferred_port_fallback_and_loopback_tls(self):
        # Occupy a port to verify Listener._bind falls back to port 0.
        with socket.socket() as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy_port = blocker.getsockname()[1]
            listener = Listener(ThreadingHTTPServer, BaseHTTPRequestHandler, preferred_port=busy_port)
            srv = listener._bind(ipaddress.IPv4Address("127.0.0.1"), busy_port)
            try:
                self.assertNotEqual(srv.server_port, busy_port)
                self.assertGreater(srv.server_port, 0)
            finally:
                srv.server_close()

        # Verify tls_identity produces a single-cert TLS 1.2+ context.
        tls_ctx, leaf_pin = tls_identity(ipaddress.IPv4Address("127.0.0.1"))
        devices = PersonalDevices(self.tmp, self.backend)
        devices.leaf_cert_pin = leaf_pin
        priv, spki_hex, _, _ = _gen_p256()
        paired = self._pair_device(devices, priv, spki_hex)

        class _TLSHandler(BaseHTTPRequestHandler):
            mobile_reply = False

            def log_message(self, *args):
                pass

            def _meet_write_allowed(self):
                return self.headers.get("Origin") == f"https://{self.server.phone_host}"

            def _meet_read_json(self, _limit):
                size = int(self.headers.get("Content-Length", "0") or "0")
                return json.loads(self.rfile.read(size).decode("utf-8")) if size else {}

            def _write_json(self, status, payload):
                if self.mobile_reply:
                    payload = {k: payload[k] for k in MOBILE_REPLY_KEYS if k in payload}
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _err(self, status, msg):
                self._write_json(status, {"ok": False, "error": msg})

            def do_POST(self):
                if self.path == "/mobile/auth/challenge":
                    devices.auth_challenge(self)
                else:
                    self._err(404, "not found")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _TLSHandler)
        srv.phone_host = f"127.0.0.1:{srv.server_port}"
        srv.socket = tls_ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            client_ctx.check_hostname = False
            client_ctx.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection("127.0.0.1", srv.server_port, context=client_ctx, timeout=5)
            conn.connect()
            observed_pin = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
            conn.request(
                "POST",
                "/mobile/auth/challenge",
                body=json.dumps({"device_id": paired["device_id"], "client_nonce": secrets.token_hex(24)}),
                headers={"Content-Type": "application/json", "Origin": f"https://{srv.phone_host}"},
            )
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(observed_pin, leaf_pin)
            self.assertEqual(data["leaf_cert_pin"], leaf_pin)
            self.assertNotIn("private_key_pem", data)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    def test_missing_leaf_pin_and_cert_pin_from_pem(self):
        devices = PersonalDevices(self.tmp, self.backend)
        priv, spki_hex, _, _ = _gen_p256()

        # Empty leaf_cert_pin must fail closed on pair with client_nonce.
        issued = devices.issue_pairing_code()
        h_pair = _FakeHandler(body={
            "code": issued["code"],
            "device_pub": spki_hex,
            "client_nonce": secrets.token_hex(24),
        })
        devices.pair(h_pair)
        self.assertEqual(h_pair.status, 503)
        self.assertEqual(h_pair.payload["reason"], "missing_leaf_cert_pin")

        # Pair with valid pin, then clear pin to verify challenge/token/logout fail closed.
        devices.leaf_cert_pin = "e" * 64
        paired = self._pair_device(devices, priv, spki_hex)
        devices.leaf_cert_pin = ""
        h_ch = _FakeHandler(body={"device_id": paired["device_id"], "client_nonce": secrets.token_hex(24)})
        devices.auth_challenge(h_ch)
        self.assertEqual(h_ch.status, 503)
        self.assertEqual(h_ch.payload["reason"], "missing_leaf_cert_pin")

        h_tk = _FakeHandler(body={"device_id": paired["device_id"], "server_nonce": "0" * 64, "device_sig": "00"})
        devices.auth_token(h_tk)
        self.assertEqual(h_tk.status, 503)
        self.assertEqual(h_tk.payload["reason"], "missing_leaf_cert_pin")

        h_lo = _FakeHandler(body={"device_id": paired["device_id"], "server_nonce": "0" * 64, "device_sig": "00"})
        devices.route(h_lo, "/logout", {})
        self.assertEqual(h_lo.status, 503)
        self.assertEqual(h_lo.payload["reason"], "missing_leaf_cert_pin")

        # Verify cert_pin_from_pem matches certificate DER SHA-256.
        from cryptography import x509
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "RealMinute")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(priv.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .sign(priv, hashes.SHA256())
        )
        pem_path = self.tmp / "leaf.pem"
        pem_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.assertEqual(cert_pin_from_pem(pem_path), cert.fingerprint(hashes.SHA256()).hex())

    def test_bulk_revoke_without_device_id_revokes_all_rm2_devices(self):
        devices = PersonalDevices(self.tmp, self.backend)
        devices.leaf_cert_pin = "f" * 64
        p1, spki1, _, _ = _gen_p256()
        p2, spki2, _, _ = _gen_p256()
        d1 = self._pair_device(devices, p1, spki1)
        d2 = self._pair_device(devices, p2, spki2)

        rev = _FakeHandler(command="POST", body={"action": "revoke"})
        devices.manage(rev)
        self.assertEqual(rev.status, 200)

        for did in (d1["device_id"], d2["device_id"]):
            self.assertTrue(devices.devices_state["devices"][did]["revoked"])
            ch = _FakeHandler(body={"device_id": did, "client_nonce": secrets.token_hex(24)})
            devices.auth_challenge(ch)
            self.assertEqual(ch.status, 401)
            self.assertEqual(ch.payload["reason"], "revoked")

    def test_tls_resumption_and_tickets_disabled(self):
        ctx, _ = tls_identity(ipaddress.IPv4Address("127.0.0.1"))
        self.assertTrue(bool(ctx.options & ssl.OP_NO_TICKET))
        if ssl.OP_NO_COMPRESSION:
            self.assertTrue(bool(ctx.options & ssl.OP_NO_COMPRESSION))
        if hasattr(ctx, "num_tickets"):
            self.assertEqual(ctx.num_tickets, 0)
        custom = disable_tls_resumption(ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
        self.assertTrue(bool(custom.options & ssl.OP_NO_TICKET))
        self.assertEqual(custom.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_recording_scope_corrupt_and_symlink_fail_closed(self):
        devices = PersonalDevices(self.tmp, self.backend)
        devices.leaf_cert_pin = "1" * 64
        priv, spki_hex, _, _ = _gen_p256()
        paired = self._pair_device(devices, priv, spki_hex)

        # Corrupt recording-scope AFTER startup: must return 503 instead of ValueError.
        scope_path = self.tmp / "recording-scope"
        scope_path.write_text("not-hex", encoding="ascii")
        ch = _FakeHandler(body={"device_id": paired["device_id"], "client_nonce": secrets.token_hex(24)})
        devices.auth_challenge(ch)
        self.assertEqual(ch.status, 503)
        self.assertEqual(ch.payload["reason"], "device_store_unavailable")

        sess = _FakeHandler(
            command="GET",
            headers={"Authorization": f"Bearer {paired['session_token']}", "X-Device-Id": paired["device_id"]},
        )
        devices.route(sess, "/recordings", {})
        self.assertEqual(sess.status, 503)
        self.assertEqual(scope_path.read_text(encoding="ascii"), "not-hex")

        # Symlink recording-scope on startup must set policy_ok = False.
        sym_dir = Path(tempfile.mkdtemp(prefix="rm-scope-sym-"))
        try:
            target = sym_dir / "target"
            target.write_text("a" * 64, encoding="ascii")
            (sym_dir / "recording-scope").symlink_to(target)
            d_sym = PersonalDevices(sym_dir, self.backend)
            self.assertFalse(d_sym.policy_ok)
        finally:
            shutil.rmtree(sym_dir, ignore_errors=True)

    def test_digest_wrong_token_rate_cap_and_listener_default(self):
        # Length-prefixed digest avoids boundary collision.
        self.assertNotEqual(_challenge_digest("RM", "a", "bc"), _challenge_digest("RM", "ab", "c"))

        devices = PersonalDevices(self.tmp, self.backend)
        self.assertFalse(devices.listener_enabled)

        # Toggle listener_enabled ON and verify persistence across restart.
        en = _FakeHandler(command="POST", body={"action": "enable"})
        devices.manage(en)
        self.assertEqual(en.status, 200)
        self.assertTrue(en.payload["listener_enabled"])
        devices.close()

        d2 = PersonalDevices(self.tmp, self.backend)
        self.assertTrue(d2.listener_enabled)
        d2.leaf_cert_pin = "2" * 64
        priv, spki_hex, _, _ = _gen_p256()
        paired = self._pair_device(d2, priv, spki_hex)

        for token, expected in ((paired["session_token"], 200), ("wrong-token", 401)):
            probe = _FakeHandler(
                command="GET",
                headers={"Authorization": f"Bearer {token}", "X-Device-Id": paired["device_id"]},
            )
            d2.route(probe, "/recordings", {})
            self.assertEqual(probe.status, expected, probe.payload)

        # Rate-hit bucket map stays bounded even under many distinct IPs.
        for i in range(RATE_LIMIT_MAX_BUCKETS + 40):
            d2._rate_limited(f"ip:10.0.{i // 256}.{i % 256}")
        self.assertLessEqual(len(d2._rate_hits), RATE_LIMIT_MAX_BUCKETS)

        # Rate limit applies to pair, auth_token, and logout.
        for endpoint, fn in (
            ("pair", lambda: d2.pair(_FakeHandler(body={"code": "bad", "device_pub": spki_hex}, client_ip="10.9.0.1"))),
            ("token", lambda: d2.auth_token(_FakeHandler(body={"device_id": paired["device_id"], "server_nonce": "0" * 64, "device_sig": "00"}, client_ip="10.9.0.2"))),
            ("logout", lambda: d2.route(_FakeHandler(body={}, client_ip="10.9.0.3"), "/logout", {})),
        ):
            statuses = []
            for _ in range(CHALLENGE_RATE_LIMIT + 1):
                h_holder = None
                if endpoint == "pair":
                    h_holder = _FakeHandler(body={"code": "bad", "device_pub": spki_hex}, client_ip="10.9.0.1")
                    d2.pair(h_holder)
                elif endpoint == "token":
                    h_holder = _FakeHandler(body={"device_id": paired["device_id"], "server_nonce": "0" * 64, "device_sig": "00"}, client_ip="10.9.0.2")
                    d2.auth_token(h_holder)
                else:
                    h_holder = _FakeHandler(body={}, client_ip="10.9.0.3")
                    d2.route(h_holder, "/logout", {})
                statuses.append(h_holder.status)
            self.assertEqual(statuses[-1], 429, endpoint)

        # Disable listener persists without revoking paired device.
        dis = _FakeHandler(command="POST", body={"action": "disable"})
        d2.manage(dis)
        self.assertEqual(dis.status, 200)
        self.assertFalse(d2.listener_enabled)
        self.assertFalse(d2.devices_state["devices"][paired["device_id"]]["revoked"])
        d2.close()
        d3 = PersonalDevices(self.tmp, self.backend)
        self.assertFalse(d3.listener_enabled)
        self.assertFalse(d3.devices_state["devices"][paired["device_id"]]["revoked"])

    def test_remaining_nonblockers(self):
        devices = PersonalDevices(self.tmp, self.backend)
        priv, spki_hex, _, _ = _gen_p256()

        # 3) pair() without client_nonce still fails closed when leaf_cert_pin is empty.
        issued = devices.issue_pairing_code()
        h_no_nonce = _FakeHandler(body={"code": issued["code"], "device_pub": spki_hex})
        devices.pair(h_no_nonce)
        self.assertEqual(h_no_nonce.status, 503)
        self.assertEqual(h_no_nonce.payload["reason"], "missing_leaf_cert_pin")

        # 1) Flooding known device_id from another IP must not rate-limit the legitimate IP.
        devices.leaf_cert_pin = "3" * 64
        paired = self._pair_device(devices, priv, spki_hex)
        for _ in range(CHALLENGE_RATE_LIMIT + 2):
            flood = _FakeHandler(
                body={"device_id": paired["device_id"], "client_nonce": secrets.token_hex(24)},
                client_ip="10.8.8.8",
            )
            devices.auth_challenge(flood)
        self.assertEqual(flood.status, 429)
        legit = _FakeHandler(
            body={"device_id": paired["device_id"], "client_nonce": secrets.token_hex(24)},
            client_ip="192.168.1.50",
        )
        devices.auth_challenge(legit)
        self.assertEqual(legit.status, 200)

        for enabled, failure, said in ((True, ImportError("cryptography"), "cryptography 패키지가 필요합니다"),
                                       (True, OSError("no network"), "리스너를 시작하지 못했습니다"),
                                       (False, OSError("no network"), "")):
            with self.subTest(enabled=enabled, failure=type(failure).__name__):
                starts, errors = self._serve_with_failing_listener(enabled, failure)
                self.assertEqual(starts, int(enabled))
                if said:
                    self.assertIn(said, errors)
                else:
                    self.assertNotIn("리스너", errors)

    def _serve_with_failing_listener(self, enabled, failure):
        import contextlib
        import io
        from unittest import mock

        import test_onboarding

        real = test_onboarding.serve

        def serve(args, *rest):
            args.no_phone_qr = False
            devices = PersonalDevices(args.data, None)
            devices.set_listener_enabled(enabled)
            devices.close()
            return real(args, *rest)

        def check(data, origin, port, secret):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", "/launch", headers={"X-App-Start": secret})
                self.assertEqual(conn.getresponse().status, 303)
            finally:
                conn.close()

        errors = io.StringIO()
        with mock.patch.object(test_onboarding, "serve", serve), \
                mock.patch.object(Listener, "start", side_effect=failure) as start, \
                contextlib.redirect_stderr(errors):
            test_onboarding.TestLocalServerOnboardingAPI()._run_with_server(check)
        return start.call_count, errors.getvalue()

    def test_lazy_cryptography_missing_allows_pc_run_and_rejects_enable(self):
        from unittest import mock

        no_crypto_dir = Path(tempfile.mkdtemp(prefix="rm-nocrypto-"))
        try:
            with mock.patch.dict(sys.modules, {"cryptography": None}):
                devices = PersonalDevices(no_crypto_dir, self.backend)
                self.assertTrue(devices.policy_ok)
                self.assertFalse(devices.listener_enabled)
                en = _FakeHandler(command="POST", body={"action": "enable"})
                devices.manage(en)
                self.assertEqual(en.status, 503)
                self.assertIn("cryptography", en.payload["error"])
                self.assertFalse(devices.listener_enabled)
        finally:
            shutil.rmtree(no_crypto_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
