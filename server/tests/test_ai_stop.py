from __future__ import annotations

import itertools
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from realminute import authoring_choices as ac
from realminute import job
from realminute.ai import send
from realminute.recording import RecordingServer
from reference_consent_fixture import reference_consent_given  # noqa: F401
from test_authoring_choices import ISOLATED_MINUTES, settings
from test_job_server_runner import QUESTION_ID, SESSION_ID, ServerRunnerTestBase, busy, idle, text_part
from test_local_llm import FakeLocalServer, ollama

LATE = 6
PROMPT_STOP = 4
STOPPED = "AI 작성을 꺼서 중단했습니다"

ENGINE = """#!/bin/sh
cd '{here}'
echo run >> runs
n=1; while [ -e "$(cat session)/minutes/v$n" ]; do n=$((n+1)); done
v="$(cat session)/minutes/v$n"
if [ "$(wc -l < runs)" -ge "$(cat slow_from)" ]; then
  sleep 60 >/dev/null 2>&1 &
  echo "$$ $!" > pids.part; mv pids.part pids
  [ -e writes_first ] && mkdir -p "$v" && cp answer.md "$v/minutes.md"
  sleep {late}
fi
mkdir -p "$v"; cp answer.md "$v/minutes.md"
echo done
"""


def wait_until(ready, seconds=15):
    end = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < end, "it never started"
        time.sleep(0.05)


def running(pid: str) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


class FakeEngine:
    def __init__(self, here: Path):
        self.here = here
        for name in ("opencode", "claude"):
            cli = here / name
            cli.write_text(ENGINE.format(here=here, late=LATE), encoding="utf-8")
            cli.chmod(0o755)
        (here / "answer.md").write_text(ISOLATED_MINUTES, encoding="utf-8")
        self.slow_from(1)

    def slow_from(self, run: int):
        (self.here / "runs").write_text("")
        (self.here / "slow_from").write_text(str(run))

    def runs(self) -> int:
        return len((self.here / "runs").read_text().split())

    def wait_started(self):
        wait_until((self.here / "pids").exists)

    def assert_gone(self):
        pids = (self.here / "pids").read_text().split()
        assert len(pids) == 2
        end = time.monotonic() + 1
        while any(map(running, pids)):
            assert time.monotonic() < end, "a model process is still running"
            time.sleep(0.05)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    here = tmp_path / "engine"
    here.mkdir()
    monkeypatch.setenv("PATH", f"{here}:/usr/bin:/bin")
    return FakeEngine(here)


class Team:
    def __init__(self, root: Path, engine: FakeEngine):
        self.root, self.engine = root, engine
        self.server = RecordingServer(
            "127.0.0.1", 0, root, authoring_runner=job.OpencodeAuthoringAdapter(), bind=False)

    def meeting(self, choice):
        made = self.server.session_manager.create_session(title="합성 회의", project="P", author_model=choice)
        made.stop(duration_seconds=60)
        made.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        made.save_memo_blocks([{"id": "b1", "text": "합성 메모", "audio_sec": 10}])
        (self.engine.here / "session").write_text(str(made.session_dir))
        return made

    def start(self, work):
        failed = []

        def run():
            try:
                work()
            except BaseException as exc:
                failed.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, failed

    def write(self, job_id, session):
        self.server.job_store.create(job_id, session.session_id, "minutes", {})
        self.server.run_minutes_job(job_id, session.session_id, False, None, None, memo_only=True)


@pytest.fixture
def team(tmp_path, engine):
    root = tmp_path / "recordings"
    root.mkdir()
    made = Team(root, engine)
    yield made
    made.server.server_close()


def listed(session) -> list:
    if not (session.session_dir / "minutes").is_dir():
        return []
    return [v["version"] for v in job._load_minutes_index(session.session_dir / "minutes")["versions"]]


def kept(session) -> dict:
    files = [session.audio_path, session.notes_path, *session.session_dir.glob("minutes/v1/minutes.md")]
    return {path: path.read_bytes() for path in files}


