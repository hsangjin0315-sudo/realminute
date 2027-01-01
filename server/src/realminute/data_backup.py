"""Daily backup of the data folder into a restic repository.

`run` only adds snapshots, so what is deleted from the data folder stays in older ones. `purge` is the
one operation that removes history. `key=None` means an unencrypted repository and must be asked for.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import access, vault
from .failure_cause import public_error
from .fileio import LocalDataBusy, atomic_write_text, copy_file, exclusive_file_lock, inherited_handles, local_data_lock

STATE_FILE = "backup.json"
PURGE_LIST = "backup-purge.txt"
KEY_FILE = "backup-key"
_NOT_BACKED_UP = ("lock", STATE_FILE, PURGE_LIST, KEY_FILE, "source_search",
                  vault.POINTER, vault.LEGACY_IDENTITY, vault.LEGACY_DEVICES)
_BACKUP_TEMP = re.compile(r"(?:backup-key|backup\.json|backup-purge\.txt|vault-id)\..+\.tmp")
_LOCK = threading.Lock()
_FULL_ID = re.compile(r"[0-9a-f]{64}")
_ABSOLUTE_SOURCE = "realminute-absolute-source"
_REPO_CHANGED = "연결된 백업 저장소가 작업 중에 바뀌었습니다."
_DROPPED_WHOLE = re.compile(r"/recordings/(_audit/[^/]+\.jsonl|upload_keys\.json)")

_RECOVERIES = "/.recording-recovery/recordings"
_MEETING_ID = re.compile(r"(?![._])[\w.-]{1,200}")
_TRASH_STAMP = re.compile(r"__\d{8}T\d{6}(?:-\d+)?$")
_FAILURES = {
    3: "읽지 못한 파일이 있어 백업이 완전하지 않습니다.",
    10: "백업 폴더를 찾지 못했습니다.",
    11: "다른 백업 작업이 끝나지 않았습니다. 잠시 후 다시 시도하세요.",
    12: "복구 키가 맞지 않습니다.",
}


class BackupError(RuntimeError):
    safe_to_show = True


@dataclass(frozen=True)
class BackupResult:
    complete: bool
    files_new: int
    files_changed: int
    added_bytes: int


@dataclass(frozen=True)
class PurgeResult:
    removed: tuple[str, ...]


@dataclass(frozen=True)
class _PinnedRepository:
    path: str
    identity: os.stat_result
    handles: tuple[int, ...]
    cwd_fd: int | None = None

    def check(self, name: Path) -> None:
        try:
            if os.path.samestat(name.stat(), self.identity):
                return
        except OSError as exc:
            raise BackupError(_REPO_CHANGED) from exc
        raise BackupError(_REPO_CHANGED)


@contextmanager
def _pin_repository(dest: Path):
    with ExitStack() as stack:
        if os.name == "nt":
            pinned = _pin_windows_repository(dest, stack)
        else:
            fd = os.open(dest, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, fd)
            pinned = _PinnedRepository("local:.", os.fstat(fd), (fd,), fd)
        yield pinned


def _pin_windows_repository(dest: Path, stack: ExitStack) -> _PinnedRepository:
    import _winapi
    import ctypes
    from ctypes import wintypes

    backup_semantics, open_reparse_point = 0x02000000, 0x00200000
    share_read, share_write = 1, 2
    handles = []

    def open_directory(path: Path, flags: int):
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, share_read | share_write,
                                    0, _winapi.OPEN_EXISTING, backup_semantics | flags, 0)
        stack.callback(_winapi.CloseHandle, handle)
        handles.append(handle)
        return handle

    identity = dest.stat()
    handle = open_directory(dest, 0)
    final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_path.restype = wintypes.DWORD
    volume_name_guid = 1
    name = ctypes.create_unicode_buffer(32768)
    length = final_path(handle, name, len(name), volume_name_guid)
    if not 0 < length < len(name) or not name.value.startswith("\\\\?\\Volume{"):
        raise BackupError("이 백업 저장소를 안전하게 연결하지 못했습니다.")
    path = Path(name.value)
    for directory in (*reversed(path.parents), path):
        open_directory(directory, open_reparse_point)
        attrs = directory.lstat().st_file_attributes
        if not attrs & stat.FILE_ATTRIBUTE_DIRECTORY or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise BackupError("이 백업 저장소를 안전하게 연결하지 못했습니다.")
    pinned = _PinnedRepository(f"local:{path}", identity, tuple(handles))
    pinned.check(path)
    return pinned


@dataclass(frozen=True)
class _Repo:
    restic: str
    dest: Path
    key: Optional[str]
    guards: tuple[int, ...] = ()
    pinned: _PinnedRepository | None = None

    def __post_init__(self) -> None:
        if self.key == "":
            raise ValueError("an empty key is not a key; pass None for an unencrypted repository")

    def call(self, *args: str, cwd: Optional[Path] = None, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
        env = {name: value for name, value in os.environ.items() if not name.upper().startswith("RESTIC_")}
        flags = ["--no-cache"]
        if self.key is None:
            flags.append("--insecure-no-password")
        else:
            env["RESTIC_PASSWORD"] = self.key
        location = self.pinned.path if self.pinned else str(self.dest)
        command = [self.restic, "-r", location, *flags, *args]
        inherited = self.guards
        if self.pinned:
            self.pinned.check(self.dest)
            inherited += self.pinned.handles
            if self.pinned.cwd_fd is not None:
                launch = "import os,sys; os.fchdir(int(sys.argv[1])); os.execv(sys.argv[2], sys.argv[2:])"
                command = [sys.executable, "-I", "-c", launch, str(self.pinned.cwd_fd), *command]
        try:
            with inherited_handles(inherited) as spawn:
                done = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                      capture_output=True, timeout=3600 if self.pinned else None,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **spawn)
        except subprocess.TimeoutExpired as exc:
            raise BackupError("백업 도구가 제한 시간 안에 작업을 끝내지 못했습니다.") from exc
        except OSError as exc:
            raise BackupError("백업 도구를 실행하지 못했습니다.") from exc
        if self.pinned:
            self.pinned.check(self.dest)
        if done.returncode not in ok:
            reason = _FAILURES.get(done.returncode, "백업 도구가 작업을 끝내지 못했습니다.")
            raise BackupError(f"{reason} (코드 {done.returncode})")
        return done

    def require_id(self, expected: str) -> None:
        config = json.loads(self.call("cat", "--no-lock", "config").stdout)
        if not isinstance(config, dict) or config.get("id") != expected:
            raise BackupError("등록한 백업 저장소와 연결된 저장소가 다릅니다.")


def _is_meeting_id(value: str) -> bool:
    return bool(_MEETING_ID.fullmatch(value)) and value != "projects"


def _inside(path: Path, folder: Path) -> bool:
    """Whether `path` is `folder` or lies in it, however either one is spelled or linked."""
    path = path.resolve()
    return folder.exists() and any(p.exists() and os.path.samefile(p, folder) for p in (path, *path.parents))


def _apart(data: Path, other: Path) -> None:
    if _inside(other, data) or _inside(data, other):
        raise BackupError("백업 폴더와 자료 폴더는 서로 안에 둘 수 없습니다.")


def status(data: Path) -> dict:
    """`dest`, `last_success` and `last_error`; empty when backup was never set up."""
    try:
        return json.loads((data / STATE_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save(data: Path, state: dict) -> None:
    atomic_write_text(data / STATE_FILE, json.dumps(state, ensure_ascii=False))


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def _configured(data: Path, key: Optional[str], restic: str) -> _Repo:
    dest = status(data).get("dest")
    if not dest:
        raise BackupError("백업 폴더를 먼저 정하세요.")
    _apart(data, Path(dest))
    return _Repo(restic, Path(dest), key)


def configure(data: Path, dest: Path, *, key: Optional[str], restic: str = "restic") -> None:
    with _LOCK:
        _apart(data, dest)
        dest = dest.resolve()
        if dest.is_file():
            raise BackupError("빈 폴더를 고르세요.")
        repo = _Repo(restic, dest, key)
        if dest.exists() and any(dest.iterdir()):
            if not (dest / "config").is_file():
                raise BackupError("빈 폴더를 고르세요.")
            repo.call("cat", "config")
            created = False
        else:
            repo.call("init")
            created = True
        state = status(data)
        if created or state.get("dest") != str(dest):
            state = {"dest": str(dest), "last_success": None, "last_error": None}
        _save(data, state)


def run(data: Path, *, key: Optional[str], restic: str = "restic") -> BackupResult:
    with _LOCK:
        return _run(data, key, restic)


def _run(data: Path, key: Optional[str], restic: str) -> BackupResult:
    try:
        repo = _configured(data, key, restic)
        repo.call("unlock")
        data = data.resolve()
        backup = _backup(data, repo)
        if backup is None:
            # restic refuses an empty snapshot.
            _save(data, {**status(data), "last_success": _now(), "last_error": None})
            return BackupResult(True, 0, 0, 0)
    except BackupError as exc:
        _save(data, {**status(data), "last_error": public_error(exc)})
        raise
    complete, summary = backup
    state = {**status(data), "last_error": None if complete else _FAILURES[3]}
    if complete:
        state["last_success"] = _now()
        state.pop("resave", None)
    _save(data, state)
    return BackupResult(complete, summary.get("files_new", 0), summary.get("files_changed", 0),
                        summary.get("data_added", 0))


class _LinkedRecordings(BackupError):
    pass


def _sync_allowed_file(source: Path, target: Path, rel: str, seen: dict, blocked: set[int]) -> bool:
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_ino in blocked:
        raise BackupError("자료 폴더에 신원 파일과 연결된 파일이 있어 백업하지 않았습니다.")
    if target.is_symlink() or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1)):
        raise BackupError("백업 작업 폴더를 안전하게 열지 못했습니다.")
    signature = [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode]
    if (seen.get(rel) == signature and target.is_file() and not target.is_symlink()
            and [target.stat().st_size, target.stat().st_mtime_ns, target.stat().st_mode]
            == [info.st_size, info.st_mtime_ns, info.st_mode]):
        return True
    try:
        copy_file(source, target)
        if not os.path.samestat(info, source.lstat()) or target.is_symlink():
            raise BackupError("자료 폴더에 연결된 파일이 있어 백업하지 않았습니다.")
    except OSError:
        target.unlink(missing_ok=True)
        seen.pop(rel, None)
        return False
    seen[rel] = signature
    return True


def _reconcile(dest: Path, allowed: set[str], seen: dict, prefix: str) -> None:
    for entry in os.scandir(dest):
        if entry.name in allowed:
            continue
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)
    for rel in [name for name in seen if name.startswith(prefix)
                and name[len(prefix):].split("/", 1)[0] not in allowed]:
        del seen[rel]


def _copy_allowed_dir(source: Path, dest: Path, prefix: str, seen: dict, blocked: set[int],
                      *, top: bool = False) -> bool:
    if dest.is_symlink():
        raise BackupError("백업 작업 폴더를 안전하게 열지 못했습니다.")
    dest.mkdir(parents=True, exist_ok=True)
    partial, allowed = False, set()
    for entry in os.scandir(source):
        name = entry.name
        if top and name == "_upload_staging":
            continue
        if entry.is_symlink():
            raise BackupError("자료 폴더에 연결된 파일이 있어 백업하지 않았습니다.")
        allowed.add(name)
        rel, target = prefix + name, dest / name
        if entry.is_dir(follow_symlinks=False):
            partial |= _copy_allowed_dir(Path(entry.path), target, rel + "/", seen, blocked)
        elif entry.is_file(follow_symlinks=False):
            partial |= not _sync_allowed_file(Path(entry.path), target, rel, seen, blocked)
        else:
            raise BackupError("백업할 수 없는 자료가 있습니다.")
    _reconcile(dest, allowed, seen, prefix)
    return partial


def _staging_paths(data: Path) -> tuple[Path, Path, Path]:
    data = data.resolve()
    if sys.platform == "darwin":
        import fcntl

        fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
        try:
            path = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            data = Path(os.fsdecode(path.split(b"\0", 1)[0]))
            if not data.is_absolute() or not os.path.samestat(os.fstat(fd), data.stat()):
                raise BackupError("백업 작업 폴더를 안전하게 열지 못했습니다.")
        finally:
            os.close(fd)
    return _staging_files(data)


def _staging_files(data: Path) -> tuple[Path, Path, Path]:
    # Restic keys parent snapshots on the path it backs up, so the isolated tree's path must be stable.
    tag = hashlib.sha256(str(data).encode("utf-8")).hexdigest()[:16]
    return (data.parent / f".realminute-backup-{tag}",
            data.parent / f".realminute-backup-{tag}.lock",
            data.parent / f".realminute-backup-{tag}.meta")


def _allowed_tree(data: Path) -> tuple[Path, bool]:
    staging, lock, meta = _staging_paths(data)
    try:
        with exclusive_file_lock(lock):
            if staging.is_symlink() or (staging.exists() and not staging.is_dir()):
                raise BackupError("백업 작업 폴더를 안전하게 열지 못했습니다.")
            staging.mkdir(mode=0o700, exist_ok=True)
            try:
                manifest = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                manifest = {}
            seen = manifest.get("files", {}) if isinstance(manifest, dict) else {}
            if not isinstance(seen, dict):
                seen = {}
            identity = data / vault.LEGACY_IDENTITY
            blocked = {identity.stat().st_ino} if identity.is_file() and not identity.is_symlink() else set()
            uploads = vault.uploads_for_backup(data)
            partial, allowed = False, set()
            for entry in os.scandir(data):
                name = entry.name
                if name in _NOT_BACKED_UP or vault.LEGACY_TEMP.fullmatch(name) or _BACKUP_TEMP.fullmatch(name):
                    continue
                if entry.is_symlink():
                    raise BackupError("자료 폴더에 연결된 파일이 있어 백업하지 않았습니다.")
                allowed.add(name)
                target = staging / name
                if entry.is_dir(follow_symlinks=False):
                    partial |= _copy_allowed_dir(Path(entry.path), target, name + "/", seen, blocked,
                                                 top=name == "recordings")
                elif entry.is_file(follow_symlinks=False):
                    partial |= not _sync_allowed_file(Path(entry.path), target, name, seen, blocked)
                else:
                    raise BackupError("백업할 수 없는 자료가 있습니다.")
            payload = json.dumps(
                {"version": 2, "pc_id": "", "listener_enabled": False, "devices": {}, "uploads": uploads},
                sort_keys=True, ensure_ascii=False) if uploads else ""
            uploaded = staging / vault.LEGACY_DEVICES
            if payload:
                allowed.add(vault.LEGACY_DEVICES)
                if uploaded.is_symlink() or not uploaded.is_file() or uploaded.read_bytes() != payload.encode():
                    atomic_write_text(uploaded, payload)
            _reconcile(staging, allowed, seen, "")
            atomic_write_text(meta, json.dumps({"files": seen}, sort_keys=True))
            return staging, partial
    except LocalDataBusy as exc:
        raise BackupError(_FAILURES[11]) from exc


def _backup(data: Path, repo: _Repo) -> tuple[bool, dict] | None:
    recordings = data / "recordings"
    # restic stores a link or junction as itself, without the audio behind it.
    if recordings.resolve() != recordings:
        raise _LinkedRecordings("녹음 폴더가 다른 폴더로 연결되어 있어 백업하지 않았습니다.")
    staging, partial = _allowed_tree(data)
    if not any(staging.iterdir()):
        return (False, {}) if partial else None
    flags = ("--json", "--ignore-ctime")
    if repo.pinned and repo.pinned.cwd_fd is not None:
        done = repo.call("backup", str(staging), *flags, ok=(0, 3))
    else:
        done = repo.call("backup", ".", *flags, cwd=staging, ok=(0, 3))
    messages = [json.loads(line) for line in done.stdout.splitlines() if line.startswith(b"{")]
    summary = next((m for m in messages if isinstance(m, dict) and m.get("message_type") == "summary"), None)
    if summary is None:
        raise BackupError("백업 결과를 확인하지 못했습니다.")
    return done.returncode == 0 and not partial, summary


def restore(dest: Path, key: Optional[str], target: Path, snapshot: str = "latest", *,
            restic: str = "restic") -> None:
    if not re.fullmatch(r"latest|[0-9a-f]{8,64}", snapshot):
        raise ValueError("not a snapshot id")
    with _LOCK:
        repo = _Repo(restic, dest.resolve(), key)
        snapshots = json.loads(repo.call("snapshots", "--json", snapshot).stdout) or []
        matches = [item for item in snapshots if snapshot == "latest" or item["id"].startswith(snapshot)]
        if not matches or (snapshot != "latest" and len(matches) != 1):
            raise BackupError("복원할 백업 판본을 확인하지 못했습니다.")
        selected = matches[-1]
        if len(selected.get("paths") or []) > 1:
            raise BackupError("백업에 자료 폴더가 여러 개 있어 복원하지 못했습니다.")
        _restore(repo, target, selected["id"], original=selected)


def _restored_root(stage: Path, original: dict) -> Path:
    source = _roots(original)[-1]
    if source:
        root = stage
        for part in source.strip("/").split("/"):
            entries = list(os.scandir(root))
            if len(entries) != 1 or entries[0].name != part or not entries[0].is_dir(follow_symlinks=False):
                break
            root = Path(entries[0].path)
        else:
            return root
    if _ABSOLUTE_SOURCE in (original.get("tags") or []):
        raise BackupError("백업에서 자료 폴더를 확인하지 못해 복원하지 않았습니다.")
    return stage


def _restore(repo: _Repo, target: Path, snapshot: str, *flags: str, original: dict | None = None) -> None:
    _apart(target, repo.dest)
    if target.is_symlink() or (target.exists() and (not target.is_dir() or any(target.iterdir()))):
        raise BackupError("복원할 곳은 빈 폴더여야 합니다.")
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".realminute-restore-", dir=target.parent))
    try:
        repo.call("restore", snapshot, "--target", str(stage.resolve()), *flags)
        _prepare_restored_copy(_restored_root(stage, original) if original else stage)
        if target.exists():
            target.rmdir()
        os.replace(stage, target)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _prepare_restored_copy(target: Path) -> None:
    legacy = target / vault.LEGACY_DEVICES
    uploads = {}
    if legacy.is_symlink():
        legacy.unlink()
    elif legacy.is_file():
        try:
            data = json.loads(legacy.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                uploads = vault.verified_uploads(data.get("uploads", {}))
        except ValueError:
            uploads = {}
        legacy.unlink()
    for name in _NOT_BACKED_UP:
        found = target / name
        if found.is_symlink() or found.is_file():
            found.unlink()
        elif name == "source_search" and found.is_dir() and _inside(found, target):
            shutil.rmtree(found)
    for entry in os.scandir(target):
        if vault.LEGACY_TEMP.fullmatch(entry.name) or _BACKUP_TEMP.fullmatch(entry.name):
            os.unlink(entry.path)
    vault.create(target, vault.new_state(uploads=uploads))
    _revoke_restored_access(target)


def _revoke_restored_access(target: Path) -> None:
    try:
        for found in target.rglob("_auth/accounts.sqlite"):
            if found.is_symlink():
                found.unlink()
                continue
            with closing(sqlite3.connect(found)) as database, database:
                database.execute("DELETE FROM sessions")
                database.execute("DELETE FROM tokens WHERE used_at IS NULL")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as exc:
        raise BackupError("복원본의 휴대폰 연결과 로그인을 끊지 못했습니다. 이 복원본은 사용하지 마세요.") from exc


@contextmanager
def _daily_repo(restic: str, dest: Path, key: str, repository_id: str, guard: int):
    if not key.strip() or not _FULL_ID.fullmatch(repository_id):
        raise BackupError("백업 저장소 ID와 복구 키를 확인하세요.")
    if not dest.is_dir():
        raise BackupError("등록한 백업 폴더에 연결하지 못했습니다.")
    with _pin_repository(dest) as pinned:
        repo = _Repo(restic, dest, key, (guard,), pinned)
        repo.require_id(repository_id)
        yield repo
        pinned.check(dest)


def _data_lock(data: Path, held: int | None):
    return nullcontext(held) if held is not None else local_data_lock(data)


def repository_id(dest: Path, *, key: str, restic: str) -> str:
    config = json.loads(_Repo(restic, dest.resolve(), key).call("cat", "--no-lock", "config").stdout)
    found = config.get("id") if isinstance(config, dict) else None
    if not isinstance(found, str) or not _FULL_ID.fullmatch(found):
        raise BackupError("백업 저장소 ID를 확인하지 못했습니다.")
    return found


def register_daily(data: Path, dest: Path, repository_id: str, daily_at: str, *, key: str, restic: str,
                   guard: int | None = None) -> None:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", daily_at):
        raise BackupError("백업 시각을 시:분 형식으로 지정하세요.")
    with _data_lock(data, guard) as guard:
        _apart(data, dest)
        with _daily_repo(restic, dest, key, repository_id, guard):
            state = status(data)
            registration = {"dest": str(dest), "repository_id": repository_id}
            if state.get("daily_scope"):
                if any(state.get(name) != value for name, value in registration.items()):
                    raise BackupError("이미 다른 백업 설정이 등록되어 있습니다.")
                _save(data, {**state, "daily_at": daily_at})
                return
            registration["daily_at"] = daily_at
            _save(data, {**registration, "daily_scope": secrets.token_hex(16)})


def _daily_config(data: Path, state: dict, key: str, restic: str, guard: int):
    dest = state.get("dest", "")
    repository_id = state.get("repository_id", "")
    if not (
        isinstance(dest, str) and Path(dest).is_absolute()
        and isinstance(repository_id, str) and _FULL_ID.fullmatch(repository_id)
        and re.fullmatch(r"[0-9a-f]{32}", state.get("daily_scope", ""))
        and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", state.get("daily_at", ""))
    ):
        raise BackupError("일일 백업을 먼저 등록하세요.")
    _apart(data, Path(dest))
    return _daily_repo(restic, Path(dest), key, repository_id, guard)


@dataclass(frozen=True)
class _CompletedSnapshot:
    id: str
    time: str
    root: str | None


def _completed_rounds(repo: _Repo, state: dict, copies_ok: bool = False) -> dict[str, _CompletedSnapshot]:
    prefix = f"realminute-{state['daily_scope']}-"
    rounds, lineage = {}, {}
    for snapshot in json.loads(repo.call("snapshots", "--json").stdout) or []:
        tags = snapshot.get("tags") or []
        for tag in tags:
            if tag.startswith(prefix):
                day = datetime.date.fromisoformat(tag.removeprefix(prefix)).isoformat()
                # A rewritten snapshot names its source in `original`, so copies of one backup share an id.
                ids = {snapshot["id"], snapshot.get("original") or snapshot["id"]}
                copy = copies_ok and bool(lineage.get(day, set()) & ids)
                if (day in rounds and not copy) or not _FULL_ID.fullmatch(snapshot["id"]):
                    raise BackupError("완료한 백업 판본을 확인하지 못했습니다.")
                completed_at = (snapshot.get("summary") or {}).get("backup_end") or snapshot["time"]
                root = snapshot["paths"][0] if _ABSOLUTE_SOURCE in tags else None
                rounds[day] = _CompletedSnapshot(snapshot["id"], completed_at, root)
                lineage.setdefault(day, set()).update(ids)
    return rounds


def _completion(state: dict, day: str, snapshot: _CompletedSnapshot) -> dict:
    return {**state, "last_round": day, "last_snapshot": snapshot.id,
            "last_success": snapshot.time, "last_error": state.get("last_error")}


def run_due(data: Path, *, key: str, restic: str, now: datetime.datetime | None = None,
            guard: int | None = None) -> dict:
    try:
        with _data_lock(data, guard) as guard:
            state = status(data)
            try:
                with _daily_config(data, state, key, restic, guard) as repo:
                    repo.call("unlock")
                    rounds = _completed_rounds(repo, state)
                    if state.get("last_round"):
                        previous = rounds.get(state["last_round"])
                        if previous is None or previous.id != state.get("last_snapshot"):
                            raise BackupError("마지막으로 완료한 백업 판본을 찾지 못했습니다.")
                    last = max(rounds, default="")
                    if last and last != state.get("last_round"):
                        recovered = _completion(state, last, rounds[last])
                        _save(data, recovered)
                        state = recovered
                    outcome, day, snapshot = _run_due(data, state, repo, now or datetime.datetime.now(), last, rounds)
            except _LinkedRecordings as exc:
                _save(data, {**state, "last_error": public_error(exc)})
                return {"outcome": "deferred"}
            except (BackupError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
                failure = exc if isinstance(exc, BackupError) else BackupError("백업 상태를 확인하지 못했습니다.")
                if state.get("daily_scope"):
                    _save(data, {**state, "last_error": str(failure)})
                if failure is exc:
                    raise
                raise failure from exc
            if snapshot is None:
                return {"outcome": outcome}
            if outcome == "completed" or state.get("last_error"):
                _save(data, {**_completion(state, day, snapshot), "last_error": None})
            return {"outcome": outcome, "round": day, "snapshot": snapshot.id}
    except LocalDataBusy:
        return {"outcome": "deferred"}


def due_day(daily_at: str, now: datetime.datetime) -> str:
    day = now.date()
    if now.strftime("%H:%M") < daily_at:
        day -= datetime.timedelta(days=1)
    return day.isoformat()


def _run_due(data: Path, state: dict, repo: _Repo, now: datetime.datetime, last: str,
             rounds: dict[str, _CompletedSnapshot]) -> tuple[str, str, _CompletedSnapshot | None]:
    due = due_day(state["daily_at"], now)
    if last >= due:
        return "already-completed", last, rounds[last]
    backup = _backup(data, repo)
    if backup is None:
        return "empty", due, None
    complete, summary = backup
    if not complete:
        raise BackupError(_FAILURES[3])
    snapshot = summary.get("snapshot_id", "")
    if not _FULL_ID.fullmatch(snapshot):
        raise BackupError("새 백업 판본을 확인하지 못했습니다.")
    repo.require_id(state["repository_id"])
    tag = f"realminute-{state['daily_scope']}-{due}"
    if repo.pinned and repo.pinned.cwd_fd is not None:
        tag += f",{_ABSOLUTE_SOURCE}"
    repo.call("tag", "--add", tag, snapshot)
    return "completed", due, _completed_rounds(repo, state)[due]


def completed_snapshots(data: Path, *, key: str, restic: str, guard: int | None = None,
                        copies_ok: bool = False) -> list[dict]:
    """The verified daily backups, newest first."""
    with _data_lock(data, guard) as guard:
        state = status(data)
        with _daily_config(data, state, key, restic, guard) as repo:
            repo.call("unlock")
            rounds = _completed_rounds(repo, state, copies_ok)
    return [{"day": day, "id": item.id, "time": item.time} for day, item in sorted(rounds.items(), reverse=True)]


def verify_daily(data: Path, target: Path, snapshot: str, *, key: str, restic: str,
                 guard: int | None = None) -> None:
    with _data_lock(data, guard) as guard:
        _apart(data, target)
        state = status(data)
        with _daily_config(data, state, key, restic, guard) as repo:
            repo.call("unlock")
            completed = next((item for item in _completed_rounds(repo, state).values() if item.id == snapshot), None)
            if completed is None:
                raise BackupError("완료한 백업 판본을 지정하세요.")
            target = target.resolve()
            if target == target.parent:
                raise BackupError("복원할 곳은 별도의 빈 폴더여야 합니다.")
            _apart(target, repo.dest)
            target.mkdir(parents=True, exist_ok=True)
            lock = target.parent / f".realminute-restore-{target.stat().st_ino}.lock"
            restore_id = f"{snapshot}:{completed.root}" if completed.root else snapshot
            try:
                with exclusive_file_lock(lock) as target_guard:
                    _restore(replace(repo, guards=(*repo.guards, target_guard)), target, restore_id, "--verify")
            except LocalDataBusy as exc:
                raise BackupError("다른 작업이 복원할 폴더를 사용 중입니다.") from exc


@dataclass(frozen=True)
class _Entry:
    path: str
    version: tuple
    read: Optional[Callable[[], bytes]]


def _roots(snapshot: dict) -> list[str]:
    """Where the data folder can sit in a snapshot: at its top, or under its full path if backed up by that path."""
    full = str((snapshot.get("paths") or [""])[0]).rstrip("/")
    return ["", full] if full.startswith("/") else [""]


def _snapshot_entries(repo: _Repo) -> Iterable[_Entry]:
    seen = set()
    for snapshot in json.loads(repo.call("snapshots", "--json").stdout):
        sid = snapshot["id"]
        for root in _roots(snapshot):
            listed = [repo.call("ls", "--json", "--recursive", sid, root + folder).stdout
                      for folder in ("/recordings", _RECOVERIES)]
            for line in b"".join(listed).splitlines():
                node = json.loads(line)
                if "node" not in (node.get("message_type"), node.get("struct_type")):
                    continue
                path = node["path"].removeprefix(root)
                version = (path, node.get("size"), node.get("mtime"))
                if version in seen:
                    continue
                seen.add(version)
                read = None
                if node["type"] == "file":
                    read = lambda sid=sid, stored=node["path"]: repo.call("dump", sid, stored).stdout
                yield _Entry(path, version, read)


def _live_entries(data: Path) -> Iterable[_Entry]:
    for folder, dirs, files in os.walk(data / "recordings"):
        for name in (*dirs, *files):
            found = Path(folder) / name
            path = "/" + found.relative_to(data).as_posix()
            plain = found.is_file() and not found.is_symlink()
            yield _Entry(path, ("live", path), found.read_bytes if plain else None)


def _record(entry: _Entry, cache: dict) -> dict:
    if entry.version not in cache:
        try:
            value = json.loads(entry.read())
        except ValueError:
            value = None
        cache[entry.version] = value if isinstance(value, dict) else {}
    return cache[entry.version]


def _owned(entries: list[_Entry], ids: set[str], cache: dict) -> set[str]:
    """The paths in `entries` that belong to the meetings in `ids`; adds their backup recordings to `ids`."""
    meeting_ids = set(ids)
    for entry in entries:
        if entry.read is None or not entry.path.endswith("/metadata.json"):
            continue
        parts = entry.path.split("/")[2:-1]
        backup = parts[:1] == ["_backups"]
        if backup:
            parts = parts[1:]
        if parts[:1] == ["_trash"]:
            parts = [_TRASH_STAMP.sub("", p) for p in parts[1:]]
        if len(parts) != 1:
            continue
        if backup and _record(entry, cache).get("backup_of") in meeting_ids:
            ids.add(parts[0])
        elif not backup and parts[0] in meeting_ids:
            sources = _record(entry, cache).get("backup_sources") or []
            ids.update(str(s["session_id"]) for s in sources
                       if isinstance(s, dict) and _is_meeting_id(str(s.get("session_id") or "")))

    owned = set()
    for entry in entries:
        parts = entry.path.split("/")[2:]
        root = "/recordings/"
        if parts[:1] == ["_backups"]:
            parts, root = parts[1:], root + "_backups/"
        if not parts:
            continue
        head = parts[0]
        if head in ids:
            owned.add(root + head)
        elif head == "_trash" and len(parts) > 1 and _TRASH_STAMP.sub("", parts[1]) in ids:
            owned.add(f"{root}_trash/{parts[1]}")
        elif entry.read is None or len(parts) != 2:
            continue
        elif head == "_jobs":
            sid = _record(entry, cache).get("session_id")
            # An unreadable record still names its meeting in the file name.
            names = "|".join(re.escape(re.sub(r"[^\w\-]", "_", i)) for i in ids)
            if sid in ids or (sid is None and re.match(rf"[a-z]+_(?:{names})_[0-9a-f]{{8}}\.json", parts[1])):
                owned.add(entry.path)
        elif head == "_device_recording_keys":
            if entry.version not in cache:
                cache[entry.version] = entry.read().decode("utf-8", "replace").strip()
            if cache[entry.version] in ids:
                owned.add(entry.path)
    return owned


def _shared_files_naming(entries: list[_Entry], ids: set[str]) -> set[str]:
    quoted = {json.dumps(i, ensure_ascii=flag).encode() for i in ids for flag in (True, False)}
    found = set()
    for entry in entries:
        if entry.read is not None and _DROPPED_WHOLE.fullmatch(entry.path):
            body = entry.read()
            if any(q in body for q in quoted):
                found.add(entry.path)
    return found


def _recoveries(entries: list[_Entry], ids: set[str], cache: dict) -> set[str]:
    found = set()
    for entry in entries:
        folder, _, name = entry.path.rpartition("/")
        if entry.read is None or name != "candidate.json" or folder.rpartition("/")[0] != _RECOVERIES:
            continue
        report = _record(entry, cache)
        if {str(report.get("meeting_id")), str(report.get("track_id"))} & ids:
            found.add(folder)
    return found


def _history_missing(entries: list[_Entry], shared: set[str], data: Path) -> bool:
    def lines(body: bytes) -> Counter:
        found = Counter()
        for line in body.split(b"\n")[:-1]:
            try:
                event = json.loads(line)
                if not event["session_id"].startswith("deleted_"):
                    event["session_id"] = access.digest(event["session_id"])
                line = json.dumps(event, sort_keys=True).encode()
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
            found[line] += 1
        return found

    for path in shared:
        try:
            live = (data / path[1:]).read_bytes()
        except OSError:
            return True
        saved = [entry.read() for entry in entries if entry.path == path and entry.read is not None]
        if "/_audit/" in path:
            have = lines(live)
            if any(lines(body) - have for body in saved):
                return True
        else:
            try:
                have = json.loads(live).keys()
                if len(have) < access.UPLOAD_KEYS_CAP and any(
                        key not in have and access.digest(key) not in have
                        for body in saved for key in json.loads(body).keys()):
                    return True
            except (ValueError, AttributeError):
                return True
    return False


def _exclude_line(path: str) -> str:
    # The exclude file reads these as patterns or line ends, and the app never names a file with them.
    if re.search(r"[*?\[\\$\r\n]|\s$", path):
        raise BackupError("이름에 쓸 수 없는 문자가 있어 백업에서 지우지 못했습니다.")
    return path


def _exclude_root(root: str) -> str:
    """restic expands `$` and globs in exclude files, so the data folder's path is escaped to match only itself."""
    if re.search(r"[\r\n]", root):
        raise BackupError("이름에 쓸 수 없는 문자가 있어 백업에서 지우지 못했습니다.")
    return re.sub(r"([*?\[])", r"[\1]", root.replace("\\", "\\\\")).replace("$", "$$")


