"""Where the text writers start their model program or open their connection.

A `Send` rechecks cancel, then whether the AI is still allowed, before anything leaves and while it runs.
"""
from __future__ import annotations

import http.client
import logging
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time
from typing import Callable, Mapping, NamedTuple, Optional
import urllib.error
import urllib.parse
import urllib.request

from realminute import fileio
from realminute.ai import catalog
from realminute.desktop_authoring import AuthoringError

log = logging.getLogger(__name__)

RECHECK_SECONDS = 1.0
POLL_SECONDS = 0.1
MAX_OUTPUT_BYTES = 2 * 1024 * 1024
WORK_PREFIX = "ai-tool-"
RUN_DIR = "{base}"
EMBEDDING_MODEL_URL = ("https://huggingface.co/Qwen/Qwen3-Embedding-0.6B-GGUF/resolve/main/"
                       "Qwen3-Embedding-0.6B-Q8_0.gguf")
MAX_MODEL_BYTES = 2 * 1024 ** 3
_LOOPBACK = frozenset({"127.0.0.1", "::1"})
_LLAMA_ENV_NAMES = ("HOME", "PATH", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
ProcessError = subprocess.SubprocessError
ServerProcess = subprocess.Popen
_MADE_HERE = object()


def _kill_on_close_job(proc: subprocess.Popen) -> Callable[[], None]:
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    info = Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000
    if not (job and kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            and kernel32.AssignProcessToJobObject(job, int(proc._handle))
            and ntdll.NtResumeProcess(int(proc._handle)) == 0):
        if job:
            kernel32.CloseHandle(job)
        raise OSError("job object unavailable")
    return lambda: kernel32.CloseHandle(job)


def _tree_killer(proc: subprocess.Popen) -> Callable[[], None]:
    if os.name == "nt":
        try:
            return _kill_on_close_job(proc)
        except OSError:
            proc.kill()
            proc.wait()
            raise

    def kill_group():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    return kill_group


def start_llama_server(exe: Path, model: Path, *, key: str,
                       mark: str) -> tuple[subprocess.Popen, Callable[[], None], str]:
    if exe.stem.lower() != "llama-server":
        raise ValueError("only llama-server is started here")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {name: os.environ[name] for name in _LLAMA_ENV_NAMES if name in os.environ}
    env["LLAMA_API_KEY"] = key
    argv = [str(exe), "-m", str(model), "--embedding", "--host", "127.0.0.1",
            "--port", str(port), "--device", "none", "-c", "2048", "-b", "2048", "-ub", "2048",
            "--parallel", "1", "--cache-ram", "0", "--no-ui", "--offline",
            "--alias", mark]
    suspended = 0x4 if os.name == "nt" else 0
    proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | suspended)
    return proc, _tree_killer(proc), f"http://127.0.0.1:{port}"


