from __future__ import annotations

import datetime
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from realminute.recording import SessionManager, backup_merge
from realminute.recording.inputs import sweep_merge_workdirs

T0 = datetime.datetime(2026, 10, 23, 10, 0, 0)


def _tone(path: Path, seconds: float, expr: str) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='{expr}':s=16000:d={seconds}", "-ac", "1",
                    "-ar", "16000", str(path)], check=True)
    return path


def _aged(path: Path, content: bytes = b"raw-audio", age_sec: float = 25 * 3600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    old = time.time() - age_sec
    os.utime(path, (old, old))
    if path.parent.name.startswith(".merge-"):
        os.utime(path.parent, (old, old))
    return path


def _source(label, audio, started=T0):
    return {"label": label, "audio": audio, "started_at": started, "pauses": [], "seqs": []}


def _snapshot_files(root: Path) -> dict:
    return {p: p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
            and not any(part.startswith(".merge-") for part in p.parts)}


def test_restart_reaps_crashed_merge_workdir(tmp_path):
    mgr = SessionManager(base_dir=tmp_path / "recordings")
    sess = mgr.create_session(title="merge debris probe")
    crashed = sess.session_dir / ".merge-deadbeef"
    (crashed).mkdir()
    (crashed / "0.raw").write_bytes(b"\0" * 32000)
    (crashed / "1.raw").write_bytes(b"\0" * 32000)
    before = _snapshot_files(sess.session_dir)

    reloaded = SessionManager(base_dir=tmp_path / "recordings")

    assert reloaded.merge_workdirs_swept >= 1
    assert not crashed.exists()
    assert list(sess.session_dir.glob(".merge-*")) == []
    assert _snapshot_files(sess.session_dir) == before


def test_periodic_sweep_keeps_live_workdir_and_reaps_aged_one(tmp_path):
    mgr = SessionManager(base_dir=tmp_path / "recordings")
    sess = mgr.create_session(title="merge sweep probe")
    live = sess.session_dir / ".merge-live"
    live.mkdir()
    (live / "0.raw").write_bytes(b"\0" * 16000)

    assert sweep_merge_workdirs(tmp_path / "recordings") == 0
    assert (live / "0.raw").exists()

    old = time.time() - 25 * 3600
    os.utime(live / "0.raw", (old, old))
    os.utime(live, (old, old))
    assert sweep_merge_workdirs(tmp_path / "recordings") == 1
    assert not live.exists()


def test_merge_retry_starts_clean_and_leaves_no_workdir(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_merge, "STRETCH_SEC", 1.0)
    stale = tmp_path / ".merge-stale"
    stale.mkdir()
    (stale / "0.raw").write_bytes(b"\0" * 16000)
    main = _tone(tmp_path / "main.wav", 5, "0.3*sin(2*PI*300*t)")
    backup = _tone(tmp_path / "backup.wav", 5, "0.05*sin(2*PI*700*t)")
    out_path = tmp_path / "audio.merged.wav"

    info = backup_merge.merge([_source("main", main), _source("b1", backup)], out_path)

    assert out_path.is_file()
    assert info["duration_sec"] > 0
    assert not stale.exists()
    assert list(tmp_path.glob(".merge-*")) == []


def test_sweep_never_follows_symlinked_workdir(tmp_path):
    mgr = SessionManager(base_dir=tmp_path / "recordings")
    sess = mgr.create_session(title="merge symlink probe")
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.raw"
    victim.write_bytes(b"\0" * 16000)
    link = sess.session_dir / ".merge-link"
    link.symlink_to(outside, target_is_directory=True)

    assert sweep_merge_workdirs(tmp_path / "recordings", max_age_sec=0) == 0
    assert link.is_symlink()
    assert victim.is_file()


def test_periodic_loop_reaps_aged_merge_workdir(tmp_path, monkeypatch):
    from realminute.recording import server as srv_mod

    mgr = SessionManager(base_dir=tmp_path / "recordings")
    sess = mgr.create_session(title="periodic merge probe")
    base = tmp_path / "recordings"
    monkeypatch.setattr(time, "time", lambda: 2_000_000_000.0)
    _aged(sess.session_dir / ".merge-old" / "0.raw", age_sec=25 * 3600)
    stale = sess.session_dir / ".merge-old"
    assert stale.is_dir()

    stop = mock.Mock()
    stop.wait.side_effect = [False, True]
    server = SimpleNamespace(
        _closing=False,
        _maintenance_stop=stop,
        recordings_dir=base,
        session_manager=SimpleNamespace(sweep_empty_preparing=mock.Mock()),
        sweep_stalled=mock.Mock(),
        sweep_expired_trash=mock.Mock(),
        check_all_audio=mock.Mock(),
    )
    monkeypatch.setattr(srv_mod.time, "monotonic", lambda: srv_mod.AWAITING_SWEEP_INTERVAL_SEC)

    srv_mod.RecordingServer._sweep_loop(server)

    assert not stale.exists()
    assert mgr.merge_workdirs_swept == 0
