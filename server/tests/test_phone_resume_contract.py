"""What the PC must keep so an installed phone app can finish an unsent recording and stay paired.

A failure means an update would cut that off: fix the product, not the expected value.
"""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import uuid

import test_personal_devices_rm2 as rm2
import test_personal_devices_segments as segments
from realminute.personal_devices import MOBILE_UPLOAD, PersonalDevices


class StoredKeyValues(unittest.TestCase):
    def test_recording_key_formula(self):
        handler = SimpleNamespace(_meet_device_principal=lambda: hashlib.sha256(b"owner").hexdigest())
        self.assertEqual(
            PersonalDevices._recording_scoped_key(handler, {"device_id": "c" * 32}, "e" * 32),
            "a9686f5eee95246957fe98ab7ad49aa3e8ef356e3d73a10e8093944b7e1e4b34")

    def test_account_scope_formula(self):
        with tempfile.TemporaryDirectory() as folder:
            policy = Path(folder) / "pc-only.json"
            policy.with_name("recording-scope").write_text("1" * 64, encoding="ascii")
            stub = SimpleNamespace(policy=policy)
            member = SimpleNamespace(target="local-owner")
            self.assertEqual(
                PersonalDevices._current_account_scope(stub, member),
                "09759958929cd223b143f29d5e17f983c501d89de20a5fb8b445d952bdc829b3")

    def test_whole_file_upload_key_prefix(self):
        self.assertEqual(MOBILE_UPLOAD, "mobile-")


class PairingAndRecordingSurviveRestart(unittest.TestCase):
    setUp = segments.SegmentUploadLiveTests.setUp
    _stop_server = segments.SegmentUploadLiveTests._stop_server
    _pc_api = segments.SegmentUploadLiveTests._pc_api
    _phone_req = segments.SegmentUploadLiveTests._phone_req
    _pair_phone = segments.SegmentUploadLiveTests._pair_phone

    def _restart(self):
        self._stop_server()
        log = (self.work / "pc.log").open("a")
        self.addCleanup(log.close)
        self.process = segments.subprocess.Popen(
            self.process.args, env=self.env, stdin=segments.subprocess.PIPE, stdout=segments.subprocess.PIPE,
            stderr=log, text=True)
        secret = segments.secrets.token_hex(32)
        self.process.stdin.write(secret + "\n")
        self.process.stdin.flush()
        origin = self.process.stdout.readline().strip()
        self.assertTrue(origin, (self.work / "pc.log").read_text())
        self.pc_port = int(origin.rsplit(":", 1)[1])
        connection = segments.http.client.HTTPConnection("127.0.0.1", self.pc_port, timeout=10)
        connection.request("GET", "/launch", headers={"Host": f"127.0.0.1:{self.pc_port}", "X-App-Start": secret})
        launched = connection.getresponse()
        launched.read()
        self.pc_cookie = launched.getheader("Set-Cookie").split(";", 1)[0]
        connection.close()

    def _sign_in(self, phone):
        nonce = segments.secrets.token_urlsafe(32)
        status, challenge = self._phone_req(
            "POST", "/mobile/auth/challenge", {"device_id": phone["device_id"], "client_nonce": nonce})
        self.assertEqual(status, 200, challenge)
        signature = rm2._sign(
            phone["priv"], "RM-DEV-V2", phone["pc_id"], phone["device_id"], challenge["account_scope"],
            challenge["server_nonce"], self.leaf_pin)
        status, granted = self._phone_req("POST", "/mobile/auth/token", {
            "device_id": phone["device_id"], "server_nonce": challenge["server_nonce"], "device_sig": signature})
        self.assertEqual(status, 200, granted)
        return challenge["account_scope"], granted["session_token"]

    def test_paired_phone_resumes_the_same_meeting(self):
        phone = self._pair_phone()
        scope, token = self._sign_in(phone)
        key = uuid.uuid4().hex
        body = {"recording_key": key, "mime_type": "audio/wav"}
        status, started = self._phone_req(
            "POST", "/mobile/recording/start", body, token=token, device_id=phone["device_id"])
        self.assertEqual(status, 200, started)
        principal = hashlib.sha256(b"owner").hexdigest()
        stored = hashlib.sha256(f"{principal}:mobile:{phone['device_id']}:{key}".encode()).hexdigest()
        metadata = self.work / "data" / "recordings" / started["session_id"] / "metadata.json"
        self.assertEqual(json.loads(metadata.read_text(encoding="utf-8"))["device_recording_key"], stored)

        self._restart()

        scope_after, token = self._sign_in(phone)
        self.assertEqual(scope_after, scope)
        status, resumed = self._phone_req(
            "POST", "/mobile/recording/start", body, token=token, device_id=phone["device_id"])
        self.assertEqual((status, resumed.get("session_id")), (200, started["session_id"]), resumed)

        again = self._pair_phone()
        status, other = self._phone_req(
            "POST", "/mobile/recording/start", body, token=again["token"], device_id=again["device_id"])
        print(f"\nNOW pairing again, same recording: HTTP {status}, "
              f"same meeting = {other.get('session_id') == started['session_id']}")


if __name__ == "__main__":
    unittest.main()