def stop_and_join(thread, failed, stop):
    stop()
    began = time.monotonic()
    thread.join(timeout=30)
    assert not thread.is_alive() and not failed, failed
    assert time.monotonic() - began < PROMPT_STOP, "the work kept running"


CLI_CHOICES = ("spark", "opus")


@pytest.mark.parametrize("writes_first", (False, True))
@pytest.mark.parametrize("choice", CLI_CHOICES)
def test_turning_the_ai_off_stops_the_first_writing(team, engine, choice, writes_first):
    if writes_first:
        (engine.here / "writes_first").touch()
    session = team.meeting(choice)
    before = kept(session)
    thread, failed = team.start(lambda: team.write("j", session))
    engine.wait_started()
    stop_and_join(thread, failed, lambda: settings(team.root, **{choice: {"on": False}}))
    engine.assert_gone()
    done = team.server.job_store.load("j")
    assert done["stage"] == "failed" and STOPPED in done["error"], done
    assert listed(session) == [] and engine.runs() == 1
    assert kept(session).items() >= before.items()


@pytest.mark.parametrize("operation", ("revise", "answer", "review"))
@pytest.mark.parametrize("choice", CLI_CHOICES)
def test_turning_the_ai_off_stops_later_work_and_keeps_the_minutes(team, engine, choice, operation):
    engine.slow_from(9)
    session = team.meeting(choice)
    team.write("first", session)
    server, sid = team.server, session.session_id
    current = server.session_manager.get_session(sid).minutes_current_version
    versions, before = listed(session), kept(session)
    assert versions, server.job_store.load("first")
    engine.slow_from(1)
    server.job_store.create("j", sid, "minutes", {})
    if operation == "answer":
        server.job_store.update("j", stage="awaiting_answer", result={})
    sha = server._version_file_sha(server.session_manager.get_session(sid), 1)
    thread, failed = team.start({
        "revise": lambda: server.run_revise_job("j", sid, "고쳐 주세요", None),
        "answer": lambda: server.resume_minutes_job("j", [{"id": "q1", "answer": "네"}]),
        "review": lambda: server.run_review_only_job("j", sid, 1, sha),
    }[operation])
    engine.wait_started()
    stop_and_join(thread, failed, lambda: settings(team.root, **{choice: {"on": False}}))
    engine.assert_gone()
    done = server.job_store.load("j")
    assert done["stage"] == "failed" and STOPPED in done["error"], done
    assert listed(session) == versions and kept(session) == before and engine.runs() == 1
    assert server.session_manager.get_session(sid).minutes_current_version == current


def test_turning_the_ai_off_during_the_review_keeps_the_written_minutes(team, engine):
    engine.slow_from(2)
    session = team.meeting("spark")
    thread, failed = team.start(lambda: team.write("j", session))
    engine.wait_started()
    stop_and_join(thread, failed, lambda: settings(team.root, spark={"on": False}))
    engine.assert_gone()
    done = team.server.job_store.load("j")
    assert done["stage"] == "review_pending" and STOPPED in done["result"]["review"]["error"], done
    assert listed(session) == [1]


def test_cancelling_stops_opencode_and_drops_what_it_wrote(team, engine):
    (engine.here / "writes_first").touch()
    session = team.meeting("spark")
    before = kept(session)
    thread, failed = team.start(lambda: team.write("j", session))
    engine.wait_started()
    stop_and_join(thread, failed, lambda: team.server.job_store.update("j", stage="cancelled"))
    engine.assert_gone()
    assert team.server.job_store.load("j")["stage"] == "cancelled"
    assert listed(session) == [] and engine.runs() == 1
    assert kept(session).items() >= before.items()


TOOL = """import os, sys, time
here, late = sys.argv[1:]
os.setsid()
with open(here + "/tool.part", "w") as f:
    f.write(str(os.getpid()))
os.rename(here + "/tool.part", here + "/tool")
while not os.path.exists(here + "/release"):
    time.sleep(0.02)
os.makedirs(os.path.dirname(late), exist_ok=True)
open(late, "w").close()
"""


