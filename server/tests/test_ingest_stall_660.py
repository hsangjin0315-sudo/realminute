from __future__ import annotations

import datetime
import hashlib
import json
import threading
import time
from pathlib import Path

from realminute import publish
from realminute.job import PAID_MODEL_LOCK, _SubmitFileLock
from realminute.recording.server import RecordingServer

MINUTES = "# 주간 회의\n\n## 회의 개요\n- 목적: 일정 점검\n\n## 결정사항\n- 다음 주 현장 점검을 진행함\n"


def _write_version(session_dir: Path, vnum: int = 1) -> None:
    text = MINUTES + f"\n판본 {vnum}\n"
    vdir = session_dir / "minutes" / f"v{vnum}"
    vdir.mkdir(parents=True)
    (vdir / "minutes.md").write_text(text, encoding="utf-8")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    meta = {"version": vnum, "sha256": digest, "stage": "review_pending",
            "validation_errors": [], "needs_confirmation": [],
            "trace": {"review": {"of_version": vnum}},
            "files": [{"name": "minutes.md", "kind": "main", "sha256": digest}]}
    (vdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    (session_dir / "minutes" / "index.json").write_text(
        json.dumps({"current_version": vnum, "versions": [meta]}, ensure_ascii=False),
        encoding="utf-8")


def _complete(session) -> None:
    session.status = "completed"
    session.stopped_at = datetime.datetime.now()
    session.duration_seconds = 60.0
    session._save_metadata()


class HungPublisher:

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = []

    def publish(self, request, checkpoint):
        self.calls.append(request)
        self.entered.set()
        self.release.wait(timeout=10)
        return {"state": "done", "result": {"id": "orphan-doc"}}


class QuickPublisher:
    def __init__(self) -> None:
        self.calls = []

    def publish(self, request, checkpoint):
        self.calls.append(request)
        return {"state": "done", "result": {"id": "fresh-doc"}}


def _snapshot(session_dir: Path, session_id: str, at: str) -> dict:
    built = publish.build_snapshot(session_dir, session_id, 1, "record", "일반 회의",
                                   requested_at=at, meeting_date="2026-10-12")
    assert built["ok"], built
    return built["snapshot"]


def _wait_for(predicate, timeout: float = 10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    return predicate()


def test_stalled_publish_cancel_retry_and_orphan_drop(tmp_path):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    hung = HungPublisher()
    try:
        sess = server.session_manager.create_session(title="Stall Meeting", project="일반 회의")
        _complete(sess)
        _write_version(sess.session_dir)

        kw, error = publish.submit_kwargs(hung, server.job_runner, server.job_store)
        assert error == ""
        out = publish.submit_request(sess.session_dir, _snapshot(sess.session_dir, sess.session_id,
                                                                 "2026-10-13T01:00:00Z"), **kw)
        assert out["note"] == "accepted", out
        job_id = out["job_id"]
        request_id = out["record"]["request_id"]
        assert hung.entered.wait(timeout=10), "publish worker never started"

        assert PAID_MODEL_LOCK.acquire(timeout=3), "stalled publish holds PAID_MODEL_LOCK"
        PAID_MODEL_LOCK.release()

        other = server.session_manager.create_session(title="Other Meeting", project="일반 회의")
        _complete(other)
        _write_version(other.session_dir)
        other_kw, _ = publish.submit_kwargs(QuickPublisher(), server.job_runner, server.job_store)
        other_out = publish.submit_request(other.session_dir, _snapshot(
            other.session_dir, other.session_id, "2026-10-13T01:00:00Z"), **other_kw)
        assert other_out["is_new"] is True, other_out

        res = server.cancel_minutes_job(sess.session_id)
        assert res.get("ok"), res
        assert res.get("stage") == "cancelled", res
        assert server.job_store.find_active(sess.session_id, "ingest") is None
        assert server.job_store.find_active(sess.session_id, "minutes") is None

        hung.release.set()
        record = _wait_for(lambda: publish.load_record(sess.session_dir, request_id)
                           if (publish.load_record(sess.session_dir, request_id) or {}).get("state") == "failed"
                           else None)
        assert record is not None and record["state"] == "failed", record
        assert (server.job_store.load(job_id) or {}).get("stage") == "cancelled"

        fresh = QuickPublisher()
        fresh_kw, _ = publish.submit_kwargs(fresh, server.job_runner, server.job_store)
        resumed: dict = {"note": "busy"}
        deadline = time.time() + 10.0
        while time.time() < deadline and resumed.get("note") == "busy":
            resumed = publish.resume_request(sess.session_dir, request_id, **fresh_kw)
            if resumed.get("note") == "busy":
                time.sleep(0.05)
        assert resumed.get("note") == "resumed", resumed
        done_job = _wait_for(lambda: server.job_store.load(resumed["job_id"])
                             if ((server.job_store.load(resumed["job_id"]) or {}).get("stage") == "done")
                             else None)
        assert done_job is not None, server.job_store.load(resumed["job_id"])
        final = publish.load_record(sess.session_dir, request_id)
        assert final["state"] == "done", final
        assert (final.get("result") or {}).get("id") == "fresh-doc", final
        assert (server.job_store.load(job_id) or {}).get("stage") == "cancelled"
    finally:
        hung.release.set()
        server.shutdown()


def test_stalled_publish_cancel_then_delete(tmp_path):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    hung = HungPublisher()
    try:
        sess = server.session_manager.create_session(title="Stall Delete", project="일반 회의")
        _complete(sess)
        _write_version(sess.session_dir)
        kw, error = publish.submit_kwargs(hung, server.job_runner, server.job_store)
        assert error == ""
        out = publish.submit_request(sess.session_dir, _snapshot(sess.session_dir, sess.session_id,
                                                                 "2026-10-13T02:00:00Z"), **kw)
        assert out["note"] == "accepted", out
        assert hung.entered.wait(timeout=10), "publish worker never started"

        res = server.cancel_minutes_job(sess.session_id)
        assert res.get("ok"), res

        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.job_store.find_active(sess.session_id, "minutes") is None
            assert server.job_store.find_active(sess.session_id, "ingest") is None
            result = server.session_manager.delete_session_unless_recording(sess.session_id)
        assert result.get("ok"), result
        assert not sess.session_dir.exists()
    finally:
        hung.release.set()
        server.shutdown()
