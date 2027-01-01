#!/usr/bin/env python3
"""Issue 624: empty-transcript hold can be cancelled, retry does not re-hold."""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import realminute.recording.server as server_mod
from realminute import recording

os.environ.setdefault("MINUTES_PRETRANSCRIBE", "0")


@pytest.fixture
def server624(tmp_path):
    with patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            patch.object(recording.RecordingServer, "_sweep_loop"), \
            patch.object(recording, "pretranscribe_enabled", return_value=False):
        server = recording.RecordingServer("127.0.0.1", 0, tmp_path, bind=False)
    try:
        yield server
    finally:
        server.shutdown()


def _empty_session(server):
    sess = server.session_manager.create_session(
        title="Synthetic low", recording_source="upload")
    (sess.session_dir / "transcription_bundle.json").write_text(
        json.dumps({"segments": [], "metadata": {}}), encoding="utf-8")
    return sess


def _stub_low():
    stub = SimpleNamespace(
        transcript_density=lambda segs, path, dur: {
            "low": True, "reasons": [], "windows": [],
            "per_min": 0.0, "active_min": 0.0},
    )
    return stub


def test_hold_offers_cancel_exit(server624, monkeypatch):
    server = server624
    sess = _empty_session(server)
    monkeypatch.setattr(server_mod, "_transcriber", lambda: _stub_low())
    server.job_store.create("j-624-a", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-624-a", sess) is True
    assert sess.review_stage == "transcript_low"
    out = server.cancel_minutes_job(sess.session_id)
    assert out.get("ok") is True, out
    assert out.get("stage") == "cancelled"
    assert sess.review_stage == "cancelled"
    assert (server.job_store.load("j-624-a") or {}).get("stage") == "cancelled"


def test_retry_on_unchanged_audio_does_not_rehold(server624, monkeypatch):
    server = server624
    sess = _empty_session(server)
    monkeypatch.setattr(server_mod, "_transcriber", lambda: _stub_low())
    server.job_store.create("j-624-b1", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-624-b1", sess) is True
    server._reset_stage_for_new_minutes_job(sess)
    assert sess.review_stage == "idle"
    server.job_store.create("j-624-b2", sess.session_id, "minutes", {"dry_run": False})
    held2 = server._hold_for_low_transcript("j-624-b2", sess)
    assert held2 is False
    assert sess.review_stage != "transcript_low"
    assert (server.job_store.load("j-624-b2") or {}).get("stage") != "transcript_low"


def test_accept_low_bypasses_hold(server624, monkeypatch):
    server = server624
    sess = _empty_session(server)
    monkeypatch.setattr(server_mod, "_transcriber", lambda: _stub_low())
    server.job_store.create("j-624-c1", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-624-c1", sess) is True
    receipt = dict(getattr(sess, "last_transcript_receipt", {}) or {})
    sess.transcript_ack = {
        "audio_sha256": receipt.get("audio_sha256"),
        "engine": receipt.get("engine", "transcribe"),
    }
    sess._save_metadata()
    server._reset_stage_for_new_minutes_job(sess)
    server.job_store.create("j-624-c2", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-624-c2", sess) is False
    assert sess.review_stage != "transcript_low"


def test_ack_is_consumed_so_unapproved_retry_holds_again(server624, monkeypatch):
    """A failed write-anyway job must not leave its approval behind."""
    server = server624
    sess = _empty_session(server)
    monkeypatch.setattr(server_mod, "_transcriber", lambda: _stub_low())
    server.job_store.create("j-1704-a1", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-1704-a1", sess) is True
    receipt = dict(getattr(sess, "last_transcript_receipt", {}) or {})
    sess.transcript_ack = {
        "audio_sha256": receipt.get("audio_sha256"),
        "engine": receipt.get("engine", "transcribe"),
    }
    sess._save_metadata()
    server._reset_stage_for_new_minutes_job(sess)
    server.job_store.create("j-1704-a2", sess.session_id, "minutes", {"dry_run": False})
    # Approved attempt bypasses the hold and consumes the approval.
    assert server._hold_for_low_transcript("j-1704-a2", sess) is False
    assert sess.transcript_ack == {}
    # That job then fails; a retry without a new approval holds again
    # instead of authoring minutes from the empty transcript.
    sess.review_stage = "failed"
    sess._save_metadata()
    server._reset_stage_for_new_minutes_job(sess)
    server.job_store.create("j-1704-a3", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-1704-a3", sess) is True
    assert sess.review_stage == "transcript_low"


def test_cancel_clears_write_anyway_ack(server624, monkeypatch):
    """Cancelling must not leave the approval for a later retry."""
    server = server624
    sess = _empty_session(server)
    monkeypatch.setattr(server_mod, "_transcriber", lambda: _stub_low())
    server.job_store.create("j-1704-b1", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-1704-b1", sess) is True
    receipt = dict(getattr(sess, "last_transcript_receipt", {}) or {})
    sess.transcript_ack = {
        "audio_sha256": receipt.get("audio_sha256"),
        "engine": receipt.get("engine", "transcribe"),
    }
    sess._save_metadata()
    out = server.cancel_minutes_job(sess.session_id)
    assert out.get("ok") is True, out
    assert sess.transcript_ack == {}


def test_job_failing_before_hold_clears_write_anyway_ack(server624, monkeypatch):
    """A job that fails before the hold check must not leave its approval behind."""
    server = server624
    sess = _empty_session(server)
    sess.transcript_ack = {"audio_sha256": "a" * 64, "engine": "transcribe"}
    sess._save_metadata()
    server.job_store.create("j-ack-c1", sess.session_id, "minutes", {"dry_run": False})

    def silent_audio(session):
        session.audio_check = {"silent": True}

    monkeypatch.setattr(server, "check_session_audio", silent_audio)
    monkeypatch.setattr(server, "_merge_backup_sources", lambda job_id, session: None)
    server.run_minutes_job("j-ack-c1", sess.session_id, False, None, None)
    assert (server.job_store.load("j-ack-c1") or {}).get("stage") == "failed"
    reloaded = server.session_manager.get_session_for_write(sess.session_id)
    assert reloaded.transcript_ack == {}


def test_job_failing_trim_check_clears_write_anyway_ack(server624, monkeypatch):
    """A job stopped by the trim check must not leave its approval behind."""
    server = server624
    sess = _empty_session(server)
    sess.transcript_ack = {"audio_sha256": "a" * 64, "engine": "transcribe"}
    sess._save_metadata()
    server.job_store.create("j-ack-d1", sess.session_id, "minutes", {"dry_run": False})
    monkeypatch.setattr(type(sess), "verify_effective_audio",
                        lambda self: {"ok": False, "mode": "trim-missing"})
    monkeypatch.setattr(server, "_merge_backup_sources", lambda job_id, session: None)
    server.run_minutes_job("j-ack-d1", sess.session_id, False, None, None)
    assert (server.job_store.load("j-ack-d1") or {}).get("stage") == "failed"
    reloaded = server.session_manager.get_session_for_write(sess.session_id)
    assert reloaded.transcript_ack == {}
