from __future__ import annotations

import errno
import functools
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path, PurePath
from typing import Callable, Collection, Dict, FrozenSet, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Set, Tuple

from .context import GLOSSARY_LEARNED_FILE, resolve_glossary_dir
from .fileio import SessionFileRefused, atomic_write_text, open_session_write, read_session_bytes, write_session_bytes
from .minutes_artifacts import MinutesArtifacts
from .search_scope import SCOPE_FILE, recordings_root

log = logging.getLogger(__name__)
_INPUT_GUARD = ContextVar("model_input_guard", default=None)


@contextmanager
def guard_model_inputs(guard):
    token = _INPUT_GUARD.set(guard)
    try:
        yield
    finally:
        _INPUT_GUARD.reset(token)

# Claude Code attaches the file named after "@" and Codex loads the skill named after "$" in prompt text.
_INERT = str.maketrans("@$", "＠＄")
_RESTORE = str.maketrans("＠＄", "@$")
_OUTPUT_SUFFIXES = (".md", ".json", ".txt")


def inert_text(text: str) -> str:
    return text.translate(_INERT)


def restored_text(text: str) -> str:
    return text.translate(_RESTORE)


def has_inert_marks(text: str) -> bool:
    return "＠" in text or "＄" in text


def inert_prompt(prompt: str, trusted: Iterable[object]) -> str:
    keep = set()
    for item in trusted:
        text = str(item)
        keep.add(text)
        if isinstance(item, Path):
            keep.add(str(item.resolve()))
    pattern = "|".join(re.escape(text) for text in sorted(keep, key=len, reverse=True) if len(text) > 1)
    if not pattern:
        return inert_text(prompt)
    parts = re.split(f"({pattern})", prompt)
    return "".join(part if index % 2 else inert_text(part) for index, part in enumerate(parts))


IMPORTABLE_SUFFIXES = (".py", ".pyw", ".pyc", ".pyo", ".so", ".pyd")


def importable_code(session_dir: Path) -> str:
    try:
        entries = sorted(Path(session_dir).iterdir())
    except OSError:
        return ""
    for entry in entries:
        if entry.suffix.lower() in IMPORTABLE_SUFFIXES and not entry.is_dir():
            return entry.name
        if entry.is_dir() and any((entry / f"__init__{suffix}").exists() for suffix in IMPORTABLE_SUFFIXES):
            return entry.name
    return ""


def is_session_file(path: object, session_dir: Path) -> bool:
    item = Path(path)
    try:
        if item.is_symlink() or (item.is_file() and item.stat().st_nlink > 1):
            return False
        return item.resolve().is_relative_to(Path(session_dir).resolve())
    except (OSError, RuntimeError):
        return False


RECORDING_SUFFIXES = (
    ".webm", ".ogg", ".wav", ".m4a", ".mp3", ".flac", ".aac", ".mp4", ".opus", ".mov", ".weba", ".oga",
    ".amr", ".wma", ".caf", ".aif", ".aiff", ".m4b", ".3gp", ".mkv", ".avi",
)

WORK_DIR = ".model-work"
OUTPUT_DIR = "minutes"
WORK_INPUTS = ("transcription_bundle.json", "notes.txt", "gate_receipt.json", "search-reference.md", SCOPE_FILE)
LEGACY_QUESTIONS_FILE = "pending_questions.json"
_COPY_OWNERS: Dict[Path, object] = {}
_COPY_LOCK = threading.Lock()


class ModelInputsRefused(Exception):
    safe_to_show = True


_COPY_FAILED = "회의 입력을 복사하지 못해 실행하지 않았습니다. 저장 공간을 확인하세요."


def _link_refusal(name: str) -> ModelInputsRefused:
    return ModelInputsRefused(
        f"회의 폴더에 다른 파일로 이어진 연결 파일({name})이 있어 실행하지 않았습니다. "
        "저장이 끝난 뒤 남은 .tmp 파일이라면 원래 파일은 두고 임시 파일만 지운 뒤 다시 시도하세요.")


def find_session_link(folder: Path) -> Optional[Tuple[str, Path]]:
    if folder.is_symlink():
        return "symlink", folder
    try:
        resolved = folder.resolve()
    except (OSError, RuntimeError):
        return "symlink", folder
    if not resolved.exists():
        return None
    for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False, onerror=_raise_walk_error):
        for name in (*dirnames, *filenames):
            entry = Path(dirpath) / name
            try:
                info = os.lstat(entry)
            except OSError:
                return "symlink", entry
            if stat.S_ISLNK(info.st_mode):
                return "symlink", entry
            if stat.S_ISREG(info.st_mode) and info.st_nlink >= 2:
                return "hardlink", entry
    return None


