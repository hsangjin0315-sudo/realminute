from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from realminute import data_backup, desktop_cli, mcp_context, reference_consent as rc, source_index, source_tools
from realminute import teamserver
from realminute.model_guard import model_inputs
from realminute.recording import server as recording_server
from realminute_connect.convert import Refused
from test_desktop_cli_connectors import Stub, codex_events, opencode_events, unmanaged_pc as unmanaged_pc
from test_mcp_authoring_context import meeting, recorded_meeting  # noqa: F401
from test_meeting_rebuild import asr_output, submit, wait_for_job
from test_reference_consent_paths import PLACES
from test_source_wiring import WRITE, _Wired

pytest.importorskip("mcp")

MODEL_SHA = hashlib.sha256(b"model").hexdigest()

FAKE = r'''#!__PYTHON__
import hashlib, json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

port = int(sys.argv[sys.argv.index("--port") + 1])
key = os.environ["LLAMA_API_KEY"]
control = __CONTROL__
with open(os.path.join(control, "argv"), "w", encoding="utf-8") as seen:
    seen.write(" ".join(sys.argv))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(503 if os.path.exists(os.path.join(control, "loading")) else 200, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if os.path.exists(os.path.join(control, "loading")):
            return self.reply(503, {})
        if self.headers.get("Authorization") != "Bearer " + key:
            return self.reply(401, {})
        if os.path.exists(os.path.join(control, "hang")):
            time.sleep(600)
        if self.path == "/tokenize":
            text = body["content"]
            return self.reply(200, {"tokens": [{"piece": c} for c in text]})
        with open(os.path.join(control, "embedded"), "a", encoding="utf-8") as log:
            for text in body["input"]:
                log.write(text.split("\n")[0] + "\n")
        if os.path.exists(os.path.join(control, "slow")):
            time.sleep(0.3)
        rows = [{"index": i, "embedding": [b + 1 for b in hashlib.sha256(t.encode()).digest()[:8]]}
                for i, t in enumerate(body["input"])]
        self.reply(200, {"data": rows})


ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
'''


class Backend:
    def __init__(self, recordings: Path):
        self.recordings_dir = recordings
        self.busy = False
        self.session_manager = SimpleNamespace(sessions={})
        self.job_store = SimpleNamespace(has_active=lambda stages: self.busy)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("REALMINUTE_EMBEDDING_SHA256", MODEL_SHA)
    data, folder, control = tmp_path / "app", tmp_path / "wiki", tmp_path / "control"
    (data / "recordings").mkdir(parents=True)
    folder.mkdir()
    control.mkdir()
    for n in range(5):
        (folder / f"doc{n}.md").write_text(f"# Synthetic {n}\n\nalpha budget line {n}\n", encoding="utf-8")
    exe = tmp_path / "llama-server"
    exe.write_text(FAKE.replace("__PYTHON__", sys.executable).replace("__CONTROL__", repr(str(control))), encoding="utf-8")
    exe.chmod(0o755)
    backend = Backend(data / "recordings")
    made = []

    def make(**kwargs):
        index = source_index.SourceIndex(data, lambda: backend, server_exe=exe, **kwargs)
        index.model.parent.mkdir(parents=True, exist_ok=True)
        index.model.write_bytes(b"model")
        made.append(index)
        return index

    yield SimpleNamespace(data=data, folder=folder, control=control, exe=exe, backend=backend, make=make,
                          embedded=lambda: (control / "embedded").read_text(encoding="utf-8").split("\n")[:-1])
    for index in made:
        index.close()


def wait(check, seconds=20):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def gone(pid: int) -> bool:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def endpoint(index) -> dict:
    return json.loads((index.folder / "endpoint.json").read_text(encoding="utf-8"))


def test_every_combination_has_one_next_step():
    names = ("connected", "semantic", "installed", "alive", "resting", "busy")
    for values in itertools.product((False, True), repeat=len(names)):
        case = dict(zip(names, values))
        step = source_index.next_step(**case)
        assert step in {"off", "missing_model", "launch", "failed", "paused", "index"}
        assert (step == "off") == (not case["connected"] or not case["semantic"])
        if step in ("index", "paused", "launch", "failed"):
            assert case["installed"]
        if step == "index":
            assert case["alive"] and not case["busy"]
        if step == "launch":
            assert not case["alive"] and not case["resting"]