def process_has_argument(pid: int, mark: str) -> bool:
    if os.name == "nt":
        return False  # the kill-on-close job ends the server together with the app
    shown = subprocess.run(["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, timeout=5)
    if shown.stderr:
        raise OSError("ps failed")
    return mark.encode() in shown.stdout.split()


def local_status(url: str, seconds: float) -> int:
    """The status of a GET with no body on this computer. No proxy is read and no redirect is followed."""
    target = urllib.parse.urlsplit(url)
    if target.scheme != "http" or target.hostname not in _LOOPBACK:
        raise ValueError("only this computer is asked")
    connection = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=seconds)
    try:
        connection.request("GET", target.path or "/")
        return connection.getresponse().status
    finally:
        connection.close()


def allowed_model_url(url: str) -> bool:
    if url == EMBEDDING_MODEL_URL:
        return True
    local = re.fullmatch(r"http://127\.0\.0\.1(?::([0-9]{1,5}))?(?:/\S*)?", url)
    return local is not None and int(local[1] or 80) <= 65535


def fetch_model_part(url: str, part: Path, *, offset: int, limit: int,
                     stop: Callable[[], bool], max_bytes: int = MAX_MODEL_BYTES) -> tuple[int, int | None, bool]:
    if not allowed_model_url(url):
        raise OSError("model source refused")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    resuming = bool(offset)
    request = urllib.request.Request(url, headers={"Range": f"bytes={offset}-"} if offset else {})
    try:
        try:
            response = opener.open(request, timeout=30)
        except urllib.error.HTTPError as exc:
            if exc.code != 416 or not offset:
                raise
            request = urllib.request.Request(url)
            response = opener.open(request, timeout=30)
            offset = 0
        with response:
            total = None
            if response.status == 200:
                if resuming:
                    limit = max_bytes + 1
                offset = 0
                if response.headers.get("Content-Length", "").isdigit():
                    total = int(response.headers["Content-Length"])
            elif response.status == 206:
                found = re.match(r"bytes (\d+)-(\d+)/(\d+|\*)", response.headers.get("Content-Range", ""))
                if not found or int(found[1]) != offset:
                    raise OSError("model source sent the wrong range")
                if found[3] != "*":
                    total = int(found[3])
            else:
                raise OSError(f"model source answered HTTP {response.status}")
            if total is not None and total > max_bytes:
                return offset, total, False
            limit = min(limit, max_bytes + 1 - offset)
            with fileio.open_session_write(part, "r+b" if offset else "wb") as output:
                if offset:
                    output.truncate(offset)
                    output.seek(offset)
                written, eof = 0, False
                while written < limit:
                    if stop():
                        break
                    chunk = response.read(min(65536, limit - written))
                    if not chunk:
                        eof = True
                        break
                    output.write(chunk)
                    written += len(chunk)
                size = output.tell()
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
        raise OSError("model source could not be read") from None
    return size, total, (total is not None and size >= total) or (eof and total is None)


class Secrets(NamedTuple):
    root: Path
    files: Mapping[str, str]


def _erase(path: Path) -> None:
    for _ in range(50):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError:
            time.sleep(POLL_SECONDS)
    log.warning("a temporary login copy could not be removed")


def run_folder(root: Path | None):
    return tempfile.TemporaryDirectory(prefix=WORK_PREFIX, dir=root, ignore_cleanup_errors=True)


def run(argv: list[str], env: Mapping[str, str], stdin: str, should_cancel: Callable[[], bool], seconds: float,
         *, files: Mapping[str, str] = {}, secrets: Secrets | None = None,
         watch: Callable[[list[bytes]], bool] | None = None,
         hold_open: bool = False, max_output: int = MAX_OUTPUT_BYTES) -> tuple[int, str, str, bool]:
    hidden = secrets.files if secrets else {}
    if secrets:
        secrets.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with run_folder(secrets.root if secrets else None) as base:
        work = Path(base) / "work"
        work.mkdir()
        for name, content in files.items():
            path = Path(base) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode("utf-8", errors="replace"))
        try:
            for name, content in hidden.items():
                path = Path(base) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as sealed:
                    sealed.write(content.encode("utf-8"))
            here = Path(base).as_posix()
            argv = [arg.replace(RUN_DIR, here) for arg in argv]
            env = {key: value.replace(RUN_DIR, here) for key, value in env.items()}
            source, out, err = (Path(base) / name for name in ("stdin", "stdout", "stderr"))
            source.write_bytes(stdin.encode("utf-8", errors="replace"))
            stopped = False
            with source.open("rb") as feed, out.open("wb") as stdout, err.open("wb") as stderr, out.open("rb") as reader:
                if should_cancel():
                    raise InterruptedError
                suspended = 0x4 if os.name == "nt" else 0
                proc = subprocess.Popen(
                    argv, cwd=work, env=env, stdin=subprocess.PIPE if hold_open else feed, stdout=stdout, stderr=stderr,
                    shell=False, start_new_session=os.name != "nt",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | suspended)
                kill_tree = _tree_killer(proc)
                try:
                    if hold_open:
                        proc.stdin.write(source.read_bytes())
                        proc.stdin.flush()
                    deadline = time.monotonic() + seconds
                    pending = b""
                    while True:
                        finished = proc.poll() is not None
                        if max(os.fstat(stdout.fileno()).st_size, os.fstat(stderr.fileno()).st_size) > max_output:
                            raise AuthoringError("too_long")
                        if watch:
                            *lines, pending = (pending + reader.read()).split(b"\n")
                            if finished:
                                lines.append(pending)
                            stopped = watch(lines)
                        if finished or stopped:
                            break
                        if should_cancel():
                            raise InterruptedError
                        if time.monotonic() >= deadline:
                            raise AuthoringError("timeout")
                        time.sleep(POLL_SECONDS)
                finally:
                    kill_tree()
                    proc.wait()
                    if proc.stdin:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
            return (proc.returncode, out.read_text(encoding="utf-8", errors="replace"),
                    err.read_text(encoding="utf-8", errors="replace"), stopped)
        finally:
            for name in hidden:
                _erase(Path(base) / name)