def _raise_walk_error(error: OSError) -> None:
    raise error


def _raise_unless_unreadable(error: OSError) -> None:
    if not isinstance(error, (PermissionError, FileNotFoundError)):
        raise error


def _file_id(path: Path) -> Optional[Tuple[int, int]]:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _prepare_output(session: Path, artifacts: MinutesArtifacts) -> None:
    output = session / OUTPUT_DIR
    try:
        artifacts.directory((OUTPUT_DIR,))
    except FileNotFoundError:
        if output.is_symlink():
            raise _link_refusal(OUTPUT_DIR)
        try:
            os.mkdir(OUTPUT_DIR, dir_fd=artifacts.dirs[()])
        except FileExistsError:
            pass
        artifacts.directory((OUTPUT_DIR,))
    except OSError:
        if output.is_symlink():
            raise _link_refusal(OUTPUT_DIR)
        raise
    found = find_session_link(output)
    if found:
        raise _link_refusal(found[1].relative_to(session).as_posix())
    artifacts.check()


def _input_files(session: Path, bundle_name: str):
    for name in dict.fromkeys((bundle_name, *WORK_INPUTS)):
        if os.path.lexists(session / name):
            yield Path(name), name in (bundle_name, "transcription_bundle.json")
    inputs = session / "inputs"
    if inputs.is_symlink():
        return
    if not inputs.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(inputs, followlinks=False, onerror=_raise_walk_error):
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        for name in filenames:
            if name.startswith(".") and name.endswith(".tmp"):
                continue
            if Path(name).suffix.lower() not in RECORDING_SUFFIXES:
                yield (Path(dirpath) / name).relative_to(session), False


def _copy_inputs(session: Path, work: Path, bundle_name: str) -> None:
    if Path(bundle_name).suffix.lower() in RECORDING_SUFFIXES:
        raise ModelInputsRefused("녹음 파일을 회의 입력으로 사용할 수 없어 AI를 실행하지 않았습니다.")
    for relative, required in _input_files(session, bundle_name):
        try:
            data = read_session_bytes(session / relative, session_root=session)
        except FileNotFoundError:
            continue
        except SessionFileRefused:
            if required:
                raise _link_refusal(relative.as_posix()) from None
            continue
        (work / relative).parent.mkdir(parents=True, exist_ok=True)
        write_session_bytes(work / relative, data)


@contextmanager
def model_inputs(
    session_dir: Path, bundle_path: Path, *, artifacts: Optional[MinutesArtifacts] = None
):
    session = Path(session_dir).resolve()
    work = session / WORK_DIR
    token = object()
    with ExitStack() as stack:
        try:
            if artifacts is None:
                try:
                    artifacts = stack.enter_context(MinutesArtifacts(session))
                except OSError as exc:
                    raise ModelInputsRefused(_COPY_FAILED) from exc
            try:
                _prepare_output(session, artifacts)
                guard = _INPUT_GUARD.get()
                with (guard() if guard else nullcontext()), _COPY_LOCK:
                    if work.is_symlink():
                        raise _link_refusal(WORK_DIR)
                    if work.exists():
                        shutil.rmtree(work)
                    work.mkdir(mode=0o700)
                    _COPY_OWNERS[work] = token
                    _copy_inputs(session, work, Path(bundle_path).name)
                    artifacts.check()
            except OSError as exc:
                log.warning("cannot copy the model inputs of %s: %s", session, exc)
                raise ModelInputsRefused(_COPY_FAILED) from exc
            yield work
        finally:
            with _COPY_LOCK:
                if _COPY_OWNERS.get(work) is token:
                    del _COPY_OWNERS[work]
                    shutil.rmtree(work, ignore_errors=True)


def input_path(text: str, session_dir: Path, bundle_name: str) -> str:
    session = Path(session_dir)
    roots = sorted({str(session), str(session.absolute()), str(session.resolve())}, key=len, reverse=True)
    names = "|".join(map(re.escape, (bundle_name, *WORK_INPUTS)))
    pattern = (f"(?:{'|'.join(map(re.escape, roots))})"
               f"(?=[/\\\\](?:inputs[/\\\\]|(?:{names})(?![\\w-])))")
    work = str(session.resolve() / WORK_DIR)
    return re.sub(pattern, lambda _match: work, text)


