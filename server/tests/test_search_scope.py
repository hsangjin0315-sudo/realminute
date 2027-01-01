from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

import test_access_rollout as rollout
import test_authoring_choices
from opencode_rules import agents, decision
from realminute import access, context, job, model_guard, search_scope
from realminute.search_scope import NOTHING, Scope, _digest

A, B, C = rollout.ids("seojin", "minho", "yuna")
HIDDEN = "projects/p1/meetings/hidden.md"
SCOPE = Scope(frozenset({"p1"}), frozenset({_digest(HIDDEN.split("/"))}))


@pytest.mark.parametrize("document, project, shown", [
    ("projects/p1/Home.md", "", True),
    ("projects/p2/Home.md", "", False),
    ("wiki/Projects/p2/Home.md", "", False),
    ("projects\\p2\\Home.md", "", False),
    ("projects/p2.md", "", False),
    ("projects/p1/../p2/Home.md", "", False),
    ("glossary/terms.md", "", True),
    (HIDDEN, "", False),
    (f"/kb/{HIDDEN}", "", False),
    ("opaque-id", "p2", False),
    ("opaque-id", "p1", True),
])
def test_what_a_scope_shows(document, project, shown):
    assert SCOPE.shows(document, project) is shown
    assert not NOTHING.shows(document, project)


def test_a_knowledge_base_may_itself_lie_in_a_folder_called_projects():
    assert SCOPE.shows("/home/demo/projects/kb/projects/p1/Home.md", under="/home/demo/projects/kb")
    assert not SCOPE.shows("/home/demo/projects/kb/projects/p2/Home.md", under="/home/demo/projects/kb")


@pytest.mark.parametrize("stored", ["", "[]", "{}", '{"projects": ["p1"]}', '{"nothing": true, "projects": [], "documents": []}'])
def test_an_unreadable_scope_shows_nothing(tmp_path, stored):
    (tmp_path / "scope.json").write_text(stored, encoding="utf-8")
    assert search_scope.read(tmp_path / "scope.json") == NOTHING
    assert search_scope.read(tmp_path / "missing.json") == NOTHING


class _Provider:
    name = "fake"

    def search(self, query, top_k=4):
        paths = ["projects/p2/a.md", "projects/p2/b.md", HIDDEN, "projects/p1/Home.md", "general.md"]
        return [context.SearchHit(path, "Title of " + path, 1.0) for path in paths[:top_k]]


class _Registry:
    name = "fake"

    def __init__(self, root):
        self.root = root

    def list(self):
        return [context.ProjectRef(pid, "Label " + pid) for pid in ("p1", "p2")]

    def resolve(self, pid):
        docs = self.root / "projects" / pid
        return context.ProjectContext(pid, "Label " + pid, str(docs / "Home.md"), str(docs),
                                      tuple(str(p) for p in sorted(docs.glob("meetings/*.md")))) if docs.is_dir() else None