def test_a_stopped_index_goes_on_where_it_was(world):
    index = world.make()
    index.connect(world.folder)
    (world.control / "slow").touch()
    seen = []

    def busy_after_two(stages):
        seen.append(1)
        return (world.control / "embedded").exists() and len(world.embedded()) >= 2

    world.backend.job_store = SimpleNamespace(has_active=busy_after_two)
    index.round()
    assert index.state() == {"state": "paused"}
    first = world.embedded()
    assert len(first) == 2
    index.round()
    assert world.embedded() == first
    index.close()

    world.backend.job_store = SimpleNamespace(has_active=lambda stages: False)
    again = world.make()
    again.round()
    assert again.state() == {"state": "ready"}
    assert sorted(world.embedded()) == [f"Synthetic {n}" for n in range(5)]


def test_a_recording_stops_the_work(world):
    index = world.make()
    index.connect(world.folder)
    recording = SimpleNamespace(status="recording", recording_stalled=lambda: False)
    world.backend.session_manager.sessions = {"s": recording}
    index.round()
    assert index.state() == {"state": "paused"} and not (world.control / "embedded").exists()


def test_a_killed_server_comes_back_and_search_answers_by_words_meanwhile(world):
    index = world.make()
    index.connect(world.folder)
    index.round()
    before = endpoint(index)
    os.kill(before["pid"], 9)
    wait(lambda: gone(before["pid"]) or not index._alive())
    assert search(world, index)["warnings"] == [source_tools.SEARCH_WARNINGS["semantic_unavailable"]]
    index.round()
    after = endpoint(index)
    assert after["pid"] != before["pid"] and after["key"] != before["key"]
    assert "warnings" not in search(world, index)


def test_three_failed_starts_rest_an_hour(world):
    index = world.make()
    index.connect(world.folder)
    world.exe.write_text(f"#!{sys.executable}\nraise SystemExit(1)\n", encoding="utf-8")
    for _ in range(3):
        index.round()
    assert index.state() == {"state": "failed"}
    index.server_exe = None
    assert index._retry_at - time.monotonic() > 3500


def test_missing_model_and_no_folder_start_nothing(world):
    index = world.make()
    index.round()
    assert index.state() == {"state": "off"} and index._proc is None
    index.connect(world.folder)
    index.model.unlink()
    index.round()
    assert index.state() == {"state": "missing_model"} and index._proc is None


def test_close_ends_the_server_and_the_next_start_ends_an_abandoned_one(world):
    index = world.make()
    index.connect(world.folder)
    index.round()
    pid = endpoint(index)["pid"]
    index.close()
    assert gone(pid) and not (index.folder / "endpoint.json").exists()

    abandoned = world.make()
    abandoned.round()
    left = abandoned._proc  # the app dies here without closing
    abandoned._proc = None
    source_index.reap(abandoned.folder)
    assert left.wait(timeout=10) != 0
    assert not (abandoned.folder / "endpoint.json").exists()


def test_a_process_number_alone_ends_nothing(world):
    index = world.make()
    index.connect(world.folder)
    index.round()
    saved = endpoint(index)
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        for url, key in ((saved["url"], "wrong"), ("http://127.0.0.1:1", saved["key"])):
            (index.folder / "endpoint.json").write_text(
                json.dumps({"url": url, "key": key, "pid": bystander.pid}), encoding="utf-8")
            source_index.reap(index.folder)
            assert bystander.poll() is None
    finally:
        bystander.kill()


