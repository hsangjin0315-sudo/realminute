import os
import stat
import sys
from types import SimpleNamespace

from realminute import job


def test_session_lock_with_minimal_embedded_winapi(tmp_path, monkeypatch):
    lock = job.SessionLock(tmp_path / "lock")
    operations = []

    def create(path, access, share, security, disposition, attributes, template):
        operations.append((share, disposition, attributes))
        return os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)

    api = SimpleNamespace(CreateFile=create, GENERIC_WRITE=0x40000000, NULL=0, CloseHandle=os.close)
    monkeypatch.setitem(sys.modules, "_winapi", api)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=lambda handle, flags: handle))
    monkeypatch.setattr(job, "fcntl", None)
    monkeypatch.setattr(job, "os", SimpleNamespace(name="nt", O_WRONLY=os.O_WRONLY, fdopen=os.fdopen))
    with lock:
        assert not lock.acquire()
    assert operations == [(0, 4, stat.FILE_ATTRIBUTE_NORMAL)]


def test_unreadable_job_cannot_be_replaced_by_duplicate(tmp_path, monkeypatch):
    import pytest
    from pathlib import Path

    monkeypatch.setattr(job, "fcntl", None)
    store = job.JobStore(tmp_path)
    store.create("active", "demo", "minutes", {})
    runner = job.SingleJobRunner(store)
    original = Path.read_text

    def sharing_violation(path, *args, **kwargs):
        if path.name == "active.json":
            raise PermissionError("sharing violation")
        return original(path, *args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", sharing_violation)
            with pytest.raises(PermissionError):
                runner.submit("demo", "minutes", {}, lambda _: lambda: None)
        record, created = runner.submit("demo", "minutes", {}, lambda _: lambda: None)
        assert not created and record["job_id"] == "active"
        assert len(list(tmp_path.glob("*.json"))) == 1
    finally:
        runner.close(timeout=5)


def test_submission_waits_for_inflight_record_replacement(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    monkeypatch.setattr(job, "fcntl", None)
    store = job.JobStore(tmp_path)
    store.create("active", "demo", "minutes", {})
    runner = job.SingleJobRunner(job.JobStore(tmp_path))
    writing, resume, submitting = Event(), Event(), Event()
    original = job.atomic_write_json

    def interrupted(path, data):
        if path.name == "active.json":
            path.rename(path.with_suffix(".moving"))
            writing.set()
            assert resume.wait(5)
        original(path, data)

    def submit():
        submitting.set()
        return runner.submit("demo", "minutes", {}, lambda _: lambda: None)

    monkeypatch.setattr(job, "atomic_write_json", interrupted)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            update = pool.submit(store.update, "active", stage="running")
            try:
                assert writing.wait(5)
                outcome = pool.submit(submit)
                assert submitting.wait(5)
                assert not wait([outcome], timeout=.15).done
            finally:
                resume.set()
            assert update.result()["stage"] == "running"
            record, created = outcome.result()
            assert not created and record["job_id"] == "active"
            assert len(list(tmp_path.glob("*.json"))) == 1
    finally:
        runner.close(timeout=5)


def test_session_lock_without_fcntl_does_not_follow_a_planted_link(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "fcntl", None)
    session = tmp_path / "session"
    session.mkdir()
    victim = tmp_path / "outside"
    lock_path = session / "job.lock"
    lock_path.symlink_to(victim)
    with job.SessionLock(lock_path):
        assert not lock_path.is_symlink()
    assert not victim.exists()