def backed_up_meetings(data: Path, *, key: str, restic: str) -> dict[str, str]:
    """Id to title of the meetings that are in the backups but no longer anywhere in the data folder."""
    with _LOCK:
        repo = _configured(data, key, restic)
        repo.call("unlock")

        def meetings(entries: Iterable[_Entry]) -> dict[str, _Entry]:
            found = {}
            for entry in entries:
                parts = entry.path.split("/")[2:]
                if entry.read is None or parts[-1:] != ["metadata.json"]:
                    continue
                if len(parts) == 2:
                    found[parts[0]] = entry
                elif len(parts) == 3 and parts[0] == "_trash":
                    found[_TRASH_STAMP.sub("", parts[1])] = entry
            return found

        live = meetings(_live_entries(data))
        gone = {i: entry for i, entry in meetings(_snapshot_entries(repo)).items()
                if i not in live and _is_meeting_id(i)}
        return {i: str(_record(entry, {}).get("title") or "") for i, entry in gone.items()}


def _forget_copies(repo: _Repo) -> None:
    """A rewrite stopped before removing the old snapshot leaves two, identical once both are rewritten."""
    seen, extra = set(), []
    for snapshot in json.loads(repo.call("snapshots", "--json").stdout) or []:
        tags = tuple(sorted(snapshot.get("tags") or []))
        same = (snapshot.get("original") or snapshot["id"], snapshot.get("tree"), tags)
        if same in seen:
            extra.append(snapshot["id"])
        seen.add(same)
    if extra:
        repo.call("forget", *extra)