@pytest.mark.parametrize("condition", ["loading", "frozen"])
def test_the_next_start_ends_an_abandoned_server_that_cannot_answer(world, condition):
    index = world.make()
    index.connect(world.folder)
    if condition == "loading":
        (world.control / "loading").touch()
    round_ = threading.Thread(target=index.round)
    round_.start()
    if condition == "frozen":
        round_.join(timeout=20)
    wait(lambda: (index.folder / "endpoint.json").exists() and (world.control / "argv").exists())
    left, index._proc = index._proc, None
    try:
        if condition == "frozen":
            left.send_signal(signal.SIGSTOP)
        source_index.reap(index.folder)
        assert left.wait(timeout=10) == -signal.SIGKILL
        assert not (index.folder / "endpoint.json").exists()
    finally:
        left.kill()
        left.wait()
        index._interrupt.set()
        round_.join(timeout=20)


@contextmanager
def another_program(answer):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle(self):
            if answer == "not HTTP":
                self.request.recv(65536)
                self.request.sendall(b"220 synthetic service ready\r\n")
            else:
                super().handle()

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(answer if self.headers.get("Authorization") else 401)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("answer", [200, 400, 401, 403, 404, 500, 503, "not HTTP"])
def test_another_program_on_the_recorded_port_ends_nothing_and_the_app_starts(world, answer):
    index = world.make()
    index.connect(world.folder)
    index.round()
    saved = endpoint(index)
    index.close()
    (index.folder / "source.json").unlink()
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        with another_program(answer) as url:
            (index.folder / "endpoint.json").write_text(
                json.dumps({**saved, "url": url, "pid": bystander.pid}), encoding="utf-8")
            started = source_index.start(world.data, lambda: world.backend, server_exe=world.exe,
                                         per_person=lambda: False)
            started.close()
        with pytest.raises(subprocess.TimeoutExpired):
            bystander.wait(timeout=0.3)
        assert not (index.folder / "endpoint.json").exists()
    finally:
        bystander.kill()
        bystander.wait()


@pytest.mark.parametrize("error", [PermissionError(), subprocess.TimeoutExpired("ps", 5)])
def test_an_unreadable_process_is_left_with_its_record_and_the_app_starts(world, monkeypatch, error):
    index = world.make()
    index.connect(world.folder)
    index.round()
    left, index._proc = index._proc, None
    (index.folder / "source.json").unlink()
    monkeypatch.setattr(source_index, "_has_argument", mock.Mock(side_effect=error))
    try:
        source_index.start(world.data, lambda: world.backend, server_exe=world.exe, per_person=lambda: False).close()
        assert left.poll() is None and endpoint(index)["pid"] == left.pid
        monkeypatch.undo()
        source_index.reap(index.folder)
        assert left.wait(timeout=10) == -signal.SIGKILL
    finally:
        left.kill()
        left.wait()


def test_folders_that_hold_app_or_meeting_data_are_refused(world, tmp_path):
    index = world.make()
    meeting = tmp_path / "elsewhere" / "meeting"
    meeting.mkdir(parents=True)
    (meeting / "metadata.json").write_text("{}", encoding="utf-8")
    for bad in (world.data, world.data.parent, world.data / "recordings", meeting, index.folder):
        bad.mkdir(exist_ok=True, parents=True)
        with pytest.raises(Refused):
            index.connect(bad)
    assert not (index.folder / "source.json").exists()


def test_disconnecting_deletes_the_index_and_preserves_legacy_copies(world, tmp_path):
    index = world.make()
    index.connect(world.folder)
    index.round()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.md").write_text("keep", encoding="utf-8")
    (index.folder / "copy").mkdir(exist_ok=True)
    (index.folder / "copy" / "legacy.md").write_text("legacy", encoding="utf-8")
    (index.folder / "copy" / "linked-folder").symlink_to(outside)
    (index.folder / "copy" / "linked-file").symlink_to(outside / "keep.md")
    (world.folder / "link.md").symlink_to(outside / "keep.md")
    pid = endpoint(index)["pid"]
    index.disconnect()
    assert not any((index.folder / name).exists() for name in ("source.json", "index", "endpoint.json"))
    assert (index.folder / "copy" / "legacy.md").read_text(encoding="utf-8") == "legacy"
    assert all((index.folder / "copy" / name).is_symlink() for name in ("linked-folder", "linked-file"))
    assert (outside / "keep.md").read_text(encoding="utf-8") == "keep"
    assert (world.folder / "doc0.md").exists() and gone(pid)
    assert index.search_command() == ""
    index.round()
    assert index.state() == {"state": "off"}


