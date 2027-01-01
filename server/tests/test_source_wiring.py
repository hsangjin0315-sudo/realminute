from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest

from realminute import desktop_cli, job, reference_consent as rc, source_tools, source_writer
from realminute.ai import send
from realminute.desktop_authoring import AuthoringError
from realminute.recording import pipeline, server as recording_server
from test_desktop_cli_connectors import MINUTES, codex_events, installed, opencode_events
from test_desktop_cli_connectors import stub as stub, unmanaged_pc as unmanaged_pc
from test_reference_consent_paths import PLACES, PROFILE, _Switch

WRITE = desktop_cli.write
MODELS = {"opencode": "opencode-go/synthetic-model", "codex": "second"}


def source(tmp_path: Path) -> desktop_cli.Source:
    return desktop_cli.Source(source_tools.server_command(tmp_path / "none.json"),
                              source_tools.server_command(tmp_path / "live.json"))


def write(stub, tool, **kw):
    kw.setdefault("model", MODELS[tool])
    return desktop_cli.write(tool, stub.env, "지침", "회의", send.Send(send.permit(tool, lambda: True)), **kw)


def offered(tool: str, *names: str) -> list[str]:
    prefix = "realminute_" if tool == "opencode" else ""
    return [prefix + name for name in names]


def test_opencode_is_given_the_source_server_and_nothing_else(stub, tmp_path):
    stub.set(source_offered=offered("opencode", "search", "open_document"))
    assert write(stub, "opencode", source=source(tmp_path)) == MINUTES
    live, rehearsed = stub.ran()["config"], stub.ran("rehearsal")["config"]
    allowed = [{"action": f"realminute_{name}", "resource": "*", "effect": "allow"}
               for name in ("find_by_date", "open_document", "search")]
    for config in (live, rehearsed):
        agent = config["agents"]["realminute"]
        assert config["permissions"] == agent["permissions"] == [
            {"action": "*", "resource": "*", "effect": "deny"}, *allowed]
        assert list(config["mcp"]["servers"]) == ["realminute"]
    assert live["mcp"]["servers"]["realminute"]["command"][-1] == str(tmp_path / "live.json")
    assert rehearsed["mcp"]["servers"]["realminute"]["command"][-1] == str(tmp_path / "none.json")
    assert MODELS["opencode"] in stub.ran()["args"]


def test_codex_is_given_the_source_server_with_the_shell_still_off(stub, tmp_path):
    stub.set(source_offered=["search", "open_document", "request_user_input", "read_mcp_resource"])
    assert write(stub, "codex", source=source(tmp_path)) == MINUTES
    ran = stub.ran()
    settings = dict(ran["args"][i + 1].split("=", 1) for i, arg in enumerate(ran["args"]) if arg == "-c")
    assert json.loads(settings["mcp_servers.realminute.args"])[-1] == str(tmp_path / "live.json")
    assert json.loads(settings["mcp_servers.realminute.enabled_tools"]) == ["find_by_date", "open_document", "search"]
    assert settings["analytics.enabled"] == "false" and "--no-subagents" not in ran["args"]
    assert ran["model"]["slug"] == "second" and ran["model"]["shell_type"] == "disabled"
    disabled = {ran["args"][i + 1] for i, arg in enumerate(ran["args"]) if arg == "--disable"}
    assert {"shell_tool", "unified_exec"} <= disabled


@pytest.mark.parametrize("tool", ["opencode", "codex"])
@pytest.mark.parametrize("names, kind", [
    (("search", "open_document", "bash"), "tools_open"),
    (("search",), "cli_failed"),
    ((), "cli_failed"),
])
def test_a_tool_outside_the_list_or_a_missing_search_starts_no_run(stub, tmp_path, tool, names, kind):
    stub.set(source_offered=offered(tool, *names))
    with pytest.raises(AuthoringError) as caught:
        write(stub, tool, source=source(tmp_path))
    assert (caught.value.kind, stub.ran()) == (kind, None)


