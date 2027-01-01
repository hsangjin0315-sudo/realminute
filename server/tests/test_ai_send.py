from __future__ import annotations

import dataclasses
import http.client
import itertools
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from realminute import desktop_authoring, desktop_cli, local_llm
from realminute.ai import catalog, engines, send
from realminute.desktop_authoring import AuthoringError
from realminute.text_runner import TextRunner
from test_authoring_choices import ISOLATED_MINUTES as MINUTES
from test_local_llm import FakeLocalServer, ollama

CLI = """
import json, os, subprocess, sys, time
from pathlib import Path
home = Path(sys.argv[1])
(home / "run.json").write_text(json.dumps({"env": dict(os.environ), "stdin": sys.stdin.read(),
                                          "cwd": os.getcwd(), "files": os.listdir(".")}))
if (home / "hang").exists():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (home / "child").write_text(str(child.pid))
    time.sleep(60)
"""


def running(pid: str) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


class Fake:
    """One registered engine wired to a stand-in for the program or server it sends to."""

    def __init__(self, engine_id: str, tmp_path: Path, monkeypatch):
        self.id, self.server = engine_id, None
        self.home = tmp_path.resolve()
        connect = catalog.ENGINES[engine_id].connect
        if connect == "login":
            self.fields = self._cli(monkeypatch)
        elif connect == "key":
            self.fields = self._key(monkeypatch)
        else:
            self.server = FakeLocalServer({**ollama(), "/api/chat": (200, {
                "message": {"role": "assistant", "content": MINUTES}, "done_reason": "stop"})})
            self.fields = {"url": self.server.url, "model": "synthetic"}

    def _cli(self, monkeypatch) -> dict:
        (self.home / "cli.py").write_text(CLI, encoding="utf-8")
        tool = self.home / self.id
        tool.write_text("#!/bin/sh\n", encoding="utf-8")
        tool.chmod(0o700)

        def request(executable, env, system, material, should_cancel, model="", source=None):
            launch = desktop_cli.Launch([sys.executable, str(self.home / "cli.py"), str(self.home),
                                         "--model", model], env, {})
            return desktop_cli.Request(launch, lambda event: None, lambda *result: MINUTES)

        monkeypatch.setitem(desktop_cli.CONNECTORS, self.id, desktop_cli.CONNECTORS[self.id]._replace(
            problem=lambda *args: None, request=request))
        return {"env": {**os.environ, "PATH": str(self.home)}, "model": "synthetic"}

    def _key(self, monkeypatch) -> dict:
        self.server = FakeLocalServer({"/write": (200, {"candidates": [
            {"finishReason": "STOP", "content": {"parts": [{"text": MINUTES}]}}]})})
        engine = catalog.ENGINES[self.id]
        monkeypatch.setitem(catalog.ENGINES, self.id, dataclasses.replace(
            engine, place=dataclasses.replace(engine.place, hosts=frozenset({"127.0.0.1"}))))
        monkeypatch.setattr(desktop_authoring, "GEMINI_URL", f"{self.server.url}/write")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        return {"key": "synthetic-key"}

    def bound(self, allowed=lambda: True) -> send.Bound:
        return send.Bound(send.permit(self.id, allowed), engines.writer(self.id, **self.fields))

    def sent(self) -> int:
        if catalog.ENGINES[self.id].connect == "login":
            return int((self.home / "run.json").exists())
        return len(self.server.seen)

    def hang(self):
        if catalog.ENGINES[self.id].connect == "login":
            (self.home / "hang").touch()
        else:
            self.server.hold = "/api/chat" if self.id == "local" else "/write"

    def hanging(self) -> bool:
        if catalog.ENGINES[self.id].connect == "login":
            return (self.home / "child").exists()
        return any(path == self.server.hold for _, path, _ in self.server.seen)

    def assert_nothing_left(self):
        if catalog.ENGINES[self.id].connect == "login":
            pid, end = (self.home / "child").read_text(), time.monotonic() + 2
            while running(pid):
                assert time.monotonic() < end, "a model process is still running"
                time.sleep(0.05)
        else:
            assert self.server.hung_up.wait(2)


@pytest.fixture(params=sorted(catalog.ENGINES))
def fake(request, tmp_path, monkeypatch):
    monkeypatch.setattr(send, "RECHECK_SECONDS", 0.05)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-secret")
    made = Fake(request.param, tmp_path, monkeypatch)
    yield made
    if made.server:
        made.server.close()