def test_the_search_folder_is_not_backed_up():
    assert source_index.DIR_NAME in data_backup._NOT_BACKED_UP


@pytest.mark.parametrize("desktop_like", [True, False])
def test_nothing_runs_where_people_have_their_own_permissions(world, desktop_like):
    assert source_index.start(world.data, lambda: world.backend, server_exe=world.exe, per_person=lambda: True) is None
    assert rc._FOLDER_COMMAND is None
    index = source_index.start(world.data, lambda: world.backend, server_exe=world.exe,
                               per_person=lambda: False)
    try:
        assert rc._FOLDER_COMMAND is not None
    finally:
        index.close()
    assert rc._FOLDER_COMMAND is None


def test_a_later_account_withdraws_the_folder_command(world):
    accounts = []
    index = world.make(per_person=lambda: bool(accounts))
    index.connect(world.folder)
    index.round()
    assert index.search_command()
    accounts.append(1)
    index.round()
    assert index.search_command() == "" and index._proc is None


@pytest.mark.parametrize("mode,enabled", [("proxy", False), ("local", False), ("no-login", True)])
def test_the_team_server_enables_it_only_without_accounts(monkeypatch, tmp_path, mode, enabled):
    calls = []
    server = SimpleNamespace(server_port=1, serve_forever=lambda: None, server_close=lambda: None,
                             account_store=SimpleNamespace(close=lambda: None, user_count=lambda: 1))
    settings = {"mode": mode, "allow_web_setup": False}
    if mode != "proxy":
        settings["recordings_dir"] = tmp_path / "recordings"
    monkeypatch.setattr(teamserver, "settings_from", lambda *a, **k: settings)
    monkeypatch.setattr(teamserver, "build_server", lambda *a: server)
    monkeypatch.setattr(teamserver.web, "_meetings_backend", lambda: None)
    monkeypatch.setattr(teamserver.web, "_MEET_BACKEND", SimpleNamespace(shutdown=lambda: None))
    monkeypatch.setattr(teamserver.web, "configure_backup", lambda _: None)
    monkeypatch.setattr(teamserver.backup_service, "for_team_server", lambda _: None)
    monkeypatch.setattr(teamserver.signal, "signal", lambda *a: None)
    monkeypatch.setattr(teamserver.source_index, "SourceIndex", lambda *a, **k: SimpleNamespace(
        start=lambda: calls.append("start"), close=lambda: calls.append("close")))
    assert teamserver.main([]) == 0
    assert calls == (["start", "close"] if enabled else [])


def search(world, index) -> dict:
    ticket = rc.issue_ticket(world.data / "recordings", rc.make_proof("alice", ["opencode"], "once"),
                             place="opencode", command=index.search_command())
    try:
        return _call_search(source_tools.server_command(ticket), "alpha budget")
    finally:
        rc.revoke_ticket(ticket)


def test_a_silent_model_server_still_gets_word_results_in_time_on_both_roads(world, monkeypatch):
    index = world.make()
    index.connect(world.folder)
    index.round()
    assert len(search(world, index)["results"]) == 4
    (world.control / "hang").touch()
    started = time.monotonic()
    reply = search(world, index)
    assert reply["results"] and reply["warnings"] == [source_tools.SEARCH_WARNINGS["semantic_unavailable"]]
    assert time.monotonic() - started < source_tools.CALL_TIMEOUT_SECONDS
    monkeypatch.delenv(rc.SEARCH_COMMAND_ENV, raising=False)
    rc.use_folder_search(index.search_command)
    try:
        old = mcp_context.authoring_reference("alpha")
    finally:
        rc.use_folder_search(None)
    assert "alpha budget" in old and source_tools.SEARCH_WARNINGS["semantic_unavailable"] in old


