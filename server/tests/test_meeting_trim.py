from __future__ import annotations

import http.client
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import job, media_process, publish, web
from test_teamserver import TeamServerTest

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg required")
class MeetingTrimTest(unittest.TestCase):
    request = TeamServerTest.request

    def setUp(self):
        TeamServerTest.setUp(self)
        status, raw = self.call("start", {"prepare": True, "title": "Demo review", "time_zone": "Asia/Seoul"})
        self.assertEqual(status, 200, raw)
        self.sid = raw["session_id"]
        self.session = web._MEET_BACKEND.session_manager.get_session(self.sid)
        self.audio = self.session.audio_path
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=65",
                        "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]", "-map", "[a]",
                        "-c:a", "libopus", "-b:a", "32k", str(self.audio)], check=True, timeout=120)
        self.original = self.audio.read_bytes()
        self.session.status = "completed"
        self.session.duration_seconds = 68.0
        self.session._save_metadata()

    def call(self, name, body, user="seojin"):
        status, raw, _ = self.request("POST", "/api/meetings/" + name, user, body=json.dumps(body).encode())
        return status, json.loads(raw)

    def trim(self, end_sec=4.0, **extra):
        return self.call("trim", {"session_id": self.sid, "end_sec": end_sec, **extra})

    def test_suggests_the_silent_tail_and_cuts_a_copy(self):
        status, found = self.call("trim/suggest", {"session_id": self.sid})
        self.assertEqual(status, 200, found)
        self.assertTrue(1.0 <= found["suggested_end_sec"] <= 6.0, found)
        self.session.last_transcript_receipt = {"mode": "live"}

        status, done = self.trim(suggested_from={"not": "stored"})

        self.assertEqual(status, 200, done)
        self.assertEqual(set(done["trim"]), {"end_sec", "end_formatted", "original_duration_formatted"})
        copy = self.session.effective_audio_path()
        self.assertEqual(copy, self.session.trimmed_audio_path.resolve())
        self.assertLess(copy.stat().st_size, len(self.original))
        self.assertEqual(self.audio.read_bytes(), self.original)
        self.assertEqual(self.session.last_transcript_receipt, {})
        self.assertIsNone(self.session.trim_info["suggested_from"])
        self.assertTrue(self.session.verify_effective_audio()["ok"])

    def test_viewers_may_neither_cut_nor_run_the_analysis(self):
        def as_admin(name, **body):
            return self.request("POST", "/api/meetings/" + name, "yuna", groups="admins",
                                body=json.dumps({"session_id": self.sid, **body}).encode())[:2]

        status, raw = as_admin("access", user="yuna", role="viewer")
        self.assertEqual(status, 200, raw)
        for name in ("trim", "trim/suggest"):
            status, raw = as_admin(name, end_sec=4.0)
            self.assertEqual(status, 403, (name, raw))
            status, raw = self.call(name, {"session_id": self.sid, "end_sec": 4.0}, user="yuna")
            self.assertEqual(status, 404, (name, raw))
        self.assertEqual(self.session.trim_info, {})

    def test_end_must_be_a_finite_number_inside_the_recording(self):
        for end_sec in (None, True, "4", float("nan"), 10 ** 400, 0.5, 67.5):
            status, raw = self.trim(end_sec)
            self.assertEqual(status, 400, (end_sec, raw))
        self.assertEqual(self.session.trim_info, {})

    def test_refused_while_recording_working_or_confirmed(self):
        store = web._MEET_BACKEND.job_store
        store.create("synthetic-job", self.sid, "minutes", {})
        self.assertEqual(self.trim()[0], 409)
        store.update("synthetic-job", stage="failed")
        held = []

        def while_cutting(end_sec):
            with self.assertRaises(TimeoutError):
                with job._SubmitFileLock(store.jobs_dir, timeout=0.2):
                    pass
            held.append(end_sec)
            return {"ok": False, "error": "stop here"}

        with mock.patch.object(self.session, "apply_trim", while_cutting):
            self.assertEqual(self.trim()[0], 400)
        self.assertEqual(held, [4.0])
        with mock.patch.object(publish, "read_confirmation", return_value={"version": 1}):
            self.assertEqual(self.trim()[0], 409)
        self.session.status = "recording"
        self.assertEqual(self.trim()[0], 409)
        self.assertEqual(self.call("trim/suggest", {"session_id": self.sid})[0], 409)
        self.assertEqual(self.session.trim_info, {})

    def test_a_failed_cut_keeps_the_earlier_copy(self):
        self.assertEqual(self.trim()[0], 200)
        copy = self.session.effective_audio_path()
        before = copy.read_bytes()
        real = media_process.run

        def half_written(command, **kwargs):
            if command[0] != "ffmpeg" or "-t" not in command:
                return real(command, **kwargs)
            Path(command[-1]).write_bytes(b"half")
            return subprocess.CompletedProcess(command, 1, "", f"broke on {command[-1]}")

        with mock.patch.object(media_process, "run", half_written):
            status, raw = self.trim(2.0)

        self.assertEqual(status, 400, raw)
        self.assertNotIn(str(self.session.session_dir), raw["error"])
        self.assertEqual(copy.read_bytes(), before)
        self.assertTrue(self.session.verify_effective_audio()["ok"])
        self.assertEqual(sorted(p.name for p in self.session.session_dir.glob(".trim-*")), [])

    def test_a_link_at_the_copys_name_is_replaced_not_written_through(self):
        outside = Path(self.session.session_dir).parent / "outside.webm"
        outside.write_bytes(b"keep me")
        self.session.trimmed_audio_path.symlink_to(outside)

        self.assertEqual(self.trim()[0], 200)

        self.assertEqual(outside.read_bytes(), b"keep me")
        self.assertFalse(self.session.trimmed_audio_path.is_symlink())

    def test_audio_linked_from_outside_the_meeting_is_refused(self):
        outside = Path(self.session.session_dir).parent / "outside.webm"
        self.audio.rename(outside)
        self.audio.symlink_to(outside)

        status, raw = self.trim()
        self.assertEqual(status, 400, raw)
        status, raw = self.call("trim/suggest", {"session_id": self.sid})
        self.assertEqual(status, 409, raw)
        self.assertEqual(self.session.trim_info, {})
        self.assertEqual(outside.read_bytes(), self.original)


class DesktopTrimRouteTest(unittest.TestCase):
    def test_the_desktop_app_reaches_both_routes(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        work = Path(folder.name).resolve()
        (work / "dist").mkdir()
        for name in ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js"):
            (work / "dist" / name).write_text("x")
        (work / "model.bin").write_text("x")
        secret = secrets.token_hex(32)
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "scripts/local_server.py"), "--data", str(work / "data"), "--desktop",
             "--port", "0", "--model", str(work / "model.bin"), "--dist", str(work / "dist"), "--no-phone-qr"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 30)
        self.addCleanup(process.stdin.close)
        process.stdin.write(secret + "\n")
        process.stdin.flush()
        connection = http.client.HTTPConnection(process.stdout.readline().strip().removeprefix("http://"), timeout=30)
        self.addCleanup(connection.close)

        def send(method, path, headers, body=None):
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response, response.read()

        launched, _ = send("GET", "/launch", {"X-App-Start": secret})
        headers = {"Cookie": launched.getheader("Set-Cookie").split(";")[0],
                   "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        for name in ("trim", "trim/suggest"):
            response, raw = send("POST", "/api/meetings/" + name, headers, json.dumps({"session_id": "x y"}))
            self.assertEqual(response.status, 400, (name, raw))


if __name__ == "__main__":
    unittest.main()
