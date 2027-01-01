"""Daily backup engine against a fake restic and, when REALMINUTE_TEST_RESTIC is set, the real one."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from realminute import access, approval, data_backup, fileio
from realminute.data_backup import BackupError
from realminute.job import JobStore
from realminute.personal_devices import PersonalDevices
from realminute.recording import RecordingServer, SessionLock
from realminute.recording.backups import open_manager
from realminute.recording.manager import SessionManager

KEY = "synthetic-recovery-key"

FAKE = r'''
import hashlib, json, os, shutil, sys
from pathlib import Path

args = sys.argv[1:]
repo = key = None
while args and args[0].startswith("-"):
    flag = args.pop(0)
    if flag == "-r":
        repo = Path(args.pop(0))
    elif flag == "--insecure-no-password":
        key = ""
command = args.pop(0)
key = os.environ.get("RESTIC_PASSWORD") if key is None else key
config, snaps = repo / "config", repo / "snapshots"

def option(name):
    found = []
    while name in args:
        at = args.index(name)
        found.append(args.pop(at + 1))
        args.pop(at)
    return found

def files(root):
    return {p.relative_to(root).as_posix(): p for p in sorted(root.rglob("*"))}

if command == "init":
    repo.mkdir(parents=True, exist_ok=True)
    snaps.mkdir()
    config.write_text(json.dumps(key))
    sys.exit(0)
if not config.is_file():
    sys.exit(10)
if json.loads(config.read_text()) != key:
    sys.exit(12)
ids = sorted(p.name for p in snaps.iterdir())
if command == "backup":
    skipped = {os.path.normcase(p.replace("[[]", "[")) for p in option("--exclude")}
    last = files(snaps / ids[-1]) if ids else {}
    if all(os.path.normcase(str(p)) in skipped for p in Path.cwd().iterdir()):
        sys.exit(1)
    snap = snaps / f"{len(ids) + 1:08x}"
    snap.mkdir()
    new = changed = added = code = 0
    for name, path in files(Path.cwd()).items():
        if os.path.normcase(str(Path.cwd() / name)) in skipped:
            continue
        target = snap / name
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(path, target)
        except PermissionError:
            code = 3
            continue
        old = last.get(name)
        if old is None or old.read_bytes() != path.read_bytes():
            new, changed = new + (old is None), changed + (old is not None)
            added += path.stat().st_size
    print(json.dumps({"message_type": "summary", "files_new": new, "files_changed": changed, "data_added": added}))
    sys.exit(code)
if command == "snapshots":
    print(json.dumps([{"id": i} for i in ids]))
elif command == "ls":
    args.remove("--json"); args.remove("--recursive")
    for name, path in files(snaps / args[0]).items():
        if ("/" + name).startswith(args[1] + "/"):
            stat = path.stat()
            print(json.dumps({"message_type": "node", "type": "dir" if path.is_dir() else "file",
                              "path": "/" + name, "size": stat.st_size,
                              "mtime": hashlib.sha256(b"" if path.is_dir() else path.read_bytes()).hexdigest()}))
elif command == "dump":
    sys.stdout.buffer.write((snaps / args[0] / args[1].lstrip("/")).read_bytes())
elif command == "rewrite":
    for line in Path(option("--exclude-file")[0]).read_text(encoding="utf-8").splitlines():
        for i in ids:
            target = snaps / i / line.lstrip("/")
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
elif command == "restore":
    target = Path(option("--target")[0])
    shutil.copytree(snaps / (ids[-1] if args[0] == "latest" else args[0]), target, dirs_exist_ok=True)
'''


@pytest.fixture(params=["fake", "real"])
def restic(request, tmp_path):
    if request.param == "real":
        path = os.environ.get("REALMINUTE_TEST_RESTIC")
        if not path:
            pytest.skip("REALMINUTE_TEST_RESTIC is not set")
        return path
    if os.name == "nt":
        pytest.skip("the fake restic is a shebang script")
    script = tmp_path / "bin" / "restic"
    script.parent.mkdir()
    script.write_text(f"#!{sys.executable}\n{FAKE}", encoding="utf-8")
    script.chmod(0o700)
    return str(script)


@pytest.fixture
def calls(monkeypatch):
    seen: list[list[str]] = []
    real = subprocess.run

    def record(command, *args, **kwargs):
        seen.append([str(part) for part in command])
        return real(command, *args, **kwargs)

    monkeypatch.setattr(data_backup.subprocess, "run", record)
    return seen


def meeting(data: Path, title: str, *, device_key: str, audio: bytes = b"synthetic audio"):
    """One meeting with a job record, a backup recording and a device key, as the product writes them."""
    recordings = data / "recordings"
    manager = SessionManager(recordings)
    main = manager.create_session(title=title)
    (main.session_dir / "audio.webm").write_bytes(audio)
    main.device_recording_key = device_key
    manager.bind_device_key(main)
    spare = open_manager(recordings, manager).create_session(title=f"{title} spare")
    spare.backup_of, spare.status = main.session_id, "completed"
    spare._save_metadata()
    (spare.session_dir / "audio.webm").write_bytes(audio[::-1])
    JobStore(recordings / "_jobs").create(f"minutes_{main.session_id}_0000abcd", main.session_id, "minutes", {})
    return manager, main.session_id, spare.session_id


def setup(tmp_path, restic, key=KEY):
    data, dest = tmp_path / "data [1]", tmp_path / "backup"
    data.mkdir()
    (data / "lock").write_text("")
    (data / "account.json").write_text("{}")
    data_backup.configure(data, dest, key=key, restic=restic)
    return data, dest


def raw(restic, dest, *args) -> bytes:
    done = subprocess.run([restic, "-r", str(dest), "--no-cache", *args], check=True, capture_output=True,
                          env={**os.environ, "RESTIC_PASSWORD": KEY})
    return done.stdout


def everything(restic, dest, root="/recordings") -> list[tuple[str, bytes]]:
    """Every path and file body in every snapshot."""
    found = []
    for snap in json.loads(raw(restic, dest, "snapshots", "--json")):
        for line in raw(restic, dest, "ls", "--json", "--recursive", snap["id"], root).splitlines():
            node = json.loads(line)
            if node.get("message_type") != "node" and node.get("struct_type") != "node":
                continue
            body = raw(restic, dest, "dump", snap["id"], node["path"]) if node["type"] == "file" else b""
            found.append((node["path"], body))
    return found


def mentions(found, *ids) -> list[str]:
    return [path for path, body in found for i in ids if i in path or i.encode() in body]


def test_second_backup_adds_nothing(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    meeting(data, "주간 회의", device_key="a" * 64)
    first = data_backup.run(data, key=KEY, restic=restic)
    assert first.complete and first.files_new > 0
    success = data_backup.status(data)["last_success"]
    again = data_backup.run(data, key=KEY, restic=restic)
    assert (again.complete, again.files_new, again.files_changed, again.added_bytes) == (True, 0, 0, 0)
    assert data_backup.status(data)["last_success"] >= success


def test_lock_and_backup_state_stay_out_and_the_key_is_never_written_or_passed(tmp_path, restic, calls):
    data, dest = setup(tmp_path, restic)
    data_backup.run(data, key=KEY, restic=restic)
    target = tmp_path / "restored"
    data_backup.restore(dest, KEY, target, restic=restic)
    assert not (target / "lock").exists() and not (target / "backup.json").exists()
    assert KEY not in (data / "backup.json").read_text(encoding="utf-8")
    assert KEY not in json.dumps(calls)


def test_a_folder_with_nothing_to_back_up_is_not_a_failure(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    (data / "account.json").unlink()
    assert data_backup.run(data, key=KEY, restic=restic).complete
    assert data_backup.status(data)["last_success"]


def test_deleted_meeting_stays_in_the_older_snapshot_and_opens_at_another_path(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    manager, sid, _ = meeting(data, "분기 검토", device_key="a" * 64)
    data_backup.run(data, key=KEY, restic=restic)
    older = json.loads(raw(restic, dest, "snapshots", "--json"))[0]["id"]
    assert manager.delete_session(sid)["ok"]
    shutil.rmtree(data / "recordings" / "_trash")
    data_backup.run(data, key=KEY, restic=restic)

    latest, before = tmp_path / "latest", tmp_path / "다른 PC" / "meetings"
    data_backup.restore(dest, KEY, latest, restic=restic)
    data_backup.restore(dest, KEY, before, older, restic=restic)

    assert SessionManager(latest / "recordings").get_session(sid) is None
    reopened = SessionManager(before / "recordings").get_session(sid)
    assert reopened.title == "분기 검토"
    assert (reopened.session_dir / "audio.webm").read_bytes() == b"synthetic audio"


def test_restore_refuses_a_folder_with_anything_in_it(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    data_backup.run(data, key=KEY, restic=restic)
    (data / "keep.txt").write_text("live")
    for target in (data, dest, dest / "inside"):
        with pytest.raises(BackupError):
            data_backup.restore(dest, KEY, target, restic=restic)
    assert (data / "keep.txt").read_text() == "live"


@pytest.mark.parametrize("where", ["same", "inside", "outside", "linked"])
def test_destination_overlapping_the_data_folder_is_refused(tmp_path, restic, where):
    data = tmp_path / "home" / "data"
    data.mkdir(parents=True)
    if where == "linked":
        (tmp_path / "link").symlink_to(data, target_is_directory=True)
    dest = {"same": data, "inside": data / "backup", "outside": data.parent, "linked": tmp_path / "link" / "b"}[where]
    with pytest.raises(BackupError):
        data_backup.configure(data, dest, key=KEY, restic=restic)
    assert not (data / "backup.json").exists() and list(data.iterdir()) == []


def test_destination_must_be_empty_or_this_backup(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    data_backup.run(data, key=KEY, restic=restic)
    success = data_backup.status(data)["last_success"]
    data_backup.configure(data, dest, key=KEY, restic=restic)
    assert data_backup.status(data)["last_success"] == success
    with pytest.raises(BackupError):
        data_backup.configure(data, dest, key="another-key", restic=restic)
    foreign = tmp_path / "photos"
    foreign.mkdir()
    (foreign / "a.txt").write_text("someone else's")
    with pytest.raises(BackupError):
        data_backup.configure(data, foreign, key=KEY, restic=restic)
    assert [p.name for p in foreign.iterdir()] == ["a.txt"]
    assert data_backup.status(data)["dest"] == str(dest.resolve())


def test_encryption_is_turned_off_only_on_request(tmp_path, restic):
    data, dest = setup(tmp_path, restic, key=None)
    assert data_backup.run(data, key=None, restic=restic).complete
    data_backup.restore(dest, None, tmp_path / "plain", restic=restic)
    with pytest.raises(ValueError):
        data_backup.run(data, key="", restic=restic)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a file this user cannot read")
def test_partly_unread_source_does_not_count_as_success(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    (data / "a.txt").write_text("a")
    data_backup.run(data, key=KEY, restic=restic)
    success = data_backup.status(data)["last_success"]
    (data / "a.txt").chmod(0)
    try:
        result = data_backup.run(data, key=KEY, restic=restic)
    finally:
        (data / "a.txt").chmod(0o600)
    assert not result.complete
    assert data_backup.status(data)["last_success"] == success
    assert data_backup.status(data)["last_error"]


def test_missing_destination_is_an_error_and_nothing_is_recreated(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    data_backup.run(data, key=KEY, restic=restic)
    success = data_backup.status(data)["last_success"]
    shutil.move(str(dest), str(tmp_path / "unplugged"))
    with pytest.raises(BackupError):
        data_backup.run(data, key=KEY, restic=restic)
    assert not dest.exists()
    assert data_backup.status(data)["last_success"] == success
    assert data_backup.status(data)["last_error"]


def history(tmp_path, restic):
    """Snapshots holding one meeting live, then trashed, then gone, beside a meeting that stays."""
    data, dest = setup(tmp_path, restic)
    manager, sid, spare = meeting(data, "지울 회의", device_key="a" * 64, audio=os.urandom(3_000_000))
    _, kept, kept_spare = meeting(data, "남길 회의", device_key="b" * 64)
    recordings = data / "recordings"
    torn = recordings / "_jobs" / f"minutes_{re.sub(r'[^\w-]', '_', sid)}_ffff0000.json"
    torn.write_text("{torn")
    data_backup.run(data, key=KEY, restic=restic)
    torn.unlink()
    assert manager.delete_session(sid)["ok"]
    data_backup.run(data, key=KEY, restic=restic)
    shutil.rmtree(recordings / "_trash")
    shutil.rmtree(recordings / "_backups" / spare)
    (recordings / "_device_recording_keys" / ("a" * 64)).unlink()
    data_backup.run(data, key=KEY, restic=restic)
    return data, dest, (sid, spare, "a" * 64), (kept, kept_spare)


def test_only_purge_forgets_and_it_removes_the_meeting_from_every_snapshot(tmp_path, restic, calls):
    data, dest, gone, kept = history(tmp_path, restic)
    before = everything(restic, dest)
    paths = " ".join(path for path, _ in before)
    for part in ("/recordings/_trash/", "/recordings/_backups/", "/_jobs/", "/_device_recording_keys/"):
        assert part in paths
    assert not [c for c in calls if {"forget", "prune", "rewrite"} & set(c)]

    result = data_backup.purge(data, gone[0], key=KEY, restic=restic)

    after = everything(restic, dest)
    assert result.removed and mentions(after, gone[0], gone[1]) == []
    assert not [path for path, _ in after if path.endswith(gone[2])]
    assert sorted(mentions(after, *kept)) == sorted(mentions(before, *kept))


def test_purge_frees_the_audio_itself(tmp_path, restic):
    if restic.startswith(str(tmp_path)):
        pytest.skip("only the real restic stores blobs")
    data, dest = setup(tmp_path, restic)
    audio = os.urandom(100_000)
    manager, sid, spare = meeting(data, "지울 회의", device_key="a" * 64, audio=audio)
    meeting(data, "남길 회의", device_key="b" * 64, audio=os.urandom(8_000_000))
    data_backup.run(data, key=KEY, restic=restic)
    # A file this small is one blob named by the SHA-256 of its bytes.
    blobs = [hashlib.sha256(body).hexdigest() for body in (audio, audio[::-1])]
    for blob in blobs:
        raw(restic, dest, "cat", "blob", blob)
    assert manager.delete_session(sid)["ok"]
    shutil.rmtree(data / "recordings" / "_trash")
    shutil.rmtree(data / "recordings" / "_backups" / spare)
    (data / "recordings" / "_device_recording_keys" / ("a" * 64)).unlink()

    data_backup.purge(data, sid, key=KEY, restic=restic)

    for blob in blobs:
        with pytest.raises(subprocess.CalledProcessError):
            raw(restic, dest, "cat", "blob", blob)
    raw(restic, dest, "check")


def test_purge_finishes_after_being_interrupted(tmp_path, restic, monkeypatch):
    data, dest, gone, _ = history(tmp_path, restic)
    real = subprocess.run
    pruned = []

    def fail_first_prune(command, *args, **kwargs):
        if "prune" in command:
            pruned.append(command)
            if len(pruned) == 1:
                return subprocess.CompletedProcess(command, 1, b"", b"")
        return real(command, *args, **kwargs)

    monkeypatch.setattr(data_backup.subprocess, "run", fail_first_prune)
    with pytest.raises(BackupError):
        data_backup.purge(data, gone[0], key=KEY, restic=restic)
    data_backup.purge(data, gone[0], key=KEY, restic=restic)
    assert len(pruned) == 2
    assert mentions(everything(restic, dest), gone[0], gone[1]) == []


def test_the_purge_list_is_removed_and_a_leftover_one_is_never_backed_up(tmp_path, restic):
    data, dest, gone, _ = history(tmp_path, restic)
    before = sorted(p.name for p in data.iterdir())
    data_backup.purge(data, gone[0], key=KEY, restic=restic)
    assert sorted(p.name for p in data.iterdir()) == before
    (data / data_backup.PURGE_LIST).write_text(f"/recordings/{gone[0]}\n", encoding="utf-8")
    data_backup.run(data, key=KEY, restic=restic)
    target = tmp_path / "restored"
    data_backup.restore(dest, KEY, target, restic=restic)
    assert (target / "recordings").is_dir() and not (target / data_backup.PURGE_LIST).exists()


@pytest.mark.parametrize("link", ["only the meeting names it", "only the spare names the meeting"])
def test_purge_takes_a_spare_recording_linked_from_one_side(tmp_path, restic, link):
    data, dest = setup(tmp_path, restic)
    _, sid, spare = meeting(data, "한쪽만 적힌 예비", device_key="a" * 64)
    recordings = data / "recordings"
    record = recordings / sid / "metadata.json"
    saved = json.loads(record.read_text(encoding="utf-8"))
    named = [{"session_id": spare}] if link == "only the meeting names it" else []
    record.write_text(json.dumps({**saved, "backup_sources": named}), encoding="utf-8")
    if named:
        (recordings / "_backups" / spare / "metadata.json").unlink()
    data_backup.run(data, key=KEY, restic=restic)
    shutil.rmtree(recordings)
    data_backup.purge(data, sid, key=KEY, restic=restic)
    assert mentions(everything(restic, dest), sid, spare) == []


@pytest.mark.parametrize("left", ["meeting", "trash", "spare", "job", "device key"])
def test_purge_refuses_while_the_data_folder_still_holds_any_of_it(tmp_path, restic, calls, left):
    data, _ = setup(tmp_path, restic)
    manager, sid, spare = meeting(data, "아직 있는 회의", device_key="a" * 64)
    data_backup.run(data, key=KEY, restic=restic)
    recordings = data / "recordings"
    found = {"meeting": recordings / sid, "spare": recordings / "_backups" / spare,
             "job": next((recordings / "_jobs").glob("*.json")),
             "device key": recordings / "_device_recording_keys" / ("a" * 64)}
    if left == "trash":
        assert manager.delete_session(sid)["ok"]
        found["trash"] = next((recordings / "_trash").iterdir())
    held = found[left]
    aside = tmp_path / "aside"
    shutil.move(str(held), str(aside))
    for other in [recordings / sid, recordings / "_trash", recordings / "_jobs",
                  recordings / "_backups" / spare, recordings / "_device_recording_keys"]:
        shutil.rmtree(other, ignore_errors=True)
    held.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(aside), str(held))
    with pytest.raises(BackupError):
        data_backup.purge(data, sid, key=KEY, restic=restic)
    assert not [c for c in calls if {"prune", "rewrite"} & set(c)]


@pytest.mark.parametrize("bad", ["", ".", "..", "_jobs", "_trash", "_backups", "a/b", "a\\b", "*", "a\nb"])
def test_purge_refuses_anything_that_is_not_a_meeting_id(tmp_path, restic, calls, bad):
    data, _ = setup(tmp_path, restic)
    calls.clear()
    with pytest.raises(ValueError):
        data_backup.purge(data, bad, key=KEY, restic=restic)
    assert calls == []


def test_purge_stops_at_a_name_the_exclude_file_would_read_as_a_pattern(tmp_path, restic, calls):
    data, _ = setup(tmp_path, restic)
    jobs = data / "recordings" / "_jobs"
    jobs.mkdir(parents=True)
    (jobs / "odd[1].json").write_text(json.dumps({"session_id": "gone"}))
    data_backup.run(data, key=KEY, restic=restic)
    (jobs / "odd[1].json").unlink()
    with pytest.raises(BackupError):
        data_backup.purge(data, "gone", key=KEY, restic=restic)
    assert not [c for c in calls if {"prune", "rewrite"} & set(c)]


def test_purge_does_not_succeed_when_meetings_are_not_under_recordings(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    manager = SessionManager(data)
    sid = manager.create_session(title="평평한 배치").session_id
    data_backup.run(data, key=KEY, restic=restic)
    shutil.rmtree(data / sid)
    with pytest.raises(BackupError):
        data_backup.purge(data, sid, key=KEY, restic=restic)


def traced(data: Path):
    recordings = data / "recordings"
    manager, sid, spare = meeting(data, "인수 후보 검토", device_key="a" * 64)
    _, kept, _ = meeting(data, "남길 회의", device_key="b" * 64)
    for one in (sid, spare, kept):
        access.set_grant(recordings, one, "user", "u1", "view")
        approval.decide(recordings, one, 1, "0" * 64, "u1", "approved", "")
        access.audit(recordings, "u1", "session", one, "allowed")
    ledger = {one: {"session_id": one, "audio_sha": None} for one in (sid, kept)}
    (recordings / "upload_keys.json").write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
    return manager, sid, spare, kept


def forms(*ids) -> list[str]:
    return [form for one in ids for form in (one, json.dumps(one)[1:-1])]


def audit_events(recordings: Path) -> list[dict]:
    return access.read_audit(recordings, f"{datetime.now(timezone.utc):%Y-%m}")[0]


def held(recordings: Path) -> list[tuple[str, bytes]]:
    return [(p.as_posix(), p.read_bytes() if p.is_file() else b"") for p in recordings.rglob("*")]


def test_permanent_delete_leaves_no_meeting_id_but_keeps_the_audit_lines(tmp_path):
    recordings = tmp_path / "recordings"
    _, sid, spare, kept = traced(tmp_path)
    lines = len(audit_events(recordings))
    backend = RecordingServer("127.0.0.1", 0, recordings, authoring_runner=object(), bind=False)
    try:
        assert backend.session_manager.delete_session(sid, retention_days=-1)["ok"]
        assert backend.backup_manager.delete_session(spare, retention_days=-1)["ok"]
        backend.sweep_expired_trash()
    finally:
        backend.shutdown()
        backend.server_close()
    without_cloud_erase = [item for item in held(recordings) if not item[0].endswith("/_cloud_erase.json")]
    assert mentions(without_cloud_erase, *forms(sid, spare)) == []
    assert len(audit_events(recordings)) == lines
    assert access.read_grants(recordings, kept) and audit_events(recordings)[2]["session_id"] == kept
    assert kept in json.loads((recordings / "upload_keys.json").read_text(encoding="utf-8"))


def test_purge_leaves_no_meeting_id_in_the_backup_or_the_data_folder(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    recordings = data / "recordings"
    manager, sid, spare, kept = traced(data)
    lines = len(audit_events(recordings))
    data_backup.run(data, key=KEY, restic=restic)
    assert manager.delete_session(sid)["ok"]
    shutil.rmtree(recordings / "_trash")
    shutil.rmtree(recordings / "_backups" / spare)
    (recordings / "_device_recording_keys" / ("a" * 64)).unlink()

    data_backup.purge(data, sid, key=KEY, restic=restic)

    assert mentions(everything(restic, dest), *forms(sid, spare)) == []
    assert mentions(held(recordings), *forms(sid, spare)) == []
    restored = tmp_path / "restored"
    data_backup.restore(dest, KEY, restored, restic=restic)
    assert len(audit_events(restored / "recordings")) == lines
    assert access.read_grants(restored / "recordings", kept)


def test_a_new_empty_repository_has_no_last_success(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    data_backup.run(data, key=KEY, restic=restic)
    shutil.move(str(dest), str(tmp_path / "unplugged"))
    data_backup.configure(data, dest, key=KEY, restic=restic)
    assert data_backup.status(data)["last_success"] is None


def test_a_linked_recordings_folder_is_not_reported_as_backed_up(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    meeting(data, "링크된 녹음", device_key="a" * 64)
    shutil.move(str(data / "recordings"), str(tmp_path / "elsewhere"))
    (data / "recordings").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(BackupError):
        data_backup.run(data, key=KEY, restic=restic)
    assert data_backup.status(data)["last_success"] is None
    assert data_backup.status(data)["last_error"]


def removed_meeting(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    recordings = data / "recordings"
    manager, sid, spare, _ = traced(data)
    data_backup.run(data, key=KEY, restic=restic)
    assert manager.delete_session(sid)["ok"]
    shutil.rmtree(recordings / "_trash")
    shutil.rmtree(recordings / "_backups" / spare)
    (recordings / "_device_recording_keys" / ("a" * 64)).unlink()
    return data, dest, sid


def test_purge_retried_after_its_backup_failed_saves_the_audit_log_again(tmp_path, restic, monkeypatch):
    data, dest, sid = removed_meeting(tmp_path, restic)
    real = subprocess.run
    failed = []

    def fail_first_backup(command, *args, **kwargs):
        if "backup" in command and not failed:
            failed.append(command)
            return subprocess.CompletedProcess(command, 1, b"", b"")
        return real(command, *args, **kwargs)

    monkeypatch.setattr(data_backup.subprocess, "run", fail_first_backup)
    with pytest.raises(BackupError):
        data_backup.purge(data, sid, key=KEY, restic=restic)
    data_backup.purge(data, sid, key=KEY, restic=restic)
    assert any("/_audit/" in path for path, _ in everything(restic, dest))


def test_purge_keeps_audit_lines_that_only_the_backup_has(tmp_path, restic):
    data, dest, sid = removed_meeting(tmp_path, restic)
    shutil.rmtree(data / "recordings" / "_audit")
    with pytest.raises(BackupError):
        data_backup.purge(data, sid, key=KEY, restic=restic)
    assert any("/_audit/" in path for path, _ in everything(restic, dest))


def test_purge_never_follows_an_id_out_of_the_meeting_records(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    _, sid, _ = meeting(data, "조작된 기록", device_key="a" * 64)
    recordings = data / "recordings"
    record = recordings / sid / "metadata.json"
    saved = json.loads(record.read_text(encoding="utf-8"))
    sources = [{"session_id": "../../account"}, {"session_id": "projects"}]
    record.write_text(json.dumps({**saved, "backup_sources": sources}), encoding="utf-8")
    (recordings / "_access").mkdir()
    (recordings / "_access" / "projects.json").write_text("{}")
    data_backup.run(data, key=KEY, restic=restic)
    for left in recordings.iterdir():
        if left.name != "_access":
            shutil.rmtree(left)
    data_backup.purge(data, sid, key=KEY, restic=restic)
    assert (data / "account.json").exists() and (recordings / "_access" / "projects.json").exists()
    with pytest.raises(ValueError):
        data_backup.purge(data, "projects", key=KEY, restic=restic)


@pytest.mark.parametrize("missing", ["_audit", "upload_keys.json"])
def test_purge_refuses_when_the_data_folder_has_less_history_than_the_backup(tmp_path, restic, calls, missing):
    data, dest, sid = removed_meeting(tmp_path, restic)
    recordings = data / "recordings"
    before = everything(restic, dest)
    if missing == "_audit":
        shutil.rmtree(recordings / "_audit")
        access.audit(recordings, "u1", "session", "20270101_000000_new", "allowed")
    else:
        (recordings / "upload_keys.json").write_text("{}")
    with pytest.raises(BackupError):
        data_backup.purge(data, sid, key=KEY, restic=restic)
    assert not [c for c in calls if {"prune", "rewrite"} & set(c)]
    assert everything(restic, dest) == before


def test_purge_succeeds_after_other_meetings_were_permanently_deleted(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    recordings = data / "recordings"
    _, sid, spare, kept = traced(data)
    data_backup.run(data, key=KEY, restic=restic)
    backend = RecordingServer("127.0.0.1", 0, recordings, authoring_runner=object(), bind=False)
    try:
        for one in (sid, kept):
            assert backend.session_manager.delete_session(one, retention_days=-1)["ok"]
        backend.sweep_expired_trash()
    finally:
        backend.shutdown()
        backend.server_close()
    shutil.rmtree(recordings / "_backups" / spare)
    data_backup.purge(data, sid, key=KEY, restic=restic)
    assert mentions(everything(restic, dest), *forms(sid, spare)) == [
        path for path, _ in everything(restic, dest) if path.endswith("/_cloud_erase.json")]


class Killed(BaseException):
    pass


def sweep(recordings: Path) -> list[str]:
    backend = RecordingServer.__new__(RecordingServer)
    backend.recordings_dir = recordings
    return backend.sweep_expired_trash(retention_days=-1)


def recovery(data: Path, name: str, meeting_id: str, track_id: str) -> Path:
    folder = data / ".recording-recovery" / "recordings" / name
    (folder / "restore" / "track").mkdir(parents=True)
    (folder / "candidate.json").write_text(json.dumps({"meeting_id": meeting_id, "track_id": track_id}))
    (folder / "audio.webm").write_bytes(b"recovered audio")
    (folder / "restore" / "track" / "minutes.md").write_bytes(b"minutes")
    return folder


def expired_beside_a_kept_meeting(data: Path):
    manager, sid, spare, kept = traced(data)
    recordings = data / "recordings"
    recovery(data, "1" * 32, sid, sid)
    recovery(data, "2" * 32, sid, spare)
    recovery(data, "3" * 32, kept, kept)
    assert manager.delete_session(sid, retention_days=-1)["ok"]
    assert open_manager(recordings, manager).delete_session(spare, retention_days=-1)["ok"]
    return sid, spare, kept


@pytest.mark.parametrize("stop", [OSError, Killed])
def test_permanent_delete_stopped_at_any_step_is_finished_by_the_next_sweep(tmp_path, monkeypatch, stop):
    template, data = tmp_path / "template", tmp_path / "data"
    template.mkdir()
    sid, spare, kept = expired_beside_a_kept_meeting(template)
    of_kept = {(p.relative_to(template), p.read_bytes()) for p in template.rglob("*")
               if p.is_file() and (kept in p.parts or "3" * 32 in p.parts)}
    left_after = {}
    for step in range(200):
        shutil.copytree(template, data)
        done = []

        def stopping(real):
            def call(*args, **kwargs):
                done.append(args[0])
                if len(done) == step + 1:
                    raise stop("synthetic stop")
                return real(*args, **kwargs)
            return call

        with monkeypatch.context() as patch:
            for name in ("unlink", "rmdir", "replace"):
                patch.setattr(os, name, stopping(getattr(os, name)))
            try:
                sweep(data / "recordings")
            except Killed:
                pass
        sweep(data / "recordings")
        left = [item for item in held(data) if not item[0].endswith("/_cloud_erase.json")]
        names = mentions(left, *forms(sid, spare))
        names += [p for p in data.rglob("*") if p.is_file() and {"1" * 32, "2" * 32} & set(p.parts)]
        queued = set(json.loads((data / "recordings" / "_cloud_erase.json").read_text(encoding="utf-8")))
        if names or queued != {sid, spare}:
            left_after[step] = names, queued
        assert of_kept <= {(p.relative_to(data), p.read_bytes()) for p in data.rglob("*") if p.is_file()}
        shutil.rmtree(data)
        if len(done) <= step:
            break
    assert step > 20
    assert left_after == {}


def test_a_busy_upload_ledger_delays_the_permanent_delete_without_keeping_audio(tmp_path, monkeypatch):
    sid, spare, _ = expired_beside_a_kept_meeting(tmp_path)
    recordings = tmp_path / "recordings"
    monkeypatch.setattr(access.time, "sleep", lambda _: None)
    monkeypatch.setattr(access.time, "monotonic", iter(range(0, 1000, 3)).__next__)
    lock = SessionLock(recordings / "upload_keys.lock")
    assert lock.acquire()
    try:
        assert sweep(recordings) == []
    finally:
        lock.release()
    assert not (tmp_path / ".recording-recovery" / "recordings" / ("1" * 32)).exists()
    assert not [p for p in (recordings / "_trash").rglob("audio.webm")]
    assert not SessionManager(recordings).restore_session(sid)["ok"]
    assert {name.rsplit("__", 1)[0] for name in sweep(recordings)} == {sid, spare}


def test_a_linked_trash_entry_leaves_the_folder_behind_it_alone(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "metadata.json").write_text('{"purge_after": "2020-01-01T00:00:00"}')
    (outside / "audio.webm").write_bytes(b"audio")
    before = held(outside)
    trash = tmp_path / "recordings" / "_trash"
    trash.mkdir(parents=True)
    (trash / "linked__20200101T000000").symlink_to(outside, target_is_directory=True)
    assert sweep(tmp_path / "recordings") == []
    assert held(outside) == before


def test_another_meetings_damaged_recovery_record_does_not_keep_the_audio(tmp_path):
    sid, _, kept = expired_beside_a_kept_meeting(tmp_path)
    candidates = tmp_path / ".recording-recovery" / "recordings"
    for name in ("0" * 32, "f" * 32):
        (recovery(tmp_path, name, kept, kept) / "candidate.json").write_text("{torn")
    sweep(tmp_path / "recordings")
    assert access.read_grants(tmp_path / "recordings", sid) == []
    assert {folder.name for folder in candidates.iterdir()} == {"0" * 32, "3" * 32, "f" * 32}


@pytest.mark.parametrize("restic", ["fake"], indirect=True)
def test_purge_never_succeeds_beside_a_half_deleted_spare(tmp_path, restic, monkeypatch):
    template, data = tmp_path / "template", tmp_path / "data"
    template.mkdir()
    manager, sid, spare, _ = traced(template)
    assert manager.delete_session(sid, retention_days=-1)["ok"]
    sweep(template / "recordings")
    assert open_manager(template / "recordings", manager).delete_session(spare, retention_days=-1)["ok"]
    real = os.unlink
    outcomes = set()
    for step in range(50):
        shutil.copytree(template, data)
        done = []

        def stopping(*args, **kwargs):
            done.append(args)
            if len(done) == step + 1:
                raise Killed
            return real(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", stopping)
            try:
                sweep(data / "recordings")
            except Killed:
                pass
        dest = tmp_path / f"backup{step}"
        data_backup.configure(data, dest, key=KEY, restic=restic)
        try:
            data_backup.purge(data, sid, key=KEY, restic=restic)
            outcomes.add("purged")
            assert not [p for p in (data / "recordings" / "_backups").rglob(f"{spare}*/**/*") if p.is_file()], step
        except BackupError:
            outcomes.add("refused")
        shutil.rmtree(data)
        if len(done) <= step:
            break
    assert outcomes == {"purged", "refused"}


@pytest.mark.parametrize("paired", [True, False])
def test_phone_identity_key_stays_out_and_a_restore_without_it_can_pair_again(tmp_path, restic, paired):
    pytest.importorskip("cryptography")
    data, dest = setup(tmp_path, restic)
    devices = PersonalDevices(data, None)
    devices._ensure_identity()
    data_backup.run(data, key=KEY, restic=restic)
    saved = b"".join(body for _, body in everything(restic, dest) if body)
    assert devices._pc_priv_pem.encode() not in saved
    target = tmp_path / "restored"
    data_backup.restore(dest, KEY, target, restic=restic)
    assert not (target / "pc-identity.json").exists()

    restored = PersonalDevices(target, None)
    assert restored.policy_ok and not restored._pc_priv_pem and not restored.has_paired()
    assert restored.vault_id != devices.vault_id
    restored._ensure_identity()
    assert PersonalDevices(target, None).policy_ok


def test_identity_replacement_temp_stays_out_of_snapshots(tmp_path, restic, request):
    if request.node.callspec.params.get("restic") == "fake":
        pytest.skip("the fake restic does not expand glob excludes")
    data, dest = setup(tmp_path, restic)
    temp = data / "pc-identity.json.ABCDEF12.tmp"
    temp.write_text("synthetic private key")
    attachment = data / "recordings" / "demo" / "attachments" / temp.name
    attachment.parent.mkdir(parents=True)
    attachment.write_text("synthetic meeting attachment")
    assert data_backup.run(data, key=KEY, restic=restic).complete
    target = tmp_path / "restored"
    data_backup.restore(dest, KEY, target, restic=restic)
    assert not (target / temp.name).exists()
    assert (target / attachment.relative_to(data)).read_text() == "synthetic meeting attachment"


def test_partial_device_state_write_recovers_after_restart(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    from realminute import vault

    data = tmp_path / "restored"
    live = PersonalDevices(data, None)
    live._ensure_identity()
    saved = live.devices_state
    vault.save(live.vault_id, vault.new_state(live.vault_id))
    restored = PersonalDevices(data, None)
    assert restored.policy_ok
    original = fileio._replace

    def no_space(src, dst):
        if Path(dst) == restored.devices_path:
            raise OSError(errno.ENOSPC, "synthetic storage condition")
        return original(src, dst)

    monkeypatch.setattr(fileio, "_replace", no_space)
    with pytest.raises(OSError):
        restored._ensure_identity()
    assert not vault.load(data)["private_key_pem"]
    monkeypatch.undo()
    restored._ensure_identity()
    reboot = PersonalDevices(data, None)
    assert reboot.policy_ok and reboot.pc_id == restored.pc_id and reboot.pc_pin == restored.pc_pin
    assert reboot.devices_state["pc_id"] == reboot.pc_id
    assert saved["pc_id"] != reboot.pc_id
    state = json.loads(restored.devices_path.read_text())
    state["listener_enabled"] = "broken"
    restored.devices_path.write_text(json.dumps(state))
    assert not PersonalDevices(data, None).policy_ok
