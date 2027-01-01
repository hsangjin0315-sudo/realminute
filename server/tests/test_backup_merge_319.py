"""Merging a meeting's backup recordings into one transcription input (#319). Synthetic generated audio only."""
import datetime
import subprocess
import threading
import time
from pathlib import Path

import pytest
from realminute.recording import RecordingServer, backup_merge, backups

T0 = datetime.datetime(2026, 10, 23, 10, 0, 0)


def _tone(path: Path, seconds: float, expr: str) -> Path:
    """Write `seconds` of mono 16 kHz audio from an aevalsrc expression of t."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='{expr}':s=16000:d={seconds}", "-ac", "1", "-ar", "16000", str(path)],
                   check=True)
    return path


LOUD_300 = "0.3*sin(2*PI*300*t)"
SOFT_700 = "0.05*sin(2*PI*700*t)"
# Irregular bursts, so a level envelope has one clear best match.
BURSTS = "0.3*sin(2*PI*440*t)*gt(sin(2.3*t)+sin(5.1*t)+sin(0.7*t),0.6)"


def _source(label, audio, started=T0, seqs=(), pauses=()):
    return {"label": label, "audio": audio, "started_at": started, "pauses": list(pauses), "seqs": list(seqs)}


def _spans(info):
    return [(s["start_sec"], s["end_sec"], s["source"], s["reason"]) for s in info["stretches"]]


def test_missing_main_chunks_are_filled_from_the_backup_at_their_own_time(tmp_path):
    # The main lost chunks 8-11: its decodable copy holds 16 s, and what follows the hole is 4 s later in time.
    main = _tone(tmp_path / "main.wav", 16, LOUD_300)
    backup = _tone(tmp_path / "backup.wav", 20, SOFT_700)
    info = backup_merge.merge(
        [_source("main", main, seqs=[*range(8), *range(12, 20)]), _source("b1", backup, seqs=range(20))],
        tmp_path / "audio.merged.wav")
    assert info["duration_sec"] == pytest.approx(20, abs=0.05)
    assert _spans(info) == [(0.0, 8.0, "main", "main"), (8.0, 12.0, "b1", "main-missing"),
                            (12.0, 20.0, "main", "main")]


def test_backup_start_second_rounding_is_corrected_by_matching_levels(tmp_path):
    main = _tone(tmp_path / "main.wav", 40, BURSTS)
    full = _tone(tmp_path / "full.wav", 40, BURSTS)
    backup = tmp_path / "backup.wav"
    # The backup really started 5.37 s after the main, but its device reported a whole 5 s.
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "5.37", "-i", str(full), "-af", "volume=0.3",
                    str(backup)], check=True)
    info = backup_merge.merge(
        [_source("main", main), _source("b1", backup, started=T0 + datetime.timedelta(seconds=5))],
        tmp_path / "audio.merged.wav")
    assert info["sources"][1]["offset_sec"] == pytest.approx(0.37, abs=0.02)


def test_what_a_backup_heard_during_the_main_pause_stays_out(tmp_path):
    # Main: 10 s recorded around a 10 s pause; silent for its last 5 s. The backup never paused.
    main = _tone(tmp_path / "main.wav", 10, f"{LOUD_300}*lt(t,5)")
    backup = _tone(tmp_path / "backup.wav", 20, SOFT_700)
    pause = (T0 + datetime.timedelta(seconds=5), T0 + datetime.timedelta(seconds=15))
    info = backup_merge.merge(
        [_source("main", main, seqs=range(10), pauses=[pause]), _source("b1", backup, seqs=range(20))],
        tmp_path / "audio.merged.wav")
    assert info["duration_sec"] == pytest.approx(10, abs=0.05)
    assert _spans(info) == [(0.0, 5.0, "main", "main"), (5.0, 10.0, "b1", "main-silent")]


def test_recording_runs_reads_padded_and_unpadded_holes():
    assert backup_merge.recording_runs([0, 1, 4, 5], 4.0) == [(0.0, 0.0, 2.0), (4.0, 2.0, 2.0)]
    assert backup_merge.recording_runs([0, 1, 4, 5], 6.0) == [(0.0, 0.0, 6.0)]
    assert backup_merge.recording_runs([], 3.0) == [(0.0, 0.0, 3.0)]


# -- Two devices through the server: the meeting and its backup are real sessions (#314) --

@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_merge, "WAIT_SEC", 0.0)
    monkeypatch.setattr(backup_merge, "POLL_SEC", 0.0)
    server = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    yield server
    server.job_runner.close()


def _recorded(session, seconds, expr, *, started=T0):
    """Finish a session as if its device had sent `seconds` one-second chunks."""
    _tone(session.audio_path.with_suffix(".wav"), seconds, expr).replace(session.audio_path)
    with session._lock:
        session.recording_started_at = started.isoformat()
        session.assembled_seq = int(seconds)
        session.bytes_written = session.audio_path.stat().st_size
        session.status = "completed"
        session.stopped_at = datetime.datetime.now()
        session._save_metadata()
    return session


def _meeting_with_backup(backend):
    meeting = backend.session_manager.create_session(title="Demo joint meeting", recording_source="portal_recording")
    backup, reason = backups.start(backend.session_manager, backend.backup_manager, meeting.session_id, cloud=False)
    assert backup is not None, reason
    return meeting, backup


def test_meeting_without_backups_keeps_its_own_audio(backend):
    meeting = _recorded(backend.session_manager.create_session(title="Demo meeting",
                                                               recording_source="portal_recording"), 5, LOUD_300)
    before = meeting.effective_audio_path()
    backend._merge_backup_sources("job-plain", meeting)
    assert meeting.merge_info == {}
    assert meeting.effective_audio_path() == before
    assert not (meeting.session_dir / backup_merge.MERGED_NAME).exists()


def test_finished_backup_is_merged_into_the_transcription_input(backend, monkeypatch):
    monkeypatch.setattr(backup_merge, "STRETCH_SEC", 2.0)  # a 4 s silence in a 10 s meeting
    meeting, backup = _meeting_with_backup(backend)
    _recorded(meeting, 10, f"{LOUD_300}*lt(t,6)")
    _recorded(backup, 10, SOFT_700)
    assert meeting.backup_sources[0]["upload_complete"] is True
    backend._merge_backup_sources("job-merge", meeting)
    info = meeting.merge_info
    assert [s["label"] for s in info["sources"]] == ["main", backup.session_id]
    assert _spans(info)[-1] == (6.0, 10.0, backup.session_id, "main-silent")
    assert meeting.effective_audio_path() == meeting.session_dir / backup_merge.MERGED_NAME
    # Stored with the meeting, and dropped from use once its backup is no longer attached.
    reloaded = backend.session_manager.get_session(meeting.session_id)
    assert reloaded.merge_info["merged_file"] == backup_merge.MERGED_NAME
    backups.discard(backend, backup)
    assert meeting.effective_audio_path() != meeting.session_dir / backup_merge.MERGED_NAME


def test_abandoned_backup_is_ended_and_merged_but_a_live_one_keeps_recording(backend, monkeypatch):
    meeting, backup = _meeting_with_backup(backend)
    _recorded(meeting, 6, LOUD_300)
    _recorded(backup, 6, SOFT_700)
    with backup._lock:
        backup.status = "recording"  # its phone was lost before it could finish
        backup._save_metadata()

    monkeypatch.setattr(type(backup), "recording_stalled", lambda self: False)
    backend._merge_backup_sources("job-live", meeting)
    assert backups.find(backend, backup.session_id).status == "recording"
    assert meeting.merge_info == {}

    monkeypatch.setattr(type(backup), "recording_stalled", lambda self: self.status == "recording")
    backend._merge_backup_sources("job-abandoned", meeting)
    assert backups.find(backend, backup.session_id).status == "completed"
    assert [s["label"] for s in meeting.merge_info["sources"]] == ["main", backup.session_id]


def test_minutes_wait_for_a_backup_still_sending(backend, monkeypatch):
    meeting, backup = _meeting_with_backup(backend)
    _recorded(meeting, 6, LOUD_300)
    _recorded(backup, 6, SOFT_700)
    with backup._lock:
        backup.status = "recording"
        backup._save_metadata()
    monkeypatch.setattr(backup_merge, "WAIT_SEC", 60.0)
    monkeypatch.setattr(backup_merge, "POLL_SEC", 0.05)
    polls = []
    real_sleep, waiter = time.sleep, threading.get_ident()

    def sleep(sec):
        if threading.get_ident() != waiter or sec != backup_merge.POLL_SEC:
            return real_sleep(sec)
        polls.append(sec)
        if len(polls) == 3:  # the backup's device finishes while the minutes wait
            with backup._lock:
                backup.status = "completed"
                backup._save_metadata()

    monkeypatch.setattr(time, "sleep", sleep)
    backend._merge_backup_sources("job-wait", meeting)
    assert len(polls) == 3
    assert [s["label"] for s in meeting.merge_info["sources"]] == ["main", backup.session_id]
