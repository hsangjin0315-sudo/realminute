"""Seekable playback copy and bounded-memory audio streaming (synthetic audio, made at runtime)."""
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from realminute import recording, web
from realminute.recording import RecordingServer

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_cueless_webm(dest: Path, seconds: int = 20) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:a", "libopus", "-f", "webm", "-live", "1", str(dest)], check=True)


def probe_duration(path: Path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        capture_output=True, text=True).stdout
    value = (json.loads(out or "{}").get("format") or {}).get("duration")
    return float(value) if value not in (None, "N/A") else None


def atom_order(path: Path):
    """Top-level MP4 atom names in file order."""
    data = path.read_bytes()
    pos, names = 0, []
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        names.append(data[pos + 4:pos + 8].decode("latin1"))
        if size < 8:
            break
        pos += size
    return names


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")

    def _write(self, status, content_type, body, headers=None):
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload):
        self._write(status, "application/json", json.dumps(payload).encode())

    def do_GET(self):
        parsed = urlparse(self.path)
        if not self._route_meetings_get(parsed.path, parse_qs(parsed.query), parsed):
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class PlaybackCopyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.src = Path(cls.tmp.name) / "src.webm"
        if HAVE_FFMPEG:
            make_cueless_webm(cls.src)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def get(self, sid, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=20)
        conn.request("GET", f"/api/meetings/audio?session_id={sid}", headers=headers or {})
        r = conn.getresponse()
        data = r.read()
        head = dict(r.getheaders())
        conn.close()
        return r.status, head, data

    def session(self, audio=None):
        s = self.backend.session_manager.create_session(title="synthetic")
        s.audio_path.write_bytes(audio if audio is not None else self.src.read_bytes())
        s.status = "completed"
        return s

    def wait_copy(self, s, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            copy = s.playback_copy(s.audio_path)
            if copy and s.playback_ready():
                return copy
            time.sleep(0.1)
        self.fail("playback copy was not built")

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg required")
    def test_copy_is_light_faststart_aac_original_untouched(self):
        s = self.session()
        original = s.audio_path.read_bytes()
        self.assertIsNone(probe_duration(s.audio_path))
        self.assertFalse(s.playback_ready())
        self.assertTrue(s.schedule_playback_copy())
        copy = self.wait_copy(s)
        self.assertEqual(copy.suffix, ".m4a")
        self.assertAlmostEqual(probe_duration(copy), 20, delta=0.5)
        names = atom_order(copy)
        self.assertLess(names.index("moov"), names.index("mdat"))  # faststart
        info = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name,channels", "-of", "json", str(copy)],
            capture_output=True, text=True).stdout
        stream = json.loads(info)["streams"][0]
        self.assertEqual((stream["codec_name"], stream["channels"]), ("aac", 1))
        self.assertEqual(s.audio_path.read_bytes(), original)
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", "15", "-i", str(copy), "-t", "1",
                            "-f", "null", "-"], capture_output=True)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(s.playback_ready())
        self.assertTrue(s.to_dict()["playback_ready"])

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg required")
    def test_endpoint_serves_original_then_m4a_with_ranges(self):
        s = self.session()
        status, head, raw = self.get(s.session_id)
        self.assertEqual((status, raw), (200, s.audio_path.read_bytes()))
        self.assertEqual(head["X-Playback-Ready"], "0")
        self.assertFalse(s.to_dict()["playback_ready"])
        copy = self.wait_copy(s)
        body = copy.read_bytes()
        status, head, raw = self.get(s.session_id)
        self.assertEqual((status, raw), (200, body))
        self.assertEqual(head["Content-Type"], "audio/mp4")
        self.assertEqual(head["X-Playback-Ready"], "1")
        self.assertEqual(head["Accept-Ranges"], "bytes")
        status, head, raw = self.get(s.session_id, {"Range": "bytes=10-99"})
        self.assertEqual(status, 206)
        self.assertEqual(raw, body[10:100])
        self.assertEqual(head["Content-Range"], f"bytes 10-99/{len(body)}")
        status, head, _ = self.get(s.session_id, {"Range": f"bytes={len(body) + 5}-"})
        self.assertEqual(status, 416)
        self.assertEqual(head["Content-Range"], f"bytes */{len(body)}")
        # A stale validator must not mix the original and the copy.
        status, _, raw = self.get(s.session_id, {"Range": "bytes=0-9", "If-Range": '"stale"'})
        self.assertEqual((status, raw), (200, body))

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg required")
    def test_wav_upload_gets_a_copy(self):
        wav = Path(self.tmp.name) / "tone.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=330:duration=3", str(wav)], check=True)
        s = self.session(wav.read_bytes())
        s.audio_path.rename(s.audio_path.with_suffix(".wav"))
        s.audio_path = s.audio_path.with_suffix(".wav")
        self.assertTrue(s.playback_wanted(s.audio_path))
        copy = s._build_playback_copy(s.audio_path)
        self.assertAlmostEqual(probe_duration(copy), 3, delta=0.5)

    def test_small_aac_and_small_mp3_are_not_re_encoded(self):
        s = self.session(b"x" * 100)
        for suffix in (".m4a", ".mp3"):
            small = s.audio_path.with_suffix(suffix)
            small.write_bytes(b"x" * 100)
            self.assertFalse(s.playback_wanted(small))
            self.assertFalse(s.schedule_playback_copy(small))
        big = s.audio_path.with_suffix(".mp3")
        with mock.patch.object(recording, "PLAYBACK_SMALL_MP3_BYTES", 10):
            self.assertTrue(s.playback_wanted(big))

    def test_display_paths_never_invoke_ffmpeg(self):
        s = self.session(b"x" * 64)
        with mock.patch.object(recording.RecordingSession, "_build_playback_copy",
                               side_effect=AssertionError("ffmpeg on display path")), \
             mock.patch.object(recording.subprocess, "run",
                               side_effect=AssertionError("ffmpeg on display path")):
            self.assertFalse(s.to_dict()["playback_ready"])
            s._save_metadata()
            s.playback_copy(s.audio_path)
            s.playback_ready()

    def test_active_sessions_are_not_built(self):
        s = self.session(b"x" * 64)
        s.status = "recording"
        self.assertFalse(s.schedule_playback_copy(s.audio_path))
        self.assertFalse(s.playback_ready())

    def test_builds_are_serialized_globally(self):
        sessions = [self.session(b"x" * 64) for _ in range(3)]
        sources = {str(x.audio_path) for x in sessions}
        active, peak, lock = [0], [0], threading.Lock()
        overlaps: list = []
        real_run = subprocess.run

        def fake_run(cmd, **kw):
            if not sources.intersection(map(str, cmd)):
                return real_run(cmd, **kw)
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                if active[0] > 1:
                    overlaps.append((threading.current_thread().name, repr(recording.session._PLAYBACK_BUILD_LOCK)))
            time.sleep(0.15)
            with lock:
                active[0] -= 1
            return subprocess.CompletedProcess(cmd, 1, "", "stub")

        with mock.patch.object(recording.subprocess, "run", fake_run), \
             self.assertLogs(recording.log, "WARNING"):
            threads = [threading.Thread(target=x._build_playback_copy, args=(x.audio_path,))
                       for x in sessions]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(peak[0], 1, overlaps)

    def test_backfill_runs_once_and_sequentially(self):
        old = self.session(b"x" * 64)
        built = []
        with mock.patch.object(recording, "_backfill_started", False), \
             mock.patch.object(recording.RecordingSession, "_build_playback_copy",
                               lambda self_, src: built.append(self_.session_id)):
            self.assertTrue(self.backend.session_manager.start_playback_backfill())
            self.assertFalse(self.backend.session_manager.start_playback_backfill())
            end = time.time() + 10
            while old.session_id not in built and time.time() < end:
                time.sleep(0.05)
        self.assertIn(old.session_id, built)

    def test_ffmpeg_failure_falls_back_to_original(self):
        s = self.session(b"not really webm " * 100)
        with self.assertLogs(recording.log, "WARNING"):
            self.assertIsNone(s._build_playback_copy(s.audio_path))
        status, _, raw = self.get(s.session_id)
        self.assertEqual((status, raw), (200, s.audio_path.read_bytes()))

    def test_streaming_range_larger_than_block(self):
        data = bytes(range(256)) * 40  # 10240 bytes
        s = self.session(data)
        with mock.patch.object(web, "_MEET_AUDIO_BLOCK", 1000):
            status, head, raw = self.get(s.session_id, {"Range": "bytes=0-"})
            self.assertEqual((status, raw), (206, data))
            self.assertEqual(head.get("X-Content-Type-Options"), "nosniff")  # streamed replies keep host headers
            self.assertEqual(head["Content-Range"], f"bytes 0-{len(data) - 1}/{len(data)}")
            status, _, raw = self.get(s.session_id)
            self.assertEqual((status, raw), (200, data))
            status, _, raw = self.get(s.session_id, {"Range": "bytes=-5000"})
            self.assertEqual((status, raw), (206, data[-5000:]))

        reads = []
        real_open = open

        class Spy:
            def __init__(self, f):
                self.f = f

            def __getattr__(self, n):
                return getattr(self.f, n)

            def read(self, n=-1):
                reads.append(n)
                return self.f.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

        def spy_open(p, *a, **k):
            f = real_open(p, *a, **k)
            return Spy(f) if os.path.realpath(str(p)) == os.path.realpath(s.audio_path) else f

        with mock.patch.object(web, "_MEET_AUDIO_BLOCK", 1000), \
             mock.patch("builtins.open", spy_open):
            self.get(s.session_id, {"Range": "bytes=0-"})
        self.assertTrue(reads and max(reads) <= 1000, reads)


if __name__ == "__main__":
    unittest.main()
