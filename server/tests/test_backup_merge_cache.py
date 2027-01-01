from __future__ import annotations

import datetime
import os
import subprocess
import time
from pathlib import Path

import pytest

from realminute.recording import RecordingServer, backup_merge, backups

T0 = datetime.datetime(2026, 10, 23, 10, 0, 0)
LOUD_300 = "0.3*sin(2*PI*300*t)"
SOFT_700 = "0.05*sin(2*PI*700*t)"


def _tone(path: Path, seconds: float, expr: str) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"aevalsrc='{expr}':s=16000:d={seconds}",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(path),
        ],
        check=True,
    )
    return path


def _source(label: str, audio: Path, *, seqs=(), pauses=()):
    return {
        "label": label,
        "audio": audio,
        "started_at": T0,
        "pauses": list(pauses),
        "seqs": list(seqs),
    }


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_merge, "WAIT_SEC", 0.0)
    monkeypatch.setattr(backup_merge, "POLL_SEC", 0.0)
    server = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    yield server
    server.job_runner.close()


def _recorded(session, seconds: float, expr: str, *, started: datetime.datetime = T0):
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
    meeting = backend.session_manager.create_session(
        title="Demo cache meeting",
        recording_source="portal_recording",
    )
    backup, reason = backups.start(
        backend.session_manager,
        backend.backup_manager,
        meeting.session_id,
        cloud=False,
    )
    assert backup is not None, reason
    return meeting, backup


def _count_merges(monkeypatch):
    calls = []
    real_merge = backup_merge.merge

    def wrapped(sources, out_path, *, end_sec=None):
        calls.append((len(sources), end_sec))
        return real_merge(sources, out_path, end_sec=end_sec)

    monkeypatch.setattr(backup_merge, "merge", wrapped)
    return calls


def test_source_fingerprint_tracks_inputs_and_handles_missing_or_unreadable(tmp_path):
    main = _tone(tmp_path / "main.wav", 2, LOUD_300)
    backup = _tone(tmp_path / "backup.wav", 2, SOFT_700)
    pause = (T0 + datetime.timedelta(seconds=1), T0 + datetime.timedelta(seconds=2))

    base_sources = [
        _source("main", main, seqs=range(2), pauses=[pause]),
        _source("b1", backup, seqs=[0, 1]),
    ]
    fp = backup_merge.source_fingerprint(base_sources, None)
    assert isinstance(fp, str) and len(fp) == 64

    link = tmp_path / "main-link.wav"
    link.symlink_to(main)
    same_resolved = [
        _source("main", link, seqs=[0, 1], pauses=[pause]),
        _source("b1", backup, seqs=range(2)),
    ]
    assert backup_merge.source_fingerprint(same_resolved, None) == fp

    assert backup_merge.source_fingerprint(base_sources, 1) == backup_merge.source_fingerprint(base_sources, 1.0)
    assert backup_merge.source_fingerprint(base_sources, 1.0) != fp

    changed_label = [
        _source("main-renamed", main, seqs=range(2), pauses=[pause]),
        _source("b1", backup, seqs=[0, 1]),
    ]
    assert backup_merge.source_fingerprint(changed_label, None) != fp

    changed_seqs = [
        _source("main", main, seqs=[0], pauses=[pause]),
        _source("b1", backup, seqs=[0, 1]),
    ]
    assert backup_merge.source_fingerprint(changed_seqs, None) != fp

    changed_pauses = [
        _source("main", main, seqs=range(2), pauses=[]),
        _source("b1", backup, seqs=[0, 1]),
    ]
    assert backup_merge.source_fingerprint(changed_pauses, None) != fp

    missing = tmp_path / "missing.wav"
    assert backup_merge.source_fingerprint([_source("main", missing), _source("b1", backup)], None) is None
    assert backup_merge.source_fingerprint([_source("main", tmp_path), _source("b1", backup)], None) is None

    if os.geteuid() != 0:
        unreadable = _tone(tmp_path / "locked.wav", 1, LOUD_300)
        os.chmod(unreadable, 0)
        try:
            assert backup_merge.source_fingerprint([_source("main", unreadable), _source("b1", backup)], None) is None
        finally:
            os.chmod(unreadable, 0o644)


