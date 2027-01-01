"""Descriptor-relative host access to model-writable minutes artifacts.

The session's ancestors belong to the host. Descendants are opened without
following links and their bindings are checked again before publication. Open
descriptors keep a replacement directory/link from redirecting an operation.
This is a POSIX boundary, not a sandbox for a process with arbitrary host access.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

_DIR_FD_OPERATIONS = {os.open, os.stat, os.unlink, os.rename, os.link}
_NOFOLLOW_OPERATIONS = {os.stat, os.link}
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_SECTION = re.compile(r"^ {0,3}(#{1,2})(?:[ \t]+(.*)|$)")


class ArtifactChanged(OSError):
    """An artifact or directory changed during host collection/registration."""


def _identity(info):
    return info.st_dev, info.st_ino


def _revision(info):
    return (*_identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def bind_minutes(session_dir: Path) -> dict:
    try:
        (session_dir / "minutes").mkdir(exist_ok=True)
        with MinutesArtifacts(session_dir) as artifacts:
            parts = ("minutes",)
            marker = artifacts.read(parts, ".authoring-id", optional=True, limit=17)
            if marker is None:
                marker = os.urandom(16)
                artifacts.write(parts, ".authoring-id", marker, create_only=True)
            binding = {"root": artifacts.directory_id(()), "minutes": artifacts.directory_id(parts),
                       "marker": marker.hex() if len(marker) == 16 else ""}
            artifacts.commit()
            return binding
    except OSError:
        return {}


class MinutesArtifacts:
    """One checked read/write transaction; undo owned writes on failure.

    Call commit only after all files and the index have been prepared. Rollback
    uses pinned descriptors and only replaces files still owned by this attempt.
    Multi-file crash atomicity and hostile in-place writes are not promised.
    """

    def __new__(cls, session_dir):
        if cls is MinutesArtifacts and os.name == "nt":
            return object.__new__(_WindowsArtifacts)
        return object.__new__(cls)

    def __init__(self, session_dir):
        if (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
                or not _DIR_FD_OPERATIONS <= os.supports_dir_fd
                or not _NOFOLLOW_OPERATIONS <= os.supports_follow_symlinks
                or os.listdir not in os.supports_fd):
            raise NotImplementedError("minutes artifacts require POSIX no-follow and dir_fd support")
        self.root = Path(session_dir).absolute()
        self.dirs = {}
        self.files = {}
        self.writes = []
        self.committed = False

    def __enter__(self):
        self.dirs[()] = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        return self

    def __exit__(self, kind, value, traceback):
        try:
            if not self.committed:
                self._rollback()
        finally:
            for fd in reversed(list(self.dirs.values())):
                os.close(fd)

    @staticmethod
    def _name(name):
        if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
            raise ArtifactChanged("invalid artifact name")

    def directory(self, parts):
        parts = tuple(parts)
        if parts not in self.dirs:
            parent = self.directory(parts[:-1])
            self._name(parts[-1])
            self.dirs[parts] = os.open(
                parts[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent,
            )
        self.check()
        return self.dirs[parts]

    def directory_id(self, parts):
        device, inode = _identity(os.fstat(self.directory(parts)))
        return f"{device}-{inode}"

    def owns_minutes(self, binding, *, restored=False):
        if not isinstance(binding, dict) or not binding.get("root"):
            return False
        if self.directory_id(()) == binding["root"]:
            return self.directory_id(("minutes",)) == binding.get("minutes")
        if restored and binding.get("marker"):
            marker = self.read(("minutes",), ".authoring-id", optional=True, limit=17)
            return marker is not None and len(marker) == 16 and marker.hex() == binding["marker"]
        return False

    def _stat(self, parts, name):
        try:
            return os.stat(name, dir_fd=self.dirs[tuple(parts)], follow_symlinks=False)
        except FileNotFoundError:
            return None

    def check(self):
        for parts, fd in self.dirs.items():
            info = (os.stat(self.root, follow_symlinks=False) if not parts else
                    os.stat(parts[-1], dir_fd=self.dirs[parts[:-1]], follow_symlinks=False))
            if not stat.S_ISDIR(info.st_mode) or _identity(info) != _identity(os.fstat(fd)):
                raise ArtifactChanged("minutes directory binding changed")
        for (parts, name), expected in self.files.items():
            info = self._stat(parts, name)
            actual = _revision(info) if info is not None else None
            if actual != expected:
                raise ArtifactChanged("minutes file binding changed")

    def at(self, parts, name):
        """(path, dir_fd) for an os call on one entry of a pinned directory."""
        self._name(name)
        return name, self.directory(parts)

    def names(self, parts):
        names = sorted(os.listdir(self.directory(parts)))
        self.check()
        return names

    def read(self, parts, name, *, optional=False, limit=None):
        self._name(name)
        parts = tuple(parts)
        directory = self.directory(parts)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            if not optional:
                raise
            self.files[parts, name] = None
            self.check()
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ArtifactChanged("minutes artifact must be a regular file with one link")
            data = stream.read() if limit is None else stream.read(limit)
            if _revision(info) != _revision(os.fstat(stream.fileno())):
                raise ArtifactChanged("minutes artifact changed while reading")
            self.files[parts, name] = _revision(info)
            self.check()
            return data

    def write(self, parts, name, data, *, create_only=False):
        """Publish via pinned parent; snapshot old bytes before replacing anything."""
        parts = tuple(parts)
        old = self.read(parts, name, optional=True)
        if create_only and old is not None:
            return
        directory = self.dirs[parts]
        temporary = f".minutes-{os.urandom(16).hex()}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                owned = _identity(os.fstat(stream.fileno()))
            self.check()
            staged = self._stat(parts, temporary)
            if staged is None or _identity(staged) != owned:
                raise ArtifactChanged("minutes staging file changed")
            # Record ownership before publication, including a post-publication error.
            self.writes.append((parts, name, old, owned))
            if create_only:
                os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False)
                os.unlink(temporary, dir_fd=directory)
            else:
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            info = self._stat(parts, name)
            if info is None or _identity(info) != owned:
                raise ArtifactChanged("minutes publication changed")
            self.files[parts, name] = _revision(info)
            self.check()
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass

    def commit(self):
        self.check()
        self.committed = True

    def _rollback(self):
        for parts, name, old, owned in reversed(self.writes):
            info = self._stat(parts, name)
            if info is None or _identity(info) != owned:
                continue
            directory = self.dirs[parts]
            if old is None:
                os.unlink(name, dir_fd=directory)
                continue
            temporary = f".minutes-undo-{os.urandom(16).hex()}.tmp"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(old)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass


class _WindowsArtifacts(MinutesArtifacts):
    def __init__(self, session_dir):
        self.root = Path(session_dir).absolute()
        self.dirs = {}
        self.files = {}
        self.writes = []
        self.committed = False

    @staticmethod
    def _name(name):
        MinutesArtifacts._name(name)
        if ":" in name or name.endswith((" ", ".")) or os.path.isreserved(name):
            raise ArtifactChanged("invalid Windows artifact name")

    @staticmethod
    def _open(path, directory):
        import _winapi
        import ctypes
        import msvcrt
        from ctypes import wintypes

        open_existing = 3
        open_reparse_point, backup_semantics = 0x00200000, 0x02000000
        share_read, share_write = 1, 2
        handle = _winapi.CreateFile(
            str(path), _winapi.GENERIC_READ, share_read | share_write if directory else share_read,
            _winapi.NULL, open_existing, open_reparse_point | backup_semantics, _winapi.NULL,
        )
        try:
            get_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
            get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
            get_info.restype = wintypes.BOOL
            tag_info = (wintypes.DWORD * 2)()
            file_attribute_tag_info = 9
            if not get_info(handle, file_attribute_tag_info, tag_info, ctypes.sizeof(tag_info)):
                raise ctypes.WinError(ctypes.get_last_error())
            if tag_info[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT or (
                    bool(tag_info[0] & stat.FILE_ATTRIBUTE_DIRECTORY) != directory):
                raise ArtifactChanged("unexpected Windows artifact type")
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise

    def __enter__(self):
        self.dirs[()] = self._open(self.root, True)
        return self

    def directory(self, parts):
        parts = tuple(parts)
        if parts not in self.dirs:
            self._name(parts[-1])
            self.directory(parts[:-1])
            self.dirs[parts] = self._open(self.root.joinpath(*parts), True)
        self.check()
        return self.dirs[parts]

    def _stat(self, parts, name):
        self._name(name)
        try:
            fd = self._open(self.root.joinpath(*parts, name), False)
        except FileNotFoundError:
            return None
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)

    def check(self):
        for parts, fd in self.dirs.items():
            info = self.root.joinpath(*parts).lstat()
            if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or not stat.S_ISDIR(info.st_mode) or _identity(info) != _identity(os.fstat(fd))):
                raise ArtifactChanged("minutes directory binding changed")
        for (parts, name), expected in self.files.items():
            info = self._stat(parts, name)
            if (_revision(info) if info else None) != expected or (info and info.st_nlink != 1):
                raise ArtifactChanged("minutes file binding changed")

    def at(self, parts, name):
        self._name(name)
        # The handle held on the directory keeps the full path from being redirected.
        self.directory(parts)
        return self.root.joinpath(*parts, name), None

    def names(self, parts):
        parts = tuple(parts)
        self.directory(parts)
        names = sorted(os.listdir(self.root.joinpath(*parts)))
        self.check()
        return names

    def read(self, parts, name, *, optional=False, limit=None):
        self._name(name)
        parts = tuple(parts)
        self.directory(parts)
        try:
            fd = self._open(self.root.joinpath(*parts, name), False)
        except FileNotFoundError:
            if not optional:
                raise
            self.files[parts, name] = None
            self.check()
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ArtifactChanged("minutes artifact must be a regular file with one link")
            data = stream.read() if limit is None else stream.read(limit)
            if _revision(info) != _revision(os.fstat(fd)):
                raise ArtifactChanged("minutes artifact changed while reading")
            self.files[parts, name] = _revision(info)
            self.check()
            return data

    def _publish(self, parts, name, data, old, create_only=False, undo=False):
        directory = self.root.joinpath(*parts)
        temporary = directory / f".minutes-{os.urandom(16).hex()}.tmp"
        with temporary.open("xb") as stream:
            owned = _identity(os.fstat(stream.fileno()))
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            if not undo:
                self.check()
            staged = self._stat(parts, temporary.name)
            if staged is None or _identity(staged) != owned or staged.st_nlink != 1:
                raise ArtifactChanged("minutes staging file changed")
            if not undo:
                self.writes.append((parts, name, old, owned))
            (os.rename if create_only else os.replace)(temporary, directory / name)
            info = self._stat(parts, name)
            if info is None or _identity(info) != owned:
                raise ArtifactChanged("minutes publication changed")
            self.files[parts, name] = _revision(info)
        finally:
            staged = self._stat(parts, temporary.name)
            if staged is not None and _identity(staged) == owned:
                temporary.unlink()

    def write(self, parts, name, data, *, create_only=False):
        parts = tuple(parts)
        old = self.read(parts, name, optional=True)
        if create_only and old is not None:
            return
        self._publish(parts, name, data, old, create_only)
        self.check()

    def _rollback(self):
        for parts, name, old, owned in reversed(self.writes):
            info = self._stat(parts, name)
            if info is None or _identity(info) != owned:
                continue
            if old is None:
                self.root.joinpath(*parts, name).unlink()
            else:
                self._publish(parts, name, old, None, undo=True)


def artifact_text(data):
    """Match Path.read_text's universal-newline decoding, retaining bytes on disk."""
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def without_recording_status(text: str) -> str:
    if "녹음 상태" not in text:
        return text
    kept = []
    fence = ""
    skipping = False
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        marker = _FENCE.match(content)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
        else:
            section = _SECTION.fullmatch(content)
            if section:
                heading = re.sub(r"[ \t]+#+[ \t]*$", "", section[2] or "").strip()
                skipping = section[1] == "##" and heading == "녹음 상태"
        if not skipping:
            kept.append(line)
    return "".join(kept)
