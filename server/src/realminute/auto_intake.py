from __future__ import annotations

import ctypes
import hashlib
import json
import os
import secrets
import shutil
import stat
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from . import fileio

AUDIO_SUFFIXES = frozenset({".aac", ".flac", ".m4a", ".mp3", ".mp4", ".ogg", ".opus", ".wav", ".webm", ".wma"})
FileVersion = tuple[int, int, int, int, int]


def _version(info: os.stat_result) -> FileVersion:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _unchanged(path: Path, version: FileVersion) -> bool:
    try:
        return _version(path.lstat()) == version
    except OSError:
        return False


def _rename_exclusive(source: Path, target: Path, src_fd: int | None, dst_fd: int | None) -> None:
    if os.name == "nt":
        os.rename(source, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename_excl = 4
        rename, flags = getattr(libc, "renameatx_np", None), rename_excl
    elif sys.platform == "linux":
        rename_noreplace = 1
        rename, flags = getattr(libc, "renameat2", None), rename_noreplace
    else:
        raise OSError("exclusive rename unavailable")
    if rename is None or src_fd is None or dst_fd is None:
        raise OSError("exclusive rename unavailable")
    if rename(src_fd, os.fsencode(source.name), dst_fd, os.fsencode(target.name), flags):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _plain(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not fileio._is_link(info)


def _open_input(path: Path):
    return fileio.open_session_file(path, session_root=Path(path.absolute().anchor))


def _read_text(path: Path) -> str:
    with _open_input(path) as stream:
        return stream.read().decode("utf-8")


class IntakeError(Exception):
    """The meeting intake refused the file."""


class RetryableIntakeError(IntakeError):
    """The meeting intake may succeed on a later attempt with the same key."""


class IntakeScopeChanged(IntakeError):
    pass


def _default_state_dir(environ: Any) -> Path:
    base = environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "realminute" / "auto-intake"


def _check_folder(folder: Path | None, state_dir: Path | None) -> None:
    if folder is None:
        return
    if not folder.is_dir() or fileio._is_link(folder.lstat()):
        raise ValueError("auto intake folder must be an existing local directory, not a link")
    if state_dir is not None:
        root = Path(os.path.realpath(folder))
        state = Path(os.path.realpath(state_dir))
        if (any(p.exists() and root.samefile(p) for p in (state, *state.parents))
                or state.exists() and any(state.samefile(p) for p in root.parents)):
            raise ValueError("auto intake state directory must be outside the watched folder")


@dataclass(frozen=True)
class IntakeConfig:
    folder: Path | None = None
    state_dir: Path | None = None
    stable_polls: int = 3
    min_quiet_sec: float = 1.5
    max_attempts: int = 3
    submit: Callable[[str, Path, str, str], dict] | None = None
    scope: str | None = None

    def __post_init__(self) -> None:
        _check_folder(self.folder, self.state_dir or _default_state_dir(os.environ))

    @classmethod
    def from_env(cls, *, environ: Any = None, submit: Callable[[str, Path, str, str], dict] | None = None) -> "IntakeConfig":
        env = os.environ if environ is None else environ
        raw = (env.get("MINUTES_AUTO_INTAKE_DIR") or "").strip()
        if not raw:
            return cls(submit=submit)
        state_raw = (env.get("MINUTES_AUTO_INTAKE_STATE_DIR") or "").strip()
        state_dir = Path(state_raw) if state_raw else _default_state_dir(env)
        return cls(folder=Path(raw), state_dir=state_dir, submit=submit)


class FolderAutoIntake:
    def __init__(self, config: IntakeConfig):
        self.config = config
        self._scope = secrets.token_hex() if config.scope is None else config.scope
        self._seen: dict[str, tuple[FileVersion, int]] = {}
        self._directories: dict[Path, tuple[int, int]] = {}
        if config.folder is not None:
            self._remember(config.folder.absolute(), config.folder.lstat())

    def _remember(self, path: Path, info: os.stat_result) -> None:
        identity = info.st_dev, info.st_ino
        if self._directories.setdefault(path, identity) != identity:
            raise OSError("intake directory changed")

    @contextmanager
    def _pin(self, path: Path, *, create: bool = False):
        path = path.absolute()
        if ".." in path.parts:
            raise OSError("ambiguous intake path")
        with ExitStack() as stack:
            current = Path(path.anchor)
            fd = None
            for part in path.parts[1:]:
                current /= part
                name = current if fd is None else part
                if create:
                    try:
                        os.mkdir(name, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                if os.name == "nt":
                    fileio._pin_windows_write_parent(current, (), stack, OSError("unsafe intake directory"))
                    info = current.lstat()
                else:
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    stack.callback(os.close, fd)
                    info = os.fstat(fd)
                self._remember(current, info)
            yield fd

    @property
    def enabled(self) -> bool:
        return self._access() != "blocked"

    def _access(self) -> Literal["empty", "owned", "blocked"]:
        if self.config.folder is None or not self._scope:
            return "blocked"
        state = self._state_dir()
        marker = state / "owner"
        try:
            with self._pin(self.config.folder):
                pass
            if not os.path.lexists(state):
                return "empty"
            with self._pin(state):
                for path in (state / "owner.lock", state / "keys", self._quarantine_dir(), self._ledger_path()):
                    if os.path.lexists(path) and fileio._is_link(path.lstat()):
                        return "blocked"
                if not os.path.lexists(marker):
                    if any(os.path.lexists(p) for p in (self._ledger_path(), self._quarantine_dir(), state / "retained")):
                        return "blocked"
                    return "empty"
                return "owned" if _read_text(marker) == self._scope else "blocked"
        except (OSError, ValueError):
            return "blocked"

    @contextmanager
    def _locked(self, *, claim: bool = False):
        access = self._access()
        if access == "blocked" or (access == "empty" and not claim):
            yield False
            return
        state = self._state_dir()
        with ExitStack() as stack:
            try:
                fd = stack.enter_context(self._pin(state, create=claim))
                if fd is None:
                    stack.enter_context(fileio.exclusive_file_lock(state / "owner.lock"))
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if claim and self._access() == "empty":
                    fileio.atomic_write_text(state / "owner", self._scope, dir_fd=fd)
            except OSError:
                yield False
                return
            yield self._access() == "owned"

    def _entries(self, directory: Path, suffixes: set[str] | frozenset[str]) -> list[Path]:
        try:
            with self._pin(directory) as fd:
                names = os.listdir(directory if fd is None else fd)
                result = []
                for name in names:
                    if name.startswith(".") or Path(name).suffix.lower() not in suffixes:
                        continue
                    path = directory / name
                    try:
                        info = os.stat(path if fd is None else name, dir_fd=fd, follow_symlinks=False)
                    except OSError:
                        continue
                    if _plain(info):
                        result.append(path)
                return sorted(result)
        except FileNotFoundError:
            return []

    def status(self) -> dict:
        access = self._access()
        try:
            ledger = self._read_ledger() if access == "owned" else {}
        except (ValueError, OSError):
            access, ledger = "blocked", {}
        status = {
            "enabled": access != "blocked",
            "folder": str(self.config.folder) if self.config.folder is not None else None,
            "submitted": [entry.get("session_id") for entry in ledger.values()
                          if isinstance(entry, dict) and entry.get("session_id")],
            "quarantined": [],
        }
        if access == "owned":
            try:
                status["quarantined"] = [p.name for p in self._receipts()]
                retained = self._entries(self._state_dir() / "retained", AUDIO_SUFFIXES)
                if retained:
                    status["retained"] = [str(p) for p in retained]
                    status["notice"] = "회의 목록에서 제목을 확인하세요. 보관한 원본에 나중에 추가한 음성은 전송되지 않을 수 있습니다."
            except OSError:
                status["notice"] = "보관 폴더와 접근 권한을 확인하세요."
        return status

    def poll_once(self, *, now: float | None = None) -> list[dict]:
        with self._locked(claim=True) as owned:
            if not owned:
                return []
            moment = time.time() if now is None else now
            events: list[dict] = []
            try:
                for path in self._candidates():
                    events.extend(self._consider(path, moment))
            except (OSError, ValueError):
                events.append({"action": "paused", "notice": "접수 기록과 폴더 권한을 확인한 뒤 다시 실행하세요."})
            return events

    def _receipts(self) -> list[Path]:
        return self._entries(self._quarantine_dir(), {".json"})

    def retry_quarantined(self) -> list[dict]:
        with self._locked() as owned:
            if not owned:
                return []
            events: list[dict] = []
            try:
                receipts = self._receipts()
            except OSError:
                return [{"action": "paused", "notice": "다시 보낼 파일이 있는 폴더와 접근 권한을 확인하세요."}]
            for path in receipts:
                try:
                    events.extend(self._retry(path))
                except (OSError, ValueError):
                    continue
            return events

    def _retry(self, path: Path) -> list[dict]:
        receipt_version = _version(path.lstat())
        text = _read_text(path)
        receipt = json.loads(text)
        if not isinstance(receipt, dict) or not _unchanged(path, receipt_version):
            return []
        target = path.with_suffix("")
        sha = receipt.get("sha")
        if (not isinstance(sha, str) or len(sha) != 64 or not target.name.startswith(sha[:16] + "-")
                or target.suffix.lower() not in AUDIO_SUFFIXES):
            return []
        key = "auto-" + sha
        ledger = self._read_ledger()
        entry = ledger.get(key)
        if entry:
            if entry.get("receipt_version") != list(receipt_version):
                return []
            if not os.path.lexists(target):
                self._retain(path, receipt_version, hashlib.sha256(text.encode()).hexdigest())
                return []
        version = _version(target.lstat())
        if self._digest(target, version) != sha:
            return []
        action = "dedup" if entry else "submitted"
        if not entry:
            attempts = receipt.get("attempts")
            if type(attempts) is not int or not 1 <= attempts < self.config.max_attempts:
                return []
            if not _unchanged(path, receipt_version):
                return []
            receipt["attempts"] = attempts + 1
            text = json.dumps(receipt, ensure_ascii=False)
            self._save(path, text)
            receipt_version = _version(path.lstat())
            try:
                sid = self._submit(key, target, sha, str(receipt.get("original") or target.stem))
            except IntakeScopeChanged:
                raise
            except Exception as exc:
                return [{"action": "quarantined", "file": target.name, "reason": str(exc)}]
            entry = {"session_id": sid, "audio_sha": sha, "file": receipt.get("original") or target.name,
                     "receipt_version": list(receipt_version)}
            ledger[key] = entry
            self._write_ledger(ledger)
        result = self._retain(target, version, sha)
        if "cleanup_pending" not in result:
            archived = self._retain(path, receipt_version, hashlib.sha256(text.encode()).hexdigest())
            if "cleanup_pending" in archived:
                result.update(archived)
        return [{"action": action, "upload_key": key, "session_id": entry["session_id"], **result}]

    def _state_dir(self) -> Path:
        return self.config.state_dir or _default_state_dir(os.environ)

    def _ledger_path(self) -> Path:
        return self._state_dir() / "ledger.json"

    def _quarantine_dir(self) -> Path:
        return self._state_dir() / "quarantine"

    def _read_ledger(self) -> dict:
        try:
            loaded = json.loads(_read_text(self._ledger_path()))
        except FileNotFoundError:
            return {}
        if not isinstance(loaded, dict) or not all(isinstance(v, dict) and v.get("session_id") for v in loaded.values()):
            raise ValueError("invalid intake ledger")
        return loaded

    def _save(self, path: Path, text: str) -> None:
        with self._pin(path.parent) as fd:
            if self._access() != "owned":
                raise OSError("intake owner changed")
            fileio.atomic_write_text(path, text, dir_fd=fd)

    def _write_ledger(self, ledger: dict) -> None:
        self._save(self._ledger_path(), json.dumps(ledger, ensure_ascii=False))

    def _candidates(self) -> list[Path]:
        return self._entries(self.config.folder, AUDIO_SUFFIXES) if self.config.folder else []

    def _consider(self, path: Path, now: float) -> list[dict]:
        try:
            info = path.lstat()
        except OSError:
            self._seen.pop(path.name, None)
            return []
        if not _plain(info) or info.st_size <= 0:
            return []
        if now - info.st_mtime < self.config.min_quiet_sec:
            self._seen.pop(path.name, None)
            return []
        version = _version(info)
        prev = self._seen.get(path.name)
        count = prev[1] + 1 if prev and prev[0] == version else 1
        self._seen[path.name] = (version, count)
        if count < self.config.stable_polls:
            return []
        self._seen.pop(path.name)
        sha = self._digest(path, version)
        if sha is None:
            return []
        return self._intake(path, sha, version)

    def _digest(self, path: Path, version: FileVersion) -> str | None:
        try:
            with self._pin(path.parent), _open_input(path) as stream:
                if _version(os.fstat(stream.fileno())) != version:
                    return None
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            return None
        return digest if _unchanged(path, version) else None

    def _submit(self, key: str, path: Path, sha: str, title: str) -> str:
        if self.config.submit is None:
            raise RetryableIntakeError("no intake submitter configured")
        result = self.config.submit(key, path, sha, title)
        sid = str(result.get("session_id") or "") if isinstance(result, dict) else ""
        if not sid:
            raise RetryableIntakeError("intake response has no session_id")
        return sid

    def _intake(self, path: Path, sha: str, version: FileVersion) -> list[dict]:
        key = "auto-" + sha
        ledger = self._read_ledger()
        if not _unchanged(path, version) or self._access() != "owned":
            return []
        if key in ledger:
            return [{"action": "dedup", "upload_key": key, "session_id": ledger[key].get("session_id"),
                     **self._retain(path, version, sha)}]
        for receipt in self._receipts():
            if receipt.name.startswith(sha[:16] + "-"):
                pending = json.loads(_read_text(receipt))
                if not isinstance(pending, dict) or pending.get("sha") == sha:
                    return []
        try:
            sid = self._submit(key, path, sha, path.stem)
        except IntakeScopeChanged:
            raise
        except Exception as exc:
            if not _unchanged(path, version):
                return []
            return self._quarantine(path, sha, version, str(exc))
        ledger[key] = {"session_id": sid, "audio_sha": sha, "file": path.name}
        self._write_ledger(ledger)
        return [{"action": "submitted", "upload_key": key, "session_id": sid,
                 **self._retain(path, version, sha)}]

    def _retain(self, path: Path, version: FileVersion, sha: str) -> dict:
        retained = self._state_dir() / "retained"
        destination = retained / f"{secrets.token_hex(8)}-{path.name}"
        pending = {"cleanup_pending": str(path),
                   "notice": "원본 정리를 보류했습니다. 표시된 파일과 접수된 음성을 대조하세요."}
        try:
            if self._access() != "owned":
                return pending
            with self._pin(path.parent) as src, self._pin(retained, create=True) as dst:
                if not _unchanged(path, version):
                    return pending
                _rename_exclusive(path, destination, src, dst)
                pending["cleanup_pending"] = str(destination)
                info = os.stat(destination if dst is None else destination.name, dir_fd=dst, follow_symlinks=False)
                if not _plain(info):
                    return pending
                moved = _version(info)
                if moved[:2] == version[:2] and self._digest(destination, moved) == sha:
                    return {"retained": str(destination)}
                if _unchanged(destination, moved):
                    _rename_exclusive(destination, path, dst, src)
                    pending["cleanup_pending"] = str(path)
        except OSError:
            pass
        return pending

    def _quarantine(self, path: Path, sha: str, version: FileVersion, reason: str) -> list[dict]:
        qdir = self._quarantine_dir()
        target = qdir / f"{sha[:16]}-{path.name}"
        try:
            if self._access() != "owned":
                raise OSError("intake owner changed")
            with self._pin(qdir, create=True) as fd:
                if not os.path.lexists(target):
                    temporary = qdir / f".{secrets.token_hex(16)}.part"
                    with _open_input(path) as source, fileio.create_private_file(temporary, dir_fd=fd) as copy:
                        shutil.copyfileobj(source, copy)
                        copy.flush()
                        os.fsync(copy.fileno())
                    if self._digest(temporary, _version(temporary.lstat())) != sha:
                        raise OSError("quarantine copy differs from source")
                    _rename_exclusive(temporary, target, fd, fd)
                if self._digest(target, _version(target.lstat())) != sha:
                    raise OSError("quarantine copy differs from source")
                receipt = {"sha": sha, "original": path.name, "reason": reason, "attempts": 1}
                self._save(target.with_suffix(target.suffix + ".json"), json.dumps(receipt, ensure_ascii=False))
        except (OSError, ValueError) as exc:
            return [{"action": "quarantine-failed", "file": target.name, "reason": str(exc)}]
        return [{"action": "quarantined", "file": target.name, "reason": reason,
                 **self._retain(path, version, sha)}]