def test_every_engine_has_an_entry():
    assert set(engines.WRITE) == set(catalog.ENGINES)


def test_nothing_is_sent_when_it_is_already_off(fake):
    with pytest.raises(AuthoringError) as failure:
        fake.bound(lambda: False)("지침", "회의", lambda: False)
    assert failure.value.kind == "turned_off" and fake.sent() == 0


def test_turning_off_while_the_engine_gets_ready_sends_no_meeting_text(fake):
    asked = []

    def allowed():
        asked.append(1)
        return len(asked) == 1 and catalog.ENGINES[fake.id].connect == "login"

    with pytest.raises(AuthoringError) as failure:
        fake.bound(allowed)("지침", "회의", lambda: False)
    assert failure.value.kind == "turned_off" and fake.sent() == 0


def test_nothing_is_sent_when_already_cancelled(fake):
    with pytest.raises(InterruptedError):
        fake.bound()("지침", "회의", lambda: True)
    assert fake.sent() == 0


@pytest.mark.parametrize("how", ("off", "cancel"))
def test_a_stop_during_the_run_ends_it(fake, how):
    fake.hang()
    began = time.monotonic()
    expected = InterruptedError if how == "cancel" else AuthoringError
    with pytest.raises(expected) as failure:
        if how == "cancel":
            fake.bound()("지침", "회의", fake.hanging)
        else:
            fake.bound(lambda: not fake.hanging())("지침", "회의", lambda: False)
    assert how == "cancel" or failure.value.kind == "stopped"
    assert time.monotonic() - began < 5
    fake.assert_nothing_left()


def connect_while_the_user_stops(monkeypatch, cls, stop, seconds, open_socket, wanted=lambda: True):
    real = getattr(cls, "connect")

    def connect(self):
        if wanted():
            stop.set()
            time.sleep(seconds)
        open_socket(self, real)

    monkeypatch.setattr(cls, "connect", connect)


def stop_and_wait(bound, how, stop):
    with pytest.raises(InterruptedError if how == "cancel" else AuthoringError):
        bound("지침", "새벼리 회의", stop.is_set if how == "cancel" else lambda: False)
    for thread in threading.enumerate():
        if thread.name == "ai-send":
            thread.join(5)


@pytest.mark.parametrize("engine_id,how,seconds", itertools.product(("gemini", "local"), ("off", "cancel"), (0, 0.5)))
def test_a_stop_while_connecting_sends_no_meeting_text(engine_id, how, seconds, tmp_path, monkeypatch):
    monkeypatch.setattr(send, "RECHECK_SECONDS", 0.05)
    fake = Fake(engine_id, tmp_path, monkeypatch)
    stop = threading.Event()
    before_the_text = 3 if engine_id == "local" else 0
    connect_while_the_user_stops(monkeypatch, http.client.HTTPConnection, stop, seconds,
                                 lambda self, real: real(self), lambda: len(fake.server.seen) == before_the_text)
    try:
        stop_and_wait(fake.bound(lambda: how != "off" or not stop.is_set()), how, stop)
        time.sleep(0.3)
        assert stop.is_set() and fake.server.sent_meeting_text() == []
    finally:
        fake.server.close()


@pytest.mark.parametrize("how,seconds", itertools.product(("off", "cancel"), (0, 0.5)))
def test_a_stop_during_a_tls_connect_writes_nothing(how, seconds, monkeypatch):
    monkeypatch.setattr(send, "RECHECK_SECONDS", 0.05)
    monkeypatch.setenv("no_proxy", "*")
    ours, theirs = socket.socketpair()
    stop = threading.Event()
    connect_while_the_user_stops(monkeypatch, http.client.HTTPSConnection, stop, seconds,
                                 lambda self, real: setattr(self, "sock", ours))
    bound = send.Bound(send.permit("gemini", lambda: how != "off" or not stop.is_set()),
                       engines.writer("gemini", key="synthetic-key"))
    with theirs:
        stop_and_wait(bound, how, stop)
        theirs.settimeout(0.3)
        try:
            written = theirs.recv(65536)
        except TimeoutError:
            written = b""
        assert stop.is_set() and written == b""
    ours.close()


