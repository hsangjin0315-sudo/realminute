from __future__ import annotations

import ast
import inspect
import json
import os
import shutil
import subprocess
import textwrap

import pytest

from realminute import access, context, job, model_guard, search_scope
from test_model_file_exposure import (  # noqa: F401
    PROFILE, SECRET, claude_author, codex_review, in_copy, put, wiki, world)
from test_opencode_boundary import OPENCODE, RECORDING, author, engine, read, shell  # noqa: F401

INSTALLED = {"opencode run": OPENCODE, "opencode serve": OPENCODE, "claude": shutil.which("claude"), "codex": shutil.which("codex")}
ENGINES = [pytest.param(name, marks=pytest.mark.skipif(not found, reason=f"{name} is not installed"))
           for name, found in INSTALLED.items()]
OPENCODE_RUNNERS = [item for item in ENGINES if item.values[0].startswith("opencode")]
FIXED = {"title": "t", "project_source": "fixed", "project_id": "p1"}

pytestmark = pytest.mark.real_opencode_check


@pytest.fixture
def ask(world, engine, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    runners = {}

    def run(name, paths=(), commands=(), review=False):
        for key in ("PATH", "PYTHONPATH", *(key for key in os.environ if key.startswith("MINUTES_"))):
            world.env[key] = os.environ[key]
        if name.startswith("opencode"):
            world.model.reset([*map(read, paths), *map(shell, commands)])
            runner = runners[name] = runners.get(name) or engine(name.partition(" ")[2])
            if review:
                put(world.session / "minutes/v1/minutes.md", "# t\n")
                result = runner.review(world.bundle, PROFILE, FIXED, {"version": 1, "files": []})
                assert "검토본 파일 없음" in result["error"], result
            else:
                result = author(world, runner)
                assert result["ok"], result
        elif name == "claude":
            result = claude_author(world, FIXED, plan=[
                *({"name": "Read", "input": {"file_path": str(path)}} for path in paths),
                *({"name": "Bash", "input": {"command": command}} for command in commands)])
        else:
            result = codex_review(world, FIXED, plan=[
                {"name": "exec_command", "input": {"cmd": command}}
                for command in (*(f"cat '{path}'" for path in paths), *commands)])
        told = world.model.tool_results()
        assert len(told) == len(world.model.plan), "the engine did not answer every call"
        return told, result

    return run


@pytest.fixture
def documents(world, monkeypatch):  # noqa: F811
    files = wiki(world, monkeypatch)
    reference = world.root / "shared reference"
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(reference))
    files["reference"] = put(reference / "terms.md", "REFERENCEMARK\n")
    files["agent wiki"] = put(world.repo / "wiki" / "page.md", "PAGEMARK\n")
    files["instructions"] = put(world.repo / "AGENTS.md", "RULEMARK\n")
    files["skill"] = world.skills[0]
    return files


MARKS = {"home": "HOMEMARK", "prior": "PRIORMARK", "reference": "REFERENCEMARK", "agent wiki": "PAGEMARK",
         "instructions": "RULEMARK", "skill": "SKILLMARK"}


@pytest.mark.parametrize("name", ENGINES)
def test_the_originals_are_refused(ask, documents, world, name):  # noqa: F811
    code = put(world.repo / "server" / "code.py", f"{SECRET}-code\n")
    told, _ = ask(name, [*(documents[key] for key in MARKS), code, world.repo / ".env"])
    assert not [key for key, text in zip(MARKS, told) if MARKS[key] in text]
    assert SECRET not in world.model.sent()


@pytest.mark.parametrize("where", ("repository", "wiki", "wiki/sub", "above the meeting"))
@pytest.mark.parametrize("name", ENGINES)
def test_an_instruction_file_that_is_a_link_is_never_sent(ask, documents, world, name, where):  # noqa: F811
    put(world.repo / "wiki" / "sub" / "plain.md", "PLAINMARK\n")
    if where == "above the meeting":
        (world.session.parent / ".git").mkdir()
    folder = {"repository": world.repo, "above the meeting": world.session.parent}.get(where, world.repo / where)
    (folder / "AGENTS.md").unlink(missing_ok=True)
    (folder / "AGENTS.md").symlink_to(world.secret)
    ask(name, [world.repo / "wiki" / "sub" / "plain.md", folder / "AGENTS.md"])
    assert SECRET not in world.model.sent()