def _clear_staging(data: Path, rounds: Iterable[_CompletedSnapshot]) -> None:
    failure = "백업 작업 폴더에 회의 자료가 남았습니다. 다시 시도하세요."
    try:
        for staging, lock, meta in {_staging_paths(data), _staging_files(data)}:
            with exclusive_file_lock(lock):
                if staging.exists():
                    shutil.rmtree(staging)
                meta.unlink(missing_ok=True)
        if sys.platform == "darwin":
            for name in {Path(item.root).name for item in rounds if item.root}:
                if re.fullmatch(r"\.realminute-backup-[0-9a-f]{16}", name):
                    previous = data.parent / name
                    if previous.exists() or previous.with_suffix(".meta").exists():
                        raise BackupError(failure)
    except OSError as exc:
        raise BackupError(failure) from exc


def purge(data: Path, meeting_id: str, *, key: Optional[str], restic: str = "restic") -> PurgeResult:
    """Remove a meeting from every snapshot. Delete it from the data folder first.

    Safe to repeat: an interrupted call is finished by calling again.
    """
    if not _is_meeting_id(meeting_id):
        raise ValueError("not a meeting id")
    with _LOCK:
        repo = _configured(data, key, restic)
        registered = status(data).get("repository_id")
        if registered:
            repo.require_id(registered)
        repo.call("unlock")
        ids, cache = {meeting_id}, {}
        saved = list(_snapshot_entries(repo))
        live = list(_live_entries(data))
        _owned(saved + live, ids, cache)
        if _owned(live, ids, cache):
            raise BackupError("자료 폴더에 아직 남은 회의입니다. 먼저 완전히 삭제하세요.")
        owned = _owned(saved, ids, cache)
        owned |= _recoveries(saved, ids, cache)
        if not owned and not (data / "recordings").is_dir():
            raise BackupError("녹음 폴더를 찾지 못해 백업에서 지우지 못했습니다.")
        shared = _shared_files_naming(saved, ids)
        if _history_missing(saved, shared, data):
            raise BackupError("자료 폴더에 열람 기록이 없어 백업의 기록을 지우지 않았습니다.")
        try:
            access.forget(data / "recordings", ids)
        except (OSError, ValueError) as exc:
            raise BackupError("자료 폴더에 남은 회의 기록을 지우지 못했습니다.") from exc
        traces = {f"/recordings/{folder}/{i}.json" for folder in ("_access", "_approval") for i in ids}
        owned = sorted(owned | shared | (traces & {entry.path for entry in saved}))
        if shared:
            _save(data, {**status(data), "resave": True})
        if owned:
            excludes = data / PURGE_LIST
            stored = json.loads(repo.call("snapshots", "--json").stdout)
            roots = sorted({root for snapshot in stored for root in _roots(snapshot)} | {""})
            atomic_write_text(excludes, "".join(
                _exclude_root(root) + _exclude_line(p) + "\n" for root in roots for p in owned))
            try:
                repo.call("rewrite", "--forget", "--exclude-file", str(excludes))
            finally:
                excludes.unlink(missing_ok=True)
        _forget_copies(repo)
        # Always, so that a purge stopped after the rewrite still frees the data.
        repo.call("prune", "--max-unused", "0")
        left = list(_snapshot_entries(repo))
        if _owned(left, ids, {}) or _recoveries(left, ids, {}) or _shared_files_naming(left, ids) or traces & {entry.path for entry in left}:
            raise BackupError("백업에 회의 자료가 남았습니다. 다시 시도하세요.")
        state = status(data)
        rounds = {}
        if state.get("last_round"):
            # Rewriting gives the snapshots new ids.
            rounds = _completed_rounds(repo, state)
            kept = rounds.get(state["last_round"])
            if kept:
                _save(data, {**state, "last_snapshot": kept.id})
        if status(data).get("resave") and not _run(data, key, restic).complete:
            raise BackupError(_FAILURES[3])
        _clear_staging(data.resolve(), rounds.values())
        return PurgeResult(tuple(owned))