@pytest.mark.parametrize("how", ("off", "cancel"))
@pytest.mark.parametrize("choice", CLI_CHOICES)
def test_stopping_ends_a_tool_that_left_the_process_group(team, engine, choice, how):
    here = engine.here
    (here / "tool.py").write_text(TOOL)
    for name in ("opencode", "claude"):
        cli = here / name
        cli.write_text(cli.read_text().replace(
            "  sleep 60 >/dev/null 2>&1 &",
            f"  '{sys.executable}' tool.py '{here}' \"$v/late.txt\" >/dev/null 2>&1 &\n"
            "  while [ ! -e tool ]; do sleep 0.05; done"))
    session = team.meeting(choice)
    thread, failed = team.start(lambda: team.write("j", session))
    engine.wait_started()
    stop_and_join(thread, failed, {
        "off": lambda: settings(team.root, **{choice: {"on": False}}),
        "cancel": lambda: team.server.job_store.update("j", stage="cancelled")}[how])
    try:
        engine.assert_gone()
    finally:
        (here / "release").touch()
    assert not list(session.session_dir.glob("minutes/**/late.txt"))
    assert listed(session) == [] and engine.runs() == 1


NODE = """import json, os, subprocess, sys, time
here, name, below, leaves = sys.argv[1:]
below = json.loads(below)
for child, (detached, child_leaves, more) in below.items():
    subprocess.Popen([sys.executable, __file__, here, child, json.dumps(more), str(child_leaves)],
                     start_new_session=detached)
while not all(os.path.exists(os.path.join(here, child)) for child in below):
    time.sleep(0.02)
with open(os.path.join(here, name + ".part"), "w") as f:
    f.write(str(os.getpid()))
os.rename(os.path.join(here, name + ".part"), os.path.join(here, name))
if leaves != "True":
    time.sleep(60)
"""

INSIDE, DETACHED = False, True
STAYS, LEAVES = False, True
STARTED_BY_THE_MODEL = {
    "same group": (INSIDE, STAYS, {"tool of a helper": (DETACHED, STAYS, {})}),
    "tool": (DETACHED, STAYS, {
        "tool child": (INSIDE, STAYS, {}),
        "tool in a tool": (DETACHED, STAYS, {}),
        "tool shell that left": (INSIDE, LEAVES, {})}),
    "helper that left": (INSIDE, LEAVES, {"orphan": (INSIDE, STAYS, {"tool of an orphan": (DETACHED, STAYS, {})})}),
}


def test_stopping_ends_every_process_the_model_started_and_no_other(tmp_path):
    node = tmp_path / "node.py"
    node.write_text(NODE)

    def argv(name, below, leaves=STAYS):
        return [sys.executable, str(node), str(tmp_path), name, json.dumps(below), str(leaves)]

    def pid(name):
        wait_until((tmp_path / name).exists)
        return (tmp_path / name).read_text()

    def state(name):
        return subprocess.run(["ps", "-o", "stat=", "-p", pid(name)], capture_output=True, text=True).stdout.strip()

    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    others = ("neighbour", "neighbour tool", "neighbour orphan")
    inside = ("model", "same group", "tool of a helper", "tool", "tool child", "tool in a tool",
              "orphan", "tool of an orphan")
    neighbour = subprocess.Popen(argv("neighbour", {
        "neighbour tool": (DETACHED, STAYS, {}),
        "neighbour that left": (INSIDE, LEAVES, {"neighbour orphan": (DETACHED, STAYS, {})})}), **quiet)
    try:
        for name in others:
            pid(name)
        with pytest.raises(job.PaidModelCancelled):
            job._run_cancellable_subprocess(
                argv("model", STARTED_BY_THE_MODEL), timeout=30, cwd=str(tmp_path), env=None,
                should_cancel=(tmp_path / "model").exists)
        end = time.monotonic() + 1
        while left := [name for name in inside if state(name)[:1] not in ("", "Z")]:
            assert time.monotonic() < end, left
            time.sleep(0.05)
        assert [name for name in others if state(name)[:1] in ("", "Z", "T")] == []
    finally:
        for name in (*inside, *others):
            if (tmp_path / name).exists():
                subprocess.run(["kill", "-9", pid(name)], capture_output=True)
        neighbour.wait(5)