def test_only_source_tool_events_pass_and_only_the_last_step_is_the_answer(stub, tmp_path):
    used = {"type": "tool_use", "part": {"tool": "realminute_search"}}
    events = [{"type": "step_start", "part": {}}, {"type": "text", "part": {"text": "자료를 찾겠습니다."}}, used,
              {"type": "step_finish", "part": {"reason": "tool-calls"}}, *opencode_events()]
    stub.set(source_offered=offered("opencode", "search", "open_document"), opencode=events)
    assert write(stub, "opencode", source=source(tmp_path)) == MINUTES
    for bad in ("bash", "read", "webfetch", "search"):
        stub.set(source_offered=offered("opencode", "search", "open_document"),
                 opencode=opencode_events(MINUTES, {"type": "tool_use", "part": {"tool": bad}}))
        with pytest.raises(AuthoringError, match="tools_open"):
            write(stub, "opencode", source=source(tmp_path))

    call = {"type": "mcp_tool_call", "server": "realminute", "tool": "search"}
    stub.set(source_offered=["search", "open_document"], codex=codex_events(MINUTES, {"type": "item.completed", "item": call}))
    assert write(stub, "codex", source=source(tmp_path)) == MINUTES
    for item in ({**call, "server": "other"}, {**call, "tool": "publish_minutes"}, {"type": "command_execution"},
                 {"type": "web_search"}):
        stub.set(source_offered=["search", "open_document"],
                 codex=codex_events(MINUTES, {"type": "item.started", "item": item}))
        with pytest.raises(AuthoringError, match="tools_open"):
            write(stub, "codex", source=source(tmp_path))
    stub.set(codex=codex_events(MINUTES, {"type": "item.completed", "item": call}))
    with pytest.raises(AuthoringError, match="tools_open"):
        write(stub, "codex")


def test_a_company_model_the_connector_cannot_reach_is_refused(stub):
    for tool, model in (("opencode", "other-provider/muse-spark-1.3"), ("codex", "not-bundled")):
        with pytest.raises(AuthoringError, match="model_unsupported"):
            write(stub, tool, model=model)
        assert stub.ran() is None


@pytest.mark.parametrize("tool", ["opencode", "codex"])
def test_each_run_works_in_a_new_empty_folder_with_no_opencode_folder_above_it(stub, tmp_path, tool):
    stub.set(source_offered=offered(tool, "search", "open_document"))
    folders = []
    for _ in range(2):
        write(stub, tool, source=source(tmp_path), company=True)
        ran = stub.ran()
        work = Path(ran["where"])
        assert ran["cwd"] == []
        if tool == "opencode":
            assert not any((folder / ".opencode").exists() for folder in (work, *work.parents))
        assert not work.exists()
        folders.append(work)
    assert folders[0] != folders[1]


@pytest.mark.parametrize("sourced", [True, False])
def test_an_opencode_folder_above_the_work_folder_runs_nothing(stub, tmp_path, monkeypatch, sourced):
    temp = tmp_path / "temp"
    (tmp_path / ".opencode" / "plugins").mkdir(parents=True)
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    with pytest.raises(AuthoringError, match="workspace"):
        write(stub, "opencode", company=True, **({"source": source(tmp_path)} if sourced else {}))
    assert not (stub.root / "calls").exists()


CLAUDE = r'''
import json, os, sys, urllib.request
from pathlib import Path
home = Path(sys.argv[1]); args = sys.argv[2:]
plan = json.loads((home / "plan.json").read_text())
flags = "-p --tools --strict-mcp-config --safe-mode --setting-sources --no-session-persistence --permission-prompts " \
        "--output-format --verbose --include-hook-events"
if args == ["--help"]:
    print(flags); sys.exit()
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                      "subscriptionType": "max"})); sys.exit()
config = json.loads(Path(args[args.index("--mcp-config") + 1]).read_text()) if "--mcp-config" in args else {}
said = sys.stdin.read()
ran = {"args": args, "config": config, "env": dict(os.environ), "cwd": os.listdir(".")}
(home / ("run.json" if said != "ok" else "rehearsal.json")).write_text(json.dumps(ran))
if os.getenv("ANTHROPIC_BASE_URL"):
    body = json.dumps({"tools": [{"name": name} for name in plan["tools"]]}).encode()
    with urllib.request.urlopen(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", data=body) as response:
        response.read()
print(json.dumps({"type": "system", "subtype": "init", "tools": plan["tools"], "mcp_servers": plan["servers"]}))
if said != "ok":
    for block in plan["used"]:
        print(json.dumps({"type": "assistant", "message": {"content": [block]}}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": plan["answer"]}), flush=True)
'''
CLAUDE_TOOLS = [f"mcp__realminute__{name}" for name in ("search", "open_document")]
SERVERS = [{"name": "realminute", "status": "connected"}]