def test_a_time_limit_leaves_nothing_behind(fake, monkeypatch):
    for module in (desktop_cli, desktop_authoring, local_llm):
        monkeypatch.setattr(module, "TOTAL_SECONDS", 2)
    fake.hang()
    with pytest.raises(AuthoringError) as failure:
        fake.bound()("지침", "회의", lambda: False)
    assert failure.value.kind == "timeout"
    fake.assert_nothing_left()


def test_the_program_gets_no_secret_and_no_meeting_folder(fake):
    assert fake.bound()("지침", "회의", lambda: False)
    if catalog.ENGINES[fake.id].connect != "login":
        return
    ran = json.loads((fake.home / "run.json").read_text())
    assert "synthetic-secret" not in ran["env"].values()
    assert ran["files"] == [] and Path(ran["cwd"]) != Path.cwd()


def test_the_review_records_the_model_that_ran(fake, tmp_path):
    session = tmp_path / "meeting"
    (session / "minutes" / "v1").mkdir(parents=True)
    (session / "minutes" / "v1" / "minutes.md").write_text(MINUTES, encoding="utf-8")
    bundle = session / "bundle.md"
    bundle.write_text("합성 녹취", encoding="utf-8")
    bound = fake.bound()

    result = TextRunner(bound).review(
        bundle, {"title": "축제"}, session, base_version=1, memo="", participants="")

    assert result["ok"], result
    expected = desktop_authoring.GEMINI_MODEL if fake.id == "gemini" else "synthetic"
    assert result["review_model"] == expected


def test_only_the_shared_part_makes_a_permit():
    with pytest.raises(TypeError):
        send.Permit(object(), None, lambda: True)
    with pytest.raises(TypeError):
        send.Send(object())


@pytest.mark.parametrize("engine_id,url", [
    ("gemini", "https://example.com/v1"),
    ("gemini", "https://generativelanguage.googleapis.com.example.com/v1"),
    ("local", "http://example.com/v1"),
    ("local", "http://10.0.0.5:11434/v1"),
    ("claude", "https://api.anthropic.com/v1"),
])
def test_http_reaches_only_the_hosts_of_the_place(engine_id, url, monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *args: pytest.fail("connected"))
    with pytest.raises(ValueError):
        send.Send(send.permit(engine_id, lambda: True)).http("POST", url, body=b"{}", seconds=1)


@pytest.mark.parametrize("engine_id", ("gemini", "local"))
def test_a_redirect_is_not_followed(engine_id, monkeypatch):
    if engine_id == "gemini":
        engine = catalog.ENGINES[engine_id]
        monkeypatch.setitem(catalog.ENGINES, engine_id, dataclasses.replace(
            engine, place=dataclasses.replace(engine.place, hosts=frozenset({"127.0.0.1"}))))
        monkeypatch.setenv("no_proxy", "127.0.0.1")
    other = FakeLocalServer({"/there": (200, {})})
    server = FakeLocalServer({"/here": (302, {"location": f"{other.url}/there"})})
    try:
        status, _ = send.Send(send.permit(engine_id, lambda: True)).http(
            "POST", f"{server.url}/here", body=b"{}", seconds=5)
        assert status == 302 and other.seen == []
    finally:
        server.close()
        other.close()


@pytest.mark.parametrize("url", ["http://192.0.2.1/health", "http://localhost/health", "http://service.example/health",
                                 "http://127.0.0.1@service.example/health", "https://127.0.0.1/health", "/health"])
def test_the_local_status_check_asks_only_this_computer(url, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("a connection was opened"))
    with pytest.raises(ValueError):
        send.local_status(url, 1)


def test_the_local_status_check_is_a_bare_get_that_takes_no_proxy_or_redirect(monkeypatch):
    other = FakeLocalServer({"/elsewhere": (200, {})})
    server = FakeLocalServer({"/health": (302, {"location": f"{other.url}/elsewhere"})})
    try:
        for name in ("http_proxy", "HTTP_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, other.url)
        monkeypatch.delenv("no_proxy", raising=False)
        assert send.local_status(f"{server.url}/health", 5) == 302
        assert server.seen == [("GET", "/health", b"")] and not other.seen
    finally:
        server.close()
        other.close()


def test_only_a_llama_server_is_started(tmp_path):
    with pytest.raises(ValueError):
        send.start_llama_server(Path(sys.executable), tmp_path / "model.gguf", key="k", mark="m")
