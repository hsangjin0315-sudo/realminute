from __future__ import annotations

import http.client
import json
import struct
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from realminute import web
from realminute.caption_input import CaptionInputReceiver
from realminute.caption_results import Segment
from realminute.caption_results import SegmentId
from realminute.caption_results import SegmentRevision
from realminute.caption_results import SnapshotQuery
from realminute.caption_results import snapshot_payload
from realminute.caption_translate import CaptionTranslator
from realminute.caption_translate import DeepLTextClient
from realminute.caption_translate import SUPPORTED_TARGET_LANGUAGES
from realminute.recording import RecordingServer

OWNER = "owner@example.com"
OTHER = "other@example.com"
RATE = 48000
COUNT = 120


def pcm16(value: int, count: int = COUNT) -> bytes:
    return struct.pack("<%dh" % count, *([value] * count))


def wait_until(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


def make_segment(seg_id: int, revision: int, kind: str, text: str) -> Segment:
    return Segment(
        id=SegmentId(seg_id),
        revision=SegmentRevision(revision),
        kind=kind,
        text=text,
        first_seq=0,
        last_seq=0,
        start_sample=0,
        end_sample=COUNT,
    )


class FakeStream:
    def __init__(self, emit):
        self._emit = emit

    def feed(self, frame, *, deadline):
        return None

    def close(self, *, deadline):
        return None


class FakeProvider:
    def __init__(self):
        self.emits = []

    def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
        self.emits.append(emit)
        return FakeStream(emit)


class DeepLState:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = 0
        self.mode = "ok"
        self.delay = 0.0
        self.gate = None
        self.gate_on_call = None
        self.seen = []


def make_deepl_handler(state: DeepLState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code: int, payload: object) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                body = {}
            with state.lock:
                state.calls += 1
                call_no = state.calls
                state.seen.append(body)
                mode = state.mode
                delay = state.delay
                gate = state.gate
                gate_on = state.gate_on_call
            if gate is not None and gate_on is not None and call_no == gate_on:
                gate.wait(timeout=10.0)
            if delay > 0:
                time.sleep(delay)
            if self.path != "/v2/translate":
                self._send(404, {"message": "not found"})
                return
            if mode == "quota":
                self._send(456, {"message": "quota"})
                return
            if mode == "auth":
                self._send(403, {"message": "forbidden"})
                return
            texts = body.get("text") if isinstance(body, dict) else None
            first = texts[0] if isinstance(texts, list) and texts else ""
            target = body.get("target_lang") if isinstance(body, dict) else ""
            if target == "KO":
                out = "안녕 " + str(first)[:64]
            else:
                out = "Hello " + str(first)[:64]
            self._send(200, {"translations": [{"text": out, "detected_source_language": "KO",
                                              "billed_characters": len(str(first))}]})
    return Handler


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

    def do_POST(self) -> None:  # noqa: N802
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if self._route_meetings_get(parsed.path, parse_qs(parsed.query, keep_blank_values=True), parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class TranslationHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "rec", bind=False)
        cls.backend.caption_input = CaptionInputReceiver(provider=FakeProvider())
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.shutdown()
        except Exception:
            pass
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
        self._identity = mock.patch.object(web, "_IDENTITY", lambda handler: {"id": OWNER, "name": "Owner"})
        self._identity.start()
        self.addCleanup(self._identity.stop)
        self._owned = []
        self._deepl = None
        self._deepl_thread = None

    def tearDown(self):
        for recv in self._owned:
            try:
                recv.shutdown()
            except Exception:
                pass
        if self._deepl is not None:
            try:
                self._deepl.shutdown()
            except Exception:
                pass
            self._deepl.server_close()
        if self._deepl_thread is not None:
            self._deepl_thread.join(timeout=2.0)

    def start_deepl(self, state: DeepLState):
        handler = make_deepl_handler(state)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._deepl = server
        self._deepl_thread = thread
        return "http://127.0.0.1:%d" % server.server_address[1]

    def make_receiver(self, base_url: str | None, state: DeepLState | None = None):
        provider = FakeProvider()
        translator = None
        if base_url is not None:
            client = DeepLTextClient("dummy-key", base_url=base_url)
            translator = CaptionTranslator(client, job_deadline_sec=4.0, max_retries=0)
        recv = CaptionInputReceiver(provider=provider, translator=translator)
        self._owned.append(recv)
        return recv, provider, translator

    def open_and_feed(self, recv, session, seqs=(0, 1)):
        ok, opened = recv.open(session, OWNER, RATE)
        self.assertTrue(ok, opened)
        run = opened["run"]
        cap = recv._caps[run]
        for seq in seqs:
            ok, _ = recv.accept(session, OWNER, run, seq, seq * COUNT, RATE, pcm16(seq + 1))
            self.assertTrue(ok)
            self.assertTrue(wait_until(lambda s=seq: s in cap.fed, timeout=5.0))
        return run

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        result = (resp.status, data)
        conn.close()
        return result

    def json_headers(self):
        return {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}

    def post_translation(self, session_id, run, target):
        return self.request("POST", "/api/meetings/captions/translation",
                            json.dumps({"session_id": session_id, "run": run,
                                        "target_language": target}).encode(),
                            self.json_headers())

    def fetch_snapshot(self, session_id, run):
        return self.request("POST", "/api/meetings/captions/snapshot",
                            json.dumps({"session_id": session_id, "run": run}).encode(),
                            self.json_headers())

    def test_off_by_default_has_no_translation_keys(self):
        session = self.backend.session_manager.create_session(title="Synthetic off", owner=OWNER)
        recv = self.backend.caption_input
        ok, opened = recv.open(session, OWNER, RATE)
        self.assertTrue(ok, opened)
        run = opened["run"]
        try:
            status, raw = self.fetch_snapshot(session.session_id, run)
            self.assertEqual(status, 200, raw)
            snap = json.loads(raw)["snapshot"]
            self.assertNotIn("translation", snap)
            for item in snap["finals"]:
                self.assertNotIn("translation", item)
            view = recv.viewer_snapshot(session)
            payload = snapshot_payload(view)
            self.assertNotIn("translation", payload)
        finally:
            recv.close(run, OWNER, session.session_id)

    def test_owner_enable_and_access_checks(self):
        state = DeepLState()
        base_url = self.start_deepl(state)
        recv, _, _ = self.make_receiver(base_url, state)
        saved = self.backend.caption_input
        self.backend.caption_input = recv
        try:
            session = self.backend.session_manager.create_session(title="Synthetic enable", owner=OWNER)
            run = self.open_and_feed(recv, session)
            status, raw = self.post_translation(session.session_id, run, "en")
            self.assertEqual(status, 200, raw)
            body = json.loads(raw)
            self.assertEqual(body["translation"]["status"], "active")
            snap = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
            self.assertEqual(snap.translation.status, "active")
            self.assertEqual(snap.translation.target_language, "en")
            for target in SUPPORTED_TARGET_LANGUAGES:
                with self.subTest(target=target):
                    status, raw = self.post_translation(session.session_id, run, target)
                    self.assertEqual(status, 200, raw)
                    self.assertEqual(json.loads(raw)["translation"]["target_language"], target)
            status, raw = self.post_translation(session.session_id, run, "xx")
            self.assertEqual(status, 400, raw)
            from unittest import mock
            with mock.patch.object(web, "_IDENTITY", lambda h: {"id": OTHER}):
                status, raw = self.post_translation(session.session_id, run, "ko")
                self.assertEqual(status, 403, raw)
            recv2 = CaptionInputReceiver(provider=FakeProvider())
            self._owned.append(recv2)
            self.backend.caption_input = recv2
            session2 = self.backend.session_manager.create_session(title="Synthetic disabled", owner=OWNER)
            ok, opened = recv2.open(session2, OWNER, RATE)
            self.assertTrue(ok)
            status, raw = self.post_translation(session2.session_id, opened["run"], "en")
            self.assertEqual(status, 503, raw)
            self.assertEqual(json.loads(raw)["block"], "caption-translation-disabled")
        finally:
            self.backend.caption_input = saved

    def test_fanout_single_call_and_wake(self):
        state = DeepLState()
        base_url = self.start_deepl(state)
        recv, _, _ = self.make_receiver(base_url, state)
        saved = self.backend.caption_input
        self.backend.caption_input = recv
        try:
            session = self.backend.session_manager.create_session(title="Synthetic fanout", owner=OWNER)
            run = self.open_and_feed(recv, session)
            ok, reply = recv.set_translation(session, OWNER, run, "en")
            self.assertTrue(ok, reply)
            key = recv._caps[run].key
            self.assertTrue(recv._publish(key, make_segment(1, 1, "final", "hello world")))
            after_publish = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
            from realminute.caption_results import viewer_revision as viewer_rev
            rev = viewer_rev(after_publish)
            latencies = []
            errors = []
            start_at = time.monotonic()

            def recorder_wait():
                try:
                    out = recv.snapshot(session, OWNER,
                                        SnapshotQuery(run=run, cursor=after_publish.cursor), wait=True)
                    latencies.append(time.monotonic() - start_at)
                except Exception as exc:
                    errors.append(exc)

            def viewer_wait():
                try:
                    recv.viewer_snapshot(session, after=rev)
                    latencies.append(time.monotonic() - start_at)
                except Exception as exc:
                    errors.append(exc)

            with ThreadPoolExecutor(max_workers=6) as pool:
                rec = pool.submit(recorder_wait)
                viewers = [pool.submit(viewer_wait) for _ in range(5)]
                rec.result(timeout=8.0)
                for fut in viewers:
                    fut.result(timeout=8.0)
            self.assertEqual(errors, [])
            self.assertTrue(wait_until(
                lambda: any(e.status == "translated" for (_, _, e) in recv.snapshot(
                    session, OWNER, SnapshotQuery(run=run, cursor=None)).translations),
                timeout=8.0))
            self.assertEqual(state.calls, 1)
            self.assertEqual(len(latencies), 6)
            ordered = sorted(latencies)
            p50 = ordered[len(ordered) // 2]
            p95 = ordered[max(0, int(len(ordered) * 0.95) - 1)]
            self.assertLess(p95, 1.0)
            self.assertLess(p50, 1.0)
        finally:
            self.backend.caption_input = saved

    def test_generation_switch_drops_stale(self):
        state = DeepLState()
        state.gate = threading.Event()
        state.gate_on_call = 1
        base_url = self.start_deepl(state)
        recv, _, _ = self.make_receiver(base_url, state)
        try:
            session = self.backend.session_manager.create_session(title="Synthetic switch", owner=OWNER)
            run = self.open_and_feed(recv, session)
            ok, first = recv.set_translation(session, OWNER, run, "en")
            self.assertTrue(ok)
            gen1 = first["translation"]
            key = recv._caps[run].key
            self.assertTrue(recv._publish(key, make_segment(1, 1, "final", "first line")))
            time.sleep(0.3)
            ok, second = recv.set_translation(session, OWNER, run, "ko")
            self.assertTrue(ok)
            gen2 = second["translation"]["status"]
            self.assertEqual(gen2, "active")
            state.gate.set()
            self.assertTrue(wait_until(
                lambda: recv.snapshot(session, OWNER,
                                      SnapshotQuery(run=run, cursor=None)).translation.generation == 2,
                timeout=5.0))
            time.sleep(0.6)
            view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
            for (_, _, entry) in view.translations:
                self.assertNotEqual(entry.target_language, "en")
            ok, third = recv.set_translation(session, OWNER, run, None)
            self.assertTrue(ok)
            cleared = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
            self.assertEqual(cleared.translation.status, "off")
            self.assertEqual(cleared.translations, ())
            payload = snapshot_payload(cleared)
            self.assertNotIn("translation", payload)
        finally:
            state.gate.set()

    def test_eviction_clears_translation(self):
        state = DeepLState()
        base_url = self.start_deepl(state)
        recv, _, _ = self.make_receiver(base_url, state)
        try:
            session = self.backend.session_manager.create_session(title="Synthetic evict", owner=OWNER)
            run = self.open_and_feed(recv, session, seqs=(0, 1, 2, 3, 4, 5))
            ok, _ = recv.set_translation(session, OWNER, run, "en")
            self.assertTrue(ok)
            key = recv._caps[run].key
            for i in range(1, 5):
                self.assertTrue(recv._publish(
                    key, Segment(id=SegmentId(i), revision=SegmentRevision(1), kind="final",
                                 text="line %d" % i, first_seq=i, last_seq=i,
                                 start_sample=i * COUNT, end_sample=(i + 1) * COUNT)))
            self.assertTrue(wait_until(
                lambda: len(recv.snapshot(session, OWNER,
                                          SnapshotQuery(run=run, cursor=None)).translations) >= 3,
                timeout=8.0))
            view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
            ids = sorted(seg_id for (seg_id, _, _) in view.translations)
            self.assertEqual(ids, [2, 3, 4])
            self.assertEqual([s.id for s in view.finals], [2, 3, 4])
        finally:
            pass

    def test_halted_fail_open(self):
        state = DeepLState()
        state.mode = "quota"
        base_url = self.start_deepl(state)
        recv, _, _ = self.make_receiver(base_url, state)
        try:
            session = self.backend.session_manager.create_session(title="Synthetic halt", owner=OWNER)
            run = self.open_and_feed(recv, session)
            ok, _ = recv.set_translation(session, OWNER, run, "en")
            self.assertTrue(ok)
            key = recv._caps[run].key
            self.assertTrue(recv._publish(key, make_segment(1, 1, "final", "needs translation")))
            self.assertTrue(wait_until(
                lambda: recv.snapshot(session, OWNER,
                                      SnapshotQuery(run=run, cursor=None)).translation.status == "halted",
                timeout=8.0))
            calls_at_halt = state.calls
            self.assertGreaterEqual(calls_at_halt, 1)
            self.assertTrue(recv._publish(key, make_segment(2, 1, "final", "source continues")))
            self.assertTrue(recv._publish(key, make_segment(3, 1, "partial", "partial ok")) is not False)
            time.sleep(0.6)
            self.assertEqual(state.calls, calls_at_halt)
            view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
            self.assertEqual([s.text for s in view.finals if s.id in (1, 2)],
                             ["needs translation", "source continues"])
        finally:
            pass

    def test_oversized_guard_strips_translation(self):
        state = DeepLState()
        base_url = self.start_deepl(state)
        recv, _, _ = self.make_receiver(base_url, state)
        saved = self.backend.caption_input
        self.backend.caption_input = recv
        saved_max = web._CAPTION_SNAPSHOT_RESPONSE_MAX
        try:
            session = self.backend.session_manager.create_session(title="Synthetic big", owner=OWNER)
            run = self.open_and_feed(recv, session)
            ok, _ = recv.set_translation(session, OWNER, run, "en")
            self.assertTrue(ok)
            key = recv._caps[run].key
            self.assertTrue(recv._publish(key, make_segment(1, 1, "final", "x" * 400)))
            self.assertTrue(wait_until(
                lambda: any(e.status == "translated" for (_, _, e) in recv.snapshot(
                    session, OWNER, SnapshotQuery(run=run, cursor=None)).translations),
                timeout=8.0))
            view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
            full = {"ok": True, "snapshot": snapshot_payload(view)}
            full_size = len(json.dumps(full, ensure_ascii=False).encode("utf-8"))
            stripped = {"ok": True, "snapshot": snapshot_payload(view)}
            for item in stripped["snapshot"]["finals"]:
                if isinstance(item.get("translation"), dict):
                    item["translation"] = {"status": item["translation"].get("status"),
                                           "text": None,
                                           "reason": item["translation"].get("reason")}
            stripped_size = len(json.dumps(stripped, ensure_ascii=False).encode("utf-8"))
            self.assertGreater(full_size, stripped_size)
            web._CAPTION_SNAPSHOT_RESPONSE_MAX = stripped_size + 16
            status, raw = self.fetch_snapshot(session.session_id, run)
            self.assertEqual(status, 200, raw)
            snap = json.loads(raw)["snapshot"]
            self.assertEqual(snap["finals"][0]["text"], "x" * 400)
            for item in snap["finals"]:
                if "translation" in item:
                    self.assertIsNone(item["translation"]["text"])
        finally:
            web._CAPTION_SNAPSHOT_RESPONSE_MAX = saved_max
            self.backend.caption_input = saved


if __name__ == "__main__":
    unittest.main()