@pytest.mark.parametrize("hits", [0, 1])
def test_a_memo_edit_cancels_only_a_draft_that_quotes_company_documents(meeting, monkeypatch, tmp_path, hits):
    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    reply = {"hits": [{"id": "d1", "title": "Synthetic", "snippet": "합성 발췌"}][:hits], "warning": "indexing"}
    connector = f"""
import json
from mcp.server.fastmcp import FastMCP
app = FastMCP("fake", log_level="WARNING")

@app.tool()
def search(query: str, limit: int) -> dict:
    return json.loads({json.dumps(json.dumps(reply))})

app.run("stdio")
"""
    monkeypatch.setenv(rc.SEARCH_COMMAND_ENV, json.dumps([sys.executable, "-c", connector]))
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30))
    run, given = author.run, []

    def edit_the_memo_while_writing(argv, bundle_path, profile, **kwargs):
        with model_inputs(Path(bundle_path).parent, Path(bundle_path)):
            given.extend(Path(arg).read_text(encoding="utf-8") for arg in argv
                         if arg.endswith(("search-status.md", "search-reference.md")))
        assert request("memo", {"memo_text": "Edited while writing"},
                       **{"X-Meeting-Revision": session.note_revision})[0] == 200
        return run(argv, bundle_path, profile, **kwargs)

    monkeypatch.setattr(author, "run", edit_the_memo_while_writing)
    result = wait_for_job(request, submit(request, dry_run=False))
    assert result["stage"] == ("cancelled" if hits else "review_pending")
    assert len(given) == 1 and source_tools.SEARCH_WARNINGS["indexing"] in given[0]


