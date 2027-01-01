import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event

import pytest

from realminute import data_backup, vault
from test_data_backup import KEY, raw, restic  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
real_restic = pytest.mark.parametrize("restic", ["real"], indirect=True)


def command(data, restic, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/local_server.py"), "backup",
         "--data", str(data), "--restic", restic, *map(str, args)],
        input=KEY + "\n", text=True, capture_output=True,
    )


def repository(tmp_path, restic):
    dest = tmp_path / "repo"
    raw(restic, dest, "init")
    return dest, json.loads(raw(restic, dest, "cat", "config"))["id"]


def test_run_without_registration_or_safe_source_does_not_start_restic(tmp_path):
    from realminute.fileio import local_data_lock

    data = tmp_path / "source"
    data.mkdir()
    missing = command(data, sys.executable, "run")
    assert missing.returncode == 1
    assert "먼저 등록" in missing.stderr
    assert data_backup.status(data) == {}
    with local_data_lock(data):
        busy = command(data, sys.executable, "run")
        assert busy.returncode == 2
        assert json.loads(busy.stdout)["outcome"] == "deferred"


@real_restic
def test_daily_command_requires_registration_and_preserves_verified_history(tmp_path, restic):
    data = tmp_path / "source"
    data.mkdir()
    (data / "minutes.md").write_text("첫 합성 회의록", encoding="utf-8")
    (data / "audio.webm").write_bytes(b"synthetic audio")
    assert command(data, restic, "run").returncode == 1
    assert data_backup.status(data) == {}
    dest, repo_id = repository(tmp_path, restic)
    unconnected = tmp_path / "unconnected"
    assert command(data, restic, "register", unconnected, repo_id, "03:00").returncode == 1
    assert not unconnected.exists()
    wrong = hashlib.sha256(b"different repository").hexdigest()
    assert command(data, restic, "register", dest, wrong, "03:00").returncode == 1
    valid = command(data, restic, "register", dest, repo_id, "03:00")
    assert valid.returncode == 0, valid.stderr

    scheduled = command(data, restic, "run")
    assert scheduled.returncode == 0, scheduled.stderr
    first = json.loads(scheduled.stdout)["snapshot"]
    manual = command(data, restic, "run")
    assert json.loads(manual.stdout)["outcome"] == "already-completed"
    assert len(json.loads(raw(restic, dest, "snapshots", "--json"))) == 1

    (data / "audio.webm").unlink()
    (data / "minutes.md").write_text("바꾼 합성 회의록", encoding="utf-8")
    missed = datetime.fromisoformat(data_backup.status(data)["last_round"]).replace(hour=12)
    missed += timedelta(days=3)
    second = data_backup.run_due(data, key=KEY, restic=restic, now=missed)["snapshot"]
    assert second != first
    assert len(json.loads(raw(restic, dest, "snapshots", "--json"))) == 2
    for snapshot, title, audio in ((first, "첫 합성 회의록", b"synthetic audio"),
                                   (second, "바꾼 합성 회의록", None)):
        target = tmp_path / f"restore-{snapshot}"
        target.mkdir()
        restored = command(data, restic, "verify", target, snapshot)
        assert restored.returncode == 0, restored.stderr
        expected_files = ({"minutes.md", "audio.webm"} if audio is not None else {"minutes.md"}) | {vault.POINTER}
        assert {path.name for path in target.iterdir()} == expected_files
        assert (target / "minutes.md").read_text(encoding="utf-8") == title
        if audio is not None:
            assert (target / "audio.webm").read_bytes() == audio
    assert command(data, restic, "verify", target, second).returncode == 1

    shutil.move(dest, tmp_path / "previous-repo")
    raw(restic, dest, "init")
    assert command(data, restic, "run").returncode == 1
    assert data_backup.status(data)["last_snapshot"] == second
    assert json.loads(raw(restic, dest, "snapshots", "--json")) == []


