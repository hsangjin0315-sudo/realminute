import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import tempfile


@contextmanager
def rejected():
    try:
        yield
    except OSError:
        return
    raise AssertionError("Unsafe artifact was accepted")


def check(app):
    sys.path.insert(0, str(app / "server/src"))
    from realminute.job import SessionLock
    from realminute.live import Room
    from realminute.minutes_artifacts import MinutesArtifacts

    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        session = root / "session"
        collab = session / "collab"
        collab.mkdir(parents=True)
        with SessionLock(session / "edit.lock"):
            assert not SessionLock(session / "edit.lock").acquire()
        archive = collab / "edit-1.jsonl"
        archive.write_bytes(b'{"base":1}\n{"u":"YQ=="}\n')
        with MinutesArtifacts(session) as files:
            assert files.names(("collab",)) == [archive.name]
            assert files.read(("collab",), archive.name) == archive.read_bytes()
            files.write(("collab",), "sample.md", b"old", create_only=True)
            files.commit()
        assert Room("demo", session).recoveries()
        with MinutesArtifacts(session) as files:
            files.write(("collab",), "sample.md", b"new")
        assert (collab / "sample.md").read_bytes() == b"old"
        outside = root / "outside"
        outside.mkdir()
        protected = outside / "sample.md"
        protected.write_bytes(b"protected")
        os.link(protected, collab / "alias.md")
        link = session / "linked"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                           check=True, timeout=10)
        else:
            link.symlink_to(outside, target_is_directory=True)
        try:
            targets = [(("..", "outside"), "sample.md"), (("linked",), "sample.md"),
                       (("collab",), "alias.md"), (("collab",), "../outside")]
            if os.name == "nt":
                targets += [(("collab",), "sample.md:stream"), (("collab",), "NUL")]
            for parts, name in targets:
                with rejected(), MinutesArtifacts(session) as files:
                    files.read(parts, name, optional=True)
                with rejected(), MinutesArtifacts(session) as files:
                    files.write(parts, name, b"changed")
                    files.commit()
            assert protected.read_bytes() == b"protected"
        finally:
            if os.name == "nt":
                link.rmdir()
            else:
                link.unlink()
        print("PASS edit lock, room recovery, read, rollback, traversal and link rejection")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, required=True)
    check(parser.parse_args().app.resolve())
