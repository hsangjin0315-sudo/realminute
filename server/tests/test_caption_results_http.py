from __future__ import annotations

import http.client
import json
import struct
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlparse

from realminute import web
from realminute.caption_input import CaptionInputReceiver
from realminute.caption_results import Segment
from realminute.caption_results import SegmentId
from realminute.caption_results import SegmentRevision
from realminute.recording import RecordingServer, SessionManager

OWNER = "owner@example.com"
RATE = 48000
COUNT = 12000
TOKEN_TEXT = "합성자막람확인표식"


def pcm16(value: int, count: int = COUNT) -> bytes:
    return struct.pack("<%dh" % count, *([value] * count))


def wait_until(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


class FakeStream:
    def __init__(self, emit, script):
        self._emit = emit
        self._script = script

    def feed(self, frame, *, deadline):
        return self._script(self._emit, frame, deadline)

    def close(self, *, deadline):
        return None


class FakeProvider:
    def __init__(self, script):
        self._script = script
        self.emits = []

    def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
        self.emits.append(emit)
        return FakeStream(emit, self._script)


def emitting_script(texts):
    def script(emit, frame, deadline):
        seq = frame.seq
        span = len(frame.pcm) // 2
        start = frame.sample_offset
        text = texts[min(seq, len(texts) - 1)]
        if seq == 0:
            emit(Segment(id=SegmentId(1), revision=SegmentRevision(1), kind="partial",
                         text=text, first_seq=0, last_seq=0,
                         start_sample=start, end_sample=start + span))
        elif seq == 1:
            emit(Segment(id=SegmentId(1), revision=SegmentRevision(1), kind="final",
                         text=texts[0], first_seq=0, last_seq=1,
                         start_sample=0, end_sample=start + span))
            emit(Segment(id=SegmentId(2), revision=SegmentRevision(1), kind="partial",
                         text=text, first_seq=1, last_seq=1,
                         start_sample=start, end_sample=start + span))
    return script


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write(self, status, body: bytes, content_type: str, **_kw) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")

    def _write_html(self, status, html: str, **_kw) -> None:
        self._write(html.encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):  # noqa: N802
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        if self._route_meetings_get(parsed.path, parse_qs(parsed.query, keep_blank_values=True), parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class SnapshotHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "rec", bind=False)
        cls.backend.caption_input = CaptionInputReceiver(
            provider=FakeProvider(emitting_script([TOKEN_TEXT, "합성자막두번째"]))
        )
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        try:
            cls.backend.caption_input.shutdown()
        except Exception:
            pass
        cls.backend.shutdown()
        cls.tmp.cleanup()

    def setUp(self):
        from unittest import mock
        self._identity = mock.patch.object(
            web, "_IDENTITY", lambda handler: {"id": OWNER, "name": "Owner"})
        self._identity.start()
        self.addCleanup(self._identity.stop)
        self.use_provider(emitting_script([TOKEN_TEXT, "합성자막두번째"]))

    def tearDown(self):
        pass

    def use_provider(self, script):
        try:
            self.backend.caption_input.shutdown()
        except Exception:
            pass
        self.backend.caption_input = CaptionInputReceiver(provider=FakeProvider(script))

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        result = (resp.status, data, resp.getheaders())
        conn.close()
        return result

    def json_headers(self):
        return {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}

    def make_session(self, owner=OWNER):
        return self.backend.session_manager.create_session(title="Synthetic caption", owner=owner)

    def open_run(self, session, rate=RATE):
        status, raw, _ = self.request("POST", "/api/meetings/caption-input/open",
                                      json.dumps({"session_id": session.session_id,
                                                  "sample_rate": rate}).encode(),
                                      self.json_headers())
        return status, json.loads(raw)

    def send_frame(self, session, run, seq, offset, rate=RATE, body=None):
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        path = ("/api/meetings/caption-input/frame?session_id=%s&run=%s&seq=%s&sample_offset=%s&sample_rate=%s"
                % (session.session_id, run, seq, offset, rate))
        return self.request("POST", path, body if body is not None else pcm16(5), headers)

    def fetch_snapshot(self, session_id, run, cursor="__unset__", retries=4, *, wait=False):
        payload = {"session_id": session_id, "run": run}
        if cursor != "__unset__":
            payload["cursor"] = cursor
        if wait:
            payload["wait"] = True
        body = json.dumps(payload).encode()
        for attempt in range(retries + 1):
            status, raw, headers = self.request(
                "POST", "/api/meetings/captions/snapshot", body, self.json_headers())
            if status != HTTPStatus.TOO_MANY_REQUESTS or attempt == retries:
                return status, raw, headers
            time.sleep(0.05)

    def header(self, headers, name):
        for key, value in headers:
            if key.lower() == name.lower():
                return value
        return ""

    def test_caption_waits_for_a_result_and_rechecks_run_state(self):
        session = self.make_session()
        sid = session.session_id

        def owner_wait(cursor=None):
            return self.fetch_snapshot(sid, run, cursor, wait=True)

        def viewer_wait(after):
            query = urlencode({"id": sid, "part": "captions", "after": after})
            return self.request("GET", "/api/meetings/session?" + query)

        with ThreadPoolExecutor(max_workers=2) as pool:
            viewer = pool.submit(viewer_wait, "initial")
            with self.assertRaises(TimeoutError):
                viewer.result(0.1)
            status, opened = self.open_run(session)
            self.assertEqual(status, 200, opened)
            run = opened["run"]
            owner = pool.submit(owner_wait)
            with self.assertRaises(TimeoutError):
                owner.result(0.1)
            with self.assertRaises(TimeoutError):
                viewer.result(0.1)
            self.assertEqual(self.send_frame(session, run, 0, 0)[0], 200)
            status, raw, _ = owner.result(0.7)
            self.assertEqual(status, 200, raw)
            owner_view = json.loads(raw)
            self.assertTrue(owner_view["waited"])
            self.assertEqual(owner_view["snapshot"]["partial"]["text"], TOKEN_TEXT)
            status, raw, _ = viewer.result(0.7)
            self.assertEqual(status, 200, raw)
            viewer_view = json.loads(raw)
            self.assertTrue(viewer_view["waited"])
            self.assertEqual(viewer_view["captions"]["partial"]["text"], TOKEN_TEXT)
            self.assertNotIn(run, raw.decode())

            updates = self.backend.caption_input._updates
            with patch.object(updates, "wait", wraps=updates.wait) as waiting:
                owner = pool.submit(owner_wait, owner_view["snapshot"]["cursor"])
                self.assertTrue(wait_until(lambda: waiting.called, timeout=0.5))
                with self.assertRaises(TimeoutError):
                    owner.result(0.1)
            viewer = pool.submit(viewer_wait, viewer_view["revision"])
            with self.assertRaises(TimeoutError):
                viewer.result(0.1)
            with session._lock, session._save_lock:
                session.paused_since = "2026-11-13T00:00:00"
            status, raw, _ = owner.result(0.7)
            self.assertEqual(status, 409, raw)
            status, raw, _ = viewer.result(0.7)
            self.assertEqual(status, 200, raw)
            self.assertIsNone(json.loads(raw)["captions"])

    def test_caption_wait_reports_stale_run_after_receiver_replacement(self):
        session = self.make_session()
        status, opened = self.open_run(session)
        self.assertEqual(status, 200, opened)
        body = json.dumps({"session_id": session.session_id, "run": opened["run"], "wait": True})
        old_receiver = self.backend.caption_input
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(
                self.request, "POST", "/api/meetings/captions/snapshot", body, self.json_headers(),
            )
            with self.assertRaises(TimeoutError):
                pending.result(0.1)
            self.backend.caption_input = CaptionInputReceiver(provider=FakeProvider(emitting_script([TOKEN_TEXT])))
            old_receiver.shutdown()
            status, raw, _ = pending.result(0.7)
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)["block"], "caption-stale-run")

    def test_partial_final_flow_over_loopback(self):
        session = self.make_session()
        status, opened = self.open_run(session)
        self.assertEqual(status, 200, opened)
        run = opened["run"]
        status, _, _ = self.send_frame(session, run, 0, 0)
        self.assertEqual(status, 200)
        status, _, _ = self.send_frame(session, run, 1, COUNT)
        self.assertEqual(status, 200)

        def has_final():
            status, raw, _ = self.fetch_snapshot(session.session_id, run)
            if status != 200:
                return False
            try:
                payload = json.loads(raw)
            except ValueError:
                return False
            finals = ((payload.get("snapshot") or {}).get("finals") or [])
            return any(f.get("text") == TOKEN_TEXT for f in finals)

        self.assertTrue(wait_until(has_final), "final snapshot never arrived")
        status, raw, headers = self.fetch_snapshot(session.session_id, run)
        self.assertEqual(status, 200, raw)
        self.assertIn("no-store", self.header(headers, "Cache-Control"))
        payload = json.loads(raw)
        snap = payload["snapshot"]
        self.assertEqual(
            set(snap.keys()),
            {"session_id", "run", "sample_rate", "cursor", "reset",
             "evicted_through", "state", "finals", "partial"},
        )
        self.assertTrue(snap["reset"])
        self.assertEqual(snap["finals"][0]["text"], TOKEN_TEXT)
        self.assertEqual(snap["partial"]["text"], "합성자막두번째")
        self.assertEqual(snap["state"]["status"], "active")
        for forbidden in (b"owner", b"note_revision", b"incarnation"):
            self.assertNotIn(forbidden, raw)
        status, raw2, _ = self.fetch_snapshot(session.session_id, run, snap["cursor"])
        self.assertEqual(status, 200, raw2)
        second = json.loads(raw2)
        self.assertFalse(second["snapshot"]["reset"])
        self.assertEqual(second["snapshot"]["cursor"], snap["cursor"])

    def test_non_owner_is_forbidden(self):
        from unittest import mock
        session = self.make_session()
        status, opened = self.open_run(session)
        run = opened["run"]
        with mock.patch.object(web, "_IDENTITY", lambda h: {"id": "other@example.com"}):
            status, raw, headers = self.fetch_snapshot(session.session_id, run)
            self.assertEqual(status, HTTPStatus.FORBIDDEN, raw)
            self.assertIn("no-store", self.header(headers, "Cache-Control"))
            self.assertNotIn("합성".encode("utf-8"), raw)

    def test_unknown_run_conflicts_with_reset(self):
        session = self.make_session()
        status, raw, headers = self.fetch_snapshot(session.session_id, "0" * 32)
        self.assertEqual(status, HTTPStatus.CONFLICT, raw)
        payload = json.loads(raw)
        self.assertEqual(payload["block"], "caption-stale-run")
        self.assertTrue(payload["reset"])
        self.assertIn("no-store", self.header(headers, "Cache-Control"))

    def test_malformed_shape_is_bad_request(self):
        session = self.make_session()
        status, opened = self.open_run(session)
        run = opened["run"]
        for body in [
            json.dumps({"session_id": session.session_id}).encode(),
            json.dumps({"session_id": session.session_id, "run": "xyz"}).encode(),
            json.dumps({"session_id": session.session_id, "run": run, "cursor": True}).encode(),
            json.dumps({"session_id": session.session_id, "run": run, "cursor": -1}).encode(),
            json.dumps({"session_id": session.session_id, "run": run,
                        "cursor": 2 ** 53}).encode(),
            json.dumps({"session_id": session.session_id, "run": run,
                        "cursor": "3"}).encode(),
            json.dumps(["list"]).encode(),
        ]:
            status, raw, _ = self.request("POST", "/api/meetings/captions/snapshot",
                                          body, self.json_headers())
            self.assertEqual(status, HTTPStatus.BAD_REQUEST, (body, raw))
        status, raw, _ = self.request("POST", "/api/meetings/captions/snapshot",
                                      b"x" * 5000, self.json_headers())
        self.assertEqual(status, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, raw)

    def test_disabled_without_provider(self):
        session = self.make_session()
        saved = self.backend.caption_input
        try:
            self.backend.caption_input = CaptionInputReceiver()
            status, opened = self.open_run(session)
            run = opened["run"]
            status, raw, _ = self.fetch_snapshot(session.session_id, run)
            self.assertEqual(status, HTTPStatus.SERVICE_UNAVAILABLE, raw)
            self.backend.caption_input = None
            status, raw, _ = self.fetch_snapshot(session.session_id, run)
            self.assertEqual(status, HTTPStatus.SERVICE_UNAVAILABLE, raw)
        finally:
            self.backend.caption_input = saved

    def test_concurrent_snapshots_are_bounded(self):
        session = self.make_session()
        status, opened = self.open_run(session)
        run = opened["run"]
        web._CAPTION_SNAPSHOT_GLOBAL.acquire()
        web._CAPTION_SNAPSHOT_GLOBAL.acquire()
        try:
            status, raw, _ = self.fetch_snapshot(session.session_id, run, retries=0)
            self.assertEqual(status, HTTPStatus.TOO_MANY_REQUESTS, raw)
            self.assertTrue(json.loads(raw)["retryable"])
        finally:
            web._CAPTION_SNAPSHOT_GLOBAL.release()
            web._CAPTION_SNAPSHOT_GLOBAL.release()
        receiver = self.backend.caption_input
        self.assertTrue(receiver.snapshot_slot_acquire(run))
        try:
            status, raw, _ = self.fetch_snapshot(session.session_id, run, retries=0)
            self.assertEqual(status, HTTPStatus.TOO_MANY_REQUESTS, raw)
        finally:
            receiver.snapshot_slot_release(run)
        status, raw, _ = self.fetch_snapshot(session.session_id, run)
        self.assertEqual(status, 200, raw)

    def test_chunk_and_stop_ignore_a_slow_provider(self):
        release = threading.Event()

        def script(emit, frame, deadline):
            release.wait(timeout=30.0)

        self.use_provider(script)
        session = self.make_session()
        status, opened = self.open_run(session)
        self.assertEqual(status, 200, opened)
        run = opened["run"]
        status, _, _ = self.send_frame(session, run, 0, 0)
        self.assertEqual(status, 200)

        def claimed():
            cap = self.backend.caption_input._caps.get(run)
            return bool(cap is not None and (cap.feeding or cap.queue))

        self.assertTrue(wait_until(claimed, timeout=5.0))
        chunk = b"RIFF" + b"\x00" * 20
        started = time.monotonic()
        status, raw, _ = self.request(
            "POST", "/api/meetings/chunk?session_id=%s&seq=0" % session.session_id,
            chunk,
            {"Content-Type": "application/octet-stream",
             "X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(status, 200, raw)
        status, raw, _ = self.request(
            "POST", "/api/meetings/stop",
            json.dumps({"session_id": session.session_id, "chunk_total": 1,
                        "chunk_produced": 1, "duration_seconds": 5.0}).encode(),
            self.json_headers(),
        )
        elapsed = time.monotonic() - started
        self.assertEqual(status, 200, raw)
        self.assertLess(elapsed, 10.0)
        self.elapsed_chunk_stop = elapsed
        fresh = self.backend.session_manager.get_session(session.session_id)
        self.assertEqual(fresh.status, "completed")
        self.assertEqual(fresh.audio_path.read_bytes(), chunk)
        self.assertEqual(fresh.chunks_received, 1)
        status, raw, _ = self.fetch_snapshot(session.session_id, run)
        self.assertEqual(status, HTTPStatus.CONFLICT, raw)
        self.assertTrue(json.loads(raw)["reset"])
        self.assertNotIn(TOKEN_TEXT.encode("utf-8"), raw)
        release.set()
        marker = TOKEN_TEXT.encode("utf-8")
        leftovers = []
        for path in sorted(session.session_dir.rglob("*")):
            if path.is_file():
                try:
                    if marker in path.read_bytes():
                        leftovers.append(str(path))
                except OSError:
                    pass
        self.assertEqual(leftovers, [])

    def test_cloud_resume_open_waits_for_relay_to_apply_that_resume(self):
        def post(path, payload):
            status, raw, _ = self.request(
                "POST", f"/api/meetings/{path}", json.dumps(payload).encode(), self.json_headers())
            return status, json.loads(raw)

        status, started = post("start", {"title": "Synthetic relay caption", "relay": "cloud"})
        self.assertEqual(status, 200, started)
        sid = {"session_id": started["session_id"]}
        session = self.backend.session_manager.get_session(sid["session_id"])
        status, first = self.open_run(session)
        self.assertEqual(status, 200, first)
        self.assertEqual(post("caption-input/close", {**sid, "run": first["run"]})[0], 200)

        resume_id = "c" * 32
        opening = {**sid, "sample_rate": RATE, "relay_resume_id": resume_id}
        early_status, early = post("caption-input/open", opening)
        self.assertEqual(post("relay-seen", {**sid, "quiet_sec": 0, "paused": True})[0], 200)
        self.assertEqual(post("relay-seen", {
            **sid, "quiet_sec": 0, "paused": False, "relay_resume_id": "b" * 32,
        })[0], 200)
        if early_status == 200:
            stale_status, _, _ = self.fetch_snapshot(sid["session_id"], early["run"])
            self.fail(f"Cloud resume opened before applying relay state: open {early_status}, snapshot {stale_status}")
        self.assertEqual((early_status, early.get("block")), (409, "caption-resume-pending"))
        status, wrong = post("caption-input/open", opening)
        self.assertEqual((status, wrong.get("block")), (409, "caption-resume-pending"))
        self.assertEqual(post("relay-seen", {
            **sid, "quiet_sec": 0, "paused": False, "relay_resume_id": resume_id,
        })[0], 200)
        status, fresh = post("caption-input/open", opening)
        self.assertEqual(status, 200, fresh)
        self.assertNotEqual(fresh["run"], first["run"])
        self.assertEqual(self.send_frame(session, fresh["run"], 0, 0)[0], 200)

        def has_new_partial():
            status, raw, _ = self.fetch_snapshot(sid["session_id"], fresh["run"])
            return status == 200 and (json.loads(raw).get("snapshot") or {}).get("partial")

        self.assertTrue(wait_until(has_new_partial))

    def test_lifecycle_transitions_block_snapshot_text(self):
        session = self.make_session()
        status, opened = self.open_run(session)
        run = opened["run"]
        status, _, _ = self.send_frame(session, run, 0, 0)
        self.assertEqual(status, 200)

        def has_partial():
            status, raw, _ = self.fetch_snapshot(session.session_id, run)
            if status != 200:
                return False
            return (json.loads(raw).get("snapshot") or {}).get("partial") is not None

        self.assertTrue(wait_until(has_partial), "partial snapshot never arrived")
        session.paused_since = "2026-11-13T00:00:00"
        status, raw, _ = self.fetch_snapshot(session.session_id, run)
        self.assertEqual(status, HTTPStatus.CONFLICT, raw)
        self.assertNotIn(TOKEN_TEXT.encode("utf-8"), raw)
        session.paused_since = None
        session.pause_ended_at = "2026-11-13T00:00:01"
        status, raw, _ = self.fetch_snapshot(session.session_id, run)
        self.assertEqual(status, HTTPStatus.CONFLICT, raw)
        deleted = self.backend.session_manager.delete_session(session.session_id)
        self.assertTrue(deleted.get("ok"), deleted)
        status, raw, _ = self.fetch_snapshot(session.session_id, run)
        self.assertIn(status, (HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT), raw)
        restored = self.backend.session_manager.restore_session(session.session_id)
        self.assertTrue(restored.get("ok"), restored)
        fresh = self.backend.session_manager.get_session(session.session_id)
        status, raw, _ = self.fetch_snapshot(fresh.session_id, run)
        self.assertEqual(status, HTTPStatus.CONFLICT, raw)
        status, reopened = self.open_run(fresh)
        self.assertEqual(status, 200, reopened)
        fresh.owner = "other@example.com"
        status, raw, _ = self.fetch_snapshot(fresh.session_id, reopened["run"])
        self.assertEqual(status, HTTPStatus.FORBIDDEN, raw)

    def test_snapshot_write_budget_leaves_chunk_usable(self):
        import socket
        from unittest import mock
        self.use_provider(emitting_script([TOKEN_TEXT, "합성자막두번째"]))
        session = self.make_session()
        status, opened = self.open_run(session)
        self.assertEqual(status, 200, opened)
        run = opened["run"]
        status, _, _ = self.send_frame(session, run, 0, 0)
        self.assertEqual(status, 200)
        status, _, _ = self.send_frame(session, run, 1, COUNT)
        self.assertEqual(status, 200)

        def has_partial():
            status, raw, _ = self.fetch_snapshot(session.session_id, run)
            if status != 200:
                return False
            return (json.loads(raw).get("snapshot") or {}).get("partial") is not None

        self.assertTrue(wait_until(has_partial), "partial snapshot never arrived")
        time.sleep(0.3)
        gate = threading.Event()
        orig = web.MeetingsHandlerMixin._snapshot_write

        def gated(host_self, status, payload):
            if status == 200 and isinstance(payload, dict) and payload.get("ok"):
                self.assertTrue(gate.wait(timeout=10.0))
            return orig(host_self, status, payload)

        client = socket.socket()
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
        client.settimeout(10)
        try:
            with mock.patch.object(web.MeetingsHandlerMixin, "_snapshot_write", gated):
                client.connect(("127.0.0.1", self.server.server_address[1]))
                body = json.dumps({"session_id": session.session_id, "run": run}).encode()
                client.sendall(
                    b"POST /api/meetings/captions/snapshot HTTP/1.1\r\nHost: localhost\r\n"
                    b"Content-Type: application/json\r\nX-Requested-With: XMLHttpRequest\r\n"
                    + ("Content-Length: %d\r\n\r\n" % len(body)).encode() + body)
                time.sleep(0.3)
                chunk = b"RIFF" + b"\x00" * 20
                status, raw, _ = self.request(
                    "POST", "/api/meetings/chunk?session_id=%s&seq=0" % session.session_id,
                    chunk,
                    {"Content-Type": "application/octet-stream",
                     "X-Requested-With": "XMLHttpRequest"},
                )
                self.assertEqual(status, 200, raw)
                gate.set()
                received = bytearray()
                while True:
                    try:
                        part = client.recv(4096)
                    except socket.timeout:
                        break
                    if not part:
                        break
                    received.extend(part)
        finally:
            gate.set()
            client.close()
        head, _, raw_body = bytes(received).partition(b"\r\n\r\n")
        self.assertIn(b"200", head.split(b"\r\n", 1)[0])
        payload = json.loads(raw_body)
        self.assertTrue(payload["ok"])
        self.assertIn(TOKEN_TEXT, json.dumps(payload, ensure_ascii=False))
        fresh = self.backend.session_manager.get_session(session.session_id)
        self.assertEqual(fresh.audio_path.read_bytes(), chunk)
        self.assertEqual(fresh.chunks_received, 1)
        acquired = [web._CAPTION_SNAPSHOT_GLOBAL.acquire(blocking=False) for _ in range(2)]
        try:
            self.assertTrue(all(acquired))
        finally:
            for ok in acquired:
                if ok:
                    web._CAPTION_SNAPSHOT_GLOBAL.release()
        self.assertNotIn(run, self.backend.caption_input._snap_held)


class SnapshotWriteBudgetTest(unittest.TestCase):
    def test_headers_and_body_share_one_absolute_second(self):
        from types import SimpleNamespace
        from unittest import mock
        clock = [0.0]
        writes = []

        class Connection:
            timeout = None

            def gettimeout(self):
                return self.timeout

            def settimeout(self, value):
                self.timeout = value

        class Writer:
            def write(self, data):
                writes.append({"start": clock[0], "timeout": conn.timeout})
                clock[0] += 0.75

        class Host(web.MeetingsHandlerMixin):
            command = "POST"
            close_connection = False

            def send_response(self, status):
                pass

            def send_header(self, *args):
                pass

            def end_headers(self):
                self.wfile.write(b"headers")

        conn = Connection()
        host = Host()
        host.connection = conn
        host.wfile = Writer()
        with mock.patch.object(web, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            host._snapshot_write(200, {"ok": True})
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[0]["timeout"], 1.0)
        self.assertEqual(writes[1]["timeout"], 0.25)

if __name__ == "__main__":
    unittest.main()
