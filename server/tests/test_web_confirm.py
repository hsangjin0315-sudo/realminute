"""Confirming a meeting's minutes over the meeting API, with and without auto publishing.

A synthetic session in a temporary recordings folder; the publisher is a fake that records what it was given.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

from realminute import publish, web
from realminute.recording import RecordingServer

from test_web import _Host

HEADERS = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
MINUTES = "# 현장 점검 회의\n\n## 결정사항\n- 다음 주 화요일에 2차 점검을 진행함\n"


@contextmanager
def eager_publish_worker(runner):
    """Force dequeue while submission still owns the ingest lock, without sleeps.

    Submission can return when the callback waits for release or finishes. On the
    old code it finishes with a lock error; on the fixed code it waits for release.
    """
    boundary = threading.Event()
    finished = threading.Event()
    original_submit = runner.submit

    class ObservedEvent:
        def __init__(self):
            self.event = threading.Event()

        def wait(self, timeout=None):
            boundary.set()
            return self.event.wait(timeout)

        def set(self):
            self.event.set()

    def submit(session_id, phase, request, fn_factory):
        boundary.clear()
        finished.clear()

        def factory(job_id):
            fn = fn_factory(job_id)

            def run():
                try:
                    fn()
                finally:
                    finished.set()
                    boundary.set()

            return run

        result = original_submit(session_id, phase, request, factory)
        if result[1]:
            assert boundary.wait(timeout=5), "worker did not dequeue the accepted job"
        return result

    observed_threading = SimpleNamespace(Event=ObservedEvent, get_ident=threading.get_ident)
    with mock.patch.object(publish, "threading", observed_threading), \
            mock.patch.object(runner, "submit", side_effect=submit):
        yield finished


class FakePublisher:
    def __init__(self):
        self.calls = []

    def publish(self, request, checkpoint):
        self.calls.append(request)
        return {"state": "done", "result": {"id": f"minutes/{request['document_id']}.md"}}


class ConfirmTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = (web._MEET_BACKEND, web._PUBLISHER, web._AUTO_PUBLISH)
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND, web._PUBLISHER, web._AUTO_PUBLISH = cls._saved
        cls.tmp.cleanup()

    def setUp(self):
        web._PUBLISHER, web._AUTO_PUBLISH = None, False

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=HEADERS)
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"{}")
        conn.close()
        return resp.status, data

    def make_session(self, reviewed=True):
        session = self.backend.session_manager.create_session(title="현장 점검 회의")
        session.meeting_date = "2026-10-12"
        session._save_metadata()
        vdir = Path(session.session_dir) / "minutes" / "v1"
        vdir.mkdir(parents=True)
        (vdir / "minutes.md").write_text(MINUTES, encoding="utf-8")
        digest = hashlib.sha256(MINUTES.encode("utf-8")).hexdigest()
        meta = {"version": 1, "sha256": digest, "stage": "review_pending", "validation_errors": [],
                "needs_confirmation": [], "files": [{"name": "minutes.md", "kind": "main", "sha256": digest}]}
        if reviewed:
            meta["trace"] = {"review": {"of_version": 1}}
        (vdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        (vdir.parent / "index.json").write_text(
            json.dumps({"current_version": 1, "versions": [meta]}, ensure_ascii=False), encoding="utf-8")
        return session

    def confirm(self, sid, **extra):
        return self.request("POST", "/api/meetings/minutes/confirm", {"session_id": sid, "version": 1, **extra})

    def test_preview_then_confirm_once_without_publisher(self):
        session = self.make_session()
        sid = session.session_id
        status, body = self.confirm(sid)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["needs_confirm"], [])
        self.assertEqual(body["preview"]["meeting_date"], "2026-10-12")
        self.assertFalse(body["auto_publish"])
        self.assertIsNone(publish.read_confirmation(session.session_dir))

        status, body = self.confirm(sid, confirmed=True, sha256=body["sha256"])
        self.assertEqual(status, 200, body)
        self.assertEqual(body["confirmed"]["version"], 1)
        self.assertTrue(body["confirmed"]["intact"])
        self.assertEqual(body["confirmed"]["project"], "일반 회의")
        self.assertIsNone(body["publish"])

        status, body = self.confirm(sid, confirmed=True)
        self.assertEqual(status, 409, body)
        self.assertEqual(body["block"], "confirmed")

        status, body = self.request("GET", f"/api/meetings/minutes/versions?session_id={quote(sid)}")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["confirmed"]["version"], 1)

    def test_unreviewed_version_cannot_be_confirmed(self):
        session = self.make_session(reviewed=False)
        status, body = self.confirm(session.session_id, confirmed=True)
        self.assertEqual(status, 422, body)
        self.assertIn("검토", body["error"])
        self.assertIsNone(publish.read_confirmation(session.session_dir))

    def test_changed_version_is_refused(self):
        session = self.make_session()
        status, body = self.confirm(session.session_id, confirmed=True, sha256="0" * 64)
        self.assertEqual(status, 409, body)
        self.assertEqual(body["block"], "changed")

    def test_auto_publish_requests_the_confirmed_version(self):
        pub = FakePublisher()
        web._PUBLISHER, web._AUTO_PUBLISH = pub, True
        session = self.make_session()
        status, body = self.confirm(session.session_id)
        self.assertTrue(body["auto_publish"])
        status, body = self.confirm(session.session_id, confirmed=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["publish"]["status"], 202, body)
        rid = body["publish"]["request"]["request_id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            record = publish.load_record(session.session_dir, rid) or {}
            if record.get("state") == "done":
                break
            time.sleep(0.05)
        self.assertEqual(record.get("state"), "done", record)
        self.assertEqual(pub.calls[0]["meeting_date"], "2026-10-12")
        self.assertEqual(pub.calls[0]["version"], 1)

    def test_auto_publish_off_leaves_publishing_to_the_button(self):
        pub = FakePublisher()
        web._PUBLISHER = pub
        session = self.make_session()
        status, body = self.confirm(session.session_id, confirmed=True)
        self.assertEqual(status, 200, body)
        self.assertIsNone(body["publish"])
        self.assertEqual(publish.load_records(session.session_dir), [])

    def test_auto_publish_dequeued_during_submission_publishes_the_confirmed_bytes(self):
        pub = FakePublisher()
        web._PUBLISHER, web._AUTO_PUBLISH = pub, True
        session = self.make_session()
        session_dir = Path(session.session_dir)
        minutes_dir = session_dir / "minutes"
        # A newer current version must not replace the explicitly confirmed v1.
        newer = MINUTES + "\n- 데모 후속 점검을 추가함\n"
        newer_digest = hashlib.sha256(newer.encode("utf-8")).hexdigest()
        v2 = minutes_dir / "v2"
        v2.mkdir()
        (v2 / "minutes.md").write_text(newer, encoding="utf-8")
        meta = {"version": 2, "sha256": newer_digest, "stage": "review_pending",
                "validation_errors": [], "needs_confirmation": [], "trace": {"review": {"of_version": 2}},
                "files": [{"name": "minutes.md", "kind": "main", "sha256": newer_digest}]}
        (v2 / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        index = json.loads((minutes_dir / "index.json").read_text(encoding="utf-8"))
        index["current_version"] = 2
        index["versions"].append(meta)
        (minutes_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        originals = {path: path.read_bytes() for path in (
            minutes_dir / "v1" / "minutes.md", minutes_dir / "v1" / "meta.json",
            v2 / "minutes.md", v2 / "meta.json", minutes_dir / "index.json")}

        with eager_publish_worker(self.backend.job_runner) as finished:
            status, body = self.confirm(session.session_id, confirmed=True)
            self.assertEqual(status, 200, body)
            self.assertEqual(body["publish"]["status"], 202, body)
            self.assertTrue(finished.wait(timeout=5), "publishing callback did not finish")

        rid = body["publish"]["request"]["request_id"]
        record = publish.load_record(session_dir, rid)
        self.assertEqual(record["state"], "done", record)
        self.assertEqual(record["attempts"], 1)
        self.assertEqual(self.backend.job_store.load(body["publish"]["job_id"])["stage"], "done")
        self.assertEqual(len(pub.calls), 1)
        request = pub.calls[0]
        self.assertEqual(request["version"], 1)
        self.assertEqual(request["meeting_date"], "2026-10-12")
        self.assertEqual(request["sha256"], body["confirmed"]["sha256"])
        self.assertEqual(Path(request["staged_path"]).read_bytes(), originals[minutes_dir / "v1" / "minutes.md"])
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertTrue(publish.read_confirmation(session_dir)["intact"])
        status, repeat = self.confirm(session.session_id, confirmed=True)
        self.assertEqual(status, 409, repeat)
        self.assertEqual(repeat["block"], "confirmed")
        self.assertEqual(len(pub.calls), 1)

    def test_auto_publish_schedule_failure_keeps_confirmation_and_reports_failure(self):
        from realminute.job import SingleJobRunner

        pub = FakePublisher()
        web._PUBLISHER, web._AUTO_PUBLISH = pub, True
        session = self.make_session()
        session_dir = Path(session.session_dir)
        originals = {path: path.read_bytes() for path in (
            session_dir / "minutes" / "v1" / "minutes.md",
            session_dir / "minutes" / "v1" / "meta.json", session_dir / "minutes" / "index.json")}
        closed_runner = SingleJobRunner(self.backend.job_store)
        closed_runner.close(timeout=5)
        with mock.patch.object(self.backend, "job_runner", closed_runner):
            status, body = self.confirm(session.session_id, confirmed=True)

        self.assertEqual(status, 200, body)
        self.assertTrue(body["confirmed"]["intact"])
        self.assertEqual(body["publish"]["status"], 503, body)
        self.assertFalse(body["publish"]["ok"])
        self.assertEqual(body["publish"]["block"], "submit_failed")
        self.assertTrue(body["publish"]["error"])
        rid = body["publish"]["request"]["request_id"]
        record = publish.load_record(session_dir, rid)
        self.assertEqual(record["state"], "failed", record)
        self.assertEqual(record["block"], "submit_failed")
        self.assertEqual(record["attempts"], 0)
        self.assertEqual(pub.calls, [])
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertEqual(publish.read_confirmation(session_dir)["version"], 1)


if __name__ == "__main__":
    unittest.main()
