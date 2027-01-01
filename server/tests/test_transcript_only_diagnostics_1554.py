from __future__ import annotations

import json

import pytest

from realminute import job as job_module
from realminute.fake_models import FakeAuthoringRunner
from realminute.recording import RecordingServer
from realminute.recording import server as recording_server
from realminute.recording.transcript_publish import (
    _OWNED_METADATA,
    begin_publication,
    discard_publication,
    restore_publication,
)


def _backend(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("MINUTES_PRETRANSCRIBE", "0")
    monkeypatch.setattr(job_module, "MINUTES_REVIEW_RUNNER", "")
    backend = RecordingServer(
        "127.0.0.1", 0, tmp_path / "recordings",
        authoring_runner=FakeAuthoringRunner(), bind=False)
    monkeypatch.setattr(backend, "check_session_audio", lambda session: False)
    return backend


def _session(backend):
    session = backend.session_manager.create_session(
        title="Example meeting", title_source="explicit", meeting_date="2026-10-29")
    session.audio_path.write_bytes(b"Example synthetic audio")
    session.stop(duration_seconds=120)
    return session


def _transcript_bytes(issues):
    return json.dumps({
        "segments": [{"speaker": "spk_1", "start": "00:00:00", "end": "00:01:30",
                      "start_sec": 0, "end_sec": 90,
                      "text": "Example healthy discussion. " * 10}],
        "metadata": {"transcribed_language": "ko", "recording_issues": issues},
    }, ensure_ascii=False).encode("utf-8")


def test_transcript_only_clears_stale_transcript_issue_keeps_gap(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    try:
        session = _session(backend)
        session.add_recording_issue(
            "transcript_low", label="전사 분량 부족",
            detail="전사된 분량이 적습니다.",
            ranges=[["00:00", "00:05"]], outcome="unresolved")
        session.add_recording_issue(
            "audio_gap", label="녹음 일부 빠짐",
            detail="Synthetic gap.",
            ranges=[["00:00:03", "00:00:06"]], outcome="partial")
        job_id = backend.job_store.create(
            "m1", session.session_id, "minutes",
            {"operation": "transcript_only"})["job_id"]
        backend._publish_transcript_only(
            job_id, session, b"# Example transcript\n",
            _transcript_bytes([]),
            {"mode": "live", "operation": "transcript_only", "engine": "transcribe"})
        kinds = [item["kind"] for item in session.recording_issues]
        assert "transcript_low" not in kinds
        assert "audio_gap" in kinds
        persisted = json.loads(session.meta_path.read_text(encoding="utf-8"))
        assert [item["kind"] for item in persisted["recording_issues"]] == kinds
    finally:
        backend.shutdown()


def test_transcript_only_imports_new_diagnostics(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    try:
        session = _session(backend)
        issue = {"kind": "quiet_audio", "label": "소리 작음",
                 "detail": "Synthetic quiet clip", "ranges": [],
                 "fallback": "", "outcome": "partial", "at": ""}
        job_id = backend.job_store.create(
            "m1", session.session_id, "minutes",
            {"operation": "transcript_only"})["job_id"]
        backend._publish_transcript_only(
            job_id, session, b"# Example transcript\n",
            _transcript_bytes([issue]),
            {"mode": "live", "operation": "transcript_only", "engine": "transcribe"})
        kinds = [item["kind"] for item in session.recording_issues]
        assert kinds == ["quiet_audio"]
    finally:
        backend.shutdown()


def test_transcript_only_failure_restores_diagnostic_state(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    try:
        session = _session(backend)
        session.add_recording_issue(
            "transcript_low", label="전사 분량 부족",
            detail="전사된 분량이 적습니다.",
            ranges=[["00:00", "00:05"]], outcome="unresolved")
        before = list(session.recording_issues)
        before_receipt = dict(session.last_transcript_receipt or {})

        real_atomic = recording_server.atomic_write_bytes

        def break_second(path, data, **kwargs):
            if path.name == "transcription_bundle.json":
                raise OSError("Example failure during publication")
            return real_atomic(path, data, **kwargs)

        monkeypatch.setattr(recording_server, "atomic_write_bytes", break_second)
        job_id = backend.job_store.create(
            "m1", session.session_id, "minutes",
            {"operation": "transcript_only"})["job_id"]
        with pytest.raises(OSError):
            backend._publish_transcript_only(
                job_id, session, b"# Example transcript\n",
                _transcript_bytes([]),
                {"mode": "live", "operation": "transcript_only", "engine": "transcribe"})
        assert session.recording_issues == before
        assert session.last_transcript_receipt == before_receipt
        persisted = json.loads(session.meta_path.read_text(encoding="utf-8"))
        assert persisted["recording_issues"] == before
    finally:
        backend.shutdown()


def test_transcript_publication_journal_covers_diagnostics(tmp_path, monkeypatch):
    backend = _backend(tmp_path, monkeypatch)
    try:
        session = _session(backend)
        assert "recording_issues" in _OWNED_METADATA
        session.add_recording_issue(
            "transcript_low", label="전사 분량 부족",
            detail="전사된 분량이 적습니다.",
            ranges=[["00:00", "00:05"]], outcome="unresolved")
        journal = begin_publication(session.session_dir, "transcript-only-example")
        try:
            session.recording_issues = []
            session._save_metadata()
            restore_publication(journal)
            reloaded = json.loads(session.meta_path.read_text(encoding="utf-8"))
            assert [item["kind"] for item in reloaded["recording_issues"]] == ["transcript_low"]
        finally:
            discard_publication(journal)
    finally:
        backend.shutdown()