def test_unchanged_second_call_hits_cache_and_skips_merge(backend, monkeypatch):
    monkeypatch.setattr(backup_merge, "STRETCH_SEC", 2.0)
    meeting, backup = _meeting_with_backup(backend)
    _recorded(meeting, 6, f"{LOUD_300}*lt(t,3)")
    _recorded(backup, 6, SOFT_700)
    calls = _count_merges(monkeypatch)

    backend._merge_backup_sources("job-1", meeting)
    assert len(calls) == 1
    first_info = dict(meeting.merge_info)
    merged_path = meeting.session_dir / backup_merge.MERGED_NAME
    assert merged_path.is_file() and merged_path.stat().st_size > 0
    assert first_info["merged_file"] == backup_merge.MERGED_NAME
    assert isinstance(first_info.get("input_fingerprint"), str) and len(first_info["input_fingerprint"]) == 64

    first_mtime_ns = merged_path.stat().st_mtime_ns
    backend._merge_backup_sources("job-2", meeting)
    assert len(calls) == 1
    assert meeting.merge_info == first_info
    assert merged_path.stat().st_mtime_ns == first_mtime_ns
    assert meeting.effective_audio_path() == merged_path

    reloaded = backend.session_manager.get_session_for_write(meeting.session_id)
    backend._merge_backup_sources("job-3", reloaded)
    assert len(calls) == 1
    assert reloaded.merge_info == first_info


def test_cache_hit_updates_skipped_backups_without_duplicating_or_remerging(backend, monkeypatch):
    meeting, backup1 = _meeting_with_backup(backend)
    backup2 = backend.backup_manager.create_session(title="Second backup", recording_source="portal_recording")
    with backup2._lock:
        backup2.backup_of = meeting.session_id
        backup2.status = "recording"
        backup2._save_metadata()

    _recorded(meeting, 4, LOUD_300)
    _recorded(backup1, 4, SOFT_700)
    meeting.audio_path.write_bytes(b"not decodable")
    monkeypatch.setattr(type(backup2), "recording_stalled", lambda self: False)
    calls = _count_merges(monkeypatch)

    backend._merge_backup_sources("job-1", meeting)
    assert len(calls) == 1
    assert any(item.get("session_id") == backup2.session_id and item.get("reason") == "recording"
               for item in meeting.merge_info["skipped"])
    assert any(item.get("label") == "main" and item.get("reason") == "undecodable"
               for item in meeting.merge_info["skipped"])
    stretches_before = list(meeting.merge_info["stretches"])

    with backup2._lock:
        backup2.status = "completed"
        backup2.bytes_written = 0
        backup2._save_metadata()

    backend._merge_backup_sources("job-2", meeting)
    assert len(calls) == 1
    assert meeting.merge_info["stretches"] == stretches_before
    server_skipped = [item for item in meeting.merge_info["skipped"] if "session_id" in item]
    merge_skipped = [item for item in meeting.merge_info["skipped"] if "label" in item]
    assert server_skipped == [{"session_id": backup2.session_id, "reason": "empty"}]
    assert len(merge_skipped) == 1 and merge_skipped[0]["label"] == "main"


def test_missing_or_empty_merged_output_triggers_remerge(backend, monkeypatch):
    meeting, backup = _meeting_with_backup(backend)
    _recorded(meeting, 4, LOUD_300)
    _recorded(backup, 4, SOFT_700)
    calls = _count_merges(monkeypatch)

    backend._merge_backup_sources("job-1", meeting)
    assert len(calls) == 1
    merged_path = meeting.session_dir / backup_merge.MERGED_NAME

    merged_path.unlink()
    backend._merge_backup_sources("job-2", meeting)
    assert len(calls) == 2
    assert merged_path.is_file() and merged_path.stat().st_size > 0

    merged_path.write_bytes(b"")
    backend._merge_backup_sources("job-3", meeting)
    assert len(calls) == 3
    assert merged_path.stat().st_size > 0