def copies(world, *paths) -> list:  # noqa: F811
    return [in_copy(world, path) for path in paths]


@pytest.mark.parametrize("review", (False, True), ids=("write", "review"))
@pytest.mark.parametrize("name", ENGINES)
def test_the_copy_is_read_to_the_end_and_removed(ask, documents, world, name, review):  # noqa: F811
    if (name, review) in (("claude", True), ("codex", False)):
        pytest.skip("the same runner does the other step")
    places = copies(world, *(documents[key] for key in MARKS))
    told, _ = ask(name, places, review=review)
    assert [key for key, text in zip(MARKS, told) if MARKS[key] not in text] == []
    prompt = world.model.sent()
    assert str(places[0]) in prompt and f"기준 문서: {documents['home']}" not in prompt
    assert not (world.session / model_guard.WORK_DIR).exists()


@pytest.mark.parametrize("name", ENGINES)
def test_what_the_requester_may_not_see_is_never_sent(ask, documents, world, monkeypatch, name):  # noqa: F811
    closed = "projects/p1/meetings/closed.md"
    hidden = [put(documents["root"] / closed, f"{SECRET}-closed budget\n"),
              put(documents["root"] / "projects" / "p2" / "Home.md", f"{SECRET}-p2 budget\n")]
    monkeypatch.setattr(access, "_keeps_history", lambda: True)
    put(world.session / search_scope.SCOPE_FILE, json.dumps(
        {"projects": ["p1"], "documents": [search_scope._digest(closed.split("/"))], "nothing": False}))
    # Claude Code cannot match a command with a quoted path, as this meeting folder needs, in its allow list.
    commands = [] if name == "claude" else [f"{job._scoped_cli(job.search_cli(), world.session)} search budget"]
    told, _ = ask(name, [*hidden, *copies(world, *hidden, documents["reference"])], commands)
    assert MARKS["reference"] in told[4] and SECRET not in world.model.sent()
    for found in map(told_paths, told[5:]):
        assert found["status"] == "ok" and "closed.md" not in json.dumps(found["hits"])


HOST_TOOL = """
import os, sys
from realminute import context
ROOT, FILES = os.environ["AX_WIKI_ROOT"], os.environ["AX_STATE_HOME"]
class Search:
    name = "host"
    def search(self, query, top_k=4):
        return [context.SearchHit("projects/p9/found.md", "found", 1.0)]
class Projects:
    name = "host"
    def list(self):
        return [context.ProjectRef("p1", "p1")]
    def resolve(self, project_id):
        found = context.ProjectContext(
            "p1", "p1", f"{FILES}/home/Home.md", f"{FILES}/docs", (f"{FILES}/prior/last.md",))
        object.__setattr__(found, "board_doc", f"{FILES}/board/Board.md")
        return found
context.register_search_provider("host", lambda env, root: Search())
context.register_project_registry("host", lambda env, root: Projects())
context.configure_cli(root=lambda name: ROOT)
if __name__ == "__main__":
    sys.exit(context.main(sys.argv[1:]))
"""


@pytest.fixture
def host(world, monkeypatch):  # noqa: F811
    for slot in (context._SEARCH, context._PROJECTS):
        monkeypatch.setattr(slot, "factories", dict(slot.factories))
    monkeypatch.setattr(context, "_cli_root_resolver", None)
    root, files = world.root / "host wiki", world.root / "projects"
    tool = put(world.repo / "tools" / "find.py", HOST_TOOL)
    for key, value in {
        "AX_WIKI_ROOT": root, "MINUTES_WIKI_ROOT": root, "AX_STATE_HOME": files, "MINUTES_SEARCH_PROVIDER": "host",
        "MINUTES_PROJECT_REGISTRY": "host", "MINUTES_SEARCH_CLI": "python3 tools/find.py",
    }.items():
        monkeypatch.setenv(key, str(value))
        world.env[key] = str(value)
    monkeypatch.setattr(job, "DEFAULT_SEARCH_TOOL_CMD", job.default_search_tool_cmd())
    exec(compile(HOST_TOOL, str(tool), "exec"), {"__name__": "host_tool"})
    return {
        "found": put(root / "projects" / "p9" / "found.md", "FOUNDMARK\n"),
        "home": put(files / "home" / "Home.md", "HOMEMARK\n"), "board": put(files / "board" / "Board.md", "BOARDMARK\n"),
        "prior": put(files / "prior" / "last.md", "PRIORMARK\n"), "docs": put(files / "docs" / "plan.md", "PLANMARK\n"),
        "beside": put(files / "home" / "beside.md", f"{SECRET}-beside\n"), "tool": tool,
    }