class Permit:
    def __init__(self, made_here, place, allowed: Callable[[], bool]):
        if made_here is not _MADE_HERE:
            raise TypeError("a Permit comes from send.permit")
        self.place, self.allowed = place, allowed


def permit(engine_id: str, allowed: Callable[[], bool]) -> Permit:
    """`allowed` answers whether this AI is still on and consented to; it is asked again during the run."""
    return Permit(_MADE_HERE, catalog.ENGINES[engine_id].place, allowed)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _cut(sock: socket.socket) -> None:
    try:
        # SSLSocket.shutdown would drop TLS first, letting a concurrent write go out in the clear.
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


def _held_handlers(before_writing: Callable[[socket.socket], None]) -> list:
    """urllib writes a request only after `connect` returns, which is after `before_writing`."""
    def held(base):
        class Held(base):
            def connect(self):
                super().connect()
                try:
                    before_writing(self.sock)
                except BaseException:
                    self.close()
                    raise

        return Held

    class Plain(urllib.request.HTTPHandler):
        def http_open(self, request):
            return self.do_open(held(http.client.HTTPConnection), request)

    class Secure(urllib.request.HTTPSHandler):
        def https_open(self, request):
            return self.do_open(held(http.client.HTTPSConnection), request)

    return [Plain, Secure]


