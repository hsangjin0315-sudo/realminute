"""Reap crash debris and set-aside files while running."""
from __future__ import annotations

import inspect
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from realminute.recording import SessionManager


def _make_mgr(tmp_path: Path) -> SessionManager:
    return SessionManager(base_dir=tmp_path / "recordings")


def _aged(path: Path, content: bytes = b"partial", age_sec: float = 3 * 24 * 3600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    old = time.time() - age_sec
    os.utime(path, (old, old))
    return path


def _memo_name(age_sec: float) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - age_sec))
    return f"memo-{stamp}-abc123.jsonl"


def test_periodic_sweep_covers_orphan_temps(tmp_path):
    from realminute.recording import server as srv_mod

    src = inspect.getsource(srv_mod.RecordingServer._sweep_loop)
    lowered = src.lower()
    assert "orphan" in lowered
    assert "memo" in lowered or "stale" in lowered
    assert "superseded" in lowered

    mgr = _make_mgr(tmp_path)
    base = tmp_path / "recordings"
    sess = mgr.create_session(title="startup sweep probe")
    expired = _aged(sess.session_dir / "chunks" / "00000007.part.tmp")
    fresh = sess.session_dir / "chunks" / "00000008.part.tmp"
    fresh.write_bytes(b"live")

    restarted = SessionManager(base_dir=base)
    assert restarted.orphan_temps_swept >= 1
    assert not expired.exists()
    assert fresh.exists()


def test_orphan_sweep_reaps_assembly_ledger_and_atomic_temps(tmp_path):
    from realminute.recording.inputs import sweep_orphan_upload_temps

    mgr = _make_mgr(tmp_path)
    base = tmp_path / "recordings"
    sess = mgr.create_session(title="sweep probe")
    sess.append_chunk_checked(b"A" * 64, seq=0)
    sess.append_chunk_checked(b"B" * 64, seq=1)

    debris = [
        _aged(sess.session_dir / "chunks" / "assembly.json.tmp", b'{"seq": 1'),
        _aged(base / "upload_keys.json.tmp", b'{"k": '),
        _aged(sess.session_dir / "inputs" / "memo_blocks.json.tmp", b'[{"id": "m1"'),
        _aged(sess.session_dir / "inputs" / "memo_blocks.json.abc123.tmp", b'[{"id": "m1"'),
        _aged(sess.session_dir / "meeting_input_bundle.md.xyz999.tmp", b"partial"),
    ]
    control = _aged(sess.session_dir / "chunks" / "00000009.part.tmp")
    fresh = sess.session_dir / "chunks" / "00000010.part.tmp"
    fresh.write_bytes(b"live")

    removed = sweep_orphan_upload_temps(base)
    assert removed >= len(debris) + 1
    for p in debris:
        assert not p.exists(), p
    assert not control.exists()
    assert fresh.exists()


def test_memo_archives_30day_retention(tmp_path):
    from realminute.recording.inputs import sweep_stale_memo_archives

    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(title="memo archive probe")
    collab = sess.session_dir / "collab"
    collab.mkdir(parents=True, exist_ok=True)
    live_log = collab / "memo.jsonl"
    live_log.write_text('{"u": "live"}\n', encoding="utf-8")
    fresh = collab / _memo_name(7 * 24 * 3600)
    fresh.write_text('{"u": "fresh"}\n', encoding="utf-8")
    old = _aged(collab / _memo_name(35 * 24 * 3600), b'{"u": "old"}\n',
                age_sec=35 * 24 * 3600)

    removed = sweep_stale_memo_archives(tmp_path / "recordings")
    assert removed == 1
    assert not old.exists()
    assert fresh.exists()
    assert live_log.exists()


def test_superseded_sweep_reaps_expired_archives(tmp_path):
    from realminute.recording.inputs import sweep_superseded_archives

    mgr = _make_mgr(tmp_path)
    base = tmp_path / "recordings"
    sess = mgr.create_session(title="memo only probe")
    sup = sess.session_dir / "superseded"
    sup.mkdir(parents=True, exist_ok=True)
    fresh = sup / "20261105_120000_fresh"
    fresh.mkdir()
    (fresh / "transcription_bundle.json").write_bytes(b"{}")
    old_file = _aged(sup / "20261001_120000_old" / "transcription_bundle.json",
                     b"{}", age_sec=31 * 24 * 3600)
    old_time = time.time() - 31 * 24 * 3600
    os.utime(old_file.parent, (old_time, old_time))
    assert fresh.is_dir() and old_file.is_file()

    removed = sweep_superseded_archives(base)
    assert removed == 1
    assert fresh.is_dir()
    assert not (sup / "20261001_120000_old").exists()

    assert mgr.superseded_swept == 0
    reloaded = SessionManager(base_dir=base)
    assert reloaded.superseded_swept == 0
    shutil.rmtree(fresh)
    old_file2 = _aged(sup / "20261001_120000_old2" / "transcription_bundle.json",
                      b"{}", age_sec=31 * 24 * 3600)
    os.utime(old_file2.parent, (old_time, old_time))
    reloaded2 = SessionManager(base_dir=base)
    assert reloaded2.superseded_swept == 1
    assert not (sup / "20261001_120000_old2").exists()