@pytest.fixture
def kb(tmp_path):
    root = tmp_path / "kb"
    for name in ("projects/p1/Home.md", HIDDEN, "projects/p1/meetings/open.md", "projects/p2/Home.md",
                 "projects/p2/meetings/m.md", "general.md"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("CONTENT " + name, encoding="utf-8")
    with mock.patch.object(context, "resolve_project_registry", lambda *a, **k: _Registry(root)), \
            mock.patch.object(context, "resolve_search_provider", lambda *a, **k: _Provider()):
        yield root


def cli(*argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = context.main(list(argv))
    return code, json.loads(out.getvalue())


def test_the_search_command_leaves_out_what_the_requester_may_not_see(kb, tmp_path):
    path = tmp_path / "scope.json"
    path.write_text(json.dumps({"projects": ["p1"], "documents": sorted(SCOPE.document_digests), "nothing": False}))
    scoped = ("--scope", str(path))
    assert [h["path"] for h in cli(*scoped, "search", "x", "--top", "2")[1]["hits"]] == ["projects/p1/Home.md", "general.md"]
    assert [p["id"] for p in cli(*scoped, "project", "list")[1]["projects"]] == ["p1"]
    assert cli(*scoped, "project", "resolve", "p2")[1]["project"] is None
    prior = cli(*scoped, "project", "resolve", "p1")[1]["project"]["prior_minutes"]
    assert [Path(p).name for p in prior] == ["open.md"]
    assert len(cli("search", "x")[1]["hits"]) == 4
    path.unlink()
    assert cli(*scoped, "search", "x")[1]["hits"] == []


@pytest.fixture
def run(kb, tmp_path, monkeypatch):
    session = tmp_path / "recordings" / "meeting-a"
    session.mkdir(parents=True)
    (session / "metadata.json").write_text("{}")
    (session / "transcription_bundle.json").write_text("{}")
    (session / search_scope.SCOPE_FILE).write_text(
        json.dumps({"projects": ["p1"], "documents": sorted(SCOPE.document_digests), "nothing": False}))
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(kb))
    monkeypatch.setattr(access, "_keeps_history", lambda: True)
    return session


SHOWN = ("projects/p1/Home.md", "projects/p1/meetings/open.md", "general.md")
KEPT_BACK = (HIDDEN, "projects/p2/Home.md", "projects/p2/meetings/m.md")
META = {"project_source": "fixed", "project_id": "p1", "project": "Demo"}


def claude_argv(session, meta=META):
    return job.build_claude_authoring_argv(session / "transcription_bundle.json", dict(job.DEFAULT_PROFILE), meta, session)


def copied_documents(session, **kw):
    shutil.rmtree(session / model_guard.WORK_DIR, ignore_errors=True)
    (session / model_guard.WORK_DIR).mkdir()
    documents = job._model_documents(session, **kw)
    documents.copy()
    return documents


def assert_only_the_shown_are_copied(session, kb, **kw):
    documents = copied_documents(session, **kw)
    assert [name for name in (*SHOWN, *KEPT_BACK) if documents.copy_of(kb / name).is_file()] == list(SHOWN)
    everything = "".join(path.read_text(encoding="utf-8", errors="replace")
                         for path in (session / model_guard.WORK_DIR).rglob("*") if path.is_file())
    assert "CONTENT general.md" in everything and "hidden.md" not in everything and "projects/p2" not in everything
    return documents


@pytest.mark.parametrize("kw", [{}, {"opencode": True}], ids=["claude and codex", "opencode"])
def test_the_copy_holds_only_what_the_requester_may_see(run, kb, kw):
    assert_only_the_shown_are_copied(run, kb, **kw)


def test_no_other_name_of_a_hidden_document_reaches_the_copy(run, kb, monkeypatch):
    (kb / "alias.md").symlink_to(kb / HIDDEN)
    (kb / "other").symlink_to(kb / "projects" / "p2")
    second = kb.parent / "second"
    second.mkdir()
    (second / "again.md").symlink_to(kb / "projects" / "p2" / "Home.md")
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", f"{kb}:{second}:{kb / 'projects' / 'p2'}")
    documents = copied_documents(run)
    held = "".join(path.read_text(encoding="utf-8", errors="replace")
                   for path in (run / model_guard.WORK_DIR).rglob("*") if path.is_file())
    assert documents.copy_of(kb / "general.md").is_file()
    assert "CONTENT projects/p2" not in held and f"CONTENT {HIDDEN}" not in held


def test_a_hidden_project_kept_outside_a_projects_folder_is_not_copied(run, kb, monkeypatch):
    (kb / "projects" / "p2").rename(kb / "client-b")
    registry = _Registry(kb)
    monkeypatch.setattr(registry, "resolve", lambda pid: context.ProjectContext(
        pid, pid, "", str(kb / ("client-b" if pid == "p2" else "projects/p1")), ()))
    monkeypatch.setattr(context, "resolve_project_registry", lambda *a, **k: registry)
    documents = copied_documents(run)
    assert documents.copy_of(kb / "general.md").is_file()
    assert not documents.copy_of(kb / "client-b" / "Home.md").exists()


def test_a_scope_that_shows_nothing_copies_no_document(run, kb):
    (run / search_scope.SCOPE_FILE).write_text("damaged")
    documents = copied_documents(run)
    assert not [name for name in (*SHOWN, *KEPT_BACK) if documents.copy_of(kb / name).exists()]


def test_a_review_is_not_handed_a_hidden_document_the_writer_cited(run, kb):
    (run / "minutes").mkdir()
    (run / job.GATE_RECEIPT_FILENAME).write_text(json.dumps({job.GATE_IDS[0]: {
        "done": True, "note": "x", "sources": [str(kb / name) for name in (*KEPT_BACK, *SHOWN)]}}))
    cited = job.gate_receipt_source_files(run, allowed_folders=job.review_reference_folders(META, run))
    assert cited == [kb / name for name in SHOWN]


def test_claude_may_not_open_or_search_past_the_scope(run, kb):
    argv = claude_argv(run)
    assert [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"] == [str(run / "minutes")]
    tools = argv[argv.index("--allowedTools") + 1]
    scope = f"--scope {run}/.model-work/search-scope.json"
    assert tools.count("Bash(") == tools.count(scope)
    assert f"{scope} search" in argv[2] and "hidden.md" not in argv[2] and "open.md" in argv[2]


def test_a_requester_outside_the_project_gets_none_of_its_documents(run, kb):
    argv = claude_argv(run, {**META, "project_id": "p2"})
    assert "projects/p2" not in argv[2]
    assert not any(str(kb / "projects/p2") in arg for arg in argv if arg != argv[argv.index("--settings") + 1])


def test_opencode_one_shot_may_not_open_or_search_past_the_scope(run, kb):
    documents = copied_documents(run, opencode=True)
    for agent in agents(job.build_one_shot_env(session_dir=run)).values():
        for name in (*SHOWN, *KEPT_BACK):
            assert decision(agent, "external_directory", kb / name) == "deny", name
        for name in SHOWN:
            for action in ("read", "external_directory"):
                assert decision(agent, action, documents.copy_of(kb / name)) == "allow", (action, name)
        assert decision(agent, "glob") == "deny"
        assert decision(agent, "shell", f'{job.search_cli()} search "x"') == "deny"
        assert decision(agent, "shell", f'{job._scoped_cli(job.search_cli(), run)} search "x"') == "allow"


def test_opencode_server_may_not_open_or_search_past_the_scope(run, kb):
    documents = copied_documents(run, opencode=True)
    runner = job.OpencodeServerRunner.__new__(job.OpencodeServerRunner)
    replies = []
    client = SimpleNamespace(permission_reply=lambda sid, rid, reply: replies.append(reply) or (200, {}))

    def ask(action, resource):
        runner._handle_permission(client, {"id": "p", "action": action, "resources": [str(resource)]}, "/", str(run))
        return replies[-1]

    with mock.patch.object(job, "SERVER_AUTO_PERMISSION", True):
        for action in ("read", "external_directory"):
            assert [ask(action, documents.copy_of(kb / name)) for name in SHOWN] == ["once"] * 3
            assert [ask(action, kb / name) for name in (*SHOWN, *KEPT_BACK)] == ["reject"] * 6
        assert ask("glob", "**/*.md") == "reject"
        assert ask("shell", f'{job.search_cli()} search "x"') == "reject"
        assert ask("shell", f'{job._scoped_cli(job.search_cli(), run)} search "x"') == "once"
        other = f"{job.search_cli()} --scope /tmp/other.json"
        assert ask("shell", f'{other} search "x"') == "reject"
    assert decision(next(iter(agents(job._server_authoring_env()).values())), "glob") == "ask"


def codex_settings(session):
    argv = job.build_codex_review_argv(session / "transcription_bundle.json", {}, META, session, (), 1, 2)
    return [arg for flag, value in zip(argv, argv[1:]) if flag == "-c" for arg in (flag, value)]


def test_codex_may_not_open_past_the_scope(run, kb):
    table = next(s for s in codex_settings(run) if s.startswith("permissions.minutes.filesystem="))
    assert f'"{run / ".model-work"}"="read"' in table
    assert not re.search(re.escape(str(kb)) + r'[^"]*"="(read|write)"', table)


def test_codex_is_refused_a_hidden_project_that_lies_beside_a_program(run, kb, monkeypatch):
    tool = kb / "find.py"
    tool.write_text("")
    monkeypatch.setenv("MINUTES_SEARCH_CLI", f"python3 {tool}")
    monkeypatch.delenv("MINUTES_REFERENCE_DIRS")
    table = next(s for s in codex_settings(run) if s.startswith("permissions.minutes.filesystem="))
    for name in ("projects/p2", HIDDEN):
        assert f'"{kb / name}"="deny"' in table


@pytest.mark.skipif(not sys.platform.startswith("linux") or shutil.which(job.CODEX_BIN) is None, reason="needs codex")
def test_the_codex_sandbox_really_refuses_them(run, kb):
    documents = copied_documents(run)
    (run / "minutes").mkdir()
    names = (*(documents.copy_of(kb / name) for name in (*SHOWN, *KEPT_BACK)), *(kb / name for name in (*SHOWN, *KEPT_BACK)))
    done = subprocess.run(
        [job.CODEX_BIN, "sandbox", *codex_settings(run), "--", "cat", *map(str, names)],
        cwd=run / ".model-work", capture_output=True, text=True, timeout=60)
    if "CONTENT" not in done.stdout:
        pytest.skip("the codex sandbox does not start here: " + done.stderr[:200])
    assert re.findall(r"CONTENT (\S+?\.md)", done.stdout) == list(SHOWN)


def test_a_codex_search_without_the_option_keeps_the_scope(run, kb, tmp_path, monkeypatch):
    from realminute import desktop_cli
    codex = tmp_path / "codex"
    codex.write_text(f"#!/bin/sh\nenv > {tmp_path}/env.txt\n")
    codex.chmod(0o755)
    monkeypatch.setattr(desktop_cli, "locked_review_catalog", lambda *a: "{}")
    (run / "minutes" / "v1").mkdir(parents=True)
    (run / "minutes" / "v1" / "minutes.md").write_text("# Demo")
    runner = job.CodexReviewAdapter(codex_bin=str(codex))
    runner.review(run / "transcription_bundle.json", dict(job.DEFAULT_PROFILE), META,
               {"version": 1, "minutes_path": str(run / "minutes/v1/minutes.md")})
    given = dict(line.split("=", 1) for line in (tmp_path / "env.txt").read_text().splitlines() if "=" in line)
    path = Path(given["MINUTES_SEARCH_SCOPE"])
    path.parent.mkdir(exist_ok=True)
    path.write_text((run / search_scope.SCOPE_FILE).read_text())
    monkeypatch.setenv("MINUTES_SEARCH_SCOPE", str(path))
    assert [h["path"] for h in cli("search", "x")[1]["hits"]] == ["projects/p1/Home.md", "general.md"]
    assert cli("project", "resolve", "p2")[1]["project"] is None
    path.unlink()
    assert cli("search", "x")[1]["hits"] == []


def test_without_access_control_nothing_changes(run, kb, monkeypatch):
    monkeypatch.setattr(access, "_keeps_history", lambda: False)
    argv = claude_argv(run)
    documents = copied_documents(run)
    assert "--scope" not in " ".join(argv) and str(documents.copy_of(kb / HIDDEN)) in argv[2]
    assert all(documents.copy_of(kb / name).is_file() for name in (*SHOWN, *KEPT_BACK))


@pytest.mark.parametrize("place", ["meeting-b", "meeting-b/minutes", "_trash/old", "_access", ".mcp-attempts/attempt-x"])
def test_no_reference_folder_reaches_another_meeting(run, monkeypatch, place):
    target = run.parent / place
    target.mkdir(parents=True)
    (run.parent / "meeting-b").mkdir(exist_ok=True)
    (run.parent / "meeting-b" / "metadata.json").write_text("{}")
    (target / "secret.md").write_text("SECRET")
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(target))
    assert target not in model_guard.reference_folders(run, run.parent.parent / "agent")
    assert target not in job.review_reference_folders(META, run)
    for opencode in (False, True):
        documents = copied_documents(run, opencode=opencode)
        assert target not in documents.originals
        assert not [path for path in (run / model_guard.WORK_DIR).rglob("*") if path.name == "secret.md"]
    attempt = run.parent / ".mcp-attempts" / "attempt-1"
    attempt.mkdir(parents=True)
    assert target not in model_guard.reference_folders(attempt, run.parent.parent / "agent")


class RequesterTest(rollout.RolloutCase):
    IN_P1 = {"project": "Demo project", "project_source": "fixed", "project_id": "p1"}

    def setUp(self):
        super().setUp()
        access.change_projects(self.root(), lambda data: data["projects"].update(
            {"p1": {"members": [A, B]}, "p2": {"members": [A, C]}}))

    def published(self, name):
        sid = self.prepare("seojin", **self.IN_P1)
        ingest = self.root() / sid / "ingest"
        ingest.mkdir()
        (ingest / "state.json").write_text(json.dumps(
            {"records": {}, "applied": [{"id": name}]}), encoding="utf-8")
        return sid

    def scope(self, user):
        return search_scope.for_person(rollout.test_access.ACCOUNTS[user], self.root())

    def test_a_person_sees_their_projects_and_no_document_of_a_closed_meeting(self):
        sid = self.published(HIDDEN)
        self.assertEqual({"p1", "p2"}, self.scope("seojin").projects)
        self.assertTrue(self.scope("minho").shows(HIDDEN))
        self.assertFalse(self.scope("minho").shows("projects/p2/Home.md"))
        self.assertFalse(self.scope("yuna").shows(HIDDEN))
        access.set_grant(self.root(), sid, "user", B, "none")
        self.assertFalse(self.scope("minho").shows(HIDDEN))
        self.assertTrue(self.scope("minho").shows("projects/p1/Home.md"))
        self.assertTrue(self.scope("seojin").shows(HIDDEN))
        self.assertFalse(search_scope.for_person(rollout.GUEST, self.root()).projects)

    def test_the_scope_file_names_no_meeting(self):
        self.published("projects/p1/meetings/quiet-merger.md")
        sid = self.prepare("yuna")
        search_scope.prepare(self.root() / sid, None)
        stored = (self.root() / sid / search_scope.SCOPE_FILE).read_text(encoding="utf-8")
        self.assertNotIn("quiet-merger", stored)
        self.assertEqual(["p2"], json.loads(stored)["projects"])

    def test_a_scope_that_cannot_be_judged_shows_nothing(self):
        sid = self.prepare("seojin", **self.IN_P1)
        (self.root() / "_access" / "projects.json").write_text("{", encoding="utf-8")
        self.assertEqual(NOTHING, search_scope.prepare(self.root() / sid, {"id": A, "groups": []}))

    def test_every_way_of_asking_records_who_asked_and_no_reply_shows_it(self):
        from realminute import web
        sid = self.prepare("seojin", **self.IN_P1)
        test_authoring_choices.settings(self.root(), "spark", spark={"excerpts": False})
        seen = []
        backend = SimpleNamespace(
            submit_revise_job=lambda *a, **k: seen.append(k["requester"]) or {"ok": False, "status": 409, "error": "x"},
            submit_review_only_job=lambda *a, **k: seen.append(k["requester"]) or {"ok": False, "status": 409, "error": "x"},
            resume_minutes_job=lambda *a, **k: seen.append(k["requester"]) or {"ok": False, "status": 409, "error": "x"})
        self.backend.job_store.create("j1", sid, "minutes", {"requested_by": {"id": B, "groups": ["team-a"]}})
        for name in vars(backend):
            patch = mock.patch.object(self.backend, name, getattr(backend, name))
            patch.start()
            self.addCleanup(patch.stop)
        for path, body in (("revise", {"session_id": sid, "request_text": "x"}),
                           ("review/resume", {"session_id": sid, "version": 1}),
                           ("answer", {"job_id": "j1", "answers": [{"id": "q1", "answer": "x"}]})):
            self.request("minho", "POST", "/api/meetings/" + path, body)
        self.assertEqual([{"id": B, "groups": ["team-a"]}] * len(seen), seen)
        self.assertEqual(3, len(seen))
        self.assertNotIn("requested_by", self.request("seojin", "GET", "/api/meetings/job?job_id=j1")[1])
        self.assertLessEqual({"requested_by", "referenced_meetings"}, web._KEYS_STRIPPED_FROM_REPLIES)
        self.assertEqual({"id": B, "groups": ["team-a"]}, self.backend._requester("j1"))