class Send:
    def __init__(self, permit: Permit, should_cancel: Callable[[], bool] = lambda: False):
        if not isinstance(permit, Permit):
            raise TypeError("a Send needs a Permit")
        self.permit, self.should_cancel = permit, should_cancel
        self.model = ""
        self._sent = False
        self._checked = 0.0

    def check(self, *, now: bool = True) -> None:
        if self.should_cancel():
            raise InterruptedError
        if now or time.monotonic() - self._checked >= RECHECK_SECONDS:
            self._checked = time.monotonic()
            if not self.permit.allowed():
                raise AuthoringError("stopped" if self._sent else "turned_off")

    def process(self, argv: list[str], env: Mapping[str, str], stdin: str, seconds: float, *,
                files: Mapping[str, str] = {}, secrets: Optional[Secrets] = None,
                watch: Callable[[list[bytes]], object] = lambda lines: None,
                max_output: int = MAX_OUTPUT_BYTES) -> tuple[int, str, str]:
        """Run the program that receives the meeting text."""
        self.check()

        def watched(lines: list[bytes]) -> bool:
            self._sent = True
            watch(lines)
            self.check(now=False)
            return False

        code, stdout, stderr, _ = run(argv, env, stdin, self.should_cancel, seconds, files=files, secrets=secrets,
                                      watch=watched, max_output=max_output)
        self._sent = True
        self.check()
        return code, stdout, stderr

    def http(self, method: str, url: str, *, body: Optional[bytes] = None,
             headers: Optional[Mapping[str, str]] = None, seconds: float, connect_seconds: float = 10,
             max_bytes: int = 4 * 1024 * 1024, meeting_text: bool = False) -> tuple[int, bytes]:
        """Answer any status, redirects included; none is followed."""
        target = urllib.parse.urlsplit(url)
        place = self.permit.place
        if target.hostname not in (place.hosts if place else _LOOPBACK):
            raise ValueError("this AI does not send to that address")
        self.check()
        deadline = time.monotonic() + seconds
        if place:
            status, answer = self._external(method, url, body, headers or {}, seconds, deadline, max_bytes)
        else:
            status, answer = self._loopback(method, target, body, headers or {}, connect_seconds, deadline, max_bytes)
        if meeting_text:
            self.check()
        if len(answer) > max_bytes:
            raise AuthoringError("too_long")
        return status, answer

    def _external(self, method, url, body, headers, seconds, deadline, max_bytes) -> tuple[int, bytes]:
        request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)

        abandoned = threading.Event()
        opened: list[socket.socket] = []

        def before_writing(sock):
            opened.append(sock)
            self.check()
            if abandoned.is_set():
                raise InterruptedError

        def hang_up():
            abandoned.set()
            for sock in opened:
                _cut(sock)

        def exchange():
            opener = urllib.request.build_opener(_NoRedirect, *_held_handlers(before_writing))
            try:
                with opener.open(request, timeout=seconds) as response:
                    return response.status, response.read(max_bytes + 1)
            except urllib.error.HTTPError as exc:
                with exc:
                    return exc.code, exc.read(65536)
            except urllib.error.URLError as exc:
                raise AuthoringError("timeout" if isinstance(exc.reason, socket.timeout) else "network") from None
            except TimeoutError:
                raise AuthoringError("timeout") from None
            except (OSError, http.client.HTTPException, ValueError):
                raise AuthoringError("network") from None

        return self._wait(exchange, deadline, hang_up)

    def _loopback(self, method, target, body, headers, connect_seconds, deadline, max_bytes) -> tuple[int, bytes]:
        # http.client reads no proxy settings and follows no redirect.
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=connect_seconds)
        try:
            connection.connect()
        except OSError:
            raise AuthoringError("network") from None
        try:
            self.check()
        except BaseException:
            connection.close()
            raise
        sock = connection.sock
        sock.settimeout(None)
        path = f"{target.path or '/'}?{target.query}" if target.query else target.path or "/"

        def exchange():
            try:
                connection.request(method, path, body, {**headers, "Connection": "close"})
                response = connection.getresponse()
                return response.status, response.read(max_bytes + 1)
            except (OSError, http.client.HTTPException, ValueError):
                raise AuthoringError("network") from None

        try:
            # Hanging up makes the model server stop generating.
            return self._wait(exchange, deadline, lambda: _cut(sock), connect_seconds)
        finally:
            connection.close()

    def _wait(self, exchange, deadline, hang_up=None, join_seconds=0.0):
        outcome: list = []
        done = threading.Event()

        def work():
            try:
                outcome.append((exchange(), None))
            except BaseException as exc:
                outcome.append((None, exc))
            finally:
                done.set()

        self._sent = True
        worker = threading.Thread(target=work, name="ai-send", daemon=True)
        worker.start()
        try:
            while not done.wait(POLL_SECONDS):
                self.check(now=False)
                if time.monotonic() >= deadline:
                    raise AuthoringError("timeout")
        finally:
            if hang_up and not done.is_set():
                hang_up()
                worker.join(join_seconds)
        answer, failure = outcome[0]
        if failure:
            # urllib wraps a stop raised in the worker (InterruptedError is an OSError), so ask again.
            self.check()
            raise failure
        return answer


class Bound:
    """A writer as `TextRunner` calls it: `(system, material, should_cancel) -> text`."""

    def __init__(self, permit: Permit, write: Callable[[str, str, Send], str], model: str = ""):
        self.permit, self.write, self.model = permit, write, model
        self.used_model = model

    def __call__(self, system: str, material: str, should_cancel: Callable[[], bool]) -> str:
        send = Send(self.permit, should_cancel)
        try:
            return self.write(system, material, send)
        finally:
            self.used_model = send.model or self.model
