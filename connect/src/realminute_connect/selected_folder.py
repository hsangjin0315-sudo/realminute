from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable

from .convert import MEETING_MARK, RECORD_NAME, _write

HANGUL = (".hwp", ".hwpx")
_DOCUMENTS = (".md", *HANGUL)
log = logging.getLogger(__name__)

_EXCLUDED_MARKERS = (MEETING_MARK, RECORD_NAME)


class SourceUnreachable(OSError):
    pass


def _component(name: str) -> bool:
    return (name not in ("", ".", "..") and "\x00" not in name
            and (os.name != "nt" or not any(c in name for c in ":\\") and not name.endswith((" ", "."))))


if os.name == "nt":
    import ctypes as ct
    import msvcrt
    from ctypes import wintypes as win

    _kernel = ct.WinDLL("kernel32", use_last_error=True)
    _GENERIC_READ = 0x80000000
    _FILE_SHARE_WITHOUT_DELETE = 0x00000003
    _OPEN_EXISTING = 3
    _OPEN_REPARSE_POINT = 0x00200000
    _BACKUP_SEMANTICS = 0x02000000
    _LOCAL_DRIVES = (2, 3)

    class _FileInfo(ct.Structure):
        _fields_ = [
            ("attributes", win.DWORD), ("created", win.FILETIME), ("accessed", win.FILETIME),
            ("written", win.FILETIME), ("volume", win.DWORD), ("size_high", win.DWORD),
            ("size_low", win.DWORD), ("links", win.DWORD), ("index_high", win.DWORD),
            ("index_low", win.DWORD),
        ]

    _create = _kernel.CreateFileW
    _create.argtypes = [win.LPCWSTR, win.DWORD, win.DWORD, win.LPVOID, win.DWORD, win.DWORD, win.HANDLE]
    _create.restype = win.HANDLE
    _close = _kernel.CloseHandle
    _close.argtypes = [win.HANDLE]
    _info = _kernel.GetFileInformationByHandle
    _info.argtypes = [win.HANDLE, ct.POINTER(_FileInfo)]
    _volume = _kernel.GetVolumeInformationByHandleW
    _volume.argtypes = [win.HANDLE, win.LPWSTR, win.DWORD, win.LPDWORD, win.LPDWORD,
                        win.LPDWORD, win.LPWSTR, win.DWORD]
    _drive = _kernel.GetDriveTypeW
    _drive.argtypes = [win.LPCWSTR]

    def _windows_info(handle: int) -> _FileInfo:
        result = _FileInfo()
        if not _info(handle, ct.byref(result)):
            raise ct.WinError(ct.get_last_error())
        return result

    def _windows_time(time: win.FILETIME) -> int:
        return (time.dwHighDateTime << 32) | time.dwLowDateTime

    def _open(path: Path, parent: int | None, *, directory: bool) -> int:
        if parent is None and _drive(path.anchor) not in _LOCAL_DRIVES:
            raise SourceUnreachable()
        handle = _create(str(path), _GENERIC_READ, _FILE_SHARE_WITHOUT_DELETE, None, _OPEN_EXISTING,
                         _OPEN_REPARSE_POINT | _BACKUP_SEMANTICS, None)
        if handle == ct.c_void_p(-1).value:
            raise ct.WinError(ct.get_last_error())
        try:
            info = _windows_info(handle)
            if (info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory):
                raise OSError()
            if not directory and info.links != 1:
                raise OSError()
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close(handle)
            raise

    def _identity(fd: int) -> tuple:
        info = _windows_info(msvcrt.get_osfhandle(fd))
        return (info.volume, (info.index_high << 32) | info.index_low, _windows_time(info.created))

    def _signature(fd: int) -> tuple:
        info = _windows_info(msvcrt.get_osfhandle(fd))
        return (_identity(fd), _windows_time(info.written), (info.size_high << 32) | info.size_low)

    def _marker(fd: int) -> list:
        fs = ct.create_unicode_buffer(16)
        if (not _volume(msvcrt.get_osfhandle(fd), None, 0, None, None, None, fs, len(fs))
                or fs.value != "NTFS"):
            raise SourceUnreachable()
        return list(_identity(fd))

    def _names(path: Path, fd: int) -> list[str]:
        return os.listdir(path)

    def _entry(path: Path, fd: int, name: str) -> os.stat_result:
        return (path / name).lstat()

    def _excluded(path: Path, fd: int) -> bool:
        for name in _EXCLUDED_MARKERS:
            try:
                (path / name).lstat()
            except FileNotFoundError:
                continue
            return True
        return False

