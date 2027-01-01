from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

from realminute import publish
from realminute import recording, web
from realminute.fileio import atomic_write_text
from realminute.job import save_minutes_version
from realminute.recording.manager import effective_status_bucket, session_status_bucket
from reference_consent_fixture import reference_consent_given

os.environ.setdefault("MINUTES_PRETRANSCRIBE", "0")


def _make_server(tmp_path):
    patcher_audio = patch.object(recording.RecordingServer, "_audio_check_first_pass")
    patcher_sweep = patch.object(recording.RecordingServer, "_sweep_loop")
    patcher_pre = patch.object(recording, "pretranscribe_enabled", return_value=False)
    patcher_audio.start()
    patcher_sweep.start()
    patcher_pre.start()
    server = recording.RecordingServer("127.0.0.1", 0, tmp_path, bind=False)
    server._test_patchers = (patcher_audio, patcher_sweep, patcher_pre)
    return server


def _close_server(server):
    try:
        server.shutdown()
    finally:
        for patcher in getattr(server, "_test_patchers", ()):
            try:
                patcher.stop()
            except Exception:
                pass


def _completed_session(server, title):
    session = server.session_manager.create_session(title=title)
    session.stop(duration_seconds=120)
    session.audio_path.write_bytes(b"synthetic audio")
    session._save_metadata()
    return session


def _post_transcribe(server, sid):
    handler = web.MeetingsHandlerMixin()
    handler.command = "POST"
    handler._meet_backend_or_503 = lambda: server
    handler._read_json_for_test = {"session_id": sid, "dry_run": False}
    handler._meet_read_json = lambda: dict(handler._read_json_for_test)
    responses = []
    handler._write_json = lambda status, resp: responses.append((int(status), resp))
    handler._handle_meet_transcribe()
    assert len(responses) == 1
    return responses[0]


def _get_list(server, status):
    handler = web.MeetingsHandlerMixin()
    handler.command = "GET"
    handler._meet_backend_or_503 = lambda: server
    responses = []
    handler._write_json = lambda st, body: responses.append((int(st), body))
    params = {}
    if status is not None:
        params["status"] = [status]
    with patch.object(web, "_ensure_host"):
        assert handler._route_meetings_get("/api/meetings/sessions", params, None)
    assert len(responses) == 1
    return responses[0]


def test_queued_retry_lists_as_active_while_transcribe_unclear_preserved(tmp_path):
    server = _make_server(tmp_path)
    try:
        session = _completed_session(server, "Synthetic queued unclear retry")
        sid = session.session_id
        server.job_store.create("queued_unclear_old", sid, "minutes", {"kind": "new"})
        server.job_store.update(
            "queued_unclear_old",
            stage="unclear_retry_needed",
            error="Synthetic interrupted transcription",
        )
        session.transcribe_status = "unclear_retry_needed"
        session.review_stage = "unclear_retry_needed"
        session._save_metadata()
        with patch.object(server, "run_minutes_job") as run:
            try:
                with server.job_runner._submit_lock:
                    status, resp = _post_transcribe(server, sid)
                    assert status == 202, (status, resp)
                    assert resp.get("is_new") is True, resp
                    new_id = resp.get("job_id")
                    queued = server.job_store.load(new_id)
                    assert queued["stage"] == "queued"
                    assert queued["attempts"] == 0
                    sess = server.session_manager.get_session(sid)
                    assert sess.review_stage == "idle"
                    assert sess.transcribe_status == "unclear_retry_needed"
                    assert session_status_bucket(sess) == "failed"
                    assert server.job_store.find_active(sid, "minutes") is not None
                    assert effective_status_bucket(sess, True) == "active"
                    assert effective_status_bucket(sess, False) == "failed"
                    active_ids = {sid}
                    items, total = server.session_manager.search_sessions(
                        status="active", active_session_ids=active_ids)
                    assert total == 1
                    assert [r["session_id"] for r in items] == [sid]
                    assert items[0]["status_bucket"] == "active"
                    items, total = server.session_manager.search_sessions(
                        status="failed", active_session_ids=active_ids)
                    assert total == 0
                    assert items == []
                    items, total = server.session_manager.search_sessions(
                        status="failed", active_session_ids=set())
                    assert total == 1
                    _, active_body = _get_list(server, "active")
                    assert active_body["total"] == 1
                    assert [r["session_id"] for r in active_body["sessions"]] == [sid]
                    assert active_body["sessions"][0]["status_bucket"] == "active"
                    assert active_body["sessions"][0]["queue"] is not None
                    _, failed_body = _get_list(server, "failed")
                    assert failed_body["total"] == 0
                    assert failed_body["sessions"] == []
                    for list_status in (None, "all"):
                        list_code, list_body = _get_list(server, list_status)
                        assert list_code == 200, list_body
                        assert [r["session_id"] for r in list_body["sessions"]] == [sid]
                        row = list_body["sessions"][0]
                        assert row["status_bucket"] == "active"
                        assert row["queue"]["phase"] == "minutes"
                        assert row["queue"]["job_id"] == new_id
                run.assert_not_called()
            finally:
                for queue in server.job_runner._queues.values():
                    queue.join()
        assert server.job_store.find_active(sid, "minutes") is not None
    finally:
        _close_server(server)