@real_restic
def test_busy_source_defers_then_same_round_can_run(tmp_path, restic):
    from realminute.fileio import local_data_lock

    data = tmp_path / "source"
    data.mkdir()
    (data / "minutes.md").write_text("합성 회의록", encoding="utf-8")
    dest, repo_id = repository(tmp_path, restic)
    assert command(data, restic, "register", dest, repo_id, "03:00").returncode == 0
    with local_data_lock(data):
        busy = command(data, restic, "run")
        assert busy.returncode == 2
        assert json.loads(busy.stdout)["outcome"] == "deferred"
        assert not data_backup.status(data).get("last_snapshot")
        assert json.loads(raw(restic, dest, "snapshots", "--json")) == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: command(data, restic, "run"), range(2)))
    assert sorted(result.returncode for result in results) in ([0, 2], [0, 0])
    assert sum(json.loads(result.stdout)["outcome"] == "completed" for result in results) == 1
    assert len(json.loads(raw(restic, dest, "snapshots", "--json"))) == 1


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a file this user cannot read")
@real_restic
def test_partial_snapshot_is_refused_and_does_not_consume_round(tmp_path, restic):
    data = tmp_path / "source"
    data.mkdir()
    (data / "minutes.md").write_text("합성 회의록", encoding="utf-8")
    dest, repo_id = repository(tmp_path, restic)
    assert command(data, restic, "register", dest, repo_id, "03:00").returncode == 0
    unreadable = data / "audio.webm"
    unreadable.write_bytes(b"synthetic audio")
    unreadable.chmod(0)
    try:
        failure = command(data, restic, "run")
        assert failure.returncode == 1
        assert "읽지 못한 파일" in failure.stderr
    finally:
        unreadable.chmod(0o600)
    failed = data_backup.status(data)
    assert failed["last_error"]
    assert "last_snapshot" not in failed
    partial, = json.loads(raw(restic, dest, "snapshots", "--json"))
    assert command(data, restic, "verify", tmp_path / "restore", partial["id"]).returncode == 1
    assert json.loads(command(data, restic, "run").stdout)["outcome"] == "completed"
    assert data_backup.status(data)["last_error"] is None


@real_restic
def test_published_round_recovers_after_local_save_failure(tmp_path, restic, monkeypatch):
    data = tmp_path / "source"
    data.mkdir()
    (data / "minutes.md").write_text("합성 회의록", encoding="utf-8")
    dest, repo_id = repository(tmp_path, restic)
    assert command(data, restic, "register", dest, repo_id, "03:00").returncode == 0

    def cannot_save(*args):
        raise OSError("test write failure")

    with monkeypatch.context() as patch:
        patch.setattr(data_backup, "_save", cannot_save)
        with pytest.raises(OSError, match="test write failure"):
            data_backup.run_due(data, key=KEY, restic=restic)
    assert "last_snapshot" not in data_backup.status(data)
    result = command(data, restic, "run")
    assert json.loads(result.stdout)["outcome"] == "already-completed"
    assert len(json.loads(raw(restic, dest, "snapshots", "--json"))) == 1


@real_restic
def test_desktop_command_uses_bundled_executable_and_requires_notices(tmp_path, restic, monkeypatch, capsys):
    from io import StringIO

    from scripts import local_server

    app = tmp_path / "resources" / "app"
    bundled = app / "bin/restic.exe"
    bundled.parent.mkdir(parents=True)
    shutil.copy2(restic, bundled)
    monkeypatch.setattr(local_server, "ROOT", app)
    monkeypatch.setattr(local_server.signal, "signal", lambda *args: None)
    monkeypatch.setattr(local_server.os, "umask", lambda *args: None)
    data = tmp_path / "source"
    data.mkdir()
    dest, repo_id = repository(tmp_path, restic)
    args = ["--data", str(data), "--desktop", "register", str(dest), repo_id, "03:00"]
    assert local_server.backup_main(args) == 1
    assert "라이선스 고지" in capsys.readouterr().err
    shutil.copyfile(ROOT / "docs/restic-notices.md", app / "RESTIC-THIRD-PARTY-NOTICES.txt")
    monkeypatch.setattr(sys, "stdin", StringIO(KEY + "\n"))
    assert local_server.backup_main(args) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "registered"


