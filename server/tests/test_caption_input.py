from __future__ import annotations

import hashlib
import http.client
import json
import struct
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from realminute import web
from realminute.caption_input import CaptionInputReceiver, PCM_BODY_MAX, SOURCE_QUEUE_MAX
from realminute.recording import RecordingServer, SessionManager

OWNER = "owner@example.com"
RATE = 48000
COUNT = 12000


def pcm16(value: int, count: int = COUNT) -> bytes:
    return struct.pack("<%dh" % count, *([value] * count))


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
        self._write(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):  # noqa: N802
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(Path(self.tmp.name))
        self.recv = CaptionInputReceiver()

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, owner=OWNER, **kw):
        return self.mgr.create_session(title="Synthetic caption", owner=owner, **kw)

    def test_disabled_by_default(self):
        server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        try:
            self.assertIsNone(server.caption_input)
        finally:
            server.shutdown()

    def test_open_accept_measure(self):
        session = self.session()
        ok, opened = self.recv.open(session, OWNER, RATE)
        self.assertTrue(ok, opened)
        body = pcm16(1000)
        ok, reply = self.recv.accept(session, OWNER, opened["run"], 0, 0, RATE, body)
        self.assertTrue(ok, reply)
        self.assertEqual(reply["samples"], COUNT)
        self.assertFalse(reply["gap"])
        measured = self.recv.measure(opened["run"])
        self.assertEqual((measured["frames"], measured["samples"]), (1, COUNT))
        self.assertEqual(measured["sum_sq"], COUNT * 1000 * 1000)
        self.assertEqual(measured["peak"], 1000)
        self.assertEqual(measured["digest"], hashlib.sha256(body).hexdigest())
        self.assertEqual(session.chunk_index, {})
        self.assertEqual(session.chunks_received, 0)

    def test_identity_owner_backup(self):
        session = self.session()
        ok, reply = self.recv.open(session, "", RATE)
        self.assertEqual((ok, reply["block"]), (False, "caption-forbidden"))
        ok, reply = self.recv.open(session, " stranger@example.com ", RATE)
        self.assertEqual(reply["block"], "caption-forbidden")
        anonymous = self.session(owner=None)
        self.assertIsNone(anonymous.owner)
        ok, reply = self.recv.open(anonymous, OWNER, RATE)
        self.assertEqual(reply["block"], "caption-unknown-owner")
        backup = self.session()
        backup.backup_of = "some-meeting"
        ok, reply = self.recv.open(backup, OWNER, RATE)
        self.assertEqual(reply["block"], "caption-backup")

    def test_bounds_bools_malformed_oversize(self):
        session = self.session()
        for bad in (True, False, "48000", 7999, 96001, None, 48000.0):
            ok, reply = self.recv.open(session, OWNER, bad)
            self.assertEqual((ok, reply["block"]), (False, "caption-bad-rate"), bad)
        ok, opened = self.recv.open(session, OWNER, RATE)
        self.assertTrue(ok, opened)
        run = opened["run"]
        for seq, offset, rate, body, block in [
            (True, 0, RATE, pcm16(1), "caption-bad-seq"),
            (-1, 0, RATE, pcm16(1), "caption-bad-seq"),
            (1000001, 0, RATE, pcm16(1), "caption-bad-seq"),
            ("0", 0, RATE, pcm16(1), "caption-bad-seq"),
            (0, True, RATE, pcm16(1), "caption-bad-offset"),
            (0, -2, RATE, pcm16(1), "caption-bad-offset"),
            (0, 2147483648, RATE, pcm16(1), "caption-bad-offset"),
            (0, 0, 44100, pcm16(1), "caption-rate-changed"),
            (0, 0, True, pcm16(1), "caption-bad-rate"),
            (0, 0, RATE, b"", "caption-empty-pcm"),
            (0, 0, RATE, b"\x01", "caption-odd-pcm"),
            (0, 0, RATE, b"\x00" * (PCM_BODY_MAX + 2), "caption-oversize"),
        ]:
            ok, reply = self.recv.accept(session, OWNER, run, seq, offset, rate, body)
            self.assertEqual((ok, reply["block"]), (False, block), (seq, offset, rate, block))
        self.assertEqual(self.recv.measure(run)["frames"], 0)

    def test_duplicate_backward_refused_without_replay(self):
        session = self.session()
        _, opened = self.recv.open(session, OWNER, RATE)
        run = opened["run"]
        self.assertTrue(self.recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(7))[0])
        before = self.recv.measure(run)
        ok, reply = self.recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(9))
        self.assertEqual((ok, reply["block"]), (False, "caption-seq-reuse"))
        ok, reply = self.recv.accept(session, OWNER, run, 1, 0, RATE, pcm16(9))
        self.assertEqual((ok, reply["block"]), (False, "caption-offset-reuse"))
        self.assertEqual(self.recv.measure(run), before)

    def test_dropped_first_middle_recover_fresh(self):
        session = self.session()
        _, opened = self.recv.open(session, OWNER, RATE)
        run = opened["run"]
        ok, first = self.recv.accept(session, OWNER, run, 5, 0, RATE, pcm16(3))
        self.assertTrue(ok, first)
        self.assertFalse(first["gap"])
        ok, second = self.recv.accept(session, OWNER, run, 7, 2 * COUNT, RATE, pcm16(4))
        self.assertTrue(ok, second)
        self.assertTrue(second["gap"])
        measured = self.recv.measure(run)
        self.assertEqual((measured["frames"], measured["gaps"], measured["skipped_samples"]),
                         (2, 1, COUNT))
        self.assertEqual(measured["samples"], 2 * COUNT)
        ok, third = self.recv.accept(session, OWNER, run, 8, 3 * COUNT, RATE, pcm16(4))
        self.assertTrue(ok and not third["gap"], third)

    def test_stream_rebind_fences_old_connection_and_uses_http_cursor(self):
        session = self.session()
        other = self.session()
        _, opened = self.recv.open(session, OWNER, RATE)
        run = opened["run"]
        first, second = object(), object()
        self.assertEqual(self.recv.bind_stream(other, OWNER, run, first),
                         {"block": "caption-stale-run"})
        self.assertEqual(self.recv.bind_stream(session, "guest@example.com", run, first),
                         {"block": "caption-stale-run"})
        self.assertTrue(self.recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(1))[0])
        self.assertEqual(self.recv.bind_stream(session, OWNER, run, first),
                         {"sample_rate": RATE, "last_seq": 0})
        self.assertTrue(self.recv.accept(session, OWNER, run, 1, COUNT, RATE, pcm16(2), stream=first)[0])
        self.assertEqual(self.recv.bind_stream(session, OWNER, run, second),
                         {"sample_rate": RATE, "last_seq": 1})
        self.assertEqual(self.recv.accept(session, OWNER, run, 2, 2 * COUNT, RATE, pcm16(3), stream=first),
                         (False, {"ok": False, "block": "caption-stale-run"}))
        self.assertTrue(self.recv.accept(session, OWNER, run, 2, 2 * COUNT, RATE, pcm16(4), stream=second)[0])
        measured = self.recv.measure(run)
        self.assertEqual((measured["frames"], measured["skipped_samples"]), (3, 0))
        self.assertEqual(measured["digest"], hashlib.sha256(pcm16(1) + pcm16(2) + pcm16(4)).hexdigest())

    def test_stream_waits_for_provider_queue_room(self):
        release = threading.Event()
        finished = threading.Event()
        result = []

        class Provider:
            def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
                release.wait(2)
                return self

            def feed(self, frame, *, deadline):
                return None

            def close(self, *, deadline):
                return None

        receiver = CaptionInputReceiver(provider=Provider())
        session = self.session()
        try:
            _, opened = receiver.open(session, OWNER, RATE)
            run, stream = opened["run"], object()
            receiver.bind_stream(session, OWNER, run, stream)
            for seq in range(SOURCE_QUEUE_MAX):
                self.assertTrue(receiver.accept(session, OWNER, run, seq, seq * COUNT,
                                                RATE, pcm16(1), stream=stream)[0])

            def send_next():
                seq = SOURCE_QUEUE_MAX
                result.append(receiver.accept(session, OWNER, run, seq, seq * COUNT,
                                              RATE, pcm16(1), stream=stream))
                finished.set()

            sender = threading.Thread(target=send_next)
            sender.start()
            self.assertFalse(finished.wait(0.05))
            release.set()
            sender.join(2)
            self.assertTrue(finished.is_set())
            self.assertTrue(result[0][0], result)
            self.assertEqual(receiver.measure(run)["frames"], SOURCE_QUEUE_MAX + 1)
            self.assertEqual(receiver.measure(run)["skipped_samples"], 0)
        finally:
            release.set()
            receiver.shutdown()

    def test_capacity_close_stale(self):
        first = self.session()
        second = self.mgr.create_session(title="Synthetic caption two", owner=OWNER)
        third = self.mgr.create_session(title="Synthetic caption three", owner=OWNER)
        _, a = self.recv.open(first, OWNER, RATE)
        _, b = self.recv.open(second, OWNER, RATE)
        ok, reply = self.recv.open(first, OWNER, RATE)
        self.assertEqual((ok, reply["block"]), (False, "caption-run-exists"))
        ok, reply = self.recv.open(third, OWNER, RATE)
        self.assertEqual((ok, reply["block"]), (False, "caption-busy"))
        self.assertFalse(self.recv.close(a["run"], "other@example.com", first.session_id))
        self.assertIn(a["run"], self.recv.run_tokens())
        self.assertFalse(self.recv.close("missing", OWNER, first.session_id))
        self.assertTrue(self.recv.close(a["run"], OWNER, first.session_id))
        ok, reply = self.recv.accept(first, OWNER, a["run"], 0, 0, RATE, pcm16(1))
        self.assertEqual((ok, reply["block"]), (False, "caption-unknown-run"))
        ok, c = self.recv.open(third, OWNER, RATE)
        self.assertTrue(ok, c)
        self.assertNotIn(a["run"], self.recv.run_tokens())
        self.assertIn(b["run"], self.recv.run_tokens())

    def test_stale_revision_refused(self):
        session = self.session()
        _, opened = self.recv.open(session, OWNER, RATE)
        session.note_revision = "rotated-revision"
        ok, reply = self.recv.accept(session, OWNER, opened["run"], 0, 0, RATE, pcm16(1))
        self.assertEqual((ok, reply["block"]), (False, "caption-stale-run"))

    def test_deleted_restored(self):
        session = self.session()
        _, opened = self.recv.open(session, OWNER, RATE)
        deleted = self.mgr.delete_session(session.session_id)
        self.assertTrue(deleted.get("ok"), deleted)
        ok, reply = self.recv.accept(session, OWNER, opened["run"], 0, 0, RATE, pcm16(1))
        self.assertEqual((ok, reply["block"]), (False, "caption-retired"))
        restored = self.mgr.restore_session(session.session_id)
        self.assertTrue(restored.get("ok"), restored)
        fresh = self.mgr.get_session(session.session_id)
        self.assertIsNot(fresh, session)
        ok, reply = self.recv.accept(fresh, OWNER, opened["run"], 0, 0, RATE, pcm16(1))
        self.assertEqual((ok, reply["block"]), (False, "caption-stale-run"))
        ok, reopened = self.recv.open(fresh, OWNER, RATE)
        self.assertTrue(ok, reopened)

    def test_stopped_session(self):
        session = self.session()
        _, opened = self.recv.open(session, OWNER, RATE)
        session.stop()
        self.assertEqual(session.status, "completed")
        ok, reply = self.recv.accept(session, OWNER, opened["run"], 0, 0, RATE, pcm16(1))
        self.assertEqual((ok, reply["block"]), (False, "caption-closed"))
        late = self.session()
        late.stop()
        ok, reply = self.recv.open(late, OWNER, RATE)
        self.assertEqual((ok, reply["block"]), (False, "caption-closed"))

    def test_idle_expiry(self):
        first = self.session()
        second = self.mgr.create_session(title="Synthetic caption two", owner=OWNER)
        third = self.mgr.create_session(title="Synthetic caption three", owner=OWNER)
        _, a = self.recv.open(first, OWNER, RATE)
        with self.recv._lock:
            self.recv.runs[a["run"]].last_active_mono -= 100.0
        _, b = self.recv.open(second, OWNER, RATE)
        ok, _ = self.recv.open(third, OWNER, RATE)
        self.assertTrue(ok)
        self.assertNotIn(a["run"], self.recv.run_tokens())
        self.assertIn(b["run"], self.recv.run_tokens())

    def test_shutdown_releases_runs(self):
        server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        server.caption_input = CaptionInputReceiver()
        session = server.session_manager.create_session(title="Synthetic caption", owner=OWNER)
        ok, _ = server.caption_input.open(session, OWNER, RATE)
        self.assertTrue(ok)
        server.shutdown()
        self.assertEqual(server.caption_input.run_tokens(), [])


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "rec", bind=False)
        cls.backend.caption_input = CaptionInputReceiver()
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
        cls.backend.shutdown()
        cls.tmp.cleanup()

    def setUp(self):
        from unittest import mock
        self._identity = mock.patch.object(
            web, "_IDENTITY", lambda handler: {"id": OWNER, "name": "Owner"})
        self._identity.start()

    def tearDown(self):
        self._identity.stop()
        self.backend.caption_input.close_all()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def json_headers(self):
        return {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}

    def make_session(self, owner=OWNER):
        return self.backend.session_manager.create_session(title="Synthetic caption", owner=owner)

    def open_run(self, session, rate=RATE):
        status, raw = self.request("POST", "/api/meetings/caption-input/open",
                                   json.dumps({"session_id": session.session_id,
                                               "sample_rate": rate}).encode(),
                                   self.json_headers())
        return status, json.loads(raw)

    def send_frame(self, session, run, seq, offset, rate=RATE, body=None, who=True):
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        if not who:
            headers = {"Content-Type": "application/octet-stream"}
        path = ("/api/meetings/caption-input/frame?session_id=%s&run=%s&seq=%s&sample_offset=%s&sample_rate=%s"
                % (session.session_id, run, seq, offset, rate))
        return self.request("POST", path, body if body is not None else pcm16(5), headers)

    def test_disabled_refuses_before_audio(self):
        session = self.make_session()
        saved, self.backend.caption_input = self.backend.caption_input, None
        try:
            status, payload = self.open_run(session)
            self.assertEqual(status, HTTPStatus.SERVICE_UNAVAILABLE, payload)
            self.assertEqual(payload["block"], "caption-disabled")
        finally:
            self.backend.caption_input = saved

    def test_csrf_rejected(self):
        session = self.make_session()
        status, raw = self.request("POST", "/api/meetings/caption-input/open",
                                   json.dumps({"session_id": session.session_id,
                                               "sample_rate": RATE}).encode(),
                                   {"Content-Type": "application/json"})
        self.assertEqual(status, HTTPStatus.FORBIDDEN, raw)

    def test_open_frame_close_flow(self):
        session = self.make_session()
        status, payload = self.open_run(session)
        self.assertEqual(status, 200, payload)
        run = payload["run"]
        status, raw = self.send_frame(session, run, 0, 0)
        self.assertEqual(status, 200, raw)
        self.assertFalse(json.loads(raw)["gap"])
        status, raw = self.send_frame(session, run, 2, 2 * COUNT)
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)["gap"])
        status, raw = self.send_frame(session, run, 0, 0)
        self.assertEqual(status, HTTPStatus.CONFLICT, raw)
        self.assertEqual(json.loads(raw)["block"], "caption-seq-reuse")
        measured = self.backend.caption_input.measure(run)
        self.assertEqual((measured["frames"], measured["gaps"], measured["skipped_samples"]),
                         (2, 1, COUNT))
        status, raw = self.request("POST", "/api/meetings/caption-input/close",
                                   json.dumps({"session_id": session.session_id,
                                               "run": run}).encode(),
                                   self.json_headers())
        self.assertEqual((status, json.loads(raw)["closed"]), (200, True))
        status, raw = self.send_frame(session, run, 3, 3 * COUNT)
        self.assertEqual(status, HTTPStatus.CONFLICT, raw)
        self.assertEqual(json.loads(raw)["block"], "caption-unknown-run")
        status, raw = self.request("POST", "/api/meetings/caption-input/close",
                                   json.dumps({"session_id": session.session_id,
                                               "run": run}).encode(),
                                   self.json_headers())
        self.assertEqual((status, json.loads(raw)["closed"]), (200, False))
        self.assertEqual(session.chunk_index, {})
        self.assertEqual(session.chunks_received, 0)

    def test_owner_mismatch_unknown_owner(self):
        from unittest import mock
        session = self.make_session()
        with mock.patch.object(web, "_IDENTITY", lambda h: {"id": "other@example.com"}):
            status, payload = self.open_run(session)
            self.assertEqual(status, HTTPStatus.FORBIDDEN, payload)
        anonymous = self.make_session(owner=None)
        status, payload = self.open_run(anonymous)
        self.assertEqual(status, HTTPStatus.FORBIDDEN, payload)
        with mock.patch.object(web, "_IDENTITY", None):
            status, payload = self.open_run(session)
            self.assertEqual(status, HTTPStatus.FORBIDDEN, payload)

    def test_frame_bounds_malformed_oversize(self):
        session = self.make_session()
        status, payload = self.open_run(session, rate=7000)
        self.assertEqual(status, HTTPStatus.BAD_REQUEST, payload)
        status, payload = self.open_run(session)
        run = payload["run"]
        status, raw = self.send_frame(session, run, "abc", 0)
        self.assertEqual(status, HTTPStatus.BAD_REQUEST, raw)
        path = ("/api/meetings/caption-input/frame?session_id=%s&seq=0&sample_offset=0&sample_rate=%s"
                % (session.session_id, RATE))
        status, raw = self.request("POST", path, pcm16(1),
                                   {"X-Requested-With": "XMLHttpRequest",
                                    "Content-Type": "application/octet-stream"})
        self.assertEqual(status, HTTPStatus.BAD_REQUEST, raw)
        status, raw = self.send_frame(session, run, 0, 0, body=b"\x00" * (PCM_BODY_MAX + 2))
        self.assertEqual(status, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, raw)
        status, raw = self.send_frame(session, run, 0, 0, body=b"")
        self.assertEqual(status, HTTPStatus.BAD_REQUEST, raw)
        self.assertEqual(json.loads(raw)["block"], "caption-empty-pcm")

    def test_unknown_session(self):
        status, raw = self.request("POST", "/api/meetings/caption-input/open",
                                   json.dumps({"session_id": "missing-session",
                                               "sample_rate": RATE}).encode(),
                                   self.json_headers())
        self.assertEqual(status, HTTPStatus.NOT_FOUND, raw)

    def test_stale_close_keeps_replacement(self):
        session = self.make_session()
        status, first = self.open_run(session)
        run = first["run"]
        status, raw = self.request("POST", "/api/meetings/caption-input/close",
                                   json.dumps({"session_id": session.session_id,
                                               "run": run}).encode(),
                                   self.json_headers())
        self.assertEqual(json.loads(raw)["closed"], True)
        status, second = self.open_run(session)
        replacement = second["run"]
        self.assertNotEqual(replacement, run)
        status, raw = self.request("POST", "/api/meetings/caption-input/close",
                                   json.dumps({"session_id": session.session_id,
                                               "run": run}).encode(),
                                   self.json_headers())
        self.assertEqual(json.loads(raw)["closed"], False)
        status, raw = self.send_frame(session, replacement, 0, 0)
        self.assertEqual(status, 200, raw)


if __name__ == "__main__":
    unittest.main()