def test_cancelled_queued_retry_restores_failed_list_while_preserving_unclear(tmp_path):
    server = _make_server(tmp_path)
    try:
        session = _completed_session(server, "Synthetic queued unclear cancel")
        sid = session.session_id
        server.job_store.create("queued_cancel_old", sid, "minutes", {"kind": "new"})
        server.job_store.update(
            "queued_cancel_old",
            stage="unclear_retry_needed",
            error="Synthetic interrupted transcription",
        )
        session.transcribe_status = "unclear_retry_needed"
        session.review_stage = "idle"
        session._save_metadata()
        old_id = "queued_cancel_old"
        with patch.object(server, "run_minutes_job") as run:
            try:
                with server.job_runner._submit_lock:
                    status, resp = _post_transcribe(server, sid)
                    assert status == 202, (status, resp)
                    assert resp.get("is_new") is True, resp
                    new_id = resp.get("job_id")
                    assert server.job_store.load(new_id)["stage"] == "queued"
                    sess = server.session_manager.get_session(sid)
                    assert sess.transcribe_status == "unclear_retry_needed"
                    cancelled = server.cancel_minutes_job(sid)
                    assert cancelled["ok"] is True, cancelled
                    assert cancelled["job_id"] == new_id
                    assert cancelled["stage"] == "cancelled"
                    sess = server.session_manager.get_session(sid)
                    assert sess.review_stage == "cancelled"
                    assert sess.transcribe_status == "unclear_retry_needed"
                    assert server.job_store.find_active(sid, "minutes") is None
                    assert effective_status_bucket(sess, False) == "failed"
                    items, total = server.session_manager.search_sessions(
                        status="active", active_session_ids=set())
                    assert total == 0
                    items, total = server.session_manager.search_sessions(
                        status="failed", active_session_ids=set())
                    assert total == 1
                    assert [r["session_id"] for r in items] == [sid]
                    assert items[0]["status_bucket"] == "failed"
                    _, active_body = _get_list(server, "active")
                    assert active_body["total"] == 0
                    _, failed_body = _get_list(server, "failed")
                    assert failed_body["total"] == 1
                    assert [r["session_id"] for r in failed_body["sessions"]] == [sid]
                    assert failed_body["sessions"][0]["status_bucket"] == "failed"
                run.assert_not_called()
            finally:
                for queue in server.job_runner._queues.values():
                    queue.join()
        assert server.job_store.load(new_id)["stage"] == "cancelled"
        assert server.job_store.load(old_id)["stage"] == "unclear_retry_needed"
        assert not server.job_store.load(old_id).get("auto_restarted")
        restored = server.session_manager.get_session(sid)
        assert restored.review_stage == "cancelled"
        assert restored.transcribe_status == "unclear_retry_needed"
    finally:
        _close_server(server)


@pytest.mark.parametrize("ingest_stage", ["queued", "running"])
@pytest.mark.parametrize(
    ("review_stage", "transcribe_status"),
    [
        ("unclear_retry_needed", "unclear_retry_needed"),
        ("idle", "unclear_retry_needed"),
        ("unclear_retry_needed", "done"),
    ],
)
def test_ingest_only_preserves_failed_status_across_lists(
    tmp_path, ingest_stage, review_stage, transcribe_status,
):
    server = _make_server(tmp_path)
    try:
        session = _completed_session(server, "Synthetic interrupted publish")
        sid = session.session_id
        version = save_minutes_version(
            session.session_dir, "# Synthetic preserved minutes\n", {},
            "2026-11-22", [], "review_pending",
        )
        version["trace"] = {"review": {"of_version": version["version"]}}
        version_dir = session.session_dir / "minutes" / f"v{version['version']}"
        atomic_write_text(version_dir / "meta.json", json.dumps(version))
        session.minutes_current_version = version["version"]
        session.review_stage = review_stage
        session.transcribe_status = transcribe_status
        session._save_metadata()
        preserved_paths = (
            session.meta_path, version_dir / "minutes.md", version_dir / "meta.json",
            session.session_dir / "minutes" / "index.json",
        )
        preserved_bytes = [path.read_bytes() for path in preserved_paths]
        snapshot = publish.build_snapshot(
            session.session_dir, sid, version["version"], "record", "Synthetic project",
        )
        assert snapshot["ok"], snapshot
        assert publish.check_eligibility(session.session_dir, snapshot["snapshot"]) == (
            True, [], "ok",
        )
        server.job_store.create("interrupted_minutes", sid, "minutes", {})
        server.job_store.update("interrupted_minutes", stage="unclear_retry_needed")
        server.job_store.create("preserved_ingest", sid, "ingest", {})
        server.job_store.update("preserved_ingest", stage=ingest_stage)
        assert server.job_store.find_active(sid, "minutes") is None
        assert server.job_store.find_active(sid, "ingest") is not None
        for list_status in (None, "all", "failed"):
            status, body = _get_list(server, list_status)
            assert status == 200, body
            assert body["ok"] is True
            assert [r["session_id"] for r in body["sessions"]] == [sid]
            row = body["sessions"][0]
            assert row["status_bucket"] == "failed"
            assert row["review_stage"] == review_stage
            assert row["transcribe_status"] == transcribe_status
            assert row["queue"]["phase"] == "ingest"
            assert row["queue"]["stage"] == ingest_stage
            assert row["queue"]["job_id"] == "preserved_ingest"
            if list_status is not None:
                assert body["total"] == 1
        status, body = _get_list(server, "active")
        assert status == 200, body
        assert body["ok"] is True
        assert body["total"] == 0
        assert body["sessions"] == []
        assert [path.read_bytes() for path in preserved_paths] == preserved_bytes
    finally:
        _close_server(server)