@pytest.fixture
def claude(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("the stub tool is a shell script")
    root = tmp_path.resolve() / "claude-tool"
    root.mkdir()
    (root / "fake.py").write_text(CLAUDE)
    (root / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{root / "fake.py"}" "{root}" "$@"\n')
    (root / "claude").chmod(0o700)
    monkeypatch.setattr(desktop_cli, "_claude_managed", lambda env: False)

    def run(tools=CLAUDE_TOOLS, servers=SERVERS, used=(), **kw):
        (root / "plan.json").write_text(json.dumps(
            {"tools": tools, "servers": servers, "used": list(used), "answer": MINUTES}))
        return desktop_cli.write("claude", {"PATH": str(root), "HOME": str(root)}, "지침", "회의",
                                 send.Send(send.permit("claude", lambda: True)), **kw)

    run.ran = lambda name="run": json.loads((root / f"{name}.json").read_text()) if (
        root / f"{name}.json").exists() else None
    return run


def test_claude_is_given_the_source_server_without_safe_mode_or_local_instructions(claude, tmp_path):
    used = {"type": "tool_use", "name": "mcp__realminute__search"}
    assert claude(model="claude-synthetic", source=source(tmp_path), used=[used]) == MINUTES
    ran, rehearsed = claude.ran(), claude.ran("rehearsal")
    assert "--safe-mode" not in ran["args"] and "--strict-mcp-config" in ran["args"]
    assert ran["args"][ran["args"].index("--tools") + 1] == ""
    assert set(ran["args"][ran["args"].index("--allowedTools") + 1].split(",")) == desktop_cli.source_tool_names("claude")
    assert ran["config"]["mcpServers"]["realminute"]["args"][-1] == str(tmp_path / "live.json")
    assert rehearsed["config"]["mcpServers"]["realminute"]["args"][-1] == str(tmp_path / "none.json")
    assert rehearsed["env"]["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")
    assert "ANTHROPIC_BASE_URL" not in ran["env"]
    assert ran["env"]["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1" and ran["cwd"] == []


@pytest.mark.parametrize("plan", [
    {"tools": [*CLAUDE_TOOLS, "Bash"]},
    {"servers": [*SERVERS, {"name": "other", "status": "connected"}]},
    {"servers": [{"name": "realminute", "status": "failed"}]},
    {"used": [{"type": "tool_use", "name": "Read"}]},
    {"used": [{"type": "server_tool_use", "name": "web_search"}]},
])
def test_claude_with_anything_but_the_source_tools_gives_no_minutes(claude, tmp_path, plan):
    with pytest.raises(AuthoringError, match="tools_open"):
        claude(source=source(tmp_path), **plan)


def test_claude_without_company_files_keeps_safe_mode_and_no_tool(claude):
    assert claude(tools=[], servers=[], model="claude-synthetic") == MINUTES
    ran = claude.ran()
    assert "--safe-mode" in ran["args"] and "--mcp-config" not in ran["args"]


class _Wired(_Switch):
    def ai_tool(self, tool, env, system, material, send, *, model="", source=None, company=False):
        should_cancel, still_on = send.should_cancel, send.permit.allowed
        self.assertTrue(company)
        self.prompts.append((tool, system, material, source))
        return self.answer

    def setUp(self):
        self.prompts, self.answer = [], MINUTES.replace("# 축제", "# 합성 회의") + "\n## 결정\n- 금요일에 연다\n"
        super().setUp()

    def company_files(self, session):
        folder = session.session_dir / "company"
        folder.mkdir()
        (folder / "weekly_plan.md").write_text("SENTINEL-WEEKLY", encoding="utf-8")
        (folder / "source.md").write_text("SENTINEL-RECEIPT", encoding="utf-8")
        session.bundle_path.write_text(
            "# 전사록\n\n## [지식 검색 연계 맥락]\nSENTINEL-KNOWLEDGE\n\n## [상세 전사 세그먼트]\n발언: 금요일에 연다\n",
            encoding="utf-8")
        (session.session_dir / "transcription_bundle.json").write_text('{"metadata": {}}', encoding="utf-8")
        session.attachments_dir.mkdir(parents=True, exist_ok=True)
        (session.attachments_dir / "agenda.md").write_text("첨부: 합성 안건", encoding="utf-8")
        session.project = session.project_id = "합성사업"
        session.project_source = "wiki"
        session._save_metadata()
        return folder

    def run_with(self, session, job_id, state):
        folder = self.company_files(session)
        with mock.patch.object(pipeline, "prepare_weekly_plan_input", lambda *a: folder / "weekly_plan.md"), \
                mock.patch.object(pipeline, "gate_receipt_source_files", lambda *a: [folder / "source.md"]), \
                mock.patch.object(recording_server, "authoring_reference", lambda *a: "SENTINEL-ONE-SHOT"), \
                mock.patch.object(recording_server, "refresh_session_inputs_bundle", lambda *a, **k: None), \
                mock.patch.object(recording_server, "session_inputs_bundle_is_complete", lambda s: True):
            return self.author(session, job_id, **self.consent(state, PLACES["spark"]))


class WhatReachesTheAI(_Wired):
    def test_switch_off_sends_no_company_material_without_confirmation(self):
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}):
            for state in ("none", "without"):
                with self.subTest(state=state):
                    self.prompts.clear()
                    record = self.run_with(self.meeting(), f"off-{state}", state)
                    self.assertEqual(self.ai.calls, [])
                    self.assertFalse(rc.tickets_dir(self.root).exists())
                    if state == "none":
                        self.assertEqual((record["stage"], self.prompts), ("failed", []))
                    else:
                        self.assertEqual([tool for tool, *_ in self.prompts], ["opencode", "codex"])
                        for _, system, material, source in self.prompts:
                            self.assertIn("합성 메모", material)
                            self.assertNotIn("SENTINEL", system + material)
                            self.assertIsNone(source)

    def test_only_the_listed_things_are_in_the_prompt(self):
        for state in ("once", "without"):
            with self.subTest(state=state):
                self.prompts.clear()
                session = self.meeting()
                self.run_with(session, f"s-{state}", state)
                self.assertEqual([tool for tool, *_ in self.prompts], ["opencode", "codex"])
                for tool, system, material, given in self.prompts:
                    sent = system + material
                    for allowed in ("발언: 금요일에 연다", "합성 메모", "첨부: 합성 안건", "<사업>\n합성사업"):
                        self.assertIn(allowed, material)
                    for hidden in ("SENTINEL", "qw", str(self.root), "find-by-handle", "company/"):
                        self.assertNotIn(hidden, sent)
                    self.assertEqual(given is not None, state == "once")
                    self.assertEqual("사내 자료 검색 도구" in system, state == "once")
                    for rule in ("다른 말로 2번 이상 검색", "open_document로 문서를 열어 확인"):
                        self.assertEqual(rule in system, state == "once")
                    self.assertEqual("검색과 파일 도구가 없습니다" in system, state == "without")

    def test_the_meeting_is_told_how_much_was_searched_or_that_nothing_was(self):
        def searched(tool, env, system, material, send, *, model="", source=None, company=False):
            should_cancel, still_on = send.should_cancel, send.permit.allowed
            source_tools.stats_path(Path(source.with_ticket[-1])).write_text(
                json.dumps({"searches": 3, "documents": 2, "connection_failed": True}))
            return self.answer

        session = self.meeting()
        with mock.patch.object(desktop_cli, "write", searched):
            record = self.run_with(session, "stats", "once")
        self.assertIn("자료 검색 3회, 문서 2건. 자료 연결 실패.", record["result"]["report_text"])
        self.assertEqual(list(rc.tickets_dir(self.root).iterdir()), [])
        record = self.author(self.meeting(), "none-searched", **self.consent("without", PLACES["spark"]))
        self.assertIn(source_writer.NO_SEARCH, record["result"]["report_text"])

    def test_a_missing_or_unusable_source_command_runs_no_ai(self):
        for index, command in enumerate(("", "not-a-list")):
            with self.subTest(command=command), mock.patch.dict(os.environ, {"MINUTES_MCP_SEARCH_COMMAND": command}):
                record = self.run_with(self.meeting(), f"bad-{index}", "once")
                self.assertEqual((record["stage"], self.prompts, self.ai.calls), ("failed", [], []))
                self.assertIn("연결 설정", record["error"])

    def test_consent_or_admin_permission_withdrawn_before_the_run_starts_stops_it(self):
        for job_id, withdraw in (
            ("w-consent", lambda: rc.set_preferences(self.root, "alice", PLACES["spark"], "ask")),
            ("w-admin", lambda: self.admin("admin_off", "spark")),
        ):
            with self.subTest(job_id):
                self.admin("once", "spark")
                self.prompts.clear()
                session = self.meeting()
                kw = self.consent("always", PLACES["spark"])
                real = source_writer.runner

                def withdrawn_then(choice):
                    withdraw()
                    return real(choice)

                with mock.patch.object(source_writer, "runner", withdrawn_then):
                    record = self.author(session, job_id, **kw)
                self.assertEqual((record["stage"], self.prompts), ("failed", []))

    def test_cancelling_a_running_job_revokes_its_ticket_before_the_runner_returns(self):
        session = self.meeting()
        observed = []

        def cancel(tool, env, system, material, send, *, model="", source=None, company=False):
            should_cancel, still_on = send.should_cancel, send.permit.allowed
            ticket = Path(source.with_ticket[-1])
            assert source_tools.load_live_ticket(ticket) is not None
            result = self.server.cancel_minutes_job(session.session_id)
            observed.append((result["status"], ticket.exists(), should_cancel()))
            raise InterruptedError

        with mock.patch.object(desktop_cli, "write", cancel):
            record = self.run_with(session, "cancelled", "once")
        self.assertEqual(observed, [(200, False, True)])
        self.assertEqual(record["stage"], "cancelled")


class TheThreeFeatures(_Wired):
    def test_questions_are_split_off_stored_and_answered(self):
        body = self.answer
        self.answer = body + '\n<<<확인 질문>>>\n[{"question": "언제로 정했나요?", "context": "결정"}]'
        session = self.meeting()
        record = self.run_with(session, "q", "once")
        self.assertEqual(record["stage"], "awaiting_answer")
        self.assertEqual(record["result"]["questions"][0]["id"], "q1")
        written = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
        self.assertNotIn("<<<", written)
        self.assertNotIn("언제로 정했나요", written)

        self.answer = body
        self.prompts.clear()
        result = self.server.resume_minutes_job(
            "q", [{"id": "q1", "answer": "금요일"}], **self.consent("once", PLACES["spark"]))
        self.assertTrue(result["ok"], result)
        self.assertIn("언제로 정했나요?\n  답: 금요일", self.prompts[0][2])
        self.assertNotIn("<<<확인 질문>>>", self.prompts[0][1])

    def test_the_external_document_is_saved_beside_the_minutes(self):
        session = self.meeting()
        session.doc_profile = {**PROFILE, "usage": "외부제출형"}
        self.answer += "\n<<<외부제출형>>>\n# 합성 회의\n\n## 회의 개요\n- 목적: 외부 공유"
        self.run_with(session, "e", "once")
        external = session.session_dir / "minutes" / "v1" / "v1-e.md"
        self.assertIn("외부 공유", external.read_text(encoding="utf-8"))
        self.assertNotIn("외부 공유", (external.parent / "minutes.md").read_text(encoding="utf-8"))
        self.assertIn("<<<외부제출형>>>", self.prompts[0][1])
        self.assertIn("<기존 외부제출형>", self.prompts[1][2])

    def test_a_missing_external_document_is_said(self):
        session = self.meeting()
        session.doc_profile = {**PROFILE, "usage": "외부제출형"}
        record = self.run_with(session, "m", "once")
        self.assertIn("외부제출형은 만들지 못했습니다", record["result"]["report_text"])


class _FakeResponsesApi(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.server.seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        text, item = self.server.answer, {"type": "message", "id": "m", "role": "assistant", "content": []}
        response = {"id": "r", "object": "response", "created_at": 1, "model": "synthetic", "output": []}
        part = {"type": "output_text", "text": text, "annotations": []}
        events = [
            ("response.created", {"response": response}),
            ("response.output_item.added", {"output_index": 0, "item": item}),
            ("response.output_text.delta", {"item_id": "m", "output_index": 0, "content_index": 0, "delta": text}),
            ("response.output_item.done", {"output_index": 0, "item": {**item, "content": [part]}}),
            ("response.completed", {"response": {**response, "usage": {
                "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}),
        ]
        body = desktop_cli._sse([(name, {"type": name, "sequence_number": i, **data})
                                 for i, (name, data) in enumerate(events)])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class InstalledSpark(_Switch):
    def test_the_default_spark_saves_minutes_without_sources_through_the_installed_cli(self):
        executable = installed("opencode")
        self.assertEqual(job.OPENCODE_MODEL, "opencode/muse-spark-1.3")
        model = ThreadingHTTPServer(("127.0.0.1", 0), _FakeResponsesApi)
        model.seen, model.answer = [], MINUTES.replace("# 축제", "# 합성 회의") + "\n## 결정\n- 설치된 도구가 쓴 문장\n"
        threading.Thread(target=model.serve_forever, daemon=True).start()
        self.addCleanup(model.server_close)
        self.addCleanup(model.shutdown)
        home = self.root / "cli-home"
        (home / "data" / "opencode").mkdir(parents=True)
        (home / "data" / "opencode" / "auth.json").write_text(json.dumps(
            {name: {"type": "api", "key": "synthetic"} for name in ("opencode", "opencode-go")}), encoding="utf-8")
        (home / "opencode").symlink_to(executable)
        for switch in ("spark", ""):
            with self.subTest(switch=switch), mock.patch.dict(os.environ, {
                "MINUTES_MCP_WRITERS": switch, "PATH": f"{home}:/usr/bin:/bin", "HOME": str(home),
                "XDG_DATA_HOME": str(home / "data"), "NO_PROXY": "127.0.0.1",
            }), mock.patch.object(desktop_cli, "write", WRITE), mock.patch.dict(
                    desktop_cli.OPENCODE_BACKENDS, {"opencode": f"http://127.0.0.1:{model.server_port}/v1"}):
                model.seen.clear()
                session = self.meeting()
                record = self.author(session, f"installed-{switch}", **self.consent("without", PLACES["spark"]))
                self.assertEqual(record["stage"], "review_pending", record.get("error"))
                saved = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
                self.assertIn("설치된 도구가 쓴 문장", saved)
                self.assertEqual([path for path, _ in model.seen], ["/v1/responses"])
                self.assertEqual(desktop_cli._offered_tools(model.seen[0][1]), [])
                self.assertIn("합성 메모: 일정 협의", json.dumps(model.seen[0][1], ensure_ascii=False))
                self.assertEqual(self.ai.calls, [])


def test_claude_is_told_not_to_add_its_tool_search_placeholder(claude, tmp_path):
    claude(source=source(tmp_path))
    assert [claude.ran(name)["env"]["ENABLE_TOOL_SEARCH"] for name in ("rehearsal", "run")] == ["0", "0"]
