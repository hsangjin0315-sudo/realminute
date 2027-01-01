import datetime
import subprocess
from pathlib import Path

import pytest

from realminute.recording import RecordingServer, backup_merge, backups

T0 = datetime.datetime(2026, 10, 23, 10, 0, 0)


def _tone(path: Path, seconds: float, expr: str) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='{expr}':s=16000:d={seconds}", "-ac", "1", "-ar", "16000", str(path)],
                   check=True)
    return path


def _source(label, audio, started=T0, seqs=(), pauses=()):
    return {"label": label, "audio": audio, "started_at": started,
            "pauses": list(pauses), "seqs": list(seqs)}


def test_unreadable_primary_is_rebuilt_from_the_intact_backup(tmp_path):
    main = tmp_path / "main.wav"
    main.write_bytes(b"this is not decodable audio")
    backup = _tone(tmp_path / "backup.wav", 5, "0.3*sin(2*PI*300*t)")
    info = backup_merge.merge([_source("main", main), _source("b1", backup)],
                              tmp_path / "audio.merged.wav")
    out = tmp_path / "audio.merged.wav"
    assert out.is_file() and out.stat().st_size > 0
    assert info["duration_sec"] == pytest.approx(5, abs=0.1)
    assert info["stretches"], "recovered audio must say which recording supplied it"
    assert {s["source"] for s in info["stretches"]} == {"b1"}
    assert [s["label"] for s in info["skipped"]] == ["main"]
    assert main.read_bytes() == b"this is not decodable audio"


def test_empty_primary_is_rebuilt_from_the_intact_backup(tmp_path):
    main = tmp_path / "main.wav"
    main.write_bytes(b"")
    backup = _tone(tmp_path / "backup.wav", 5, "0.3*sin(2*PI*300*t)")
    info = backup_merge.merge([_source("main", main), _source("b1", backup)],
                              tmp_path / "audio.merged.wav")
    assert info["duration_sec"] == pytest.approx(5, abs=0.1)
    assert {s["source"] for s in info["stretches"]} == {"b1"}


def test_one_damaged_backup_does_not_disable_the_intact_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_merge, "STRETCH_SEC", 2.0)
    main = _tone(tmp_path / "main.wav", 10, "0.3*sin(2*PI*300*t)*lt(t,5)")
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"garbage")
    good = _tone(tmp_path / "good.wav", 10, "0.05*sin(2*PI*700*t)")
    info = backup_merge.merge(
        [_source("main", main), _source("bad", bad), _source("good", good)],
        tmp_path / "audio.merged.wav")
    assert [s["label"] for s in info["skipped"]] == ["bad"]
    assert "good" in {s["source"] for s in info["stretches"]}
    assert "bad" not in {s["source"] for s in info["stretches"]}


def test_no_usable_backup_still_raises_so_the_caller_keeps_the_main(tmp_path):
    main = _tone(tmp_path / "main.wav", 5, "0.3*sin(2*PI*300*t)")
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"garbage")
    with pytest.raises(ValueError):
        backup_merge.merge([_source("main", main), _source("bad", bad)],
                           tmp_path / "audio.merged.wav")


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_merge, "WAIT_SEC", 0.0)
    monkeypatch.setattr(backup_merge, "POLL_SEC", 0.0)
    server = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    yield server
    server.job_runner.close()


def _recorded(session, seconds, expr, *, started=T0):
    _tone(session.audio_path.with_suffix(".wav"), seconds, expr).replace(session.audio_path)
    with session._lock:
        session.recording_started_at = started.isoformat()
        session.assembled_seq = int(seconds)
        session.bytes_written = session.audio_path.stat().st_size
        session.status = "completed"
        session.stopped_at = datetime.datetime.now()
        session._save_metadata()
    return session


def test_meeting_with_unreadable_primary_recovers_from_the_intact_backup(backend):
    meeting = backend.session_manager.create_session(title="Demo joint meeting",
                                                     recording_source="portal_recording")
    backup, reason = backups.start(backend.session_manager, backend.backup_manager,
                                   meeting.session_id, cloud=False)
    assert backup is not None, reason
    _recorded(meeting, 5, "0.3*sin(2*PI*300*t)")
    _recorded(backup, 5, "0.05*sin(2*PI*700*t)")
    meeting.audio_path.write_bytes(b"this is not decodable audio")
    backend._merge_backup_sources("job-recover-783", meeting)
    assert meeting.merge_info, "the intact backup must supply the transcription input"
    assert meeting.effective_audio_path() == meeting.session_dir / backup_merge.MERGED_NAME
    assert {s["source"] for s in meeting.merge_info["stretches"]} == {backup.session_id}
    assert meeting.audio_path.read_bytes() == b"this is not decodable audio"
    assert backup.audio_path.stat().st_size > 0
