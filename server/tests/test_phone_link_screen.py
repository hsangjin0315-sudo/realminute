import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipIf(os.name == "nt", "the stand-in whisper-cli is a shell script")
@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class PhoneLinkScreenTests(unittest.TestCase):
    def test_personal_desktop_page_offers_the_phone_screen_and_stays_off(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder).resolve()
            (work / "dist").mkdir()
            for name in ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js"):
                (work / "dist" / name).write_text("x")
            (work / "model.bin").write_text("x")
            (work / "bin").mkdir()
            stand_in = work / "bin" / "whisper-cli"
            stand_in.write_text("#!/bin/sh\n")
            stand_in.chmod(0o700)
            secret = secrets.token_hex(32)
            process = subprocess.Popen(
                [sys.executable, str(ROOT / "scripts/local_server.py"), "--data", str(work / "data"), "--desktop",
                 "--port", "0", "--model", str(work / "model.bin"), "--dist", str(work / "dist")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                env={**os.environ, "PATH": f"{work / 'bin'}{os.pathsep}{os.environ['PATH']}",
                     "PYTHONDONTWRITEBYTECODE": "1"})
            try:
                process.stdin.write(secret + "\n")
                process.stdin.flush()
                address = process.stdout.readline().strip().removeprefix("http://")

                def get(path, headers):
                    connection = http.client.HTTPConnection(address, timeout=30)
                    try:
                        connection.request("GET", path, headers=headers)
                        response = connection.getresponse()
                        return response, response.read().decode()
                    finally:
                        connection.close()

                launched, _ = get("/launch", {"X-App-Start": secret})
                cookie = {"Cookie": launched.getheader("Set-Cookie").split(";")[0]}
                _, page = get("/", cookie)
                _, state = get("/api/personal-devices", cookie)
            finally:
                process.stdin.close()
                process.wait(30)
                process.stdout.close()

        self.assertIn('data-phone-link="1"', page)
        self.assertIn('"listener_enabled": false', state)
        self.assertIn('"listener_running": false', state)

    def test_restart_with_failed_listener_reports_listener_not_running(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder).resolve()
            (work / "dist").mkdir()
            for name in ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js"):
                (work / "dist" / name).write_text("x")
            (work / "model.bin").write_text("x")
            (work / "bin").mkdir()
            stand_in = work / "bin" / "whisper-cli"
            stand_in.write_text("#!/bin/sh\n")
            stand_in.chmod(0o700)
            (work / "data").mkdir(mode=0o700)
            (work / "data" / "paired-devices.json").write_text(json.dumps({
                "version": 2,
                "pc_id": "",
                "listener_enabled": True,
                "devices": {},
                "uploads": {},
            }))
            secret = secrets.token_hex(32)
            process = subprocess.Popen(
                [sys.executable, str(ROOT / "scripts/local_server.py"), "--data", str(work / "data"), "--desktop",
                 "--port", "0", "--model", str(work / "model.bin"), "--dist", str(work / "dist")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                env={**os.environ, "PATH": f"{work / 'bin'}{os.pathsep}{os.environ['PATH']}",
                     "PYTHONDONTWRITEBYTECODE": "1"})
            try:
                process.stdin.write(secret + "\n")
                process.stdin.flush()
                address = process.stdout.readline().strip().removeprefix("http://")

                def request(method, path, headers, body=None):
                    connection = http.client.HTTPConnection(address, timeout=30)
                    try:
                        connection.request(method, path, body=body, headers=headers)
                        response = connection.getresponse()
                        return response, response.read().decode()
                    finally:
                        connection.close()

                launched, _ = request("GET", "/launch", {"X-App-Start": secret})
                cookie = {"Cookie": launched.getheader("Set-Cookie").split(";")[0]}
                state_res, state = request("GET", "/api/personal-devices", cookie)
                no_auth, _ = request("GET", "/api/personal-devices", {})
                bad_origin, _ = request("GET", "/api/personal-devices", {**cookie, "Origin": "https://evil.example"})
                bad_host, _ = request("GET", "/api/personal-devices", {**cookie, "Host": "evil.example"})
                no_xhr, _ = request("POST", "/api/personal-devices", cookie, json.dumps({"action": "enable"}))
            finally:
                process.stdin.close()
                process.wait(30)
                process.stdout.close()

        self.assertEqual(state_res.status, 200, state)
        payload = json.loads(state)
        self.assertTrue(payload["listener_enabled"])
        self.assertFalse(payload["listener_running"])
        self.assertEqual(no_auth.status, 401)
        self.assertEqual(bad_origin.status, 403)
        self.assertEqual(bad_host.status, 403)
        self.assertEqual(no_xhr.status, 403)


if __name__ == "__main__":
    unittest.main()