else:
    def _open(path: Path, parent: int | None, *, directory: bool) -> int:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if directory:
            flags |= os.O_DIRECTORY
        fd = os.open(path if parent is None else path.name, flags, dir_fd=parent)
        if not directory:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                os.close(fd)
                raise OSError()
        return fd

    def _identity(fd: int) -> tuple:
        info = os.fstat(fd)
        return (info.st_dev, info.st_ino, getattr(info, "st_birthtime", 0))

    def _signature(fd: int) -> tuple:
        info = os.fstat(fd)
        return (_identity(fd), info.st_mtime_ns, info.st_ctime_ns, info.st_size)

    if sys.platform == "darwin":
        import ctypes as ct
        import struct

        _ATTR_VOL_INFO = 0x80000000
        _ATTR_VOL_UUID = 0x00040000
        _ATTR_VOL_CAPABILITIES = 0x00020000
        _PERSISTENT_OBJECT_IDS = 0x00000001
        _NO_ROOT_TIMES = 0x00000020
        _attributes = struct.pack("@HHIIIII", 5, 0, 0,
                                  _ATTR_VOL_INFO | _ATTR_VOL_UUID | _ATTR_VOL_CAPABILITIES, 0, 0, 0)
        _get_attributes = ct.CDLL(None, use_errno=True).fgetattrlist
        _get_attributes.argtypes = [ct.c_int, ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_ulong]

        def _marker(fd: int) -> list:
            result = ct.create_string_buffer(52)
            if _get_attributes(fd, _attributes, result, len(result), 0):
                raise SourceUnreachable()
            length, capabilities, _, _, _, valid, _, _, _ = struct.unpack_from("=9I", result.raw)
            uuid = result.raw[36:]
            if (length != len(result) or not any(uuid)
                    or not capabilities & valid & _PERSISTENT_OBJECT_IDS or capabilities & _NO_ROOT_TIMES):
                raise SourceUnreachable()
            _, inode, created = _identity(fd)
            return [uuid.hex(), inode, created]
    else:
        def _marker(fd: int) -> list:
            return list(_identity(fd))

    def _names(path: Path, fd: int) -> list[str]:
        return os.listdir(fd)

    def _entry(path: Path, fd: int, name: str) -> os.stat_result:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)

    def _excluded(path: Path, fd: int) -> bool:
        for name in _EXCLUDED_MARKERS:
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return True
        return False


def _directory(stack: ExitStack, path: Path, parent: int | None) -> int:
    fd = _open(path, parent, directory=True)
    stack.callback(os.close, fd)
    if _excluded(path, fd):
        raise OSError()
    return fd


def _root(stack: ExitStack, path: Path) -> int:
    if not path.is_absolute() or not all(_component(part) for part in path.parts[1:]):
        raise SourceUnreachable()
    fd = None
    for directory in (*reversed(path.parents), path):
        fd = _directory(stack, directory, fd)
    return fd


def folder_marker(path: Path) -> list:
    with ExitStack() as stack:
        fd = _root(stack, path)
        marker = _marker(fd)
        if not all(marker):
            raise SourceUnreachable()
        _names(path, fd)
        return marker


def clear_conversions(folder: Path) -> None:
    store = folder / "converted"
    if not store.is_dir() or Path(os.path.realpath(store)) != store:
        return
    for entry in store.iterdir():
        if re.fullmatch(r"[0-9a-f]{32}-[0-9a-f]{64}", entry.name):
            entry.unlink(missing_ok=True)
    if not any(store.iterdir()):
        store.rmdir()


