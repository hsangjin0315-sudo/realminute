from __future__ import annotations

import os
import threading
from unittest.mock import patch

from realminute import recording, web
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


def test_retry_accept_clears_unclear_retry_needed(tmp_path):
    server = _make_server(tmp_path)
    try:
        session = _completed_session(server, "Synthetic unclear retry")
        sid = session.session_id
        server.job_store.create("first_unclear_old", sid, "minutes", {"kind": "new"})
        server.job_store.update(
            "first_unclear_old",
            stage="unclear_retry_needed",
            error="Synthetic interrupted transcription",
        )
        session.transcribe_status = "unclear_retry_needed"
        session.review_stage = "unclear_retry_needed"
        session._save_metadata()

        entered = threading.Event()
        release = threading.Event()

        def stub_run(job_id, session_id, *args, **kwargs):
            entered.set()
            assert release.wait(30), "worker never released"

        try:
            with patch.object(server, "run_minutes_job", side_effect=stub_run):
                status, resp = _post_transcribe(server, sid)
                assert status == 202, (status, resp)
                assert resp.get("is_new") is True, resp
                assert entered.wait(30), "worker never picked up the retry"
                sess = server.session_manager.get_session(sid)
                active = server.job_store.find_active(sid, "minutes")
                assert active is not None
                assert sess.review_stage == "idle", sess.review_stage
        finally:
            release.set()
            for queue in server.job_runner._queues.values():
                queue.join()
    finally:
        _close_server(server)


def test_retry_accept_clears_transcribe_only_unclear(tmp_path):
    server = _make_server(tmp_path)
    try:
        session = _completed_session(server, "Synthetic unclear transcribe only")
        sid = session.session_id
        server.job_store.create("transcribe_only_old", sid, "minutes", {"kind": "new"})
        server.job_store.update(
            "transcribe_only_old",
            stage="unclear_retry_needed",
            error="Synthetic interrupted transcription",
        )
        session.transcribe_status = "unclear_retry_needed"
        session.review_stage = "idle"
        session._save_metadata()

        entered = threading.Event()
        release = threading.Event()

        def stub_run(job_id, session_id, *args, **kwargs):
            entered.set()
            assert release.wait(30), "worker never released"

        try:
            with patch.object(server, "run_minutes_job", side_effect=stub_run):
                status, resp = _post_transcribe(server, sid)
                assert status == 202, (status, resp)
                assert resp.get("is_new") is True, resp
                assert entered.wait(30), "worker never picked up the retry"
                sess = server.session_manager.get_session(sid)
                assert sess.review_stage == "idle", sess.review_stage
                assert server.job_store.find_active(sid, "minutes") is not None
        finally:
            release.set()
            for queue in server.job_runner._queues.values():
                queue.join()
    finally:
        _close_server(server)


def test_worker_entry_clears_unclear_retry_needed(tmp_path):
    server = _make_server(tmp_path)
    try:
        session = _completed_session(server, "Synthetic unclear worker")
        sid = session.session_id
        audio = session.audio_path.stat()
        session.audio_check = {"silent": True, "size": audio.st_size,
                               "mtime": audio.st_mtime}
        session.transcribe_status = "unclear_retry_needed"
        session.review_stage = "unclear_retry_needed"
        session._save_metadata()
        server.job_store.create("worker_unclear", sid, "minutes", {})
        server.run_minutes_job("worker_unclear", sid, False, None, None)
        sess = server.session_manager.get_session(sid)
        assert sess.review_stage == "idle", sess.review_stage
        assert sess.transcribe_status != "unclear_retry_needed", sess.transcribe_status
    finally:
        _close_server(server)