def layout_note(session_dir: Path) -> str:
    session = Path(session_dir).resolve()
    output = session / OUTPUT_DIR
    return (
        f"\n회의 입력은 {session / WORK_DIR} 에서만 읽고, 회의록은 {output}{os.sep} 에, "
        f"질문은 {output / LEGACY_QUESTIONS_FILE} 에만 쓴다. "
        f"입력 사본 경로({WORK_DIR})는 회의록과 질문에 적지 마라. "
        "참조 문서도 이 사본에서만 읽는다.")


def is_allowed_reference_file(path: object, session_dir: Path, folders: Iterable[object]) -> bool:
    """A plain file of the meeting or of a reference folder; never a link or a recording."""
    item = Path(path)
    try:
        if item.suffix.lower() in RECORDING_SUFFIXES or item.is_symlink() or not item.is_file():
            return False
        if item.stat().st_nlink > 1:
            return False
        real = item.resolve()
        return is_session_file(item, session_dir) or any(
            real.is_relative_to(Path(folder).resolve()) for folder in folders)
    except (OSError, RuntimeError, ValueError):
        return False


def _is_missing(path: object) -> bool:
    return not os.path.lexists(path)


def allowed_model_inputs(paths: Iterable[object], session_dir: Path, folders: Iterable[object] = ()) -> tuple:
    folders = tuple(folders)
    session = Path(session_dir).resolve()
    allowed = []
    for item in paths:
        path = Path(item)
        if path.suffix.lower() in RECORDING_SUFFIXES:
            continue
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved.is_relative_to(session):
            parts = resolved.relative_to(session).parts
            if not parts or (parts[0] not in (*WORK_INPUTS, OUTPUT_DIR, "inputs")):
                continue
            if parts[0] == "inputs" and any(part.startswith(".") for part in parts[1:-1]):
                continue
        if _is_missing(path) or is_allowed_reference_file(path, session, folders):
            allowed.append(item)
    return tuple(allowed)


def mention_safe_inputs(paths: Iterable[Path], session_dir: Path) -> Tuple[Path, ...]:
    session = Path(session_dir).resolve()
    roots = (Path(session_dir).absolute(), session)
    safe = []
    for item in paths:
        named = Path(item).absolute()
        inside = next((named.relative_to(root) for root in roots if named.is_relative_to(root)), None)
        path = named.resolve() if inside is None else session / inside
        name = path.name
        if inert_text(name) != name and path.is_file():
            copy = session / "inputs" / "model_copies" / inert_text(name)
            if not copy.parent.resolve().is_relative_to(session):
                continue
            try:
                data = path.read_bytes() if inside is None else read_session_bytes(path)
            except SessionFileRefused:
                continue
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.unlink(missing_ok=True)
            write_session_bytes(copy, data)
            path = copy
        safe.append(path)
    return tuple(safe)


def _output_files(session_dir: Path) -> Dict[Path, Tuple[int, int, int]]:
    session = Path(session_dir)
    candidates = []
    for parent, _dirs, names in os.walk(session / "minutes", followlinks=False):
        candidates.extend(Path(parent) / name for name in names)
    found = {}
    for path in candidates:
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.suffix in _OUTPUT_SUFFIXES:
            found[path] = (info.st_ino, info.st_mtime_ns, info.st_size)
    return found


class OutputMarks:

    def __init__(self, session_dir: Path, prompt: str):
        self._session = Path(session_dir)
        self._active = has_inert_marks(prompt)
        self._before = _output_files(self._session) if self._active else {}

    def restore_files(self) -> None:
        if not self._active:
            return
        for path, signature in _output_files(self._session).items():
            if self._before.get(path) == signature:
                continue
            try:
                text = read_session_bytes(path).decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if has_inert_marks(text):
                atomic_write_text(path, restored_text(text))

    def restore(self, text: str) -> str:
        return restored_text(text) if self._active else text


_REFERENCE_ROOT_ENVS = ("MINUTES_MARKDOWN_ROOT", "MINUTES_WIKI_ROOT", "MINUTES_REFERENCE_DIRS")
_AGENT_DIR_REFERENCES = ("wiki", "raw", "dept")


def of_another_meeting(path: object, session_dir: Path) -> bool:
    real, session = Path(path).resolve(), Path(session_dir).resolve()
    root = recordings_root(session)
    if real.is_relative_to(session) or real == root or not real.is_relative_to(root):
        return False
    top = root / real.relative_to(root).parts[0]
    return top.name.startswith(("_", ".")) or (top / "metadata.json").exists()