class SelectedFolder:
    def __init__(self, root: Path, settings: Path, selection: str):
        self.root = root
        self.settings = settings
        self.selection = selection
        self.partial = False
        self.converted = settings.parent / "converted"
        self._prefix = hashlib.sha256(selection.encode()).hexdigest()[:32] + "-"

    @contextmanager
    def _directory(self, parts: tuple[str, ...] = ()):
        with ExitStack() as stack:
            try:
                saved = json.loads(self.settings.read_text(encoding="utf-8"))
                marker = saved["marker"]
                if (saved["selection"] != self.selection or saved["folder"] != str(self.root)
                        or not isinstance(marker, list) or len(marker) != 3 or not all(marker)):
                    raise SourceUnreachable()
                fd = _root(stack, self.root)
                if _marker(fd) != marker:
                    raise SourceUnreachable()
            except (ValueError, KeyError, TypeError, OSError) as exc:
                self._discard_conversions()
                raise SourceUnreachable() from exc
            path = self.root
            device = _identity(fd)[0]
            for name in parts:
                path /= name
                fd = _directory(stack, path, fd)
                if _identity(fd)[0] != device:
                    raise OSError()
            yield path, fd

    def available(self) -> bool:
        try:
            with self._directory() as (path, fd):
                _names(path, fd)
        except SourceUnreachable:
            return False
        except OSError:
            self._discard_conversions()
            return False
        return True

    def _cache_path(self, path: Path) -> Path:
        rel = path.relative_to(self.root).as_posix()
        return self.converted / (self._prefix + hashlib.sha256(os.fsencode(rel)).hexdigest())

    def _check_store(self) -> None:
        if Path(os.path.realpath(self.converted)) != self.converted:
            raise OSError("redirected conversion store")

    def _entries(self) -> set[Path]:
        try:
            self._check_store()
            return set(self.converted.glob(self._prefix + "?" * 64))
        except OSError:
            return set()

    def _discard(self, target: Path) -> None:
        try:
            self._check_store()
            target.unlink(missing_ok=True)
        except OSError:
            log.warning("could not remove an unconfirmed conversion")

    def _discard_conversions(self) -> None:
        for target in self._entries():
            self._discard(target)

    def markdown_paths(self):
        stale = self._entries()
        self.partial = False
        for path in self._paths():
            if path.suffix.lower() in HANGUL:
                stale.discard(self._cache_path(path))
            yield path
        for target in stale:
            self._discard(target)

    def _paths(self):
        pending = [()]
        while pending:
            parts = pending.pop()
            try:
                with self._directory(parts) as (directory, fd):
                    names = sorted(_names(directory, fd))
                    for name in names:
                        if name.startswith((".", "~$")) or not _component(name):
                            continue
                        try:
                            info = _entry(directory, fd, name)
                        except OSError:
                            self.partial = True
                            continue
                        path = directory / name
                        reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        if stat.S_ISDIR(info.st_mode) and not reparse:
                            pending.append((*parts, name))
                        elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in _DOCUMENTS:
                            yield path
            except SourceUnreachable:
                raise
            except OSError:
                self.partial = True
                if not parts:
                    self._discard_conversions()
                    raise SourceUnreachable() from None
                continue

    @contextmanager
    def _file(self, parts: tuple[str, ...]):
        with self._directory(parts[:-1]) as (directory, parent):
            path = directory / parts[-1]
            with ExitStack() as stack:
                fd = _open(path, parent, directory=False)
                stack.callback(os.close, fd)
                if _identity(fd)[0] != _identity(parent)[0]:
                    raise OSError()
                yield fd

    def _confirm(self, parts: tuple[str, ...], expected: tuple) -> None:
        with self._file(parts) as current:
            if _signature(current) != expected:
                raise OSError("document changed")

    def read_markdown(self, path: Path, *, render: Callable[[str, bytes], bytes] | None = None) -> bytes:
        try:
            parts = path.relative_to(self.root).parts
        except ValueError:
            raise OSError() from None
        if (not parts or path.suffix.lower() not in _DOCUMENTS
                or any(not _component(part) or part.startswith((".", "~$")) for part in parts)):
            raise OSError()
        target = self._cache_path(path) if path.suffix.lower() in HANGUL else None
        try:
            with self._file(parts) as fd:
                expected = _signature(fd)
                with os.fdopen(os.dup(fd), "rb") as file:
                    raw = file.read()
                self._confirm(parts, expected)
        except OSError:
            if target is not None:
                self._discard(target)
            raise
        if target is None:
            return raw

        self._check_store()
        key = target.name.encode() + hashlib.sha256(raw).digest()
        try:
            with os.fdopen(_open(target, None, directory=False), "rb") as cached:
                digest, text = cached.read(32), cached.read()
            if digest != hashlib.sha256(key + text).digest():
                self._discard(target)
                text = None
        except FileNotFoundError:
            text = None
        if text is None:
            if render is None:
                raise OSError("no current conversion")
            text = render(path.name, raw)
            self._confirm(parts, expected)
            self._check_store()
            _write(target, hashlib.sha256(key + text).digest() + text)
        try:
            self._confirm(parts, expected)
        except OSError:
            self._discard(target)
            raise
        return text