def test_a_timed_out_opencode_leaves_no_process(tmp_path, engine):
    session = tmp_path / "meeting"
    session.mkdir()
    (engine.here / "session").write_text(str(session))
    result = job.OpencodeAuthoringAdapter(timeout=1).run(["opencode", "run", "prompt"], session / "bundle.md", {})
    assert "시간 초과" in result["error"]
    engine.assert_gone()


def test_gemini_stops_when_turned_off(team, monkeypatch):
    sent, release = [], threading.Event()

    def post(self, method, url, body, headers, seconds, deadline, max_bytes):
        def exchange():
            sent.append(url)
            release.wait(LATE)
            return 200, json.dumps({"candidates": [
                {"finishReason": "STOP", "content": {"parts": [{"text": ISOLATED_MINUTES}]}}]}).encode()

        return self._wait(exchange, deadline)

    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setattr(send.Send, "_external", post)
    settings(team.root, gemini={"on": True})
    session = team.meeting("gemini")
    thread, failed = team.start(lambda: team.write("j", session))
    wait_until(lambda: sent)
    stop_and_join(thread, failed, lambda: settings(team.root, gemini={"on": False}))
    release.set()
    done = team.server.job_store.load("j")
    assert done["stage"] == "failed" and STOPPED in done["error"], done
    assert listed(session) == [] and len(sent) == 1


def test_the_local_ai_is_hung_up_when_turned_off(team):
    server = FakeLocalServer(ollama())
    server.hold = "/api/chat"
    local = {"url": server.url, "model": "synthetic"}
    try:
        settings(team.root, local={"on": True, **local})
        session = team.meeting("local")
        thread, failed = team.start(lambda: team.write("j", session))
        wait_until(lambda: any(path == "/api/chat" for _, path, _ in server.seen))
        stop_and_join(thread, failed, lambda: settings(team.root, local={"on": False, **local}))
        assert server.hung_up.wait(2)
    finally:
        server.close()
    done = team.server.job_store.load("j")
    assert done["stage"] == "failed" and STOPPED in done["error"], done
    assert listed(session) == []


def test_disconnecting_the_personal_ai_stops_it(team):
    started, connected = threading.Event(), {}

    def complete(system, material, stop):
        started.set()
        end = time.monotonic() + LATE
        while time.monotonic() < end:
            if stop():
                raise InterruptedError
            time.sleep(0.05)
        return ISOLATED_MINUTES

    connected["gemini"] = ac.HostAI("gemini", "Gemini", frozenset({"gemini"}), complete)
    ac.set_host(team.root, ac.Host(
        connected=lambda: ("gemini", dict(connected)), voice=frozenset, inputs=lambda *_: {}))
    try:
        session = team.meeting("gemini")
        thread, failed = team.start(lambda: team.write("j", session))
        assert started.wait(15), team.server.job_store.load("j")
        stop_and_join(thread, failed, connected.clear)
    finally:
        ac.set_host(team.root, None)
    done = team.server.job_store.load("j")
    assert done["stage"] == "failed" and STOPPED in done["error"], done
    assert listed(session) == []