def _readable_folder(candidate: object, session: Path) -> Optional[Path]:
    folder = Path(str(candidate)).resolve()
    if not folder.is_dir():
        return None
    if Path.home().resolve().is_relative_to(folder) or session.is_relative_to(folder) or folder.is_relative_to(session):
        log.warning("model read access skips a folder that is too broad: %s", folder)
        return None
    if of_another_meeting(folder, session):
        log.warning("model read access skips a folder of another meeting: %s", folder)
        return None
    return folder


def _configured_folders() -> List[str]:
    return [item.strip() for name in _REFERENCE_ROOT_ENVS
            for item in os.environ.get(name, "").split(os.pathsep) if item.strip()]


def reference_folders(
    session_dir: Path, agent_dir: Path, extra: Iterable[object] = (),
) -> Tuple[Path, ...]:
    candidates = [item for item in extra if item]
    candidates += [Path(agent_dir) / name for name in _AGENT_DIR_REFERENCES]
    session = Path(session_dir).resolve()
    found = (_readable_folder(item, session) for item in (*candidates, *_configured_folders()))
    return tuple(dict.fromkeys(folder for folder in found if folder))


AGENT_COPY = "agent"
_KNOWLEDGE_COPY = "knowledge"
_COPIES_FILE = "documents.json"
COPIES_ENV = "MINUTES_DOCUMENT_COPIES"
COPIES_FILE_FROM_AGENT_COPY = f"../{_COPIES_FILE}"
_SPARE_DISK_BYTES = 200 * 1024 * 1024


def agent_copy(session_dir: Path) -> Path:
    return Path(session_dir).resolve() / WORK_DIR / AGENT_COPY


def _own_repository(folder: Path) -> None:
    """The CLIs read the instruction files of every folder up to the nearest repository."""
    for name in ("objects", "refs"):
        (folder / ".git" / name).mkdir(parents=True)
    write_session_bytes(folder / ".git" / "HEAD", b"ref: refs/heads/main\n")


def _is_glossary_store(folder: Path) -> bool:
    store = _file_id(resolve_glossary_dir())
    return store is not None and _file_id(folder) == store


def _is_page_beside_the_store(name: str) -> bool:
    return name.lower().endswith(".md")


FileId = Tuple[int, int]


def _is_hidden(path: Path, hidden_ids: Collection[FileId]) -> bool:
    return bool(hidden_ids) and any(_file_id(place) in hidden_ids for place in (path, *path.parents))


def _entries(folder: Path, hidden_ids: Collection[FileId]) -> Iterator[Path]:
    if _is_hidden(folder, hidden_ids):
        return
    for parent, dirnames, filenames in os.walk(folder, onerror=_raise_unless_unreadable):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
        if hidden_ids:
            dirnames[:] = [name for name in dirnames if _file_id(Path(parent) / name) not in hidden_ids]
            filenames = [name for name in filenames if _file_id(Path(parent) / name) not in hidden_ids]
        if _is_glossary_store(Path(parent)):
            filenames = filter(_is_page_beside_the_store, filenames)
        for name in (*dirnames, *filenames):
            if not name.startswith("."):
                yield Path(parent) / name


class ModelCopy(NamedTuple):
    """The folders and the environment an engine is started with."""

    session: Path
    work: Path
    agent: Path
    env: Dict[str, str]


