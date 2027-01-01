import argparse
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def configure(app, no_fcntl):
    sys.path.insert(0, str(app / "server/src"))
    if no_fcntl:
        sys.modules["fcntl"] = None


def recover(app, root, no_fcntl):
    configure(app, no_fcntl)
    from realminute.job import JobStore
    from realminute.recording import transcript_publish as publication

    write = publication.atomic_write_bytes

    def pause(path, data, **kwargs):
        write(path, data, **kwargs)
        (root / "paused").touch()
        time.sleep(45)

    publication.atomic_write_bytes = pause
    publication.recover_publications(root, JobStore(root / "_jobs"))


@contextmanager
def interrupted(app, root, no_fcntl):
    paused = root / "paused"
    paused.unlink(missing_ok=True)
    program = ("import runpy, sys; from pathlib import Path; "
               "runpy.run_path(sys.argv[1])['recover'](Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]=='1')")
    child = subprocess.Popen([sys.executable, "-I", "-B", "-c", program, str(Path(__file__).resolve()),
                              str(app), str(root), str(int(no_fcntl))])
    try:
        deadline = time.monotonic() + 20
        while not paused.exists():
            if child.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("Recovery did not acquire the session lock")
            time.sleep(.02)
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)


def check(app, root, no_fcntl=False, reproduce=False):
    configure(app, no_fcntl)
    from realminute import job
    from realminute.recording import RecordingServer
    from realminute.fileio import atomic_write_bytes, atomic_write_text
    from realminute.recording import transcript_publish as publication

    job.local_index_root = root
    server = lambda: RecordingServer("127.0.0.1", 0, root, authoring_runner=object(), bind=False)
    backend = server()
    try:
        session = backend.session_manager.create_session(title="축제", status="completed")
        directory = session.session_dir
        sid = session.session_id
        atomic_write_bytes(session.audio_path, b"synthetic")
        original = "수요일로 결정했습니다."
        atomic_write_text(session.bundle_path, original)
        segments = directory / "transcription_bundle.json"
        saved_segments = '{"whisper_language":"ko","segments":[{"text":"original"}]}'
        atomic_write_text(segments, saved_segments)
        session.transcribe_status = "completed"
        session._save_metadata()
        backend.job_store.create("interrupted", sid, "minutes", {"operation": "transcript_only"})
        backend.job_store.update("interrupted", stage="failed")
        publication.begin_publication(directory, "interrupted")
        atomic_write_text(session.bundle_path, "미완성")
        atomic_write_text(segments, "{}")
        lock_path = directory / "job.lock"
        residue = directory / "job.lock.excl"
        with interrupted(app, root, no_fcntl) as owner:
            competitor = job.SessionLock(lock_path)
            assert not competitor.acquire()
            if not reproduce:
                competitor.release()
                assert not job.SessionLock(lock_path).acquire()
                assert job._pid_alive(owner.pid)
            publication.recover_publications(root, backend.job_store)
            assert publication.publication_pending(directory)
        if reproduce:
            assert residue.exists()
            publication.recover_publications(root, backend.job_store)
            assert publication.publication_pending(directory)
            print("REPRO stale job.lock.excl blocks recovery")
            return
        assert not job._pid_alive(owner.pid)
        residue.touch(exist_ok=False)
        if sys.platform == "win32":
            with lock_path.open("a"):
                assert not job.SessionLock(lock_path).acquire()
        with interrupted(app, root, no_fcntl):
            assert not job.SessionLock(lock_path).acquire()
        assert publication.publication_pending(directory)
    finally:
        backend.shutdown()
        backend.job_runner.close(timeout=None)

    backend = server()
    try:
        session = backend.session_manager.get_session(sid)
        assert not publication.publication_pending(directory)
        assert session.bundle_path.read_text(encoding="utf-8") == original
        assert segments.read_text(encoding="utf-8") == saved_segments
        assert session.transcribe_status == "completed"
        assert residue.read_bytes() == b""
        print("PASS live exclusion, repeated interruption, preserved residue and restart")
    finally:
        backend.shutdown()
        backend.job_runner.close(timeout=None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--no-fcntl", action="store_true")
    parser.add_argument("--reproduce-r4", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as work:
        check(args.app.resolve(), Path(work).resolve(), args.no_fcntl, args.reproduce_r4)
