from __future__ import annotations

import itertools
import json
import os
import secrets
import select
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from types import SimpleNamespace

import pytest

from realminute import solo
from realminute.fileio import atomic_write_text
from test_solo_contract import ROOT, Install, free_port

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and process groups")


class _DesktopServer:
    def __init__(self, install: Install):
        self.secret = secrets.token_hex(32)
        self.port = free_port()
        command = install.command("--desktop", "--no-phone-qr", port=self.port)
        command.insert(1, "-I")
        self.proc = subprocess.Popen(
            command, env=install.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)
        self.proc.stdin.write((self.secret + "\n").encode())
        self.proc.stdin.flush()
        origin = self.proc.stdout.readline().decode().strip()
        assert origin == f"http://127.0.0.1:{self.port}", origin
        self.stderr: list[bytes] = []
        self.drain = threading.Thread(target=self._read_stderr, daemon=True)
        self.drain.start()

    def _read_stderr(self):
        for line in self.proc.stderr:
            self.stderr.append(line)

    def request(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as reply:
            reply.read(256)

    def stop(self, signum=None, *, close_stdin=False):
        if close_stdin:
            self.proc.stdin.close()
        elif signum is not None:
            self.proc.send_signal(signum)
        try:
            rc = self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)
            pytest.fail("server did not exit after shutdown")
        self.drain.join(timeout=5)
        return rc, b"".join(self.stderr).decode(errors="replace")

    def assert_no_orphans(self):
        with pytest.raises(ProcessLookupError):
            os.killpg(self.proc.pid, 0)


def test_stdin_watcher_exits_on_eof_or_stop():
    for stop_first, close_write_end in itertools.product((False, True), repeat=2):
        read_fd, write_fd = os.pipe()
        stdin = os.fdopen(read_fd, "rb", buffering=0)
        stop = threading.Event()
        closed = threading.Event()
        try:
            if close_write_end:
                os.close(write_fd)
                write_fd = -1
            if stop_first:
                stop.set()
            thread = threading.Thread(
                target=solo._watch_stdin, args=(stdin, stop, closed.set), daemon=True)
            thread.start()
            thread.join(timeout=2)
            assert thread.is_alive() == (not (stop_first or close_write_end)), (stop_first, close_write_end)
            assert closed.is_set() == (close_write_end and not stop_first), (stop_first, close_write_end)
        finally:
            stop.set()
            thread.join(timeout=2)
            stopped = not thread.is_alive()
            if write_fd >= 0:
                os.close(write_fd)
            stdin.close()
        assert stopped, (stop_first, close_write_end)


@posix_only
@pytest.mark.parametrize("target", ["_watch_stdin", "daily-backup"])
def test_sigterm_before_thread_start_runs_cleanup(tmp_path, target):
    install = Install(tmp_path)
    command = install.command("--desktop", "--no-phone-qr")
    script = command.index(str(ROOT / "scripts/local_server.py"))
    launch = """
import os, signal, sys, threading
from scripts import local_server
from realminute import web

target = sys.argv.pop(1)
start = threading.Thread.start

def interrupt(thread):
    if target in (thread.name, getattr(thread._target, "__name__", None)):
        print("interrupt", target, flush=True)
        os.kill(os.getpid(), signal.SIGTERM)
    start(thread)

threading.Thread.start = interrupt
try:
    local_server.main()
finally:
    backend = web._BACKEND_FACTORY()
    print("cleanup", backend._closing, backend.job_runner.closed)
"""
    result = subprocess.run(
        [*command[:script], "-c", launch, target, *command[script + 1:]],
        cwd=ROOT, env=install.env, input=secrets.token_hex(32) + "\n", text=True,
        capture_output=True, timeout=15)
    assert f"interrupt {target}" in result.stdout, result.stderr
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "cleanup True True" in result.stdout


@posix_only
@pytest.mark.parametrize("stop_first", [False, True])
def test_windows_pipe_after_watcher_starts(monkeypatch, stop_first):
    entered = threading.Event()
    stop = threading.Event()
    calls = []

    def read(fd, size):
        entered.set()
        return os.read(fd, size)

    def peek(fd):
        entered.set()
        if select.select([fd], [], [], 0)[0]:
            raise BrokenPipeError
        return 0, 0

    monkeypatch.setattr(solo, "os", SimpleNamespace(name="nt", read=read))
    monkeypatch.setattr(solo, "select", None)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: fd))
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(PeekNamedPipe=peek))
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stdin, os.fdopen(writer, "wb") as parent:
        thread = threading.Thread(target=solo._watch_stdin, args=(stdin, stop, lambda: calls.append("closed")))
        thread.start()
        try:
            assert entered.wait(2)
            if stop_first:
                stop.set()
            else:
                parent.close()
            thread.join(timeout=2)
            stopped = not thread.is_alive()
        finally:
            parent.close()
            thread.join(timeout=2)
        assert stopped, calls
        assert calls == ([] if stop_first else ["closed"])


@posix_only
def test_desktop_shutdown_without_installed_whisper_cli(tmp_path, monkeypatch):
    for name in ("ffmpeg", "ffprobe"):
        (tmp_path / name).symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path))
    server = _DesktopServer(Install(tmp_path))
    rc, stderr = server.stop(signal.SIGTERM)
    assert rc == 0, stderr
    server.assert_no_orphans()


@posix_only
@pytest.mark.parametrize("signum, close_stdin", [
    (signal.SIGTERM, False),
    (signal.SIGINT, False),
    (signal.SIGTERM, True),
    (signal.SIGINT, True),
    (None, True),
])
def test_repeated_desktop_shutdown_exits_cleanly(tmp_path, signum, close_stdin):
    install = Install(tmp_path)
    for _ in range(3):
        server = _DesktopServer(install)
        for _ in range(3):
            server.request()
        rc, stderr = server.stop(signum, close_stdin=close_stdin)
        assert rc == 0, f"exit={rc} stderr={stderr[-1000:]}"
        assert "Fatal Python error" not in stderr, stderr[-1000:]
        assert "_enter_buffered_busy" not in stderr, stderr[-1000:]
        server.assert_no_orphans()


@posix_only
def test_shutdown_does_not_damage_in_flight_writes(tmp_path):
    server = _DesktopServer(Install(tmp_path))
    target = tmp_path / "inflight.json"
    stop = threading.Event()
    payloads = iter(
        json.dumps({"seq": n, "text": "합성 회의록 " * 40}) for n in itertools.count()
    )

    def writer():
        while not stop.is_set():
            atomic_write_text(target, next(payloads))
            time.sleep(0.005)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for _ in range(5):
            server.request()
        rc, stderr = server.stop(signal.SIGTERM)
    finally:
        stop.set()
        thread.join(timeout=5)
    assert rc == 0, f"exit={rc} stderr={stderr[-1000:]}"
    assert "Fatal Python error" not in stderr, stderr[-1000:]
    data = json.loads(target.read_text(encoding="utf-8"))
    assert isinstance(data["seq"], int) and data["text"] == "합성 회의록 " * 40
    assert not list(tmp_path.glob("*.tmp"))
    server.assert_no_orphans()