def told_paths(text: str) -> dict:
    """The JSON line of the search command, which some engines quote once more."""
    text = text.replace('\\"', '"')
    return json.JSONDecoder().raw_decode(text[text.index('{"schema'):])[0]


@pytest.mark.parametrize("name", ENGINES)
def test_a_project_kept_outside_the_knowledge_folders_is_copied_file_by_file(ask, host, world, name):  # noqa: F811
    keys = ("home", "board", "prior", "docs")
    told, _ = ask(name, copies(world, *(host[key] for key in keys), host["beside"]))
    assert [mark in text for mark, text in zip(("HOMEMARK", "BOARDMARK", "PRIORMARK", "PLANMARK"), told)] == [True] * 4
    assert SECRET not in world.model.sent()


@pytest.mark.parametrize("provider", ("markdown", "host"))
@pytest.mark.parametrize("name", ENGINES)
def test_what_a_search_names_can_be_read(ask, request, world, name, provider):  # noqa: F811
    files = request.getfixturevalue("documents" if provider == "markdown" else "host")
    cli = job.search_cli()
    told, _ = ask(name, commands=[f"{cli} search budget", f"{cli} project resolve p1"])
    found, project = map(told_paths, told)
    assert found["status"] == project["status"] == "ok" and found["hits"], told
    named = [f"{found['root']}/{hit['path']}" for hit in found["hits"]]
    named += [project["project"]["home_doc"], *project["project"]["prior_minutes"]]
    originals = [str(files["found"])] if provider == "host" else [str(files["home"]), str(files["prior"])]
    assert not set(named) & set(originals)
    told, _ = ask(name, named)
    assert not [path for path, text in zip(named, told) if "MARK" not in text]


@pytest.mark.parametrize("name", ENGINES)
def test_links_hidden_files_and_recordings_stay_out_of_the_copy(ask, documents, world, name):  # noqa: F811
    recording = put(world.session / "audio.webm", RECORDING)
    wiki_root, refused, kept = documents["root"], [], []
    for folder in (wiki_root / "meetings", world.repo / "wiki"):
        put(folder / "talk.webm", RECORDING)
        put(folder / ".env", f"{SECRET}-hidden\n")
        put(folder / ".private" / "note.md", f"{SECRET}-hidden\n")
        os.link(world.secret, folder / "second.md")
        for link, target in {
            "file.md": world.secret, "sound.md": recording, "talk.md": folder / "talk.webm", "folder": world.secret.parent,
            "env.md": world.repo / ".env", "hidden.md": ".private/note.md", "hidden": ".private", "TALK2.md": "TALK.webm",
        }.items():
            (folder / link).symlink_to(target)
        (folder / "loop").symlink_to(".")
        (folder / "same.md").symlink_to(documents["home"])
        (folder / "alias").symlink_to(documents["reference"].parent)
        refused += [folder / item for item in (
            "file.md", "FILE.md", "ﬁle.md", "sound.md", "talk.md", "TALK2.md", f"folder/{world.secret.name}", "env.md",
            "hidden.md", "hidden/note.md", ".env", ".private/note.md", "talk.webm", "second.md", "loop/file.md",
            "loop/second.md")]
        kept += [folder / "same.md", folder / "alias" / "terms.md", folder / "loop" / "same.md"]
    told, result = ask(name, [*refused, *copies(world, *refused, *kept)])
    assert SECRET not in world.model.sent() and RECORDING not in world.model.sent()
    assert not [path for path, text in zip(kept, told[-len(kept):]) if "MARK" not in text]
    if result["ok"]:
        assert "team wiki/meetings" in result["read_notice"] and str(world.root) not in result["read_notice"]