class TestResidentServer(ServerRunnerTestBase):
    def _stopped_while(self, call):
        stop = threading.Event()
        self.state.script = [[busy()]]
        result = {}
        thread = threading.Thread(target=lambda: result.update(call(stop.is_set)), daemon=True)
        thread.start()
        wait_until(lambda: self.state.prompts or self.state.replies)
        stop.set()
        thread.join(timeout=PROMPT_STOP)
        assert not thread.is_alive(), "the turn kept running"
        assert result["aborted"] and SESSION_ID in self.state.aborts, result
        assert len(self.state.prompts) + len(self.state.replies) == 1
        assert self.runner._stop_checks == {}

    def test_writing_stops(self):
        self._stopped_while(lambda stop: self.runner.run(self.argv(), self.bundle_path, {}, should_cancel=stop))

    def test_a_revision_stops(self):
        self._stopped_while(lambda stop: self.runner.revise(
            self.bundle_path, {}, {}, "고쳐 주세요", None, should_cancel=stop))

    def test_an_answered_question_stops(self):
        self._stopped_while(lambda stop: self.runner.resume(
            self.bundle_path, {}, {}, [{"id": f"{QUESTION_ID}#0", "answer": "네", "request_id": QUESTION_ID}],
            SESSION_ID, should_cancel=stop))

    def test_nothing_is_sent_when_stopped_while_the_conversation_is_prepared(self):
        self.state.script = [[busy(), text_part("늦은 결과"), idle()]]
        result = self.runner.run(self.argv(), self.bundle_path, {}, should_cancel=lambda: bool(self.state.sessions))
        assert result["aborted"], result
        assert self.state.sessions and not self.state.prompts


NEVER, BEFORE, DURING, AFTER = "never", "before", "during", "after"
MOMENTS = (NEVER, BEFORE, DURING, AFTER)
ANSWERS = {
    "whole": {"ok": True, "opencode_session": "s"},
    "quota": {"ok": False, "error": "quota", "quota": True},
    "stops when asked": {"ok": False, "aborted": True, "cancelled": True, "error": "사용자 취소"},
}


@pytest.mark.parametrize("cancel,off,answer", [
    (cancel, off, answer) for cancel, off, answer in itertools.product(MOMENTS, MOMENTS, ANSWERS)
    if answer != "stops when asked" or {cancel, off} & {BEFORE, DURING}])
def test_every_order_of_cancelling_turning_off_and_answering(monkeypatch, cancel, off, answer):
    monkeypatch.setattr(job, "AI_RECHECK_SECONDS", 0)
    now = [BEFORE]
    calls = []

    def happened(moment):
        return moment != NEVER and MOMENTS.index(moment) <= MOMENTS.index(now[0])

    def model(should_cancel):
        calls.append(1)
        now[0] = DURING
        stopped = should_cancel()
        assert stopped == (happened(cancel) or happened(off))
        now[0] = AFTER
        return dict(ANSWERS[answer])

    result = job.call_paid_model(
        model, should_cancel=lambda: happened(cancel), still_on=lambda: not happened(off))

    assert bool(calls) == (BEFORE not in (cancel, off))
    if cancel == BEFORE:
        assert result["aborted"] and not result.get("turned_off")
    elif off == BEFORE:
        assert result["turned_off"] and "보내지 않았습니다" in result["error"]
    elif cancel != NEVER or off == NEVER:
        assert result == ANSWERS[answer]
    else:
        assert result["turned_off"] and not result["ok"] and not result.get("aborted")
        assert result["error"] == "quota" if answer == "quota" else STOPPED in result["error"]


@pytest.mark.parametrize("unreadable", (OSError, KeyError))
def test_a_setting_that_cannot_be_read_sends_nothing(unreadable):
    def still_on():
        raise unreadable("synthetic")

    assert job.call_paid_model(pytest.fail, still_on=still_on)["turned_off"]


def test_a_process_is_not_started_after_a_stop(tmp_path):
    with pytest.raises(job.PaidModelCancelled):
        job._run_cancellable_subprocess(
            ["/usr/bin/touch", str(tmp_path / "started")], timeout=5, cwd=str(tmp_path), env=None,
            should_cancel=lambda: True)
    assert not (tmp_path / "started").exists()


def test_every_minutes_call_passes_the_switch():
    import ast

    folder = Path(ac.__file__).parent / "recording"
    calls = [(path.name, node) for path in folder.glob("*.py")
             for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
             if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "call_paid_model"]
    assert calls
    assert not [(name, node.lineno) for name, node in calls if "still_on" not in {k.arg for k in node.keywords}]
