from datetime import datetime, timedelta, timezone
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
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import urlencode
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server/src"))
from realminute.personal_devices import _challenge_digest  # noqa: E402
from test_personal_devices_live import STAND_IN_WHISPER  # noqa: E402

PHONE_HOST = "192.168.10.5"


def write_leaf(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "RealMinute")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=2)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address(PHONE_HOST))]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = folder / "leaf.pem", folder / "leaf.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


def wav_header_unknown_len(sample_rate=16000):
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16)
            + b"data" + struct.pack("<I", 0xFFFFFFFF))


def make_pcm_seconds(seconds, seed=1):
    return bytes(((i * 31 + seed * 7) & 0xFF) for i in range(int(seconds * 32000)))


def slice_chunks(pcm, sample_rate=16000):
    chunks = []
    pos = 0
    seq = 0
    while pos < len(pcm):
        piece = pcm[pos:pos + 32000]
        if seq == 0:
            piece = wav_header_unknown_len(sample_rate) + piece
        chunks.append(piece)
        pos += 32000
        seq += 1
    return chunks


def sign_hex(priv, domain, *fields):
    return priv.sign(_challenge_digest(domain, *fields), ec.ECDSA(hashes.SHA256())).hex()


def pub_spki_hex(priv):
    return priv.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo).hex()


class SegmentUploadLiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        work = self.work = Path(folder.name).resolve()
        (work / "dist").mkdir()
        for name in ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js"):
            (work / "dist" / name).write_text("x")
        (work / "model.bin").write_text("x")
        (work / "bin").mkdir()
        stand_in = work / "bin" / "whisper-cli"
        stand_in.write_text(STAND_IN_WHISPER, encoding="utf-8")
        stand_in.chmod(0o700)
        self.env = {**os.environ, "PATH": f"{work / 'bin'}{os.pathsep}{os.environ['PATH']}",
                    "MINUTES_PRETRANSCRIBE": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        cert, key = write_leaf(work)
        self.leaf_pin = x509.load_pem_x509_certificate(cert.read_bytes()).fingerprint(hashes.SHA256()).hex()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.phone_port = probe.getsockname()[1]
        secret = secrets.token_hex(32)
        log = (work / "pc.log").open("w")
        self.addCleanup(log.close)
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/local_server.py"), "--data", str(work / "data"), "--desktop",
             "--port", "0", "--model", str(work / "model.bin"), "--dist", str(work / "dist"),
             "--device-listener", "127.0.0.1", str(self.phone_port), PHONE_HOST, str(cert), str(key)],
            env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True,
        )
        self.addCleanup(self._stop_server)
        self.process.stdin.write(secret + "\n")
        self.process.stdin.flush()
        origin = self.process.stdout.readline().strip()
        self.assertTrue(origin, (work / "pc.log").read_text())
        self.pc_port = int(origin.rsplit(":", 1)[1])
        self.pc_conn = http.client.HTTPConnection("127.0.0.1", self.pc_port, timeout=10)
        self.pc_conn.request("GET", "/launch", headers={
            "Host": f"127.0.0.1:{self.pc_port}", "X-App-Start": secret})
        resp = self.pc_conn.getresponse()
        resp.read()
        self.pc_cookie = resp.getheader("Set-Cookie").split(";", 1)[0]
        self.pc_conn.close()

    def _stop_server(self):
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        if self.process.stdout and not self.process.stdout.closed:
            self.process.stdout.close()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()

    def _pc_api(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.pc_port, timeout=10)
        host = f"127.0.0.1:{self.pc_port}"
        headers = {"Host": host, "Origin": f"http://{host}", "Cookie": self.pc_cookie,
                   "X-Requested-With": "XMLHttpRequest"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw)

    def _phone_req(self, method, path, body=None, content_type="application/json", token=None, device_id=None):
        ctx = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection("127.0.0.1", self.phone_port, timeout=15, context=ctx)
        host = f"{PHONE_HOST}:{self.phone_port}"
        headers = {"Host": host, "Origin": f"https://{host}", "X-Requested-With": "XMLHttpRequest"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if device_id:
            headers["X-Device-Id"] = device_id
        data = None
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                data = bytes(body)
            else:
                data = json.dumps(body).encode()
            headers["Content-Type"] = content_type
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw) if raw else {}

    def _pair_phone(self):
        st, ticket = self._pc_api("POST", "/api/personal-devices", {"action": "pair"})
        self.assertEqual(st, 200, ticket)
        priv = ec.generate_private_key(ec.SECP256R1())
        pub_hex = priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint).hex()
        st, paired = self._phone_req("POST", "/mobile/pair", {
            "code": ticket["code"],
            "device_pub": pub_hex,
        })
        self.assertEqual(st, 200, paired)
        return {
            "priv": priv,
            "device_id": paired["device_id"],
            "token": paired["session_token"],
            "pc_id": paired["pc_id"],
        }

    def test_damaged_meeting_answers_409_and_keeps_its_folder(self):
        phone = self._pair_phone()
        auth = {"token": phone["token"], "device_id": phone["device_id"]}
        key = uuid.uuid4().hex
        start = {"recording_key": key, "mime_type": "audio/wav"}
        st, started = self._phone_req("POST", "/mobile/recording/start", start, **auth)
        self.assertEqual(st, 200, started)
        sid = started["session_id"]
        folder = self.work / "data/recordings" / sid
        (folder / "metadata.json").write_text("{")
        self._restart_server()

        def files():
            return {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()}

        before = files()
        chunk = slice_chunks(make_pcm_seconds(1))[0]
        query = urlencode({"session_id": sid, "recording_key": key, "first_seq": 0, "sizes": str(len(chunk))})
        writes = (
            ("/mobile/recording/start", start, "application/json"),
            (f"/mobile/recording/chunks?{query}", chunk, "application/octet-stream"),
            ("/mobile/recording/stop", {"session_id": sid, "recording_key": key, "chunk_total": 1},
             "application/json"),
        )
        for path, body, content_type in writes:
            st, reply = self._phone_req("POST", path, body, content_type, **auth)
            self.assertEqual((st, reply.get("block")), (409, "metadata-damaged"), reply)
        self.assertEqual(files(), before)

    def _restart_server(self):
        args = self.process.args
        self._stop_server()
        log = (self.work / "pc.log").open("a")
        self.addCleanup(log.close)
        self.process = subprocess.Popen(
            args, env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True,
        )
        self.process.stdin.write(secrets.token_hex(32) + "\n")
        self.process.stdin.flush()
        self.assertTrue(self.process.stdout.readline().strip(), (self.work / "pc.log").read_text())

    def test_full_segment_upload_dedup_conflict_and_isolation(self):
        phone1 = self._pair_phone()
        phone2 = self._pair_phone()
        clip_uuid = str(uuid.uuid4())
        rec_key = clip_uuid.replace("-", "")
        pcm = make_pcm_seconds(3.5, seed=3)
        chunks = slice_chunks(pcm)
        self.assertEqual(len(chunks), 4)

        # 1. Start is idempotent
        st, started = self._phone_req("POST", "/mobile/recording/start", {
            "recording_key": rec_key,
            "mime_type": "audio/wav",
            "recording_started_at": "2026-12-23T10:00:00+09:00",
            "meeting_date": "2026-12-23",
            "time_zone": "Asia/Seoul",
        }, token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, started)
        sid = started["session_id"]

        st, started2 = self._phone_req("POST", "/mobile/recording/start", {
            "recording_key": rec_key,
            "mime_type": "audio/wav",
        }, token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, started2)
        self.assertEqual(started2["session_id"], sid)

        # 2. upload-status must NOT report found while recording is in progress
        st, ustatus = self._phone_req("GET", f"/mobile/upload-status?upload_key={clip_uuid}",
                                        token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, ustatus)
        self.assertEqual(ustatus["reason"], "not_found")

        # 3. Upload first two chunks (out-of-order: send 0,1 then 3, leaving gap at 2)
        qs = urlencode({
            "session_id": sid, "recording_key": rec_key, "first_seq": 0,
            "sizes": ",".join(str(len(c)) for c in chunks[:2]),
        })
        st, res = self._phone_req("POST", f"/mobile/recording/chunks?{qs}",
                                  body=b"".join(chunks[:2]), content_type="application/octet-stream",
                                  token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, res)

        # Duplicate retry is deduped
        st, res_dup = self._phone_req("POST", f"/mobile/recording/chunks?{qs}",
                                      body=b"".join(chunks[:2]), content_type="application/octet-stream",
                                      token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, res_dup)
        self.assertTrue(res_dup.get("dedup"))

        # Conflict on same seq with different bytes -> 409 chunk-conflict
        bad_chunk = bytearray(chunks[1])
        bad_chunk[0] ^= 0xFF
        qs_bad = urlencode({"session_id": sid, "recording_key": rec_key, "first_seq": 1, "sizes": str(len(bad_chunk))})
        st, res_bad = self._phone_req("POST", f"/mobile/recording/chunks?{qs_bad}",
                                      body=bytes(bad_chunk), content_type="application/octet-stream",
                                      token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 409, res_bad)
        self.assertEqual(res_bad.get("block"), "chunk-conflict")

        # Upload seq 3 (leaving seq 2 missing)
        qs3 = urlencode({"session_id": sid, "recording_key": rec_key, "first_seq": 3, "sizes": str(len(chunks[3]))})
        st, res3 = self._phone_req("POST", f"/mobile/recording/chunks?{qs3}",
                                   body=chunks[3], content_type="application/octet-stream",
                                   token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, res3)
        self.assertIn(2, res3.get("missing", []))

        # 4. Premature stop fails with chunk-gap and leaves upload-status not_found
        st, stop_gap = self._phone_req("POST", "/mobile/recording/stop", {
            "session_id": sid, "recording_key": rec_key, "chunk_total": 4, "duration_seconds": 3.5,
        }, token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 409, stop_gap)
        self.assertEqual(stop_gap.get("block"), "chunk-gap")
        self.assertIn(2, stop_gap.get("missing", []))

        st, ustatus2 = self._phone_req("GET", f"/mobile/upload-status?upload_key={clip_uuid}",
                                         token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200)
        self.assertEqual(ustatus2["reason"], "not_found")

        # 5. Another paired phone CANNOT touch this session
        qs_other = urlencode({"session_id": sid, "recording_key": rec_key})
        st, other = self._phone_req("GET", f"/mobile/recording/receipts?{qs_other}",
                                    token=phone2["token"], device_id=phone2["device_id"])
        self.assertEqual(st, 404, other)
        self.assertEqual(other.get("reason"), "pc_only_excluded")

        # 6. Upload missing seq 2, then stop
        qs2 = urlencode({"session_id": sid, "recording_key": rec_key, "first_seq": 2, "sizes": str(len(chunks[2]))})
        st, res2 = self._phone_req("POST", f"/mobile/recording/chunks?{qs2}",
                                   body=chunks[2], content_type="application/octet-stream",
                                   token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, res2)

        st, stopped = self._phone_req("POST", "/mobile/recording/stop", {
            "session_id": sid, "recording_key": rec_key, "chunk_total": 4, "duration_seconds": 3.5,
        }, token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, stopped)
        self.assertTrue(stopped.get("ok"))

        # 7. Receipts report complete and every sha/len matches local chunks
        qs_rec = urlencode({"session_id": sid, "recording_key": rec_key, "verify": "1"})
        st, receipts = self._phone_req(
            "GET", f"/mobile/recording/receipts?{qs_rec}",
            token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, receipts)
        self.assertTrue(receipts["complete"], receipts)
        for i, chunk in enumerate(chunks):
            entry = receipts["receipts"][str(i)]
            self.assertEqual(entry["len"], len(chunk))
            self.assertEqual(entry["sha"], hashlib.sha256(chunk).hexdigest())

        # 8. upload-status now reports found, and /mobile/upload deduplicates
        st, ustatus3 = self._phone_req("GET", f"/mobile/upload-status?upload_key={clip_uuid}",
                                         token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, ustatus3)
        self.assertEqual(ustatus3["reason"], "found")
        self.assertEqual(ustatus3["session_id"], sid)

        qs_up = urlencode({"upload_key": clip_uuid, "mime_type": "audio/wav", "meeting_date": "2026-12-23"})
        st, up_dup = self._phone_req("POST", f"/mobile/upload?{qs_up}",
                                     body=wav_header_unknown_len() + pcm, content_type="application/octet-stream",
                                     token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 200, up_dup)
        self.assertTrue(up_dup.get("deduplicated"))
        self.assertEqual(up_dup["session_id"], sid)

        # 9. Verify assembled WAV decodes to full duration if ffprobe is present
        if shutil.which("ffprobe"):
            wav_path = self.work / "data" / "recordings" / sid / "audio.wav"
            self.assertTrue(wav_path.is_file(), f"missing {wav_path}")
            out = subprocess.check_output([
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(wav_path),
            ], text=True).strip()
            self.assertAlmostEqual(float(out), 3.5, delta=0.1)

        st, pco = self._pc_api("POST", "/api/personal-devices", {"action": "visibility", "session_id": sid, "pc_only": True})
        self.assertEqual(st, 200, pco)
        qs_blk = urlencode({"session_id": sid, "recording_key": rec_key})
        st, blocked = self._phone_req("GET", f"/mobile/recording/receipts?{qs_blk}",
                                      token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 404, blocked)
        self.assertEqual(blocked.get("reason"), "pc_only_excluded")
        st, blocked_start = self._phone_req("POST", "/mobile/recording/start", {
            "recording_key": rec_key, "mime_type": "audio/wav",
        }, token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 404, blocked_start)
        self.assertEqual(blocked_start.get("reason"), "pc_only_excluded")
        for method, path, body, kind in (
            ("GET", f"/mobile/upload-status?upload_key={clip_uuid}", None, "application/json"),
            ("POST", f"/mobile/upload?{qs_up}", wav_header_unknown_len() + pcm, "application/octet-stream"),
            ("POST", f"/mobile/recording/chunks?{qs2}", chunks[2], "application/octet-stream"),
            ("POST", "/mobile/recording/stop",
             {"session_id": sid, "recording_key": rec_key, "chunk_total": 4}, "application/json"),
        ):
            st, res = self._phone_req(method, path, body=body, content_type=kind,
                                      token=phone1["token"], device_id=phone1["device_id"])
            self.assertEqual((st, res.get("reason")), (404, "pc_only_excluded"), path)

        # 11. Revoking phone1 blocks further requests with 401
        st, rev = self._pc_api("POST", "/api/personal-devices", {"action": "revoke", "device_id": phone1["device_id"]})
        self.assertEqual(st, 200, rev)
        st, after_rev = self._phone_req("POST", "/mobile/recording/start", {
            "recording_key": str(uuid.uuid4()).replace("-", ""), "mime_type": "audio/wav",
        }, token=phone1["token"], device_id=phone1["device_id"])
        self.assertEqual(st, 401, after_rev)


if __name__ == "__main__":
    unittest.main()