class ModelDocuments:
    """The shared documents one run may read, and the place of each in the work folder of the meeting."""

    def __init__(self, session_dir: Path, agent_dir: Path, folders: Iterable[object] = (),
                 files: Iterable[object] = (), configured: bool = True, *,
                 not_for_requester: Iterable[object] = (),
                 hidden_under: Callable[[Iterable[Path]], Iterable[Path]] = lambda _folders: ()):
        self._session = Path(session_dir).resolve()
        self._work = self._session / WORK_DIR
        self.agent = agent_copy(session_dir)
        self._folders: Dict[Path, Path] = {}
        self._files: Dict[Path, Path] = {}
        self._copies: Dict[str, str] = {}
        self._shared = self._folders
        self._not_for_requester = tuple(Path(str(item)).resolve() for item in not_for_requester)
        self._hidden_under = hidden_under
        self._hidden_ids: FrozenSet[FileId] = frozenset()
        for name in (".agents/skills", *_AGENT_DIR_REFERENCES):
            self._add_folder(Path(agent_dir) / name, self.agent / name)
        for item in sorted(_configured_folders() if configured else (), key=lambda item: len(Path(item).resolve().parts)):
            self._add_folder(item)
        self._shared = dict(self._folders)
        for item in folders:
            self._add_folder(item)
        self._add_file(Path(agent_dir) / "AGENTS.md", self.agent / "AGENTS.md")
        for item in files:
            self._add_file(Path(str(item)))

    def _own_place(self, folder: Path) -> Path:
        mark = hashlib.sha256(os.fsencode(folder)).hexdigest()[:8]
        return self._work / _KNOWLEDGE_COPY / f"{folder.name[:40]}-{mark}"

    def _shared_place(self, path: Path) -> Optional[Path]:
        for folder, copy in self._shared.items():
            if path.is_relative_to(folder):
                inner = path.relative_to(folder)
                if not any(part.startswith(".") for part in inner.parts):
                    return copy / inner
        return None

    def _name(self, original: Path, resolved: Path, copy: Path) -> None:
        for spelled in (original.absolute(), resolved):
            self._copies.setdefault(str(spelled), str(copy))

    def _add_folder(self, item: object, copy: Optional[Path] = None) -> None:
        folder = _readable_folder(item, self._session)
        if folder is None:
            return
        place = self._shared_place(folder)
        if place is None:
            place = self._folders.setdefault(folder, copy or self._own_place(folder))
        self._name(Path(str(item)), folder, place)

    def _add_file(self, path: Path, copy: Optional[Path] = None) -> None:
        file = path.parent.resolve() / path.name
        if file.name.startswith(".") or file.is_relative_to(self._session) or not os.path.lexists(file):
            return
        if of_another_meeting(file, self._session):
            return
        if _is_glossary_store(file.parent) and not _is_page_beside_the_store(file.name):
            return
        place = self._shared_place(file)
        if place is None:
            place = self._files.setdefault(file, copy or self._own_place(file.parent) / file.name)
        self._name(path, file, place)

    @property
    def originals(self) -> Tuple[Path, ...]:
        return (*self._folders, *self._files, *self._not_for_requester)

    def copy_of(self, path: object) -> Path:
        path = Path(str(path)).absolute()
        for folder in (path, *path.parents):
            if str(folder) in self._copies:
                return Path(self._copies[str(folder)]) / path.relative_to(folder)
        return path

    def original_of(self, path: Path) -> Path:
        for original, copy in (*self._files.items(), *self._folders.items()):
            if path.is_relative_to(copy):
                return original / path.relative_to(copy)
        return path

    def rewrite(self, text: str, keep: Iterable[str] = ()) -> str:
        if not self._copies:
            return text
        names = "|".join(re.escape(name) for name in sorted(self._copies, key=len, reverse=True))
        pattern = "".join(f"{re.escape(item)}|" for item in keep if item)
        pattern += rf"(?<![A-Za-z0-9_./\\-])(?:{names})(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
        return re.sub(pattern, lambda match: self._copies.get(match[0], match[0]), text)

    def note(self) -> str:
        folders = "".join(f"\n- {original} → {copy}" for original, copy in self._shared.items())
        return f"\n검색 결과에 원본 경로가 나오면 사본에서 읽는다(원본 → 사본):{folders}" if folders else ""

    def environment(self, env: Mapping[str, str], *, sandboxed: bool = False) -> Dict[str, str]:
        env = {**env, COPIES_ENV: str(self._work / _COPIES_FILE)}
        if sandboxed:
            for name in (*_REFERENCE_ROOT_ENVS, "AX_WIKI_ROOT"):
                if env.get(name):
                    env[name] = os.pathsep.join(
                        str(self.copy_of(item.strip())) if item.strip() else item for item in env[name].split(os.pathsep))
        return env

    def copy(self) -> str:
        try:
            for folder in (self._work, self.agent):
                _own_repository(folder)
            self._hidden_ids = frozenset(filter(None, map(_file_id, self._hidden_under(tuple(self._folders)))))
            known, size = self._inventory()
            if size and shutil.disk_usage(self._work).free < size + _SPARE_DISK_BYTES:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            left_out: List[str] = []
            for folder, copy in self._folders.items():
                left_out += (str(Path(folder.name) / entry.parent.relative_to(folder))
                             for entry in _copy_folder(folder, copy, known, self._hidden_ids))
            for file, copy in self._files.items():
                if _is_hidden(file, self._hidden_ids):
                    continue
                copy.parent.mkdir(parents=True, exist_ok=True)
                if file.suffix.lower() not in RECORDING_SUFFIXES and not _copy_file(file, copy, known):
                    left_out.append(file.parent.name)
            atomic_write_text(self._work / _COPIES_FILE, json.dumps(self._copies, ensure_ascii=True))
        except OSError as exc:
            log.warning("cannot copy the shared documents of %s: %s", self._session, exc)
            raise ModelInputsRefused(_COPY_FAILED) from exc
        return _left_out_notice(list(dict.fromkeys(left_out)))

    def _inventory(self) -> Tuple[Set[Tuple[int, int]], int]:
        known, size = set(), 0
        entries = (entry for folder in self._folders for entry in (folder, *_entries(folder, self._hidden_ids)))
        for entry in (*entries, *(file for file in self._files if not _is_hidden(file, self._hidden_ids))):
            try:
                info = os.lstat(entry)
            except OSError:
                continue
            document = _is_document(info) and entry.suffix.lower() not in RECORDING_SUFFIXES
            if document or stat.S_ISDIR(info.st_mode):
                known.add((info.st_dev, info.st_ino))
                size += info.st_size if document else 0
        return known, size