@pytest.mark.skipif(os.name == "nt", reason="Windows prevents renaming the open repository")
@real_restic
def test_repository_replaced_at_backup_start_never_receives_data(tmp_path, restic, monkeypatch):
    data = tmp_path / "source"
    data.mkdir()
    (data / "minutes.md").write_text("합성 회의록", encoding="utf-8")
    dest, repo_id = repository(tmp_path, restic)
    other = tmp_path / "other"
    raw(restic, other, "init")
    data_backup.register_daily(data, dest, repo_id, "03:00", key=KEY, restic=restic)
    run = subprocess.run

    def swap_at_backup(command, *args, **kwargs):
        if "backup" in command:
            dest.rename(tmp_path / "original")
            other.rename(dest)
        return run(command, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", swap_at_backup)
        with pytest.raises(data_backup.BackupError):
            data_backup.run_due(data, key=KEY, restic=restic)
    assert json.loads(raw(restic, dest, "snapshots", "--json")) == []
    assert not any(path.is_file() for path in (dest / "data").rglob("*"))
    assert "last_snapshot" not in data_backup.status(data)


@real_restic
@pytest.mark.parametrize("fails", [False, True])
def test_prior_completion_recovers_before_new_round_returns(tmp_path, restic, monkeypatch, fails):
    data = tmp_path / "source"
    data.mkdir()
    source = data / "minutes.md"
    source.write_text("합성 회의록", encoding="utf-8")
    dest, repo_id = repository(tmp_path, restic)
    data_backup.register_daily(data, dest, repo_id, "03:00", key=KEY, restic=restic)
    day = datetime(2026, 1, 3, 12)

    def cannot_save(*args):
        raise OSError("test write failure")

    with monkeypatch.context() as patch:
        patch.setattr(data_backup, "_save", cannot_save)
        with pytest.raises(OSError, match="test write failure"):
            data_backup.run_due(data, key=KEY, restic=restic, now=day)
    previous, = json.loads(raw(restic, dest, "snapshots", "--json"))
    assert "last_snapshot" not in data_backup.status(data)
    next_day = day + timedelta(days=1)
    if fails:
        def fail_backup(*args):
            raise data_backup.BackupError("synthetic failure")

        monkeypatch.setattr(data_backup, "_backup", fail_backup)
        with pytest.raises(data_backup.BackupError, match="synthetic failure"):
            data_backup.run_due(data, key=KEY, restic=restic, now=next_day)
    else:
        source.unlink()
        assert data_backup.run_due(data, key=KEY, restic=restic, now=next_day)["outcome"] == "empty"
    recovered = data_backup.status(data)
    assert recovered["last_snapshot"] == previous["id"]
    assert recovered["last_round"] == day.date().isoformat()
    assert recovered["last_success"] == previous["summary"]["backup_end"]
    assert bool(recovered["last_error"]) == fails


@real_restic
def test_only_one_source_can_restore_to_the_same_target(tmp_path, restic, monkeypatch):
    dest, repo_id = repository(tmp_path, restic)
    first, other = (tmp_path / name for name in ("first", "other"))
    snapshots = []
    for data in (first, other):
        data.mkdir()
        (data / "minutes.md").write_text(data.name, encoding="utf-8")
        data_backup.register_daily(data, dest, repo_id, "03:00", key=KEY, restic=restic)
        snapshots.append(data_backup.run_due(data, key=KEY, restic=restic)["snapshot"])
    target = tmp_path / "restore"
    target.mkdir()
    started, onward = Event(), Event()
    call = data_backup._Repo.call

    def pause_first(repo, *args, **kwargs):
        if args[0] == "restore" and args[1].split(":")[0] == snapshots[0]:
            started.set()
            assert onward.wait(30)
        return call(repo, *args, **kwargs)

    monkeypatch.setattr(data_backup._Repo, "call", pause_first)
    with ThreadPoolExecutor(max_workers=1) as pool:
        restoring = pool.submit(data_backup.verify_daily, first, target, snapshots[0], key=KEY, restic=restic)
        try:
            assert started.wait(30)
            with pytest.raises(data_backup.BackupError):
                data_backup.verify_daily(other, target, snapshots[1], key=KEY, restic=restic)
        finally:
            onward.set()
        restoring.result(timeout=30)
    assert {path.name for path in target.iterdir()} == {"minutes.md", vault.POINTER}
    assert (target / "minutes.md").read_text(encoding="utf-8") == "first"


def test_child_keeps_source_lock_after_parent_is_killed(tmp_path):
    from realminute.fileio import LocalDataBusy, local_data_lock

    parent_code = """
from pathlib import Path
import subprocess, sys
from realminute.fileio import inherited_handles, local_data_lock
with local_data_lock(Path(sys.argv[1])) as guard, inherited_handles((guard,)) as options:
    code = "import sys; print('reading', flush=True); sys.stdin.read(1)"
    subprocess.run([sys.executable, "-c", code], stdin=sys.stdin, stdout=sys.stdout,
                   stderr=sys.stderr, check=True, **options)
"""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "server/src")}
    with subprocess.Popen([sys.executable, "-c", parent_code, str(tmp_path)], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as parent:
        try:
            assert parent.stdout.readline().strip() == "reading"
            parent.kill()
            parent.wait(timeout=10)
            with pytest.raises(LocalDataBusy), local_data_lock(tmp_path):
                pytest.fail("acquired the source lock while the child was still reading")
        finally:
            parent.stdin.close()
            assert parent.stdout.read() == ""


@real_restic
def test_verify_accepts_prior_relative_root_snapshot(tmp_path, restic):
    data = tmp_path / "source"
    data.mkdir()
    (data / "minutes.md").write_text("합성 회의록", encoding="utf-8")
    dest, repo_id = repository(tmp_path, restic)
    data_backup.register_daily(data, dest, repo_id, "03:00", key=KEY, restic=restic)
    scope = data_backup.status(data)["daily_scope"]
    repo = data_backup._Repo(restic, dest, KEY)
    repo.call("backup", ".", "--exclude", "backup.json", "--exclude", "lock",
              "--tag", f"realminute-{scope}-2026-01-03", cwd=data)
    older, = json.loads(raw(restic, dest, "snapshots", "--json"))
    target = tmp_path / "restored"
    data_backup.verify_daily(data, target, older["id"], key=KEY, restic=restic)
    assert {path.name for path in target.iterdir()} == {"minutes.md", vault.POINTER}
    assert (target / "minutes.md").read_text(encoding="utf-8") == "합성 회의록"


LOCKING_FAKE = r'''
import hashlib, json, os, sys, time
from datetime import datetime, timezone
from pathlib import Path

args = sys.argv[1:]
repo = Path(args[args.index("-r") + 1].removeprefix("local:"))
args = args[args.index("--no-cache") + 1:]
command = args.pop(0)
locks, snaps = repo / "locks", repo / "snapshots"

def published():
    return [path for path in locks.iterdir() if "-tmp-" not in path.name]

def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True

def save(snapshot):
    body = {k: v for k, v in snapshot.items() if k != "id"}
    body["id"] = hashlib.sha256(json.dumps(body).encode()).hexdigest()
    (snaps / body["id"]).write_text(json.dumps(body))
    return body["id"]

if command == "init":
    locks.mkdir(parents=True)
    snaps.mkdir()
    (repo / "config").write_text(json.dumps({"id": hashlib.sha256(os.urandom(8)).hexdigest()}))
    sys.exit()
if command == "cat":
    print((repo / "config").read_text())
    sys.exit()
if command == "unlock":
    for path in published():
        if "--remove-all" in args or not alive(json.loads(path.read_text())["pid"]):
            path.unlink()
    sys.exit()
exclusive = command == "tag"
if any(exclusive or json.loads(path.read_text())["exclusive"] for path in published()):
    sys.exit(11)
held = locks / hashlib.sha256(str(os.getpid()).encode()).hexdigest()
temp = locks / f"{held.name}-tmp-0"
temp.write_text(json.dumps({"pid": os.getpid(), "exclusive": exclusive}))
time.sleep(0.2)
temp.rename(held)
try:
    if command == "snapshots":
        print(json.dumps([json.loads(path.read_text()) for path in snaps.iterdir()]))
    elif command == "backup":
        if args[0] == "--stdin":
            files = {"stdin": sys.stdin.read()}
        else:
            files = {path.name: path.read_text() for path in Path(args[0]).iterdir()
                     if str(path) not in args}
        now = datetime.now(timezone.utc).isoformat()
        sid = save({"time": now, "paths": [args[0]], "files": files, "tags": []})
        print(json.dumps({"message_type": "summary", "snapshot_id": sid}))
    elif command == "tag":
        old = snaps / args[2]
        save({**json.loads(old.read_text()), "tags": args[1].split(",")})
        old.unlink()
    elif command == "restore":
        target = Path(args[args.index("--target") + 1])
        for name, text in json.loads((snaps / args[0].split(":")[0]).read_text())["files"].items():
            (target / name).write_text(text)
finally:
    held.unlink()
'''


@pytest.fixture(params=["fake", "real"])
def locking_restic(request, tmp_path):
    if request.param == "real":
        path = os.environ.get("REALMINUTE_TEST_RESTIC")
        if not path:
            pytest.skip("REALMINUTE_TEST_RESTIC is not set")
        return path
    if os.name == "nt":
        pytest.skip("the fake restic is a shebang script")
    script = tmp_path / "restic"
    script.write_text(f"#!{sys.executable}\n{LOCKING_FAKE}", encoding="utf-8")
    script.chmod(0o700)
    return str(script)


def completed_source(tmp_path, restic):
    data = tmp_path / "source"
    data.mkdir()
    (data / "minutes.md").write_text("합성 회의록", encoding="utf-8")
    dest, repo_id = repository(tmp_path, restic)
    data_backup.register_daily(data, dest, repo_id, "03:00", key=KEY, restic=restic)
    day = datetime.now().replace(hour=12) - timedelta(days=2)
    return data, dest, data_backup.run_due(data, key=KEY, restic=restic, now=day)["snapshot"]


@contextmanager
def restic_holding_a_lock(restic, dest):
    with subprocess.Popen([restic, "-r", str(dest), "--no-cache", "backup", "--stdin"],
                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          env={**os.environ, "RESTIC_PASSWORD": KEY}) as process:
        try:
            deadline = time.monotonic() + 30
            while not published_lock_names(dest):
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            yield process
        finally:
            process.kill()


def lock_names(dest):
    return {path.name for path in (dest / "locks").iterdir()}


def published_lock_names(dest):
    return {name for name in lock_names(dest) if re.fullmatch(r"[0-9a-f]{64}", name)}


def test_run_completes_after_a_killed_restic_left_its_lock(tmp_path, locking_restic):
    from realminute.fileio import local_data_lock

    data, dest, previous = completed_source(tmp_path, locking_restic)
    with restic_holding_a_lock(locking_restic, dest) as process:
        process.kill()
        process.wait(timeout=10)
    left = lock_names(dest)
    assert left

    with local_data_lock(data):
        assert command(data, locking_restic, "run").returncode == 2
    assert lock_names(dest) == left
    state = data_backup.status(data)
    data_backup._save(data, {**state, "repository_id": "0" * 64})
    assert command(data, locking_restic, "run").returncode == 1
    assert lock_names(dest) == left
    data_backup._save(data, state)

    result = command(data, locking_restic, "run")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["outcome"] == "completed"
    assert not lock_names(dest)
    assert previous in {item["id"] for item in json.loads(raw(locking_restic, dest, "snapshots", "--json"))}


def test_run_leaves_a_live_lock_and_reports_failure(tmp_path, locking_restic):
    data, dest, previous = completed_source(tmp_path, locking_restic)
    with restic_holding_a_lock(locking_restic, dest) as process:
        held = lock_names(dest)
        result = command(data, locking_restic, "run")
        assert result.returncode == 1
        assert "다른 백업 작업" in result.stderr
        assert lock_names(dest) == held
        failed = data_backup.status(data)
        assert failed["last_snapshot"] == previous
        assert "다른 백업 작업" in failed["last_error"]
        process.stdin.write(b"synthetic")
        process.stdin.close()
        assert process.wait(timeout=30) == 0
    assert json.loads(command(data, locking_restic, "run").stdout)["outcome"] == "completed"
    assert data_backup.status(data)["last_error"] is None


@pytest.mark.parametrize("locking_restic", ["fake"], indirect=True)
@pytest.mark.parametrize("live", [False, True])
def test_exclusive_lock_blocks_run_and_verify_only_while_its_owner_lives(tmp_path, locking_restic, live):
    data, dest, previous = completed_source(tmp_path, locking_restic)
    target = tmp_path / "restored"
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as owner:
        if not live:
            owner.kill()
            owner.wait(timeout=10)
        for action in (("verify", target, previous), ("run",)):
            lock = dest / "locks" / "interrupted-tag"
            lock.write_text(json.dumps({"pid": owner.pid, "exclusive": True}))
            result = command(data, locking_restic, *action)
            assert (result.returncode, lock.exists()) == ((1, True) if live else (0, False)), result.stderr
        owner.kill()
    if live:
        assert not target.exists()
        assert data_backup.status(data)["last_snapshot"] == previous
    else:
        assert (target / "minutes.md").read_text(encoding="utf-8") == "합성 회의록"
