"""원자적 파일 저장.

임시 파일에 쓰고 os.replace로 교체하는 절차를 한 곳에 둔다.
"""
from __future__ import annotations

import errno
import io
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

# ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION: MoveFileExW refuses a target another handle holds open.
_HELD_OPEN_WINERRORS = (5, 32)
_REPLACE_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.4)


def _retry_replace(replace) -> None:
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            replace()
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in _HELD_OPEN_WINERRORS:
                raise
        time.sleep(delay)
    replace()


def _replace(source, target) -> None:
    _retry_replace(lambda: os.replace(source, target))


def copy_file(source, target) -> None:
    """Copy one regular file without following a symlink, preserving its metadata."""
    shutil.copy2(source, target, follow_symlinks=False)


def atomic_write_bytes(
    path,
    data: bytes,
    *,
    fsync_dir: bool = False,
    refuse_symlink: bool = False,
    keep_mode: bool = False,
    temporary_dir: Path | None = None,
) -> None:
    """임시 파일에 쓴 뒤 원자적으로 교체한다."""
    path = Path(path)
    require_session_folders(path, create=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    if refuse_symlink and path.is_symlink():
        raise ValueError("refuse symlink output")
    if keep_mode:
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            mode = 0o644
    else:
        mode = None
    # mkstemp의 0600 권한을 느슨하게 만들지 않는다. fd 닫기는 os.fdopen 컨텍스트에만
    # 맡긴다 — 예외 경로의 os.close(fd)는 다중 스레드 서버에서 재사용된 다른 파일을 닫는다.
    fd, tmp = tempfile.mkstemp(dir=temporary_dir or path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        _replace(tmp, path)
        if fsync_dir and os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def append_line(path, text: str) -> None:
    """Append one line to a log that only grows, readable by its owner alone."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "ab") as stream:
        stream.write((text + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


def create_private_file(path: Path, *, dir_fd: int | None):
    fd = os.open(path if dir_fd is None else path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                 getattr(os, "O_BINARY", 0), 0o600, dir_fd=dir_fd)
    return os.fdopen(fd, "wb")


def atomic_write_text(path, text: str, *, dir_fd: int | None = None, **kwargs) -> None:
    """텍스트를 utf-8으로 부호화해 원자적으로 쓴다."""
    if dir_fd is None:
        atomic_write_bytes(path, text.encode("utf-8"), **kwargs)
        return
    if kwargs:
        raise ValueError("unsupported options for a pinned directory")
    temporary = Path(f".{os.urandom(16).hex()}.tmp")
    stream = create_private_file(temporary, dir_fd=dir_fd)
    try:
        with stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary.name, Path(path).name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temporary.name, dir_fd=dir_fd)
        raise
    os.fsync(dir_fd)


def atomic_write_secret(path: Path, text: str) -> None:
    try:
        if path.lstat().st_nlink != 1:
            raise ValueError("refuse to replace a linked secret")
    except FileNotFoundError:
        pass
    atomic_write_text(path, text, refuse_symlink=True, fsync_dir=True)


class LocalDataBusy(OSError):
    pass


def local_data_lock(data: Path):
    return exclusive_file_lock(data / "lock")


@contextmanager
def exclusive_file_lock(path: Path):
    if os.name == "nt":
        import _winapi

        open_always = 4
        try:
            handle = _winapi.CreateFile(
                str(path), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
                0, 0, open_always, 0, 0,
            )
        except OSError as exc:
            if exc.winerror in (32, 33):
                raise LocalDataBusy(exc.errno, exc.strerror) from exc
            raise
        try:
            yield handle
        finally:
            _winapi.CloseHandle(handle)
        return

    import fcntl

    with path.open("a") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise LocalDataBusy(exc.errno, exc.strerror) from exc
            raise
        yield guard.fileno()


@contextmanager
def inherited_handles(handles: tuple[int, ...]):
    if not handles:
        yield {}
        return
    if os.name != "nt":
        yield {"pass_fds": handles}
        return

    import _winapi

    process = _winapi.GetCurrentProcess()
    with ExitStack() as stack:
        duplicates = []
        for handle in handles:
            copy = _winapi.DuplicateHandle(process, handle, process, 0, True, _winapi.DUPLICATE_SAME_ACCESS)
            stack.callback(_winapi.CloseHandle, copy)
            duplicates.append(copy)
        yield {"startupinfo": subprocess.STARTUPINFO(lpAttributeList={"handle_list": duplicates})}


class SessionFileRefused(OSError):
    pass


_SESSION_TAIL = re.compile(
    r"/((?:inputs(?:/(?:attachments|attachment_text|model_copies|\.attachment-staging))?"
    r"|minutes(?:/v\d+(?:/(?:trace|hwpx))?)?|ingest(?:/[^/]+)?|superseded(?:/[^/]+)?|derived(?:/[^/]+\.work)?"
    r"|(?:\.transcribe_chunks|\.pretranscribe)(?:/[^/]+){0,2}|\.(?:merge|recovery)-[^/]+"
    r"|chat|collab|chunks|playback|logs|highlights|\.attachment-staging|\.transcript-publication)/[^/]+)$"
)
_PUBLICATION = ".transcript-publication"
_PUBLISHED = ("meeting_input_bundle.md", "transcription_bundle.json", "metadata.json")
_WALK_BY_FD = os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW")


def _within_session(path: Path) -> tuple:
    match = _SESSION_TAIL.search(path.as_posix())
    parts = tuple(match.group(1).split("/")) if match else (path.name,)
    return path.parents[len(parts) - 1], parts


def _publication_twin(parts: tuple) -> tuple | None:
    if parts[-1] not in _PUBLISHED:
        return None
    if len(parts) == 1:
        return (_PUBLICATION, parts[0])
    return parts[1:] if parts[:-1] == (_PUBLICATION,) else None


def _accept(info, parts: tuple, lstat_within) -> bool:
    if not stat.S_ISREG(info.st_mode):
        return False
    if info.st_nlink == 1:
        return True
    twin = _publication_twin(parts)
    if info.st_nlink != 2 or twin is None:
        return False
    try:
        return os.path.samestat(info, lstat_within(twin))
    except OSError:
        return False


def _open_by_walk(path: Path, root: Path, parts: tuple) -> int:
    folders = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    opened = [os.open(root, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for part in parts[:-1]:
            opened.append(os.open(part, folders, dir_fd=opened[-1]))
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=opened[-1])
        base = opened[0]

        def lstat_within(names):
            return os.stat(os.path.join(*names), dir_fd=base, follow_symlinks=False)

        if not _accept(os.fstat(fd), parts, lstat_within):
            os.close(fd)
            raise SessionFileRefused(f"not a plain session file: {path.name}")
        return fd
    finally:
        for folder in opened:
            os.close(folder)


def _open_by_check(path: Path, root: Path, parts: tuple) -> int:
    def chain():
        current, infos = root, []
        for part in parts:
            current = current / part
            info = os.lstat(current)
            reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            if stat.S_ISLNK(info.st_mode) or reparse:
                raise SessionFileRefused(f"not a plain session file: {path.name}")
            infos.append((info.st_dev, info.st_ino))
        return infos

    before = chain()
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(fd)
        if (chain() != before or (info.st_dev, info.st_ino) != before[-1]
                or not _accept(info, parts, lambda names: os.lstat(root.joinpath(*names)))):
            raise SessionFileRefused(f"not a plain session file: {path.name}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_session_file(path, *, session_root: Path | None = None):
    path = Path(os.path.abspath(path))
    if session_root is None:
        root, parts = _within_session(path)
    else:
        root = Path(os.path.abspath(session_root))
        parts = path.relative_to(root).parts
        if not parts or ".." in parts:
            raise SessionFileRefused(f"not a plain session file: {path.name}")
    opener = _open_by_walk if _WALK_BY_FD else _open_by_check

    def guarded(_file, _flags) -> int:
        try:
            return opener(path, root, parts)
        except (FileNotFoundError, PermissionError, SessionFileRefused):
            raise
        except OSError as error:
            raise SessionFileRefused(f"not a plain session file: {path.name}") from error

    return open(path, "rb", opener=guarded)


class _SessionFile(type(Path())):

    def open(self, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        stream = open_session_file(self)
        return stream if "b" in mode else io.TextIOWrapper(stream, encoding=encoding, errors=errors, newline=newline)


def read_session_bytes(path, *, session_root: Path | None = None) -> bytes:
    with open_session_file(path, session_root=session_root) as stream:
        return stream.read()


def read_session_text(path, encoding: str = "utf-8", errors: str = "strict") -> str:
    return _SessionFile(path).read_text(encoding=encoding, errors=errors)


def _is_link(info) -> bool:
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(info.st_mode) or bool(reparse)


def remove_folder(folder: Path, marker: str, before_marker=lambda: None) -> None:
    """Remove `folder`; `marker`, the file that says whose it is, goes last.

    `before_marker` runs once only the marker is left, so whatever stops earlier leaves the folder findable.
    """
    if _is_link(os.lstat(folder)):
        raise OSError("refusing to remove a linked folder")
    for name in os.listdir(folder):
        if name == marker:
            continue
        child = folder / name
        info = os.lstat(child)
        if stat.S_ISDIR(info.st_mode) and not _is_link(info):
            shutil.rmtree(child)
        else:
            os.unlink(child)
    before_marker()
    shutil.rmtree(folder)


@contextmanager
def _folder_of(path: Path, create: bool):
    root, parts = _within_session(path)
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    refused = SessionFileRefused(f"not a plain session folder: {path.parent.name}")
    if not _WALK_BY_FD:
        current = root
        for part in parts[:-1]:
            current = current / part
            if create:
                current.mkdir(mode=0o700, exist_ok=True)
            info = os.lstat(current)
            if _is_link(info) or not stat.S_ISDIR(info.st_mode):
                raise refused
        yield None, str(path)
        return
    opened = [os.open(root, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for part in parts[:-1]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=opened[-1])
                except FileExistsError:
                    pass
            try:
                opened.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=opened[-1]))
            except FileNotFoundError:
                raise
            except OSError as error:
                raise refused from error
        yield opened[-1], parts[-1]
    finally:
        for folder in opened:
            os.close(folder)


def require_session_folders(path, *, create: bool = False) -> None:
    path = Path(os.path.abspath(path))
    if len(_within_session(path)[1]) == 1:
        return
    try:
        with _folder_of(path, create):
            pass
    except FileNotFoundError:
        if create:
            raise


def clear_for_writing(path) -> None:
    path = Path(os.path.abspath(path))
    with _folder_of(path, True) as (folder, name):
        try:
            os.unlink(name, dir_fd=folder)
        except FileNotFoundError:
            pass


class _SessionOverwrite:
    def __init__(self, transaction):
        self._stream, self._close_stream = transaction.__enter__()
        self._transaction = transaction
        self._context_depth = 0

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._stream)

    def __enter__(self):
        if self.closed:
            raise ValueError("I/O operation on closed file")
        self._context_depth += 1
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self._context_depth:
            self._context_depth -= 1
        if self._context_depth and exc_type is None:
            self.close()
        else:
            self._finish(exc_type, exc, traceback)

    def _finish(self, exc_type, exc, traceback):
        transaction = self._transaction
        self._transaction = None
        if transaction is not None:
            transaction.__exit__(exc_type, exc, traceback)

    @property
    def closed(self):
        return self._transaction is None or self._stream.closed

    def close(self):
        if self._context_depth:
            if not self.closed:
                self._perform(self._close_stream)
        else:
            self._finish(None, None, None)

    def _perform(self, operation, *args):
        try:
            return operation(*args)
        except BaseException as error:
            self._finish(type(error), error, error.__traceback__)
            raise

    def write(self, data):
        return self._perform(self._stream.write, data)

    def writelines(self, lines):
        return self._perform(self._stream.writelines, lines)

    def flush(self):
        return self._perform(self._stream.flush)

    def seek(self, offset, whence=os.SEEK_SET):
        return self._perform(self._stream.seek, offset, whence)

    def truncate(self, size=None):
        return self._perform(self._stream.truncate, size)


def _pin_windows_write_parent(root: Path, folders: tuple, stack: ExitStack, refused):
    import _winapi
    import msvcrt

    share_read_write = 0x3
    open_directory = 0x02000000
    open_reparse_point = 0x00200000
    for length in range(len(folders) + 1):
        current = root.joinpath(*folders[:length])
        handle = _winapi.CreateFile(
            str(current), _winapi.GENERIC_READ, share_read_write, 0,
            _winapi.OPEN_EXISTING, open_directory | open_reparse_point, 0,
        )
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise
        stack.callback(os.close, fd)
        info = os.lstat(current)
        if _is_link(info) or not stat.S_ISDIR(info.st_mode) or not os.path.samestat(info, os.fstat(fd)):
            raise refused


def _discard_windows_readonly_temporary(path, owned):
    import _winapi
    import ctypes
    import msvcrt
    from ctypes import wintypes

    delete_access = 0x00010000
    share_read_write = 0x3
    open_reparse_point = 0x00200000
    handle = _winapi.CreateFile(
        path, _winapi.GENERIC_READ | delete_access, share_read_write, 0,
        _winapi.OPEN_EXISTING, open_reparse_point, 0,
    )
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or _is_link(info) or not os.path.samestat(info, owned)
                or not info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
            return
        file_disposition_info_ex = 21
        delete, posix_semantics, ignore_readonly_attribute = 0x1, 0x2, 0x10
        disposition = wintypes.DWORD(delete | posix_semantics | ignore_readonly_attribute)
        set_info = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
        set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        set_info.restype = wintypes.BOOL
        if not set_info(handle, file_disposition_info_ex, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        os.close(fd)


@contextmanager
def _session_overwrite(path, mode, flags, text, refused):
    with ExitStack() as stack:
        folder, name = stack.enter_context(_folder_of(path, True))
        root, parts = _within_session(path)
        if folder is None:
            root = root.resolve(strict=True)
            if os.name == "nt":
                _pin_windows_write_parent(root, parts[:-1], stack, refused)
            name = str(root.joinpath(*parts))
        parent = os.fstat(folder) if folder is not None else os.lstat(Path(name).parent)
        temporary_name = f".{path.name[:56]}.{os.urandom(8).hex()}.tmp"
        temporary = temporary_name if folder is not None else str(Path(name).with_name(temporary_name))
        owned = None

        def same_parent():
            info = os.stat(path.parent, follow_symlinks=len(parts) == 1)
            return stat.S_ISDIR(info.st_mode) and not _is_link(info) and os.path.samestat(info, parent)

        def owned_temporary(*, single_link=False):
            info = os.stat(temporary, dir_fd=folder, follow_symlinks=False)
            return (stat.S_ISREG(info.st_mode) and not _is_link(info) and os.path.samestat(info, owned)
                    and (not single_link or info.st_nlink == 1))

        def create(_file, _flags):
            nonlocal owned
            if not same_parent():
                raise refused
            try:
                target = os.stat(name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                target = None
            if target is not None and not _is_link(target) and stat.S_ISDIR(target.st_mode):
                raise IsADirectoryError(errno.EISDIR, "Is a directory", path)
            fd = os.open(temporary, flags, 0o600, dir_fd=folder)
            try:
                owned = os.fstat(fd)
                if not owned_temporary(single_link=True):
                    raise refused
                if target is not None and stat.S_ISREG(target.st_mode) and hasattr(os, "fchmod"):
                    os.fchmod(fd, stat.S_IMODE(target.st_mode) & 0o600)
            except BaseException:
                os.close(fd)
                raise
            return fd

        def publish():
            if not same_parent() or not owned_temporary(single_link=True):
                raise refused
            if folder is None:
                os.replace(temporary, name)
            else:
                os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)

        try:
            stream = open(path, mode, opener=create, **text)
            sealed = False

            def close_stream():
                nonlocal sealed
                if not sealed:
                    stream.flush()
                    os.fsync(stream.fileno())
                    stream.close()
                    sealed = True

            try:
                yield stream, close_stream
                close_stream()
            except BaseException:
                with suppress(Exception):
                    if not stream.closed:
                        stream.close()
                raise
            _retry_replace(publish)
            owned = None
        finally:
            if owned is not None:
                with suppress(OSError):
                    if (folder is not None or os.name == "nt" or same_parent()) and owned_temporary():
                        try:
                            os.unlink(temporary, dir_fd=folder)
                        except PermissionError:
                            if os.name == "nt":
                                _discard_windows_readonly_temporary(temporary, owned)


def open_session_write(path, mode: str = "wb", *, encoding: str | None = None, errors: str | None = None):
    path = Path(os.path.abspath(path))
    binary = "b" in mode
    update = "+" in mode
    base = mode.replace("b", "").replace("+", "")
    flags = os.O_RDWR if update else os.O_WRONLY
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= {"w": os.O_CREAT | os.O_EXCL, "a": os.O_CREAT | os.O_APPEND, "r": 0}[base]
    refused = SessionFileRefused(f"not a plain session file: {path.name}")
    text = {} if binary else {"encoding": encoding or "utf-8", "errors": errors}
    if base == "w":
        return _SessionOverwrite(_session_overwrite(path, mode, flags, text, refused))

    def guarded(_file, _flags) -> int:
        with _folder_of(path, base != "r") as (folder, name):
            if not _WALK_BY_FD and os.path.lexists(name) and _is_link(os.lstat(name)):
                raise refused
            try:
                fd = os.open(name, flags, 0o600, dir_fd=folder)
            except (FileNotFoundError, PermissionError):
                raise
            except OSError as error:
                raise refused from error
            try:
                root, parts = _within_session(path)
                if not _accept(os.fstat(fd), parts, lambda names: os.lstat(root.joinpath(*names))):
                    raise refused
            except BaseException:
                os.close(fd)
                raise
        return fd

    return open(path, mode, opener=guarded, **text)


def write_session_bytes(path, data: bytes) -> None:
    path = Path(os.path.abspath(path))
    temporary = path.with_name(f".{path.name[:80]}.{os.urandom(8).hex()}.tmp")
    try:
        with open_session_write(temporary, "wb") as stream:
            stream.write(data)
        try:
            info = os.lstat(path)
            if stat.S_ISREG(info.st_mode):
                os.chmod(temporary, stat.S_IMODE(info.st_mode) & 0o600)
        except FileNotFoundError:
            pass
        _replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_session_text(path, text: str, encoding: str = "utf-8") -> None:
    write_session_bytes(path, text.encode(encoding))


def make_private_folder(beside, prefix: str) -> Path:
    root = _within_session(Path(os.path.abspath(beside)))[0]
    try:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=root.parent))
    except PermissionError:
        state = Path.home() / ".local" / "state" / "realminute" / "work"
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=prefix, dir=state))


@contextmanager
def session_output(path):
    path = Path(os.path.abspath(path))
    clear_for_writing(path)
    private = make_private_folder(path, ".ax-output-")
    try:
        produced = private / path.name
        yield produced
        if os.path.lexists(produced):
            with open_session_file(produced) as source, open_session_write(path, "wb") as target:
                shutil.copyfileobj(source, target)
    finally:
        shutil.rmtree(private, ignore_errors=True)