def _is_document(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _copy_file(source: Path, target: Path, known: Set[Tuple[int, int]]) -> bool:
    try:
        opened = os.open(source, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except OSError as exc:
        log.warning("a shared document was not copied: %s", exc)
        return False
    info = os.fstat(opened)
    if not _is_document(info) or (info.st_dev, info.st_ino) not in known:
        os.close(opened)
        return False
    with os.fdopen(opened, "rb") as data, open_session_write(target) as copy:
        shutil.copyfileobj(data, copy, 1024 * 1024)
    return True


def _copy_folder(folder: Path, copy: Path, known: Set[FileId], hidden_ids: Collection[FileId], *,
                 follow_folder_links: bool = True) -> List[Path]:
    copy.mkdir(parents=True, exist_ok=True)
    left_out = []
    for entry in _entries(folder, hidden_ids):
        target = copy / entry.relative_to(folder)
        if entry.is_dir() and not entry.is_symlink():
            target.mkdir(exist_ok=True)
        elif entry.is_dir() and _file_id(entry) in known:
            if follow_folder_links:
                _copy_folder(entry, target, known, hidden_ids, follow_folder_links=False)
        elif entry.suffix.lower() in RECORDING_SUFFIXES and not entry.is_symlink():
            continue
        elif entry.suffix.lower() in RECORDING_SUFFIXES or not _copy_file(entry, target, known):
            left_out.append(entry)
    return left_out


def _left_out_notice(folders: List[str]) -> str:
    if not folders:
        return ""
    log.warning("entries of these folders were kept out of the copy: %s", folders)
    shown = ", ".join(folder.encode("utf-8", "replace").decode("utf-8") for folder in folders[:3])
    more = f" 외 {len(folders) - 3}개" if len(folders) > 3 else ""
    return (f"AI가 {shown}{more} 폴더의 일부 항목을 읽지 않았습니다. 다른 곳이나 녹음으로 이어진 연결 파일이 있습니다. "
            "필요한 자료면 원본을 그 폴더에 넣으세요.")


def _rule_path(path: PurePath) -> str:
    # Claude Code matches Windows paths as /c/..., and "//" marks a rule path as absolute.
    posix = path.as_posix()
    if path.drive[1:] == ":":
        posix = f"/{path.drive[0].lower()}{posix[2:]}"
    return f"/{posix}"


def _either_case(suffix: str) -> str:
    return "".join(f"[{char}{char.upper()}]" if char.isalpha() else char for char in suffix)


def claude_access_args(session_dir: Path) -> list:
    session = Path(session_dir).resolve()
    work, output = session / WORK_DIR, session / OUTPUT_DIR
    rules = [f"Edit({_rule_path(output)}/**)"]
    denied = [f"Edit({_rule_path(output)}/**/*{suffix})" for suffix in IMPORTABLE_SUFFIXES]
    denied.append(f"Read({_rule_path(resolve_glossary_dir(os.environ))}/{GLOSSARY_LEARNED_FILE})")
    denied += [f"Read({_rule_path(work)}/**/*{_either_case(suffix)})" for suffix in RECORDING_SUFFIXES]
    args = ["--settings", json.dumps({"permissions": {"allow": rules, "deny": denied}}, ensure_ascii=False)]
    args += ["--add-dir", str(output)]
    # No user or project settings, so none of their allow rules, hooks, imports or MCP servers.
    return args + ["--setting-sources", "", "--strict-mcp-config", "--permission-mode", "dontAsk"]


def _program_paths(command: str) -> list:
    found = shutil.which(command)
    if found is None:
        return []
    hop = Path(found).absolute()
    chain = [hop]
    while hop.is_symlink() and len(chain) < 16:
        hop = Path(os.path.normpath(hop.parent / os.readlink(hop)))
        chain.append(hop)
    chain.append(chain[-1].resolve())
    shared = {Path(item) for item in ("/", "/usr", "/usr/local", "/opt", "/opt/homebrew")}
    shared.update((Path.home(), Path.home() / ".local"))
    real = chain[-1]
    if real.parent.name == "bin" and real.parent.parent not in shared:
        return [*chain, real.parent.parent]
    return chain


def _codex_native_folder(codex_bin: str) -> list:
    """The npm package only starts a program that npm may install in a package beside it."""
    found = shutil.which(codex_bin)
    script = Path(found).resolve() if found else Path()
    if script.name != "codex.js":
        return []
    for folder in script.parent.parents:
        programs = sorted((folder / "node_modules" / "@openai").glob("codex-*/vendor/*/bin/codex"))
        if programs:
            return [program.parent.parent.resolve() for program in programs]
    return []


@functools.lru_cache(maxsize=8)
def _python_paths(command: str, python_path: str) -> Tuple[Path, ...]:
    try:
        output = subprocess.run(
            [command, "-c", "import json,sys;print(json.dumps([sys.prefix,sys.base_prefix,*sys.path]))"],
            capture_output=True, text=True, timeout=30, cwd="/",
            env=dict(os.environ, PYTHONPATH=python_path), check=True,
        ).stdout
        return tuple(Path(item) for item in json.loads(output) if item)
    except (OSError, ValueError, subprocess.SubprocessError):
        log.warning("cannot list the files the context search interpreter needs: %s", command)
        return ()


def _search_runtime_paths(search_command: str) -> list:
    try:
        parts = shlex.split(search_command)
    except ValueError:
        return []
    if not parts:
        return []
    paths = _program_paths(parts[0])
    paths += [Path(part).parent for part in parts[1:] if os.path.isabs(part) and os.path.isfile(part)]
    interpreter = shutil.which(parts[0])
    if interpreter and Path(interpreter).name.startswith("python"):
        python_path = os.pathsep.join(os.path.abspath(path)
                                     for path in os.environ.get("PYTHONPATH", "").split(os.pathsep) if path)
        paths += _python_paths(interpreter, python_path)
    # Homebrew binaries load libraries from other kegs through <prefix>/opt/<formula>/lib.
    for prefix in (Path("/opt/homebrew"), Path("/usr/local")):
        if any(path.resolve().is_relative_to(prefix / "Cellar") for path in paths):
            paths += [prefix / "Cellar", prefix / "opt", prefix / "lib"]
    return paths


def _codex_env_policy() -> Tuple[str, ...]:
    """Codex's own filter drops every KEY, SECRET and TOKEN name, including the ones passed on purpose."""
    passed = set(os.environ.get(ENV_PASS_NAME, "").replace(",", " ").split())
    if not passed:
        return ("shell_environment_policy.ignore_default_excludes=false",)
    words = ("KEY", "SECRET", "TOKEN")
    hidden = {name for name in os.environ if any(word in name.upper() for word in words)}
    hidden |= {f"{prefix}*{word}*" for prefix in (*_MODEL_PREFIXES, "AWS_", "GOOGLE_") for word in words}
    return (
        "shell_environment_policy.ignore_default_excludes=true",
        f"shell_environment_policy.exclude={json.dumps(sorted(hidden - passed))}",
    )


_CODEX_MINIMAL_LINUX_FOLDERS = tuple(Path(item) for item in (
    "/bin", "/sbin", "/usr", "/etc", "/lib", "/lib64", "/nix/store", "/run/current-system/sw"))


def codex_access_args(
    session_dir: Path, originals: Iterable[Path], codex_bin: str, search_command: str,
) -> list:
    session = Path(session_dir).resolve()
    work, output = session / WORK_DIR, session / OUTPUT_DIR
    home = Path.home().resolve()
    readable = _program_paths(codex_bin) + _codex_native_folder(codex_bin)
    readable += _search_runtime_paths(search_command)
    granted = {}
    for path in readable:
        path = Path(path).absolute()
        real = path.resolve()
        if path.exists() and not (home.is_relative_to(real) or session.is_relative_to(real)):
            granted[path] = granted[real] = None
    opened = [path for path in granted if path.is_dir()]
    if sys.platform.startswith("linux"):
        opened += _CODEX_MINIMAL_LINUX_FOLDERS
    # bubblewrap follows a link at a mount point and fails if its target is missing in the new root, as with absolute links.
    rules = {":minimal": "read"}
    shell = []
    if sys.platform == "darwin":
        # On macOS :minimal lets commands read and write these two shared folders.
        rules.update({"/private/tmp": "deny", "/private/var/tmp": "deny"})
        # zsh here-documents follow TMPPREFIX and default to /tmp; /bin/bash 3.2 cannot be redirected.
        scratch = {"TMPDIR": str(output), "TMPPREFIX": str(output / ".zsh")}
        shell = [f"shell_environment_policy.set.{name}={json.dumps(value, ensure_ascii=False)}"
                 for name, value in scratch.items()]
    rules.update(
        (str(path), "read") for path in granted
        if not any(path != folder and path.is_relative_to(folder) for folder in opened)
    )
    originals_beside_programs = [path for path in originals if any(path.is_relative_to(folder) for folder in opened)]
    rules.update((str(path), "deny") for path in originals_beside_programs if str(path) not in rules)
    rules[str(work)] = "read"
    rules[str(output)] = "write"
    rules.update((f"{work}/**/*{_either_case(suffix)}", "deny") for suffix in RECORDING_SUFFIXES)
    table = ", ".join(
        f"{json.dumps(path, ensure_ascii=False)}={json.dumps(access)}" for path, access in rules.items()
    )
    settings = (
        'default_permissions="minutes"',
        f"permissions.minutes.filesystem={{{table}}}",
        # A login shell would reorder PATH and pick an interpreter the profile cannot read.
        "allow_login_shell=false",
        'shell_environment_policy.inherit="all"',
        *_codex_env_policy(),
        *shell,
    )
    return [arg for setting in settings for arg in ("-c", setting)]


_SECRET_NAME = re.compile(
    r"(?:^|_)(?:API_?KEY|ACCESS_KEY|PRIVATE_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIALS|DSN)(?:_|$)|^PGPASS|DATABASE_URL$"
)
_MODEL_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "OPENAI_", "CODEX_", "OPENCODE_")
_NEVER_FOR_MODELS = ("OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD")
ENV_PASS_NAME = "MINUTES_MODEL_ENV_PASS"
_RUNTIME_NAMES = frozenset((
    "PATH", "HOME", "USER", "USERNAME", "LOGNAME", "SHELL", "LANG", "TZ", "TERM", "TMPDIR", "TMP", "TEMP",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "PYTHONSAFEPATH", "PYTHONPATH", "MAX_THINKING_TOKENS",
    "AX_REPO_ROOT", "AX_ENGINE_ROOT", "AX_WIKI_ROOT", "AX_CACHE_HOME", "AX_STATE_HOME", "AX_WIKI_RUNTIME_DIR",
    "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "WINDIR", "PATHEXT", "HOMEDRIVE", "HOMEPATH",
))
_RUNTIME_PREFIXES = ("LC_", "XDG_")


def model_env(env: Mapping[str, str], models: Iterable[str] = ()) -> Dict[str, str]:
    prefixes = list(_MODEL_PREFIXES)
    if env.get("CLAUDE_CODE_USE_BEDROCK"):
        prefixes.append("AWS_")
    if env.get("CLAUDE_CODE_USE_VERTEX"):
        prefixes.append("GOOGLE_")
    named = set(env.get(ENV_PASS_NAME, "").replace(",", " ").split())
    for model in models:
        provider, separator, _ = str(model).partition("/")
        if separator:
            named.add(f"{provider.upper().replace('-', '_')}_API_KEY")
            if provider == "google":
                named.update(("GEMINI_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"))
    def allowed(name: str) -> bool:
        if name in named or name in _RUNTIME_NAMES or name.startswith((*prefixes, *_RUNTIME_PREFIXES)):
            return True
        return name.startswith("MINUTES_") and not _SECRET_NAME.search(name)

    return {name: value for name, value in env.items() if name not in _NEVER_FOR_MODELS and allowed(name)}
