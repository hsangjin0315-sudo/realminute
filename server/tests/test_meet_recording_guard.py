from __future__ import annotations

import contextlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from http.server import ThreadingHTTPServer
from unittest import mock

from realminute import web
from realminute.recording import RecordingServer
from test_web import _Host as _WebHost


class _Host(_WebHost):
    def parse_request(self):
        ok = super().parse_request()
        if ok and "X-Requested-With" not in self.headers:
            self.headers["X-Requested-With"] = "XMLHttpRequest"
        return ok


@contextlib.contextmanager
def _bounded_reads(path, after_first_read=None):
    real_open = open

    class Bounded:
        def __init__(self, raw):
            self._raw = raw
            self._pending = after_first_read

        def read(self, n=-1):
            assert 0 <= n <= web._MEET_AUDIO_BLOCK, f"unbounded read {n}"
            if self._pending:
                pending, self._pending = self._pending, None
                pending()
            return self._raw.read(n)

        def fileno(self):
            return self._raw.fileno()

        def seek(self, *args):
            return self._raw.seek(*args)

        def tell(self):
            return self._raw.tell()

        def close(self):
            self._raw.close()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._raw.__exit__(*exc)

    def opened(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        return Bounded(handle) if str(file) == str(path) and "r" in mode and "b" in mode else handle

    refused = AssertionError("whole-file read")
    with mock.patch("builtins.open", opened), mock.patch("io.open", opened), \
            mock.patch.object(Path, "read_bytes", side_effect=refused):
        yield


class TestMeetRecordingRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.recordings_dir = Path(cls.temp_dir.name)

        cls.server = RecordingServer("127.0.0.1", 0, cls.recordings_dir, bind=False)
        cls.web = mock.patch.object(web, "_MEET_BACKEND", cls.server)
        cls.web.start()
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.port = cls.http.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"

        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.web.stop()
        cls.server.shutdown()
        cls.temp_dir.cleanup()

    def _get(self, path: str) -> tuple[int, dict | str]:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req) as resp:
            ct = resp.headers.get("Content-Type", "")
            raw = resp.read()
            if "application/json" in ct:
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw.decode("utf-8")

    def _post(self, path: str, data: bytes | dict, content_type: str = "application/json") -> tuple[int, dict]:
        url = f"{self.base_url}{path}"
        if isinstance(data, dict):
            body = json.dumps(data).encode("utf-8")
        else:
            body = data
        req = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_02b_stop_rejects_malformed_duration_with_400(self):
        status, res = self._post("/api/meetings/start", {
            "title": "중지_형식_검증", "project": "테스트", "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        for bad in ("abc", {"x": 1}, 10 ** 400, -(10 ** 400), -1, 86401,
                    float("inf")):
            status, res = self._post("/api/meetings/stop", {
                "session_id": sid, "duration_seconds": bad,
            })
            self.assertEqual(status, 400, res)
            self.assertFalse(res.get("ok"))
        status, info = self._get(f"/api/meetings/session?id={urllib.parse.quote(sid)}")
        self.assertEqual(status, 200)
        self.assertEqual(info["session"]["status"], "recording")
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "duration_seconds": 20.0,
        })
        self.assertEqual(status, 200, res)
        self.assertEqual(res["session"]["status"], "completed")

    def test_recording_stop_never_accepts_received_but_unassembled_audio(self):
        from unittest import mock
        session = self.server.session_manager.create_session(title="Demo raw unassembled API")
        sid = session.session_id
        with mock.patch.object(session, "_checkpoint_assembly", side_effect=OSError("demo disk full")):
            status, payload = self._post(
                f"/api/meetings/chunk?session_id={sid}&seq=0", b"synthetic raw chunk",
                "application/octet-stream")
            self.assertEqual(status, 200, payload)
            status, payload = self._post("/api/meetings/stop", {
                "session_id": sid, "chunk_total": 1, "chunk_produced": 1,
                "unrecoverable_chunks": [0],
            })
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["block"], "chunk-unassembled")
        self.assertEqual(session.audio_gap_ack, {})
        self.assertEqual(session.status, "recording")

    def test_stop_refuses_when_no_chunk_arrived_but_total_declared(self):
        status, res = self._post("/api/meetings/start", {"title": "gap-stop-empty"})
        self.assertEqual(status, 200, res)
        sid = res["session_id"]
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 1, "chunk_produced": 1,
        })
        self.assertEqual(status, 409, res)
        self.assertFalse(res.get("ok"))
        self.assertIn(0, res.get("missing") or [])
        status, info = self._get(f"/api/meetings/session?id={urllib.parse.quote(sid)}")
        self.assertEqual(status, 200)
        self.assertEqual(info["session"]["status"], "recording")
        status, res = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            b"E00-" * 50, content_type="application/octet-stream")
        self.assertEqual(status, 200, res)
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 1, "chunk_produced": 1,
        })
        self.assertEqual(status, 200, res)
        self.assertEqual(res["session"]["status"], "completed")

    def test_stop_retry_with_larger_total_does_not_hide_new_tail(self):
        status, res = self._post("/api/meetings/start", {"title": "gap-stop-regrow"})
        self.assertEqual(status, 200, res)
        sid = res["session_id"]
        status, res = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            b"G00-" * 50, content_type="application/octet-stream")
        self.assertEqual(status, 200, res)
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 2, "chunk_produced": 2,
        })
        self.assertEqual(status, 409, res)
        self.assertIn(1, res.get("missing") or [])
        status, res = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=1",
            b"G01-" * 50, content_type="application/octet-stream")
        self.assertEqual(status, 200, res)
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 3, "chunk_produced": 3,
        })
        self.assertEqual(status, 409, res)
        self.assertIn(2, res.get("missing") or [])
        status, info = self._get(f"/api/meetings/session?id={urllib.parse.quote(sid)}")
        self.assertEqual(status, 200)
        self.assertEqual(info["session"]["status"], "recording")
        status, res = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=2",
            b"G02-" * 50, content_type="application/octet-stream")
        self.assertEqual(status, 200, res)
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 3, "chunk_produced": 3,
        })
        self.assertEqual(status, 200, res)
        self.assertEqual(res["session"]["status"], "completed")

    def _assert_stop_retry_keeps_missing_tail(self, omit_total):
        status, res = self._post("/api/meetings/start", {
            "title": f"persistent-stop-tail-{omit_total}",
        })
        self.assertEqual(status, 200, res)
        sid = res["session_id"]
        chunk_path = f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}"
        status, res = self._post(chunk_path + "&seq=0", b"A",
                                 content_type="application/octet-stream")
        self.assertEqual(status, 200, res)
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 2, "chunk_produced": 2,
        })
        self.assertEqual(status, 409, res)
        self.assertEqual(res.get("missing"), [1])
        status, res = self._post(chunk_path + "&seq=1", b"B",
                                 content_type="application/octet-stream")
        self.assertEqual(status, 200, res)
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 3, "chunk_produced": 3,
        })
        self.assertEqual(status, 409, res)
        self.assertEqual(res.get("missing"), [2])
        session = self.server.session_manager.get_session(sid)
        receipts = dict(session.chunk_index)
        self.assertEqual(session.expected_chunks, 2)
        self.assertEqual(session.pending_expected_chunks, 3)
        self.assertEqual(session.audio_path.read_bytes(), b"AB")
        retry = {"session_id": sid}
        if not omit_total:
            retry.update(chunk_total=2, chunk_produced=2)
        before = session.meta_path.read_bytes()
        for total, produced in ((-1, -1), (10 ** 400, 10 ** 400),
                                (3, -1), (3, 10 ** 400), (3, 2)):
            with self.subTest(total=total, produced=produced):
                status, res = self._post("/api/meetings/stop", {
                    "session_id": sid, "chunk_total": total, "chunk_produced": produced,
                })
                self.assertEqual(status, 400, res)
                self.assertFalse(res.get("ok"), res)
                self.assertTrue(res.get("error"), res)
                self.assertEqual(session.pending_expected_chunks, 3)
                self.assertEqual(session.meta_path.read_bytes(), before)
                self.assertEqual(session.audio_path.read_bytes(), b"AB")
        for reload_session in (False, True):
            with self.subTest(reload=reload_session, omit_total=omit_total):
                if reload_session:
                    session = self.server.session_manager._load_session_dir(session.session_dir)
                    self.assertIsNotNone(session)
                    with self.server.session_manager._lock:
                        self.server.session_manager.sessions[sid] = session
                status, res = self._post("/api/meetings/stop", retry)
                self.assertEqual(status, 409, res)
                self.assertFalse(res.get("ok"), res)
                self.assertEqual(res.get("block"), "chunk-gap")
                self.assertEqual(res.get("session_id"), sid)
                self.assertEqual(res.get("missing"), [2])
                self.assertIn("2", res.get("error", ""))
                self.assertEqual(session.status, "recording")
                self.assertEqual(session.expected_chunks, 2)
                self.assertEqual(session.pending_expected_chunks, 3)
                self.assertEqual(session.audio_path.read_bytes(), b"AB")
                self.assertEqual(session.chunk_index, receipts)
                metadata = json.loads(session.meta_path.read_text(encoding="utf-8"))
                self.assertEqual(metadata["status"], "recording")
                self.assertEqual(metadata["expected_chunks"], 2)
                self.assertEqual(metadata["pending_expected_chunks"], 3)
                self.assertEqual(metadata["chunk_index"], receipts)
        status, res = self._post(chunk_path + "&seq=1", b"B",
                                 content_type="application/octet-stream")
        self.assertEqual(status, 200, res)
        self.assertTrue(res.get("dedup"), res)
        self.assertEqual(res.get("missing"), [2])
        status, res = self._post(chunk_path + "&seq=2", b"C",
                                 content_type="application/octet-stream")
        self.assertEqual(status, 200, res)
        status, res = self._post("/api/meetings/stop", {"session_id": sid})
        self.assertEqual(status, 200, res)
        self.assertEqual(res["session"]["status"], "completed")
        self.assertEqual(res["session"]["expected_chunks"], 3)
        self.assertIsNone(res["session"]["pending_expected_chunks"])
        self.assertEqual(session.audio_path.read_bytes(), b"ABC")
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 3, "chunk_produced": 3,
        })
        self.assertEqual(status, 200, res)
        self.assertEqual(res["session"]["expected_chunks"], 3)
        self.assertEqual(session.audio_path.read_bytes(), b"ABC")

    def _stop_with_interleaved_request(self, session, body, interleave):
        """Pause the HTTP stop after its first gate, before the final lock."""
        from unittest import mock

        entered = threading.Event()
        resume = threading.Event()
        results = []
        errors = []
        original_stop = session.stop

        def paused_stop(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                if not resume.wait(10):
                    raise TimeoutError("stop was not released")
            return original_stop(*args, **kwargs)

        def request_stop():
            try:
                results.append(self._post("/api/meetings/stop", body))
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(session, "stop", side_effect=paused_stop):
            worker = threading.Thread(target=request_stop, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(10), "stop never passed the first gate")
                interleave()
            finally:
                resume.set()
                worker.join(10)
            self.assertFalse(worker.is_alive(), "stop did not finish")
        if errors:
            raise errors[0]
        self.assertEqual(len(results), 1)
        return results[0]

    def test_stop_detects_damage_after_automatic_stop(self):
        status, res = self._post("/api/meetings/start", {"title": "damaged-auto-stop"})
        self.assertEqual(status, 200, res)
        sid = res["session_id"]
        for seq, chunk in ((0, b"AAA"), (1, b"BBB")):
            status, res = self._post(
                f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq={seq}",
                chunk, content_type="application/octet-stream")
            self.assertEqual(status, 200, res)
        session = self.server.session_manager.get_session(sid)
        self.assertTrue(session._stop_without_client())
        self.assertEqual(session.expected_source, "auto")
        session.audio_path.write_bytes(b"A")
        status, res = self._post("/api/meetings/stop", {
            "session_id": sid, "chunk_total": 4, "chunk_produced": 4,
        })
        self.assertEqual(status, 200, res)
        self.assertEqual(res["session"]["status"], "completed")
        self.assertTrue(res["session"]["audio_damaged"])
        self.assertEqual(res["session"]["expected_chunks"], 4)
        self.assertEqual(res["session"]["expected_source"], "client")
        self.assertEqual(session.audio_path.read_bytes(), b"A")
        self.assertNotIn("2", session.chunk_index)
        self.assertNotIn("3", session.chunk_index)

    def test_simultaneous_recording_stop_requests_keep_the_first_completed_record(self):
        from concurrent.futures import ThreadPoolExecutor
        session = self.server.session_manager.create_session(title="Demo double tap")
        barrier = threading.Barrier(2)

        def stop(duration):
            barrier.wait(timeout=5)
            return self._post("/api/meetings/stop", {
                "session_id": session.session_id, "duration_seconds": duration})

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(stop, (70.0, 1.0)))
        for status, payload in replies:
            self.assertEqual(status, 200, payload)
        first = replies[0][1]["session"]
        second = replies[1][1]["session"]
        self.assertIn(first["duration_seconds"], (70.0, 1.0))
        for field in ("stopped_at", "duration_seconds", "stop_reason", "audio_gap_ack"):
            self.assertEqual(first[field], second[field])
        reloaded = self.server.session_manager._load_session_dir(session.session_dir)
        self.assertEqual(reloaded.stopped_at.isoformat(), first["stopped_at"])
        self.assertEqual(reloaded.duration_seconds, first["duration_seconds"])

    def test_malformed_chunk_seq_rejected_with_400(self):
        """Malformed chunk seq must be 400 and never touch stored audio."""
        status, res = self._post("/api/meetings/start", {
            "title": "seq_검증_회의",
            "project": "테스트",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        c0 = b"\x1a\x45\xdf\xa3" + b"\x00" * 50
        status, r0 = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            c0,
            content_type="application/octet-stream",
        )
        self.assertEqual(status, 200, r0)
        sess = self.server.session_manager.get_session(sid)
        self.assertIsNotNone(sess)
        assert sess is not None
        bytes_before = sess.bytes_written
        chunks_before = sess.chunks_received
        audio_before = sess.audio_path.read_bytes()
        for bad in ["-1", "1.5", " 1", "abc", "²", "9" * 4301]:
            status, res = self._post(
                f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}"
                f"&seq={urllib.parse.quote(bad)}",
                b"EVIL-FROM-BAD-SEQ",
                content_type="application/octet-stream",
            )
            self.assertEqual(status, 400, (bad, res))
            self.assertFalse(res.get("ok"))
        status, res = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=",
            b"EVIL-FROM-BAD-SEQ",
            content_type="application/octet-stream",
        )
        self.assertEqual(status, 400, res)
        self.assertFalse(res.get("ok"))
        self.assertEqual(sess.bytes_written, bytes_before)
        self.assertEqual(sess.chunks_received, chunks_before)
        self.assertEqual(sess.audio_path.read_bytes(), audio_before)

    def test_chunk_conflict_rejected_with_409_and_dedup_ok(self):
        """같은 seq·다른 바이트 재전송은 409, 같은 바이트 재전송은 200 dedup."""
        status, res = self._post("/api/meetings/start", {
            "title": "충돌_검증_회의",
            "project": "테스트",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        first = b"A" * 512
        status, r0 = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            first,
            content_type="application/octet-stream",
        )
        self.assertEqual(status, 200, r0)
        self.assertTrue(r0.get("ok"))
        sess = self.server.session_manager.get_session(sid)
        self.assertIsNotNone(sess)
        assert sess is not None
        audio_before = sess.audio_path.read_bytes()
        status, r_dup = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            first,
            content_type="application/octet-stream",
        )
        self.assertEqual(status, 200, r_dup)
        self.assertTrue(r_dup.get("ok"))
        self.assertTrue(r_dup.get("dedup"), r_dup)
        self.assertEqual(sess.audio_path.read_bytes(), audio_before)
        self.assertEqual(sess.chunks_received, 1)
        status, r_conf = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            b"B" * 512,
            content_type="application/octet-stream",
        )
        self.assertEqual(status, 409, r_conf)
        self.assertFalse(r_conf.get("ok"))
        self.assertEqual(sess.audio_path.read_bytes(), audio_before)
        self.assertEqual(sess.chunks_received, 1)
        self.assertEqual(sess.bytes_written, len(first))

    def test_chunk_over_the_size_limit_rejected_before_reading_body(self):
        """상한을 넘는 조각은 본문을 읽기 전에 413으로 거절되고 저장되지 않는다."""
        import socket

        status, res = self._post("/api/meetings/start", {
            "title": "조각_상한_회의",
            "project": "테스트",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        claimed = web._MEET_CHUNK_MAX + 1
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            target = f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0"
            sock.sendall(
                f"POST {target} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Content-Length: {claimed}\r\nContent-Type: application/octet-stream\r\n"
                "Connection: close\r\n\r\n".encode("ascii"))
            sock.shutdown(socket.SHUT_WR)
            raw = b""
            while True:
                part = sock.recv(65536)
                if not part:
                    break
                raw += part
        finally:
            sock.close()
        head, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn("413", head.split(b"\r\n", 1)[0].decode("latin-1"), raw[:200])
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload.get("ok"))
        sess = self.server.session_manager.get_session(sid)
        self.assertIsNotNone(sess)
        assert sess is not None
        self.assertEqual(sess.bytes_written, 0)
        self.assertEqual(sess.chunks_received, 0)

    def test_chunk_negative_content_length_rejected_with_write_side_open(self):
        """Negative lengths must be rejected without waiting for EOF or storing audio."""
        import socket

        status, res = self._post("/api/meetings/start", {
            "title": "Negative length demo meeting",
            "project": "Test",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        sess = self.server.session_manager.get_session(sid)
        self.assertIsNotNone(sess)
        assert sess is not None
        target = f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0"

        for claimed in (-1, -(web._MEET_CHUNK_MAX + 1)):
            with self.subTest(content_length=claimed):
                with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
                    sock.sendall(
                        f"POST {target} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                        f"Content-Length: {claimed}\r\n"
                        "Content-Type: application/octet-stream\r\n"
                        "Connection: keep-alive\r\n\r\n".encode("ascii"))
                    raw = b""
                    while True:
                        part = sock.recv(65536)
                        if not part:
                            break
                        raw += part

                head, separator, body = raw.partition(b"\r\n\r\n")
                self.assertEqual(separator, b"\r\n\r\n", raw[:200])
                self.assertEqual(head.split(b"\r\n", 1)[0].split()[1], b"413", raw[:200])
                payload = json.loads(body.decode("utf-8"))
                self.assertFalse(payload.get("ok"))
                self.assertEqual(sess.bytes_written, 0)
                self.assertEqual(sess.chunks_received, 0)
                self.assertEqual(sess.audio_path.read_bytes(), b"")
                self.assertEqual(sess.status, "recording")

    def test_chunk_huge_decimal_content_length_rejected_with_write_side_open(self):
        """A 400-digit Content-Length gets a complete 413, with nothing stored."""
        import socket

        status, res = self._post("/api/meetings/start", {
            "title": "Huge length demo meeting",
            "project": "Test",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sess = self.server.session_manager.get_session(res["session_id"])
        assert sess is not None
        target = ("/api/meetings/chunk?session_id="
                  f"{urllib.parse.quote(res['session_id'])}&seq=0")
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(
                f"POST {target} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Content-Length: 1{'0' * 399}\r\n"
                "Content-Type: application/octet-stream\r\n"
                "Connection: keep-alive\r\n\r\n".encode("ascii"))
            raw = b""
            while True:
                part = sock.recv(65536)
                if not part:
                    break
                raw += part
        head, separator, body = raw.partition(b"\r\n\r\n")
        self.assertEqual(separator, b"\r\n\r\n", raw[:200])
        self.assertEqual(head.split(b"\r\n", 1)[0].split()[1], b"413", raw[:200])
        self.assertFalse(json.loads(body.decode("utf-8")).get("ok"))
        self.assertEqual(sess.bytes_written, 0)
        self.assertEqual(sess.chunks_received, 0)
        self.assertEqual(sess.audio_path.read_bytes(), b"")

    def test_chunk_at_the_size_limit_still_accepted(self):
        """회의 경로 상한 바로 아래 조각은 그대로 받아 정상 녹음이 계속된다."""
        status, res = self._post("/api/meetings/start", {
            "title": "조각_경계_회의",
            "project": "테스트",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        blob = b"\x1a\x45\xdf\xa3" + b"\x00" * (web._MEET_CHUNK_MAX - 4)
        status, res = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            blob,
            content_type="application/octet-stream",
        )
        self.assertEqual(status, 200, str(res)[:200])
        self.assertTrue(res.get("ok"))

    def test_chunk_over_the_size_limit_rejected_with_write_side_open(self):
        """헤더만 보내고 쓰기 쪽을 열어 둬도 413이 바로 와야 한다."""
        import socket

        status, res = self._post("/api/meetings/start", {
            "title": "조각_조기거절_회의",
            "project": "테스트",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        claimed = web._MEET_CHUNK_MAX + 1
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            sock.settimeout(5.0)
            target = f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0"
            sock.sendall(
                f"POST {target} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Content-Length: {claimed}\r\nContent-Type: application/octet-stream\r\n"
                "Connection: close\r\n\r\n".encode("ascii"))
            raw = b""
            while True:
                part = sock.recv(65536)
                if not part:
                    break
                raw += part
                if b"\r\n\r\n" in raw and b"413" in raw.split(b"\r\n\r\n")[0]:
                    head, _, rest = raw.partition(b"\r\n\r\n")
                    m = None
                    for line in head.split(b"\r\n"):
                        if line.lower().startswith(b"content-length:"):
                            m = int(line.split(b":", 1)[1].strip())
                    if m is not None and len(rest) >= m:
                        break
        finally:
            sock.close()
        head, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn("413", head.split(b"\r\n", 1)[0].decode("latin-1"), raw[:200])
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload.get("ok"))
        sess = self.server.session_manager.get_session(sid)
        self.assertIsNotNone(sess)
        assert sess is not None
        self.assertEqual(sess.bytes_written, 0)
        self.assertEqual(sess.chunks_received, 0)

    def test_audio_download_streams_without_reading_whole_file(self):
        """내려받기는 파일 전체를 메모리에 올리지 않고 블록으로 끊어 보낸다."""
        status, res = self._post("/api/meetings/start", {
            "title": "내려받기_회의",
            "project": "테스트",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        blob = b"\x1a\x45\xdf\xa3" + bytes(range(256)) * 4096
        status, res = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            blob,
            content_type="application/octet-stream",
        )
        self.assertEqual(status, 200, res)
        sess = self.server.session_manager.get_session(sid)
        self.assertIsNotNone(sess)
        assert sess is not None
        expected = sess.audio_path.read_bytes()
        with _bounded_reads(sess.audio_path):
            url = f"{self.base_url}/api/meetings/audio?session_id={urllib.parse.quote(sid)}"
            with urllib.request.urlopen(urllib.request.Request(url)) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Content-Length"), str(len(expected)))
                got = resp.read()
        self.assertEqual(got, expected)

    def test_audio_download_never_exceeds_advertised_length(self):
        """헤더 전송 뒤에 덧붙은 바이트는 이번 응답에 섞이지 않는다."""
        import socket

        status, res = self._post("/api/meetings/start", {
            "title": "내려받기_경계_회의",
            "project": "테스트",
            "mime_type": "audio/webm",
        })
        self.assertEqual(status, 200)
        sid = res["session_id"]
        blob = b"\x1a\x45\xdf\xa3" + b"A" * (web._MEET_AUDIO_BLOCK + 4096)
        status, res = self._post(
            f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
            blob,
            content_type="application/octet-stream",
        )
        self.assertEqual(status, 200, res)
        sess = self.server.session_manager.get_session(sid)
        self.assertIsNotNone(sess)
        assert sess is not None
        frozen = sess.audio_path.read_bytes()
        extra = b"APPENDED-AFTER-HEADERS" * 64

        def grow():
            with open(sess.audio_path, "ab") as f:
                f.write(extra)

        with _bounded_reads(sess.audio_path, after_first_read=grow):
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            try:
                sock.settimeout(10.0)
                target = f"/api/meetings/audio?session_id={urllib.parse.quote(sid)}"
                sock.sendall(
                    f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                    "Connection: close\r\n\r\n".encode("ascii"))
                raw = b""
                while True:
                    part = sock.recv(65536)
                    if not part:
                        break
                    raw += part
            finally:
                sock.close()
        head, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn("200", head.split(b"\r\n", 1)[0].decode("latin-1"), raw[:200])
        advertised = None
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                advertised = int(line.split(b":", 1)[1].strip())
        self.assertIsNotNone(advertised)
        assert advertised is not None
        self.assertEqual(advertised, len(frozen))
        self.assertEqual(len(body), advertised)
        self.assertEqual(body, frozen)

    def test_chunk_gate_reads_receipts_under_the_session_lock(self):
        session = self.server.session_manager.create_session(title="Demo receipts")
        session.append_chunk_checked(b"A", seq=0)
        held = []

        class Index(dict):
            def keys(self):
                held.append(session._lock.locked())
                return super().keys()

        session.chunk_index = Index(session.chunk_index)
        session.chunk_gate()
        self.assertTrue(held)
        self.assertTrue(all(held))