def test_superseded_sweep_preserves_symlinked_archive_root(tmp_path):
    from realminute.recording.inputs import sweep_superseded_archives

    mgr = _make_mgr(tmp_path)
    base = tmp_path / "recordings"
    sess = mgr.create_session(title="symlink root probe")
    sup = sess.session_dir / "superseded"
    if sup.is_symlink():
        sup.unlink()
    elif sup.is_dir():
        shutil.rmtree(sup)
    outside = tmp_path / "outside"
    victim = outside / "victim"
    victim.mkdir(parents=True)
    (victim / "transcription_bundle.json").write_bytes(b"{}")
    old = time.time() - 31 * 24 * 3600
    os.utime(victim / "transcription_bundle.json", (old, old))
    os.utime(victim, (old, old))
    sup.symlink_to(outside, target_is_directory=True)

    removed = sweep_superseded_archives(base)
    assert removed == 0
    assert (victim / "transcription_bundle.json").exists()


def test_orphan_sweep_preserves_symlinked_inputs_dir(tmp_path):
    from realminute.recording.inputs import sweep_orphan_upload_temps

    mgr = _make_mgr(tmp_path)
    base = tmp_path / "recordings"
    sess = mgr.create_session(title="symlink inputs probe")
    outside = tmp_path / "outside-inputs"
    stage = outside / ".attachment-staging"
    stage.mkdir(parents=True)
    staged = _aged(stage / ".report.0123456789abcdef0123456789abcdef.part",
                   age_sec=25 * 3600)
    inputs_dir = sess.session_dir / "inputs"
    if inputs_dir.is_symlink():
        inputs_dir.unlink()
    elif inputs_dir.is_dir():
        shutil.rmtree(inputs_dir)
    inputs_dir.symlink_to(outside, target_is_directory=True)

    assert sweep_orphan_upload_temps(base) == 0
    assert staged.exists()


def test_sweeps_preserve_symlinked_session_dir(tmp_path):
    from realminute.recording.inputs import sweep_stale_memo_archives, sweep_superseded_archives

    _make_mgr(tmp_path)
    base = tmp_path / "recordings"
    old = time.time() - 31 * 24 * 3600
    outside = tmp_path / "outside-session"
    collab = outside / "collab"
    collab.mkdir(parents=True)
    aged_archive = collab / _memo_name(35 * 24 * 3600)
    aged_archive.write_text('{"u": "old"}\n', encoding="utf-8")
    os.utime(aged_archive, (old, old))
    sup_old = outside / "superseded" / "20261001_120000_old"
    sup_old.mkdir(parents=True)
    (sup_old / "transcription_bundle.json").write_bytes(b"{}")
    os.utime(sup_old / "transcription_bundle.json", (old, old))
    os.utime(sup_old, (old, old))
    (base / "linked-session").symlink_to(outside, target_is_directory=True)

    assert sweep_stale_memo_archives(base) == 0
    assert sweep_superseded_archives(base) == 0
    assert aged_archive.exists()
    assert (sup_old / "transcription_bundle.json").exists()


def test_periodic_loop_reaps_debris_created_after_startup(tmp_path, monkeypatch):
    from realminute.recording import server as srv_mod

    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(title="periodic cleanup probe")
    sess.save_memo_blocks([{
        "id": "m1", "text": "current memo", "clock_ts": "",
        "audio_sec": None, "source": "none", "updated_ts": "",
    }])
    base = tmp_path / "recordings"
    monkeypatch.setattr(time, "time", lambda: 2_000_000_000.0)
    expired = [
        _aged(sess.session_dir / "inputs" / ".attachment-staging"
              / ".report.0123456789abcdef0123456789abcdef.part"),
        _aged(sess.session_dir / "chunks" / "00000007.part.tmp"),
        _aged(sess.session_dir / "chunks" / "assembly.json.tmp"),
        _aged(base / "upload_keys.json.tmp"),
        _aged(sess.session_dir / "inputs" / "memo_blocks.json.abc123.tmp"),
        _aged(sess.session_dir / "collab" / _memo_name(35 * 24 * 3600),
              age_sec=35 * 24 * 3600),
        _aged(sess.session_dir / "superseded" / "expired" / "transcription_bundle.json",
              age_sec=35 * 24 * 3600),
    ]
    expired_archive = expired[-1].parent
    old = time.time() - 35 * 24 * 3600
    os.utime(expired_archive, (old, old))
    preserved = [
        _aged(sess.session_dir / "inputs" / ".attachment-staging"
              / ".recent.0123456789abcdef0123456789abcdef.part", age_sec=0),
        _aged(sess.session_dir / "chunks" / "00000008.part.tmp", age_sec=0),
        _aged(sess.session_dir / "inputs" / "memo_blocks.json.recent.tmp", age_sec=0),
        _aged(sess.session_dir / "collab" / _memo_name(7 * 24 * 3600),
              age_sec=7 * 24 * 3600),
        _aged(sess.session_dir / "collab" / "memo.jsonl", age_sec=35 * 24 * 3600),
        _aged(sess.session_dir / "superseded" / "recent" / "transcription_bundle.json",
              age_sec=0),
        sess.memo_blocks_path,
        sess.session_dir / "metadata.json",
    ]
    fresh_archive = sess.session_dir / "superseded" / "recent"
    os.utime(fresh_archive, (time.time(), time.time()))
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in preserved}
    assert all(path.exists() for path in expired)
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

    assert stop.wait.call_args_list == [mock.call(30), mock.call(30)]
    server.check_all_audio.assert_called_once_with()
    assert all(not path.exists() for path in expired)
    assert not expired_archive.exists()
    assert fresh_archive.is_dir()
    for path, snapshot in before.items():
        assert (path.read_bytes(), path.stat().st_mtime_ns) == snapshot
    assert mgr.orphan_temps_swept == 0
    assert mgr.memo_archives_swept == 0
    assert mgr.superseded_swept == 0
