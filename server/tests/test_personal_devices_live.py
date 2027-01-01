from datetime import datetime, timedelta, timezone
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import urlencode
import uuid
import wave

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parents[2]
PHONE_HOST = "192.168.10.5"
SPOKEN = "다음 주까지 초안을 보내기로 합의했습니다."
STAND_IN_WHISPER = f"""#!/bin/sh
while [ $# -gt 1 ]; do
  [ "$1" = "-of" ] && out="$2"
  shift
done
cat > "$out.json" <<'JSON'
{{"transcription": [{{"offsets": {{"from": 0, "to": 900}}, "text": "{SPOKEN}"}}]}}
JSON
"""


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


def tone_wav():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x20\x00\xe0" * 8000)
    return buffer.getvalue()


@unittest.skipIf(os.name == "nt", "the stand-in whisper-cli is a shell script")
@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class PhoneServerTests(unittest.TestCase):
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
        cert, key = write_leaf(work)
        self.leaf_pin = x509.load_pem_x509_certificate(cert.read_bytes()).fingerprint(hashes.SHA256()).hex()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        secret = secrets.token_hex(32)
        log = (work / "pc.log").open("w")
        self.addCleanup(log.close)
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/local_server.py"), "--data", str(work / "data"), "--desktop",
             "--port", "0", "--model", str(work / "model.bin"), "--dist", str(work / "dist"),
             "--device-listener", "127.0.0.1", str(self.port), PHONE_HOST, str(cert), str(key)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True,
            env={**os.environ, "PATH": f"{work / 'bin'}{os.pathsep}{os.environ['PATH']}",
                 "PYTHONDONTWRITEBYTECODE": "1"})
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 30)
        self.addCleanup(process.stdin.close)
        process.stdin.write(secret + "\n")
        process.stdin.flush()
        origin = process.stdout.readline().strip()
        self.assertTrue(origin, (work / "pc.log").read_text())
        self.local = origin.removeprefix("http://")
        launched = self.local_request("GET", "/launch", headers={"X-App-Start": secret})
        self.cookie = launched.getheader("Set-Cookie").split(";")[0]

    def local_request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(self.local, timeout=30)
        self.addCleanup(connection.close)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        response.data = response.read()
        return response

    def manage(self, body=None):
        headers = {"Cookie": self.cookie, "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        response = self.local_request("POST" if body else "GET", "/api/personal-devices",
                                      json.dumps(body) if body else None, headers)
        self.assertEqual(200, response.status, response.data)
        return json.loads(response.data)

    def phone(self, method, path, body=None, headers=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=30, context=context)
        self.addCleanup(connection.close)
        host = f"{PHONE_HOST}:{self.port}"
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        connection.request(method, path, body=body, headers={
            "Host": host, "Origin": f"https://{host}", "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def pair_device(self):
        code = self.manage({"action": "pair"})["code"]
        key = ec.generate_private_key(ec.SECP256R1())
        public = key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        status, paired = self.phone("POST", "/mobile/pair", {"code": code, "device_pub": public.hex()})
        self.assertEqual(200, status, paired)
        return paired

    def device_headers(self):
        paired = self.pair_device()
        return {"Authorization": f"Bearer {paired['session_token']}", "X-Device-Id": paired["device_id"]}

    def upload(self, auth, key, audio):
        return self.phone(
            "POST", f"/mobile/upload?upload_key={key}&mime_type=audio%2Fwav&meeting_date=2026-12-23", audio,
            {**auth, "Content-Type": "application/octet-stream"})

    def test_paired_phone_upload_is_stored(self):
        auth = self.device_headers()
        key, audio = str(uuid.uuid4()), tone_wav()

        status, stored = self.upload(auth, key, audio)

        self.assertEqual(200, status, stored)
        self.assertTrue(stored["session_id"])
        status, found = self.phone("GET", f"/mobile/upload-status?upload_key={key}", headers=auth)
        self.assertEqual((200, stored["session_id"]), (status, found["session_id"]))
        status, again = self.upload(auth, key, audio)
        self.assertEqual((200, stored["session_id"]), (status, again["session_id"]))

    def pc_api(self, method, path, body=None):
        headers = {"Cookie": self.cookie, "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        response = self.local_request(method, path, json.dumps(body) if body else None, headers)
        return response.status, json.loads(response.data)

    def test_pc_stops_and_transcribes_a_phone_upload(self):
        auth = self.device_headers()
        status, stored = self.upload(auth, str(uuid.uuid4()), tone_wav())
        self.assertEqual(200, status, stored)
        sid = stored["session_id"]

        status, stopped = self.pc_api("POST", "/api/meetings/stop", {"session_id": sid})
        self.assertEqual(200, status, stopped)
        status, queued = self.pc_api("POST", "/api/meetings/transcribe",
                                     {"session_id": sid, "operation": "transcript_only", "force_short": True})
        self.assertEqual(202, status, queued)
        deadline = time.monotonic() + 30
        while True:
            status, job = self.pc_api("GET", f"/api/meetings/job?{urlencode({'job_id': queued['job_id']})}")
            self.assertEqual(200, status, job)
            if job["job"]["stage"] not in ("queued", "running"):
                break
            self.assertLess(time.monotonic(), deadline, job)
            time.sleep(0.1)

        status, transcript = self.pc_api("GET", f"/api/meetings/transcript?{urlencode({'session_id': sid})}")
        self.assertEqual(200, status, (job, transcript))
        self.assertIn(SPOKEN, transcript["transcript"])

    def test_phone_cannot_read_or_drive_meetings(self):
        auth = self.device_headers()
        for method, path in (
            ("GET", "/mobile/sessions"), ("GET", "/mobile/job?job_id=a"), ("GET", "/mobile/minutes?session_id=a"),
            ("GET", "/mobile/transcript?session_id=a"), ("POST", "/mobile/stop"), ("POST", "/mobile/transcribe"),
            ("POST", "/mobile/personal-draft"), ("POST", "/mobile/member-logout"),
        ):
            status, reply = self.phone(method, path, {} if method == "POST" else None, auth)
            self.assertEqual((404, "not_found"), (status, reply.get("reason")), path)

    def test_meeting_without_all_its_audio_is_not_reported_stored(self):
        auth = self.device_headers()
        key, audio = str(uuid.uuid4()), tone_wav()
        response = self.local_request(
            "POST", f"/api/meetings/upload?upload_key=mobile-{key}&mime_type=audio%2Fwav", audio[:16044],
            {"Cookie": self.cookie, "X-Requested-With": "XMLHttpRequest",
             "Content-Type": "application/octet-stream"})
        self.assertEqual(200, response.status, response.data)
        sid = json.loads(response.data)["session_id"]
        ledger = self.work / "data" / "recordings" / "upload_keys.json"
        ledger.write_text(json.dumps({f"mobile-{key}": {"session_id": sid, "audio_sha": None, "reserved": True}}))

        status, found = self.phone("GET", f"/mobile/upload-status?upload_key={key}", headers=auth)
        self.assertEqual((200, None), (status, found.get("session_id")), found)
        status, refused = self.upload(auth, key, audio)
        self.assertEqual(409, status, refused)


if __name__ == "__main__":
    unittest.main()
