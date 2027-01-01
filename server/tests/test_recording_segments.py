"""A recorder restart (fresh EBML header mid-session) is recorded as a segment
start, and every audio reader gets a correctly joined copy. All media is
generated at runtime; nothing is committed."""
from __future__ import annotations

import http.client
import json
import re
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from realminute import web
from realminute.recording import (
    EBML_MAGIC, MIC_EVENT_KINDS, RecordingServer, clean_mic_events,
    describe_mic_cause,
)

_HDR = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
_BIN = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/octet-stream"}


@lru_cache(maxsize=8)
def _tone_chunks(freq: int, count: int):
    """MediaRecorder-like stream: chunk 0 = header + first cluster, then clusters."""
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         f"sine=frequency={freq}:sample_rate=48000:duration={count}",
         "-c:a", "libopus", "-b:a", "16k", "-f", "webm", "-live", "1",
         "-cluster_time_limit", "900", "pipe:1"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    starts = [m.start() for m in re.finditer(b"\x1f\x43\xb6\x75", proc.stdout)]
    assert len(starts) >= count
    starts = [0, *starts[1:count], len(proc.stdout)]
    return tuple(proc.stdout[a:b] for a, b in zip(starts, starts[1:]))


def _decoded_sec(path: Path) -> float:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostats", "-i", str(path), "-f", "null", "-",
         "-progress", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=60)
    times = re.findall(r"out_time_us=(\d+)", proc.stdout)
    return int(times[-1]) / 1e6 if times else 0.0


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write_json(self, status, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        if not self._route_meetings_post(urlparse(self.path)):
            self._write_json(404, {"ok": False})


class RecordingSegmentsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "rec", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def _post(self, path, body, headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def _record(self, parts):
        """Post every chunk of every part with continuing seq, then stop."""
        sess = self.backend.session_manager.create_session(title="Segments", project="Demo")
        seq = 0
        sent = b""
        for chunks in parts:
            for data in chunks:
                status, res = self._post(
                    f"/api/meetings/chunk?session_id={sess.session_id}&seq={seq}", data, _BIN)
                self.assertEqual(status, 200, res)
                self.assertFalse(res.get("rejected") or res.get("damaged"), res)
                seq += 1
                sent += data
        status, res = self._post("/api/meetings/stop", json.dumps(
            {"session_id": sess.session_id, "duration_seconds": float(seq),
             "chunk_total": seq, "chunk_produced": seq}).encode(), _HDR)
        self.assertEqual(status, 200, res)
        self.assertEqual(sess.status, "completed")
        return sess, sent, seq

    def test_two_segments_are_recorded_and_joined(self):
        a, b = _tone_chunks(440, 3), _tone_chunks(880, 2)
        self.assertTrue(b[0].startswith(EBML_MAGIC))
        sess, sent, _ = self._record([a, b])
        self.assertEqual(sess.audio_segments, [{"seq": 3, "offset": sum(len(c) for c in a)}])
        self.assertEqual(sess.audio_damaged, "")
        self.assertEqual(sess.audio_path.read_bytes(), sent)  # receipt untouched
        eff = sess.effective_audio_path()
        self.assertNotEqual(eff, sess.audio_path)
        self.assertEqual(sess.decodable_audio_path(), eff)
        self.assertEqual(eff.parent, sess.session_dir / "derived")
        self.assertAlmostEqual(_decoded_sec(eff), 5.0, delta=0.3)
        meta = json.loads(sess.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["audio_segments"], sess.audio_segments)
        self.assertEqual(sess.audio_path.read_bytes(), sent)

    def test_display_paths_never_build_the_joined_copy(self):
        from realminute import recording
        sess, _, _ = self._record([_tone_chunks(440, 2), _tone_chunks(660, 2)])
        joined = sess.session_dir / "derived"
        # The stop path may not have built anything yet.
        if joined.exists():
            import shutil
            shutil.rmtree(joined)
        boom = mock.Mock(side_effect=AssertionError("ffmpeg join must not run"))
        with mock.patch.object(recording, "join_audio_segments", boom):
            self.assertEqual(sess.effective_audio_path(build=False), sess.audio_path)
            sess.to_dict()
            sess._save_metadata()
            sess.get_transcribe_cli()
        boom.assert_not_called()
        self.assertFalse(joined.exists())
        # A real consumer builds it; afterwards display paths see the cached copy.
        built = sess.effective_audio_path()
        self.assertEqual(built.parent, joined)
        with mock.patch.object(recording, "join_audio_segments", boom):
            self.assertEqual(sess.effective_audio_path(build=False), built)
            sess._save_metadata()
            self.assertEqual(sess.to_dict()["effective_audio_file"], str(built.resolve()))
        boom.assert_not_called()

    def test_joined_copy_is_cached(self):
        sess, _, _ = self._record([_tone_chunks(440, 2), _tone_chunks(660, 2)])
        self.assertAlmostEqual(_decoded_sec(sess.effective_audio_path()), 4.0, delta=0.3)
        first = sess.effective_audio_path()
        mtime = first.stat().st_mtime_ns
        self.assertEqual(sess.effective_audio_path(), first)
        self.assertEqual(first.stat().st_mtime_ns, mtime)

    def test_single_segment_unchanged(self):
        sess, _, _ = self._record([_tone_chunks(440, 3)])
        self.assertEqual(sess.audio_segments, [])
        self.assertEqual(sess.effective_audio_path(), sess.audio_path)
        self.assertEqual(sess.decodable_audio_path(), sess.audio_path)
        self.assertFalse((sess.session_dir / "derived").exists())

    def test_out_of_order_segment_start(self):
        a, b = _tone_chunks(440, 2), _tone_chunks(880, 2)
        sess = self.backend.session_manager.create_session(title="OOO", project="Demo")
        for seq, data in [(0, a[0]), (2, b[0]), (1, a[1]), (3, b[1])]:
            res = sess.append_chunk_checked(data, seq=seq)
            self.assertFalse(res.get("rejected") or res.get("damaged"), res)
        self.assertEqual(sess.audio_segments, [{"seq": 2, "offset": len(a[0]) + len(a[1])}])
        self.assertEqual(sess.audio_damaged, "")

    def test_interior_magic_bytes_are_not_a_segment(self):
        a = _tone_chunks(440, 2)
        sess = self.backend.session_manager.create_session(title="FP", project="Demo")
        sess.append_chunk_checked(a[0], seq=0)
        sess.append_chunk_checked(a[1] + EBML_MAGIC, seq=1)
        self.assertEqual(sess.audio_segments, [])

    def test_gap_audio_with_segments_is_joined(self):
        a, b = _tone_chunks(440, 3), _tone_chunks(880, 3)
        sess = self.backend.session_manager.create_session(title="Gap", project="Demo")
        for seq, data in enumerate([*a, *b]):
            if seq == 1:
                continue  # hole before the restart
            sess.append_chunk_checked(data, seq=seq)
        sess.audio_gap_ack = {"missing": [1], "receipt_count": len(sess.chunk_index)}
        sess.status = "completed"
        sess._refresh_gap_audio()
        self.assertEqual(len(sess.audio_gap_ack["segment_offsets"]), 1)
        eff = sess.effective_audio_path()
        self.assertEqual(eff.parent, sess.session_dir / "derived")
        # The hole keeps its original timing (timestamps jump, as in a plain gap file).
        self.assertAlmostEqual(_decoded_sec(eff), 6.0, delta=0.4)


class MicEventKindsTest(unittest.TestCase):
    def test_new_kinds_accepted(self):
        for kind in ("restarted", "suspended", "lost"):
            self.assertIn(kind, MIC_EVENT_KINDS)
        cleaned = clean_mic_events([
            {"sec": 12.34, "kind": "restarted"},
            {"sec": 30, "kind": "suspended", "gap_sec": 600.26},
            {"sec": 40, "kind": "suspended", "gap_sec": 86401},
            {"sec": 41, "kind": "suspended", "gap_sec": -1},
            {"sec": 42, "kind": "suspended", "gap_sec": True},
            {"sec": 50, "kind": "restarted", "gap_sec": 5},
            {"sec": 60, "kind": "lost"},
            {"sec": 70, "kind": "bogus"},
        ])
        self.assertEqual(cleaned, [
            {"sec": 12.3, "kind": "restarted"},
            {"sec": 30.0, "kind": "suspended", "gap_sec": 600.3},
            {"sec": 40.0, "kind": "suspended"},
            {"sec": 41.0, "kind": "suspended"},
            {"sec": 42.0, "kind": "suspended"},
            {"sec": 50.0, "kind": "restarted"},
            {"sec": 60.0, "kind": "lost"},
        ])

    def test_hidden_kind_keeps_seconds(self):
        cleaned = clean_mic_events([
            {"sec": 600, "kind": "hidden", "gap_sec": 41.6},
            {"sec": 700, "kind": "hidden", "gap_sec": "27"},
            {"sec": 9153, "kind": "gapcheck", "gap_sec": 27},
            {"sec": 9240.4, "kind": "end"},
        ])
        self.assertEqual(cleaned, [
            {"sec": 600.0, "kind": "hidden", "gap_sec": 41.6},
            {"sec": 700.0, "kind": "hidden"},
            {"sec": 9240.4, "kind": "end"},
        ])
        self.assertEqual(describe_mic_cause({}, cleaned), "", "screen-off records are not mic faults")

    def test_cause_text(self):
        for kind, text in (("restarted", "다시 연결됐습니다"), ("suspended", "잠들어"),
                           ("lost", "다시 연결하지 못해")):
            out = describe_mic_cause({}, [{"sec": 75, "kind": kind}])
            self.assertIn("1분 15초", out)
            self.assertIn(text, out)


if __name__ == "__main__":
    unittest.main()