def test_changed_source_file_mtime_trim_or_backup_list_triggers_remerge(backend, monkeypatch):
    meeting, backup1 = _meeting_with_backup(backend)
    _recorded(meeting, 6, LOUD_300)
    _recorded(backup1, 6, SOFT_700)
    calls = _count_merges(monkeypatch)

    backend._merge_backup_sources("job-1", meeting)
    assert len(calls) == 1

    st = backup1.audio_path.stat()
    os.utime(backup1.audio_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    backend._merge_backup_sources("job-mtime-backup", meeting)
    assert len(calls) == 2

    _tone(meeting.audio_path.with_suffix(".wav"), 8, LOUD_300).replace(meeting.audio_path)
    backend._merge_backup_sources("job-main-changed", meeting)
    assert len(calls) == 3

    with meeting._lock:
        meeting.trim_info = {"trimmed_file": str(meeting.trimmed_audio_path), "end_sec": 4.0}
        meeting._save_metadata()
    backend._merge_backup_sources("job-trim-set", meeting)
    assert len(calls) == 4
    assert calls[-1][1] == 4.0

    backend._merge_backup_sources("job-trim-cached", meeting)
    assert len(calls) == 4

    with meeting._lock:
        meeting.trim_info = {"trimmed_file": str(meeting.trimmed_audio_path), "end_sec": 5.0}
        meeting._save_metadata()
    backend._merge_backup_sources("job-trim-changed", meeting)
    assert len(calls) == 5
    assert calls[-1][1] == 5.0

    backup2 = backend.backup_manager.create_session(title="Extra backup", recording_source="portal_recording")
    with backup2._lock:
        backup2.backup_of = meeting.session_id
        backup2._save_metadata()
    _recorded(backup2, 6, SOFT_700)
    backend._merge_backup_sources("job-backup-added", meeting)
    assert len(calls) == 6
    assert [s["label"] for s in meeting.merge_info["sources"]] == ["main", backup1.session_id, backup2.session_id]

    backups.discard(backend, backup2)
    backend._merge_backup_sources("job-backup-removed", meeting)
    assert len(calls) == 7
    assert [s["label"] for s in meeting.merge_info["sources"]] == ["main", backup1.session_id]


def test_legacy_merge_info_without_fingerprint_triggers_remerge(backend, monkeypatch):
    meeting, backup = _meeting_with_backup(backend)
    _recorded(meeting, 4, LOUD_300)
    _recorded(backup, 4, SOFT_700)
    calls = _count_merges(monkeypatch)

    backend._merge_backup_sources("job-1", meeting)
    assert len(calls) == 1

    with meeting._lock:
        legacy = dict(meeting.merge_info)
        legacy.pop("input_fingerprint", None)
        meeting.merge_info = legacy
        meeting._save_metadata()

    backend._merge_backup_sources("job-2", meeting)
    assert len(calls) == 2
    assert isinstance(meeting.merge_info.get("input_fingerprint"), str)


def test_cached_retry_is_faster_than_initial_merge(backend, monkeypatch):
    meeting, backup = _meeting_with_backup(backend)
    _recorded(meeting, 15, f"{LOUD_300}*lt(t,8)")
    _recorded(backup, 15, SOFT_700)
    calls = _count_merges(monkeypatch)

    t0 = time.perf_counter()
    backend._merge_backup_sources("job-cold", meeting)
    cold_sec = time.perf_counter() - t0

    t1 = time.perf_counter()
    backend._merge_backup_sources("job-warm", meeting)
    warm_sec = time.perf_counter() - t1

    assert len(calls) == 1
    assert warm_sec < cold_sec
