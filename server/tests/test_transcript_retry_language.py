import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from realminute.recording import RecordingServer, SessionManager
from realminute.recording import server as recording_server
from realminute.transcribe import build_language_mismatch_issue


@pytest.mark.parametrize(
    ("accepted", "actual", "saved_language"),
    [(True, "en-ko", "ko-en"), (False, "ko", "ko"), (True, "invalid", "ko")],
)
def test_live_transcription_adopts_only_valid_accepted_retry(
    tmp_path, monkeypatch, accepted, actual, saved_language
):
    backend = RecordingServer("127.0.0.1", 0, tmp_path, authoring_runner=Mock(), bind=False)
    try:
        session = backend.session_manager.create_session(title="Synthetic meeting", speech_language="ko")
        session.audio_path.write_bytes(b"synthetic audio")
        job_id = backend.job_store.create("synthetic-job", session.session_id, "minutes", {})["job_id"]
        issue = build_language_mismatch_issue(["ko"], ["en"], accepted)

        def transcribe(cmd, **kwargs):
            Path(cmd[cmd.index("--output-md") + 1]).write_text("# Synthetic transcript", encoding="utf-8")
            Path(cmd[cmd.index("--output-json") + 1]).write_text(json.dumps({
                "metadata": {"transcribed_language": actual, "recording_issues": [issue]},
                "segments": [{"text": "Synthetic speech."}],
            }), encoding="utf-8")
            return CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(recording_server, "_run_cancellable", transcribe)
        monkeypatch.setattr(backend, "check_session_audio", lambda session: False)
        author = Mock()
        monkeypatch.setattr(backend, "_run_minutes_authoring_phase", author)
        backend.run_minutes_job(job_id, session.session_id, False, None, None, reuse_transcript=False)

        author.assert_called_once()
        assert session.to_dict()["speech_language"] == saved_language
        assert json.loads(session.meta_path.read_bytes())["speech_language"] == saved_language
        restored = SessionManager(tmp_path)._load_session_dir(session.session_dir, readonly=True)
        assert restored.speech_language == saved_language
        assert restored.last_transcript_receipt["engine"] == "transcribe"
        assert restored.recording_issues[-1]["outcome"] == ("fixed" if accepted else "unresolved")
        assert backend._verified_transcript_available(restored)
        if saved_language != "ko":
            restored.speech_language = "ko"
            assert not backend._verified_transcript_available(restored)
            restored._save_metadata()
            assert SessionManager(tmp_path)._load_session_dir(restored.session_dir, readonly=True).speech_language == "ko"
    finally:
        backend.shutdown()


@pytest.mark.parametrize(
    ("configured", "accepted", "expected"),
    [("ko", True, "ko-en"), ("ko", False, "ko"), ("ja", True, "ja")],
)
def test_legacy_receipt_corrects_only_unchanged_settings(tmp_path, configured, accepted, expected):
    manager = SessionManager(tmp_path)
    session = manager.create_session(title="Synthetic meeting", speech_language=configured)
    session.transcribe_status = "completed"
    session.last_transcript_receipt = {
        "mode": "live",
        "engine": "transcribe",
        "speech_language": "ko",
        "transcribed_language": "ko-en" if accepted else "ko",
    }
    session.recording_issues = [build_language_mismatch_issue(["ko"], ["en"], accepted)]
    session._save_metadata()
    original = session.meta_path.read_bytes()

    restored = manager._load_session_dir(session.session_dir, readonly=True)

    assert restored.to_dict()["speech_language"] == expected
    assert session.meta_path.read_bytes() == original