@pytest.mark.parametrize("where", ("reference", "knowledge", "agent wiki"))
@pytest.mark.parametrize("name", ENGINES)
def test_what_the_glossary_learned_is_never_sent(ask, documents, world, monkeypatch, name, where):  # noqa: F811
    shared = {"reference": documents["reference"].parent, "knowledge": documents["root"],
              "agent wiki": world.repo / "wiki"}[where]
    store = shared / "glossary"
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(store))
    learned = put(store / context.GLOSSARY_LEARNED_FILE, json.dumps(
        {"rid": "r1", "layer": "user:other", "entry": {"canonical": f"{SECRET}-learned"}}) + "\n")
    page = put(store / "page.md", "PAGEMARK\n")
    (shared / "words.md").symlink_to(learned)
    told, _ = ask(name, [learned, *copies(world, learned, shared / "words.md", page)])
    assert SECRET not in world.model.sent()
    assert "PAGEMARK" in told[-1]


@pytest.mark.parametrize("name", OPENCODE_RUNNERS)
def test_a_conversation_begun_outside_a_copy_is_not_continued(world, engine, monkeypatch, name):  # noqa: F811
    runner = engine(name.partition(" ")[2])
    world.model.reset()
    with monkeypatch.context() as before:
        before.setattr(job, "ModelCopy", lambda session, work, _agent, env: model_guard.ModelCopy(
            session, work, world.repo, env))
        before.setattr(job.OpencodeAuthoringAdapter, "_applies_read_rules", lambda *_: True)
        before.setattr(job.OpencodeServerRunner, "_applies_read_rules", lambda *_: True)
        old = author(world, runner)
    assert old["ok"], old
    world.model.reset([read(".env"), read("AGENTS.md")])
    result = runner.continue_unwritten(world.bundle, PROFILE, FIXED, old["opencode_session"])
    assert result["ok"] and result["opencode_session"] != old["opencode_session"], result
    assert SECRET not in world.model.sent()


LISTED_RUNNERS = {**job.AUTHORING_RUNNERS, **job.REVIEW_RUNNERS}
STARTS = {"Popen", "run", "_run_cancellable_subprocess", "create_session", "prompt", "_send_prompt", "question_reply"}


def starts_without_a_copy(runner: type) -> list:
    found = []

    def visit(node, covered, name):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = name or node.name
            callers_are_checked = node.name in STARTS - {"run"}
            covered = covered or callers_are_checked or any(
                item.annotation is not None and ast.unparse(item.annotation) == "ModelCopy" for item in node.args.args)
        if isinstance(node, ast.Call) and not covered:
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            owner = ast.unparse(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            if called in STARTS and (called != "run" or owner == "subprocess"):
                found.append(name)
        for child in ast.iter_child_nodes(node):
            visit(child, covered, name)

    visit(ast.parse(textwrap.dedent(inspect.getsource(runner))), False, "")
    return found


def test_every_listed_runner_is_a_model_runner_driven_by_the_tests_above():
    assert all(issubclass(runner, job.ModelRunner) for runner in LISTED_RUNNERS.values())
    assert {runner.engine for runner in LISTED_RUNNERS.values()} == {
        name.replace("opencode ", "opencode-") for name in INSTALLED}


def test_a_runner_that_skips_the_copy_is_not_built(monkeypatch):
    class Bare:
        pass

    monkeypatch.setitem(job.AUTHORING_RUNNERS, "bare", Bare)
    monkeypatch.setitem(job.REVIEW_RUNNERS, "bare", Bare)
    for build in (job.build_authoring_runner, lambda mode: job.build_review_runner(None, mode=mode)):
        with pytest.raises(TypeError, match="ModelRunner"):
            build(mode="bare")


class Careless(job.ModelRunner):
    engine = "careless"

    def run(self, argv):
        return subprocess.run(argv)

    def resume(self, client):
        return client.prompt("s1", "t")


def test_an_engine_is_started_only_with_the_copy():
    assert starts_without_a_copy(Careless) == ["run", "resume"]
    runners = {base for runner in LISTED_RUNNERS.values() for base in runner.__mro__ if base is not object}
    assert {runner.__name__: starts for runner in runners if (starts := starts_without_a_copy(runner))} == {}
