import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from realminute.recording import RecordingServer
from realminute.recording import server as recording_server


@pytest.mark.parametrize("manual", [False, True])
def test_recording_trash_retention_does_not_disable_other_maintenance(tmp_path, monkeypatch, manual):
    if manual:
        monkeypatch.setenv("MINUTES_MANUAL_TRASH_PURGE", "1")
    else:
        monkeypatch.delenv("MINUTES_MANUAL_TRASH_PURGE", raising=False)
    root = tmp_path / "recordings"
    backend = RecordingServer("127.0.0.1", 0, root, authoring_runner=object(), bind=False)
    try:
        session = backend.session_manager.create_session(title="Synthetic live recording")
        session.append_chunk_checked(b"A" * 64, seq=0)
        expired = []
        for manager in (backend.session_manager, backend.backup_manager):
            trashed = manager.create_session(title="Synthetic discarded recording")
            result = manager.delete_session(trashed.session_id, retention_days=-1)
            assert result["ok"]
            expired.append(Path(result["trash_dir"]))

        sibling = tmp_path / "other-drawer" / "_trash" / expired[0].name
        sibling.mkdir(parents=True)
        debris = root / "upload_keys.json.tmp"
        debris.write_bytes(b"synthetic partial")
        old = time.time() - 3 * 24 * 60 * 60
        os.utime(debris, (old, old))

        ticks = iter([False, True])
        loop = SimpleNamespace(
            _closing=False,
            _maintenance_stop=SimpleNamespace(wait=lambda _: next(ticks)),
            recordings_dir=root,
            session_manager=backend.session_manager,
            sweep_stalled=backend.sweep_stalled,
            sweep_expired_trash=backend.sweep_expired_trash,
            check_all_audio=backend.check_all_audio,
        )
        monkeypatch.setattr(recording_server, "AWAITING_SWEEP_INTERVAL_SEC", 0)
        RecordingServer._sweep_loop(loop)

        assert not debris.exists()
        assert session.session_dir.is_dir()
        assert sibling.is_dir()
        assert [entry.is_dir() for entry in expired] == [manual, manual]
        if manual:
            assert set(backend.sweep_expired_trash()) == {entry.name for entry in expired}
            assert [entry.exists() for entry in expired] == [False, False]
            assert sibling.is_dir()
    finally:
        backend.shutdown()
        backend.server_close()
