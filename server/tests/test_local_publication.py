import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from realminute import job
from realminute.fileio import atomic_write_bytes
from realminute.recording import RecordingServer
from realminute.recording.transcript_publish import publication_pending


@pytest.fixture
def root(tmp_path, monkeypatch):
    path = tmp_path.resolve() / "recordings"
    monkeypatch.setattr(job, "local_index_root", path)
    return path


@contextmanager
def opened(root):
    backend = RecordingServer("127.0.0.1", 0, root, authoring_runner=object(), bind=False)
    try:
        yield backend
    finally:
        backend.shutdown()
        backend.job_runner.close(timeout=None)


def publish(backend, session, key, text):
    backend.job_store.create(key, session.session_id, "minutes", {"operation": "transcript_only"})
    bundle = json.dumps({"segments": [{"text": text}]}, ensure_ascii=False).encode()
    backend._publish_transcript_only(key, session, text.encode(), bundle, {"operation": "transcript_only"})


def snapshot(session):
    files = [session.bundle_path, session.session_dir / "transcription_bundle.json"]
    metadata = json.loads(session.meta_path.read_bytes())
    assert session.last_transcript_receipt == metadata["last_transcript_receipt"]
    assert session.transcribe_status == metadata["transcribe_status"]
    return ([p.read_bytes() if p.exists() else None for p in files],
            session.last_transcript_receipt, session.transcribe_status)


def recorded(backend):
    session = backend.session_manager.create_session(title="축제", status="completed")
    atomic_write_bytes(session.audio_path, b"synthetic")
    session._save_metadata()
    return session


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("target", ["transcription_bundle.json", "meeting_input_bundle.md", "metadata.json", "job"])
def test_failed_publication_rolls_back_and_retries(root, monkeypatch, existing, target):
    with opened(root) as backend:
        session = recorded(backend)
        sid = session.session_id
        if existing:
            publish(backend, session, "original", "수요일로 결정했습니다.")
        before = snapshot(session)
        replace = os.replace
        injected = []

        def fail_once(source, dest, *args, **kwargs):
            path = Path(dest)
            match = path == session.session_dir / target
            if target == "job" and path.name == "broken.json":
                match = json.loads(Path(source).read_bytes())["stage"] == "transcript_completed"
            if match and not injected:
                injected.append(path)
                raise OSError("write failed")
            return replace(source, dest, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", fail_once)
            with pytest.raises(OSError):
                publish(backend, session, "broken", "화요일로 결정했습니다.")
        assert injected
        assert snapshot(session) == before
    with opened(root) as backend:
        session = backend.session_manager.get_session(sid)
        assert snapshot(session) == before
        publish(backend, session, "retry", "화요일로 결정했습니다.")
        assert session.bundle_path.read_text(encoding="utf-8") == "화요일로 결정했습니다."


@pytest.mark.parametrize("interruption", ["partial", "committed"])
def test_restart_recovers_publication_boundary(root, monkeypatch, interruption):
    with opened(root) as backend:
        session = recorded(backend)
        sid = session.session_id
        publish(backend, session, "original", "수요일로 결정했습니다.")
        before = snapshot(session)
        replace = os.replace

        def interrupted(source, dest, *args, **kwargs):
            path = Path(dest)
            if interruption == "partial" and path == session.session_dir / "transcription_bundle.json":
                raise SystemExit
            replace(source, dest, *args, **kwargs)
            if (interruption == "committed" and path.name == "interrupted.json"
                    and json.loads(path.read_bytes())["stage"] == "transcript_completed"):
                raise SystemExit

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", interrupted)
            with pytest.raises(SystemExit):
                publish(backend, session, "interrupted", "화요일로 결정했습니다.")
        assert publication_pending(session.session_dir)
    with opened(root) as backend:
        session = backend.session_manager.get_session(sid)
        assert not publication_pending(session.session_dir)
        if interruption == "committed":
            assert session.bundle_path.read_text(encoding="utf-8") == "화요일로 결정했습니다."
        else:
            assert snapshot(session) == before