class OneWritingRunWithTheFolderConnected(_Wired):
    def test_the_writing_ai_is_told_nothing_about_the_server_or_the_index(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        data, folder, control, tools = base / "app", base / "wiki", base / "control", base / "tools"
        for made in (data, folder, control, tools):
            made.mkdir()
        (folder / "doc.md").write_text("# Synthetic\n\n합성사업 예산 결정\n", encoding="utf-8")
        exe = base / "llama-server"
        exe.write_text(FAKE.replace("__PYTHON__", sys.executable).replace("__CONTROL__", repr(str(control))),
                       encoding="utf-8")
        exe.chmod(0o755)
        backend = SimpleNamespace(recordings_dir=self.root, session_manager=SimpleNamespace(sessions={}),
                                  job_store=SimpleNamespace(has_active=lambda stages: False))
        index = source_index.SourceIndex(data, lambda: backend, server_exe=exe)
        index.model.parent.mkdir(parents=True)
        index.model.write_bytes(b"model")
        self.addCleanup(index.close)
        self.enterContext(mock.patch.dict(os.environ, {"REALMINUTE_EMBEDDING_SHA256": MODEL_SHA}))
        index.connect(folder)
        index.start()
        wait(lambda: index.state() == {"state": "ready"})
        saved = endpoint(index)
        needles = [saved["key"], saved["url"], saved["url"].split("//")[1], str(index.folder), "source_search"]
        stub = Stub(tools)
        replies, given = [], []

        def writing_ai(tool, env, system, material, send, *, model="", source=None, company=False):
            if source is not None:
                replies.append(_call_search(source.with_ticket, "합성사업 예산"))
            stub.set(codex=codex_events(self.answer), opencode=opencode_events(self.answer), source_offered=["realminute_search", "realminute_open_document"] if tool == "opencode"
                     else ["search", "open_document", "request_user_input", "read_mcp_resource"])
            answer = WRITE(tool, stub.env, system, material, send,
                           model="opencode-go/synthetic" if tool == "opencode" else "second",
                           source=source, company=company)
            given.append(json.dumps([env, system, material, stub.ran(), stub.ran("rehearsal"),
                                     source and list(source)], ensure_ascii=False, default=str))
            return answer

        with mock.patch.dict(os.environ, {}), mock.patch.object(desktop_cli, "write", writing_ai), \
                self.assertLogs(level="DEBUG") as logs:
            os.environ.pop(rc.SEARCH_COMMAND_ENV)
            session = self.meeting()
            record = self.author(session, "folder", **self.consent("once", PLACES["spark"]))
            logging.getLogger("test").debug("end")
        self.assertEqual(record["stage"], "review_pending", record.get("error"))
        self.assertTrue(replies and all(reply["status"] == "ok" and reply["results"] for reply in replies), replies)
        kept = [path.read_text(encoding="utf-8", errors="ignore") for path in self.root.rglob("*") if path.is_file()]
        for needle in needles:
            for said in (*given, *logs.output, *kept, json.dumps(record, ensure_ascii=False), json.dumps(replies)):
                self.assertNotIn(needle, said)
        self.assertNotIn("LLAMA_API_KEY", os.environ)
        self.assertNotIn(saved["key"], (control / "argv").read_text(encoding="utf-8"))


def _call_search(command: list[str], query: str) -> dict:
    import asyncio

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def exercise():
        async with stdio_client(StdioServerParameters(command=command[0], args=command[1:])) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return (await session.call_tool("search", {"query": query})).content[0].text

    return json.loads(asyncio.run(exercise()))


def _searchable(index) -> str:
    return json.dumps(_call_search(json.loads(index.search_command()), "alpha budget"), ensure_ascii=False)


_STILL_FINDABLE = {
    "deleted beside an unreadable folder": ("kept.md",),
    "folder became unreadable": ("kept.md", "gone.md"),
    "folder deleted": (),
    "folder became a meeting": (),
    "folder moved into a meeting": (),
    "folder cannot be listed": (),
}


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs file modes")
@pytest.mark.parametrize("case", list(_STILL_FINDABLE))
def test_what_can_no_longer_be_confirmed_leaves_the_search(world, tmp_path, case):
    docs = tmp_path / "outer" / "docs"
    (docs / "sub").mkdir(parents=True)
    for rel in ("kept.md", "gone.md", "sub/inner.md"):
        (docs / rel).write_text(f"# {Path(rel).stem}\n\nalpha budget\n", encoding="utf-8")
    index = world.make()
    if case == "deleted beside an unreadable folder":
        (docs / "sub").chmod(0)
    try:
        index.connect(docs, semantic=False)
        index.round()
        assert "gone.md" in _searchable(index)

        if case == "deleted beside an unreadable folder":
            (docs / "gone.md").unlink()
        elif case == "folder became unreadable":
            (docs / "sub").chmod(0)
        elif case == "folder deleted":
            shutil.rmtree(docs)
        elif case == "folder became a meeting":
            (docs / "metadata.json").write_text("{}", encoding="utf-8")
        elif case == "folder moved into a meeting":
            (docs.parent / "metadata.json").write_text("{}", encoding="utf-8")
        else:
            docs.chmod(0)
        index.round()

        found = _searchable(index)
        for name in ("kept.md", "gone.md", "inner.md"):
            assert (name in found) is (name in _STILL_FINDABLE[case]), name
        assert not (index.folder / "copy").exists()

        if case.startswith("folder") and case != "folder deleted":
            for folder in (docs, docs / "sub"):
                folder.chmod(0o700)
            for mark in (docs / "metadata.json", docs.parent / "metadata.json"):
                mark.unlink(missing_ok=True)
            index.round()
            assert all(name in _searchable(index) for name in ("kept.md", "gone.md", "inner.md"))
    finally:
        for folder in (docs, docs / "sub"):
            if folder.exists():
                folder.chmod(0o700)


def test_bundled_kordoc_and_node_exe_are_used_before_the_system_path(tmp_path, monkeypatch):
    fake = tmp_path / "server/src/realminute/source_index.py"
    fake.parent.mkdir(parents=True)
    fake.write_text("", encoding="utf-8")
    node = tmp_path / "bin/node.exe"
    cli = tmp_path / "bin/kordoc/dist/cli.js"
    node.parent.mkdir(parents=True)
    cli.parent.mkdir(parents=True)
    node.write_bytes(b"MZ")
    cli.write_text("export default 1;", encoding="utf-8")
    monkeypatch.setattr(source_index, "__file__", str(fake))

    assert source_index.find_kordoc({}) == (str(node), str(cli))
    cli.unlink()
    assert source_index.find_kordoc({}) is None
