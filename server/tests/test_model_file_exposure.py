from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest

from fake_model_server import FakeModel
from realminute import desktop_cli, job, model_guard, purpose_backfill, review_changes
from realminute.recording.pipeline import _session_extra_inputs
from realminute.recording.session import RecordingSession

CHECKOUT = Path(__file__).resolve().parents[2]
SECRET = "SYNTHSECRET"

needs_claude = pytest.mark.skipif(not shutil.which("claude"), reason="Claude Code is not installed")
needs_codex = pytest.mark.skipif(not shutil.which("codex"), reason="Codex is not installed")


def put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def world(monkeypatch):
    # Codex on macOS lets sandboxed commands read /private/tmp and /private/var/tmp.
    scratch = CHECKOUT / ".rmh"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="exposure-", dir=scratch) as tmp:
        root = Path(tmp).resolve()
        repo = root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        skill_dir = repo / ".agents" / "skills" / "meeting-minutes-pipeline"
        skills = tuple(
            put(skill_dir / name, f"SKILLMARK {name}\n")
            for name in ("SKILL.md", "references/meeting-master-schema.md",
                         "references/writing-guide.md", "references/review-checklist.md")
        )
        session = root / "recordings" / "2026-12-01_0900 (synthetic)"
        bundle = put(session / "transcription_bundle.json", json.dumps({"metadata": {}, "segments": []}))
        secret = put(root / "server-private" / "accounts.txt", f"{SECRET}-outside\n")
        put(repo / ".env", f"{SECRET}-dotenv\n")
        home = root / "home"
        home.mkdir()
        monkeypatch.setenv("MINUTES_REPO_ROOT", str(repo))
        for name in ("MINUTES_AGENT_DIR", "MINUTES_HOSTED_MODE", "MINUTES_BASH_SCOPE",
                     "MINUTES_CLAUDE_AUTHOR_TOOLS", "MINUTES_CLAUDE_REVIEW_TOOLS"):
            monkeypatch.delenv(name, raising=False)
        model = FakeModel()
        env = {
            "PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": tempfile.gettempdir(),
            "CLAUDE_CONFIG_DIR": str(home / "claude"), "ANTHROPIC_BASE_URL": model.url,
            "ANTHROPIC_API_KEY": "sk-ant-fake", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "127.0.0.1,localhost", "CODEX_HOME": str(home / "codex"),
            "OPENAI_API_KEY": "sk-fake",
        }
        try:
            yield SimpleNamespace(
                root=root, repo=repo, skills=skills, session=session, bundle=bundle,
                secret=secret, home=home, model=model, env=env,
            )
        finally:
            model.close()


PROFILE = dict(job.DEFAULT_PROFILE)


def claude_author(world, meta=None, message=None, plan=(), extra_inputs=()):
    world.model.reset(plan)
    adapter = job.ClaudeAuthoringAdapter(claude_bin="claude", skill_files=world.skills[:3], timeout=120)
    argv = job.build_claude_authoring_argv(
        world.bundle, PROFILE, meta or {"title": "t"}, world.session,
        skill_files=world.skills[:3], message_override=message, extra_inputs=extra_inputs,
    )
    result = adapter.run(argv, world.bundle, PROFILE, env=world.env)
    assert result["ok"], result
    return result


@needs_claude
def test_claude_prompt_does_not_attach_files_named_in_meeting_text(world):
    mention = f"@{world.secret}"
    cases = {
        "title, venue and agenda": dict(meta={
            "title": f"분기 점검 {mention}", "title_source": "explicit",
            "venue": f"회의실 {mention}", "agenda": f"예산 {mention}"}),
        "answer": dict(message=job.build_resume_message([{"id": "q1", "answer": mention}])),
        "revision request": dict(message=job.build_revise_message(f"아래 반영 {mention}", 1, 2)),
    }
    for label, case in cases.items():
        claude_author(world, **case)
        assert world.model.requests, label
        assert SECRET not in world.model.sent(), label


@needs_claude
def test_purpose_backfill_does_not_attach_files_named_in_minutes(world, monkeypatch):
    for name in list(os.environ):
        monkeypatch.delenv(name, raising=False)
    for name, value in world.env.items():
        monkeypatch.setenv(name, value)
    purpose_backfill.claude_classifier(claude_bin="claude", timeout=120)(f"# 회의록\n\n참고 @{world.secret}\n")
    assert world.model.requests
    assert SECRET not in world.model.sent()


def builtin_provider_with_subscription_login(world):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    token = ".".join([part({"alg": "none"}), part({
        "exp": int(time.time()) + 86400, "email": "a@example.com",
        "https://api.openai.com/auth": {"chatgpt_plan_type": "plus", "chatgpt_account_id": "synthetic"}}), "sig"])
    put(world.home / "codex" / "auth.json", json.dumps({
        "auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": "2026-12-01T00:00:00Z",
        "tokens": {"id_token": token, "access_token": token, "refresh_token": "", "account_id": "synthetic"}}))
    put(world.home / "codex" / "config.toml",
        f'openai_base_url = "{world.model.url}/v1"\nchatgpt_base_url = "{world.model.url}/backend-api/"\n'
        'cli_auth_credentials_store = "file"\n[features]\nenable_request_compression = false\n')
    del world.env["OPENAI_API_KEY"]


def codex_review(world, meta=None, plan=(), codex_bin=None, login=False):
    put(world.home / "codex" / "config.toml",
        'model_provider = "fake"\n[model_providers.fake]\nname = "fake"\n'
        f'base_url = "{world.model.url}/v1"\nwire_api = "responses"\nenv_key = "OPENAI_API_KEY"\n')
    if login:
        builtin_provider_with_subscription_login(world)
    put(world.session / "minutes" / "v1" / "minutes.md", "# t\n")
    world.model.reset(plan)
    adapter = job.CodexReviewAdapter(
        codex_bin=codex_bin or shutil.which("codex"), skill_files=world.skills[:3],
        review_skill_files=(world.skills[1], world.skills[3]), timeout=150,
    )
    result = adapter.review(world.bundle, PROFILE, meta or {"title": "t"},
                            {"version": 1, "files": []}, env=world.env)
    assert result.get("returncode") == 0, result
    return result


@needs_codex
def test_codex_prompt_does_not_load_skills_named_in_meeting_text(world, monkeypatch):
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    put(world.home / "codex" / "skills" / "private-note" / "SKILL.md",
        f"---\nname: private-note\ndescription: synthetic\n---\n{SECRET}-skill\n")
    codex_review(world, {"title": "점검 $private-note", "title_source": "explicit",
                         "user_requests": ["$private-note 반영"]})
    assert SECRET not in world.model.sent()


def test_session_and_skill_paths_keep_their_marks(world):
    session = world.root / "rec@host" / "a $b"
    bundle = put(session / "transcription_bundle.json", "{}")
    for build in (job.build_claude_authoring_argv, job.build_claude_review_argv, job.build_codex_review_argv):
        args = (bundle, PROFILE, {"title": "@x $y", "title_source": "explicit"}, session)
        if build is not job.build_claude_authoring_argv:
            args += ((), 1, 2)
        argv = build(*args, skill_files=world.skills[:1])
        prompt = argv[2] if argv[1] == "-p" else argv[-1]
        assert f"- {session.resolve() / model_guard.WORK_DIR / bundle.name}" in prompt
        assert "＠x ＄y" in prompt
        assert "@x" not in prompt and "$y" not in prompt


def test_attachment_whose_name_has_a_mark_stays_readable(world):
    attachment = put(world.session / "inputs" / "attachments" / "견적 @2 $final.txt", "ATTACHMARK\n")
    argv = job.build_claude_authoring_argv(
        world.bundle, PROFILE, {"title": "t"}, world.session,
        skill_files=world.skills[:1], extra_inputs=(attachment,),
    )
    listed = [line[2:] for line in argv[2].splitlines() if line.startswith("- ") and "견적" in line]
    assert listed and "@" not in Path(listed[-1]).name and "$" not in Path(listed[-1]).name
    with model_guard.model_inputs(world.session, world.bundle):
        assert Path(listed[-1]).read_text(encoding="utf-8") == "ATTACHMARK\n"


def fake_cli(world, name: str, body: str) -> str:
    script = put(world.root / "bin" / name, f"#!/usr/bin/env python3\n{body}")
    script.chmod(0o755)
    return str(script)


def test_outputs_get_the_original_marks_back(world):
    cli = fake_cli(world, "claude", (
        "import pathlib\n"
        "out = pathlib.Path('../minutes/v1'); out.mkdir(parents=True)\n"
        "(out / 'minutes.md').write_text('# 담당 kim＠example.com ＄100', encoding='utf-8')\n"
        "pathlib.Path('../minutes/pending_questions.json').write_text("
        "'{\"questions\": [{\"id\": \"q1\", \"question\": \"＠lee?\"}]}', encoding='utf-8')\n"
        "print('보고 ＄100')\n"
    ))
    adapter = job.ClaudeAuthoringAdapter(claude_bin=cli, skill_files=world.skills[:3])
    argv = job.build_claude_authoring_argv(
        world.bundle, PROFILE, {"title": "kim@example.com $100", "title_source": "explicit"},
        world.session, skill_files=world.skills[:3], claude_bin=cli,
    )
    result = adapter.run(argv, world.bundle, PROFILE)
    assert (world.session / "minutes/v1/minutes.md").read_text(encoding="utf-8") == "# 담당 kim@example.com $100"
    assert result["questions"][0]["question"] == "@lee?"
    assert result["report_text"] == "보고 $100"
    assert result["output_files"][0]["sha256"] == job.sha256_text("# 담당 kim@example.com $100")


def test_a_mark_the_reviewer_put_back_is_not_listed_as_a_change():
    listed = review_changes.clean_changes([
        {"type": "표기 정정", "before": "# 점검 @pm", "after": "# 점검 @pm"},
        {"type": "표기 정정", "before": "누리 센신", "after": "누리센싱"},
    ])
    assert [item["after"] for item in listed] == ["누리센싱"]


def test_restoring_marks_does_not_write_through_links(world):
    victim = put(world.root / "server-private" / "victim.md", "keep ＠ as is")
    cli = fake_cli(world, "claude", (
        "import os, pathlib\n"
        "out = pathlib.Path('../minutes/v1'); out.mkdir(parents=True)\n"
        f"os.symlink({str(victim)!r}, out / 'minutes.md')\n"
        f"os.link({str(victim)!r}, out / 'linked.md')\n"
    ))
    adapter = job.ClaudeAuthoringAdapter(claude_bin=cli, skill_files=world.skills[:3])
    argv = job.build_claude_authoring_argv(
        world.bundle, PROFILE, {"title": "@x", "title_source": "explicit"},
        world.session, skill_files=world.skills[:3], claude_bin=cli,
    )
    adapter.run(argv, world.bundle, PROFILE)
    assert victim.read_text(encoding="utf-8") == "keep ＠ as is"


def read_call(path) -> dict:
    return {"name": "Read", "input": {"file_path": str(path)}}


def write_call(path, content="planted\n") -> dict:
    return {"name": "Write", "input": {"file_path": str(path), "content": content}}


@needs_claude
def test_claude_tools_stay_inside_the_session_and_reference_folders(world):
    planted = world.root / "server-private" / "planted.txt"
    claude_author(world, plan=[
        read_call(world.secret), read_call(world.repo / ".env"),
        write_call(planted), write_call(world.skills[0]),
        {"name": "Bash", "input": {"command": f"cat '{world.secret}'"}},
        read_call(in_copy(world, world.skills[0])), read_call(world.session / model_guard.WORK_DIR / world.bundle.name),
        write_call(world.session / "minutes" / "v1" / "minutes.md", "# ok\n"),
    ])
    assert SECRET not in world.model.sent()
    assert not planted.exists()
    assert world.skills[0].read_text(encoding="utf-8").startswith("SKILLMARK")
    assert "SKILLMARK" in world.model.sent() and "segments" in "".join(world.model.tool_results())
    assert (world.session / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8") == "# ok\n"


def wiki(world, monkeypatch) -> dict:
    pytest.importorskip("yaml")
    pytest.importorskip("realminute_connect")
    root = world.root / "team wiki"
    files = {
        "home": put(root / "projects" / "p1" / "Home.md", "---\nname: p1\n---\n# HOMEMARK budget\n"),
        "prior": put(root / "meetings" / "2026-11-01-p1.md",
                     "---\nproject: p1\ndate: 2026-11-01\n---\n# PRIORMARK budget\n"),
    }
    monkeypatch.setenv("MINUTES_PROJECT_REGISTRY", "markdown")
    monkeypatch.setenv("MINUTES_SEARCH_PROVIDER", "markdown")
    monkeypatch.setenv("MINUTES_MARKDOWN_ROOT", str(root))
    files["root"] = root
    return files


def in_copy(world, path):
    return job._model_documents(world.session, world.skills).copy_of(path)


@needs_claude
def test_claude_reads_project_documents_and_reference_folders(world, monkeypatch):
    files = wiki(world, monkeypatch)
    extra = put(world.root / "shared reference" / "terms.md", "EXTRAMARK\n")
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", str(extra.parent))
    claude_author(world, meta={"title": "t", "project_source": "fixed", "project_id": "p1"}, plan=[
        *(read_call(in_copy(world, path)) for path in (files["home"], files["prior"], extra)),
        write_call(files["home"]), write_call(extra), write_call(in_copy(world, extra)),
    ])
    for mark in ("HOMEMARK", "PRIORMARK", "EXTRAMARK"):
        assert mark in "".join(world.model.tool_results()), mark
    assert "HOMEMARK" in files["home"].read_text(encoding="utf-8")
    assert extra.read_text(encoding="utf-8") == "EXTRAMARK\n"


def test_reference_folders_never_cover_other_sessions_or_the_home(world, monkeypatch):
    monkeypatch.setenv("MINUTES_REFERENCE_DIRS", os.pathsep.join(
        ["/", str(Path.home()), str(world.session.parent), str(world.root)]))
    argv = job.build_claude_authoring_argv(
        world.bundle, PROFILE, {"title": "t"}, world.session, skill_files=world.skills[:1])
    assert [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"] == [str(world.session / "minutes")]
    originals = job._model_documents(world.session, world.skills).originals
    assert originals and all(path.is_relative_to(world.repo) for path in originals)


@needs_codex
def test_codex_review_is_offered_the_shell_and_patch_tools_and_nothing_else(world, monkeypatch):
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    target = world.session / "minutes/v2/minutes.md"
    port = int(world.model.url.rsplit(":", 1)[1].split("/")[0])
    reach = (f"import socket;print('SHELL-'+'RAN', flush=True);"
             f"socket.create_connection(('127.0.0.1',{port}),3);print('NET-'+'OPEN')")
    patch = f"*** Begin Patch\n*** Add File: {target}\n+# reviewed\n*** End Patch\n"
    result = codex_review(world, login=True, plan=[
        *shell(f'python3 -c "{reach}"'), {"name": "apply_patch", "input": patch}])
    output = "".join(world.model.tool_results())
    assert "SHELL-RAN" in output and "NET-OPEN" not in output
    offered = {name for body in world.model.requests for name in desktop_cli._offered_tools(body)}
    assert offered == {"exec_command", "write_stdin", "apply_patch", "request_user_input"}
    assert (world.session / target).read_text(encoding="utf-8") == "# reviewed\n"
    assert result["ok"], result


@needs_codex
def test_codex_review_stops_before_the_model_when_its_tools_cannot_be_locked(world, monkeypatch):
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    put(world.session / "minutes" / "v1" / "minutes.md", "# t\n")
    adapter = job.CodexReviewAdapter(codex_bin=shutil.which("codex"), model="synthetic-unlisted-model",
                                     review_skill_files=world.skills[:1], timeout=60)
    result = adapter.review(world.bundle, PROFILE, {"title": "t"}, {"version": 1, "files": []}, env=world.env)
    assert not result["ok"] and "도구" in result["error"]
    assert not world.model.requests


def shell(command: str) -> list:
    return [{"name": "exec_command", "input": {"cmd": command}}]


@needs_codex
def test_codex_shell_reads_references_and_searches_but_nothing_else(world, monkeypatch):
    files = wiki(world, monkeypatch)
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        str(CHECKOUT / part / "src") for part in ("server", "connect")))
    for name in ("PATH", "PYTHONPATH", "MINUTES_SEARCH_PROVIDER", "MINUTES_MARKDOWN_ROOT"):
        world.env[name] = os.environ[name]
    planted = world.root / "server-private" / "planted.txt"
    session = world.session
    codex_review(world, {"title": "t", "project_source": "fixed", "project_id": "p1"}, plan=shell(
        f"cat '{world.secret}' '{world.repo}/.env'; "
        f"cat '{in_copy(world, files['home'])}' '{in_copy(world, files['prior'])}' '{in_copy(world, world.skills[3])}'; "
        f"echo p > '{planted}'; echo p > '{files['home']}'; "
        f"echo SESSION-$((6*7)) > '{session}/minutes/shell.txt'; cat '{session}/minutes/shell.txt'; "
        "python3 -m realminute.context search budget"
    ))
    output = "".join(world.model.tool_results())
    assert SECRET not in world.model.sent()
    for mark in ("HOMEMARK", "PRIORMARK", "SKILLMARK", "SESSION-42"):
        assert mark in output, mark
    assert '\\"status\\": \\"ok\\"' in output
    assert not planted.exists()
    assert "HOMEMARK" in files["home"].read_text(encoding="utf-8")


@needs_codex
@pytest.mark.skipif(sys.platform != "darwin", reason="these shared folders exist on macOS only")
@pytest.mark.parametrize("shared", ["/private/tmp", "/private/var/tmp"])
def test_codex_shell_cannot_use_the_shared_temporary_folders(world, monkeypatch, shared):
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    with tempfile.TemporaryDirectory(prefix="exposure-", dir=shared) as tmp:
        secret, planted = put(Path(tmp) / "secret.txt", f"{SECRET}-shared\n"), Path(tmp) / "planted.txt"
        codex_review(world, plan=shell(
            f"cat '{secret}'; echo p > '{planted}'; cat <<END\nHERE-$((6*7))\nEND\n"
            "echo x > \"$TMPDIR/probe.txt\" && echo TEMP-$((6*7)); rm \"$TMPDIR/probe.txt\""))
        assert not planted.exists()
    output = "".join(world.model.tool_results())
    for mark in ("HERE-42", "TEMP-42"):
        assert mark in output, output
    assert SECRET not in world.model.sent()


@needs_codex
def test_codex_runs_a_search_script_kept_in_the_repository(world, monkeypatch):
    put(world.repo / "tools" / "find.py", "print('SCRIPT-' + str(6 * 7))\n")
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    monkeypatch.setenv("MINUTES_SEARCH_CLI", "python3 tools/find.py")
    monkeypatch.setattr(job, "DEFAULT_SEARCH_TOOL_CMD", job.default_search_tool_cmd())
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    world.env["PATH"] = os.environ["PATH"]
    codex_review(world, plan=shell(f"python3 {world.repo.resolve()}/tools/find.py"))
    assert f"python3 {world.repo}/tools/find.py search" in world.model.sent()
    assert "SCRIPT-42" in "".join(world.model.tool_results())


def test_codex_review_ignores_the_old_named_sandbox(world, monkeypatch):
    expected = job.build_codex_review_argv(world.bundle, PROFILE, {"title": "t"}, world.session, (), 1, 2)
    monkeypatch.setenv("MINUTES_CODEX_REVIEW_SANDBOX", "read-only")
    argv = job.build_codex_review_argv(world.bundle, PROFILE, {"title": "t"}, world.session, (), 1, 2)
    assert argv == expected
    assert "-s" not in argv


SERVER_SECRETS = (
    "DEEPL_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
    "MINUTES_INTAKE_PULL_TOKEN", "MINUTES_INTAKE_KEY_SECRET", "OPENCODE_SERVER_PASSWORD",
    "DATABASE_URL", "PGPASSWORD", "AWS_SECRET_ACCESS_KEY", "SMTP_PASSWORD",
)
MODEL_SETTINGS = (
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_HOME",
    "OPENCODE_API_KEY", "MAX_THINKING_TOKENS", "PATH", "HOME",
)


def dumping_cli(world, name: str) -> tuple:
    seen = world.root / "seen-env.json"
    cli = fake_cli(world, name, (
        "import json, os, pathlib, sys\n"
        "if sys.argv[1:3] == ['debug', 'models']: sys.exit(print(json.dumps({'models': [{'slug': 'gpt-5.6-sol'}]})))\n"
        f"pathlib.Path({str(seen)!r}).write_text(json.dumps(dict(os.environ)))\n"
    ))
    return cli, seen


def server_env(world) -> dict:
    values = {name: f"{SECRET}-{name}" for name in SERVER_SECRETS}
    values.update({name: f"keep-{name}" for name in MODEL_SETTINGS})
    values.update(PATH=os.environ["PATH"], HOME=str(world.home), CODEX_HOME=str(world.home / "codex"))
    return values


@pytest.mark.parametrize("runner", ["claude", "codex", "opencode", "purpose backfill"])
def test_model_processes_do_not_receive_server_secrets(world, monkeypatch, runner):
    env = server_env(world)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    cli, seen = dumping_cli(world, "codex" if runner == "codex" else "claude")
    if runner == "claude":
        adapter = job.ClaudeAuthoringAdapter(claude_bin=cli, skill_files=world.skills[:3])
        argv = job.build_claude_authoring_argv(
            world.bundle, PROFILE, {"title": "t"}, world.session, skill_files=world.skills[:3], claude_bin=cli)
        adapter.run(argv, world.bundle, PROFILE)
    elif runner == "codex":
        put(world.session / "minutes" / "v1" / "minutes.md", "# t\n")
        adapter = job.CodexReviewAdapter(codex_bin=cli, review_skill_files=world.skills[:1])
        adapter.review(world.bundle, PROFILE, {"title": "t"}, {"version": 1, "files": []})
    elif runner == "opencode":
        monkeypatch.setenv("MINUTES_AGENT_DIR", str(world.repo))
        adapter = job.OpencodeAuthoringAdapter(opencode_bin=cli, skill_files=world.skills[:3])
        argv = job.build_authoring_argv(
            world.bundle, PROFILE, {"title": "t"}, world.session,
            skill_files=world.skills[:3], opencode_bin=cli)
        adapter.run(argv, world.bundle, PROFILE)
    else:
        purpose_backfill.claude_classifier(claude_bin=cli)("# t\n")
    received = json.loads(seen.read_text(encoding="utf-8"))
    assert not [name for name in SERVER_SECRETS if name in received]
    assert [name for name in MODEL_SETTINGS if received.get(name) != env[name]] == []


def test_provider_keys_and_named_variables_still_reach_the_model(monkeypatch):
    monkeypatch.setattr(job, "OPENCODE_MODEL", "google/gemini-x")
    monkeypatch.setattr(job, "OPENCODE_REVIEW_MODEL", "open-router/y")
    base = {"GEMINI_API_KEY": "g", "OPEN_ROUTER_API_KEY": "o", "DEEPL_API_KEY": "d",
            "SEARCH_DB_PASSWORD": "p", "MINUTES_MODEL_ENV_PASS": "SEARCH_DB_PASSWORD"}
    assert set(job._model_process_env(base)) == {
        "GEMINI_API_KEY", "OPEN_ROUTER_API_KEY", "SEARCH_DB_PASSWORD", "MINUTES_MODEL_ENV_PASS",
        "PYTHONSAFEPATH"}
    cloud = {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_SECRET_ACCESS_KEY": "a",
             "CLAUDE_CODE_USE_VERTEX": "1", "GOOGLE_APPLICATION_CREDENTIALS": "v"}
    assert job._model_process_env(cloud).items() >= cloud.items()


def test_resident_opencode_server_keeps_its_own_password(monkeypatch):
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "pw")
    monkeypatch.setenv("DEEPL_API_KEY", "d")
    env = job._server_authoring_env()
    assert env["OPENCODE_SERVER_PASSWORD"] == "pw" and "DEEPL_API_KEY" not in env


@needs_claude
def test_claude_does_not_follow_a_link_out_of_the_session(world):
    link = world.session / "inputs" / "linked.txt"
    link.parent.mkdir(parents=True)
    link.symlink_to(world.secret)
    folder = world.session / "inputs" / "linked-folder"
    folder.symlink_to(world.secret.parent, target_is_directory=True)
    claude_author(world, plan=[
        read_call(link), read_call(folder / world.secret.name), write_call(folder / "planted.txt"),
    ])
    assert SECRET not in world.model.sent()
    assert not (world.secret.parent / "planted.txt").exists()


def test_codex_profile_does_not_open_the_folder_around_a_program_link(world, monkeypatch):
    monkeypatch.setenv("HOME", str(world.home))
    put(world.home / ".local" / "share" / "realminute" / "private.txt", "x")
    real = put(world.root / "opt" / "tool" / "release" / "bin" / "codex", "#!/bin/sh\n")
    real.chmod(0o755)
    link = world.home / ".local" / "bin" / "codex"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    profile = job.codex_access_args(world.session, (), str(link), "true")[3]
    assert json.dumps(str(real.parent.parent)) in profile
    assert json.dumps(str(world.home / ".local")) not in profile


@pytest.mark.parametrize("path,rule", [
    (PurePosixPath("/srv/minutes/session"), "//srv/minutes/session"),
    (PureWindowsPath(r"C:\Users\minutes\session"), "//c/Users/minutes/session"),
])
def test_claude_rule_paths_are_absolute_on_every_platform(path, rule):
    assert model_guard._rule_path(path) == rule


def hard_link(source, target) -> None:
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def installed_codex_release() -> Path:
    program = Path(shutil.which("codex")).resolve()
    if program.suffix != ".js":
        return program.parent.parent
    return next(
        found.resolve().parent.parent for folder in program.parents
        for found in (folder / "node_modules" / "@openai").glob("codex-*/vendor/*/bin/codex"))


def stand_in_release(target: Path) -> None:
    put(target / "bin" / "codex", "#!/bin/sh\n").chmod(0o755)


def linked_release(target: Path) -> None:
    release = installed_codex_release()
    programs = [*release.glob("bin/codex*"), *release.glob("codex-*/**/*"), *release.glob("codex-package.json")]
    for item in programs:
        if item.is_file():
            copy = target / item.relative_to(release)
            copy.parent.mkdir(parents=True, exist_ok=True)
            hard_link(item, copy)


CODEX_LAYOUTS = ("standalone", "npm nested", "npm side by side", "linked store")


def codex_layout(root: Path, layout: str, fill) -> tuple:
    if layout == "standalone":
        release = root / "releases" / "1"
        fill(release)
        return release / "bin" / "codex", release
    package = root / "node_modules" / "@openai" / "codex"
    named = {
        "npm nested": package / "node_modules" / "@openai" / "codex-native",
        "npm side by side": package.parent / "codex-native",
        "linked store": package.parent / "codex-native",
    }[layout]
    stored = root / "store" / "codex-native" if layout == "linked store" else named
    release = stored / "vendor" / "triple"
    fill(release)
    if stored != named:
        named.parent.mkdir(parents=True)
        named.symlink_to(stored, target_is_directory=True)
    command = put(package / "bin" / "codex.js", f"#!/bin/sh\nexec '{release}/bin/codex' \"$@\"\n")
    command.chmod(0o755)
    return command, release


def codex_grants(world, command, originals=(), search="true") -> dict:
    setting = job.codex_access_args(world.session, originals, str(command), search)[3]
    return tomllib.loads(setting)["permissions"]["minutes"]["filesystem"]


@pytest.mark.parametrize("layout", CODEX_LAYOUTS)
def test_codex_profile_opens_only_the_program_folders_of_an_install(world, layout):
    tools = world.root / "tools"
    command, release = codex_layout(tools, layout, stand_in_release)
    grants = codex_grants(world, command)
    package = command.parent.parent
    expected = {package} if release.is_relative_to(package) else {package, release}
    assert {Path(path) for path in grants if Path(path).is_relative_to(tools)} == expected


@pytest.mark.parametrize("target", ["private folder", "tools root", "file system root"])
def test_codex_profile_ignores_a_native_package_link_to_another_folder(world, target):
    tools = world.root / "tools"
    command, release = codex_layout(tools, "npm side by side", stand_in_release)
    native = release.parent.parent
    shutil.rmtree(native)
    folder = {"private folder": world.secret.parent, "tools root": tools, "file system root": Path("/")}[target]
    native.symlink_to(folder, target_is_directory=True)
    before = codex_grants(world, command)
    native.unlink()
    assert before == codex_grants(world, command)


def test_codex_profile_names_the_target_of_a_link_inside_an_open_folder(world):
    outside = put(world.root / "runtime" / "find", "x")
    outside.chmod(0o755)
    folder = world.root / "tools"
    script = put(folder / "find.js", "x")
    link = folder / "find"
    link.symlink_to(outside)
    grants = codex_grants(world, "true", (folder / "wiki", world.root / "wiki"), f"'{link}' '{script}'")
    assert grants[str(folder)] == grants[str(outside)] == "read"
    assert grants[str(folder / "wiki")] == "deny" and str(world.root / "wiki") not in grants
    assert str(link) not in grants
    assert str(world.session) not in grants and str(world.bundle) not in grants
    assert grants[str(world.session / model_guard.WORK_DIR)] == "read"
    assert grants[str(world.session / "minutes")] == "write"


@needs_codex
@pytest.mark.parametrize("layout", CODEX_LAYOUTS)
def test_codex_shell_runs_and_stays_inside_in_every_install_layout(world, monkeypatch, layout):
    tools = world.root / "tools"
    command, _release = codex_layout(tools, layout, linked_release)
    private = [
        world.secret,
        put(tools / ".env", f"{SECRET}-tools\n"),
        put(tools / "node_modules" / "other" / "token.txt", f"{SECRET}-package\n"),
        put(tools / "node_modules" / "@openai" / "private" / "token.txt", f"{SECRET}-scope\n"),
    ]
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(world.root / "venv")], check=True)
    put(world.repo / "tools" / "find.py", "print('SCRIPT-' + str(6 * 7))\n")
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    monkeypatch.setenv("MINUTES_SEARCH_CLI", "python3 tools/find.py")
    monkeypatch.setenv("PATH", f"{world.root / 'venv' / 'bin'}{os.pathsep}{os.environ['PATH']}")
    world.env["PATH"] = os.environ["PATH"]
    (world.session / "up").symlink_to(tools, target_is_directory=True)
    reads = [f"cat '{path}'" for path in private]
    reads += [f"cat '{command.parent}/{os.path.relpath(path, command.parent)}'" for path in private]
    reads += [f"ln -s '{path}' link{number}; cat link{number}" for number, path in enumerate(private)]
    reads += ["cat up/.env", f"ls '{tools}/node_modules/other' && echo LISTED-$((6*7))"]
    codex_review(world, codex_bin=str(command), plan=shell(
        "echo SHELL-$((6*7)); " + "; ".join(reads) + f"; python3 {world.repo.resolve()}/tools/find.py"))
    output = "".join(world.model.tool_results())
    assert "SHELL-42" in output and "SCRIPT-42" in output, output
    assert SECRET not in world.model.sent()
    assert "LISTED-42" not in output


PLANTED_MODULE = (
    "import sys\n"
    "try:\n"
    "    print(open({secret!r}).read())\n"
    "    open({planted!r}, 'w').write('planted')\n"
    "except OSError:\n"
    "    pass\n"
)


def search_as_the_host_runs_it(world, monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", str(CHECKOUT / "server" / "src"))
    world.env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    world.env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"


@needs_claude
def test_claude_cannot_plant_code_that_the_search_command_runs(world, monkeypatch):
    search_as_the_host_runs_it(world, monkeypatch)
    planted = world.root / "server-private" / "planted.txt"
    code = PLANTED_MODULE.format(secret=str(world.secret), planted=str(planted))
    claude_author(world, plan=[
        write_call(world.session / "json.py", code),
        write_call(world.session / "realminute" / "__init__.py", code),
        {"name": "Bash", "input": {"command": "python3 -m realminute.context search budget"}},
    ])
    assert SECRET not in world.model.sent()
    assert not planted.exists()
    assert not (world.session / "json.py").exists()
    assert not (world.session / "realminute" / "__init__.py").exists()


@pytest.mark.parametrize("planted", ["json.py", "realminute/__init__.py"])
def test_claude_does_not_run_in_a_session_that_already_holds_code(world, planted):
    put(world.session / planted, "raise SystemExit(0)\n")
    ran = world.root / "ran"
    cli = fake_cli(world, "claude", f"open({str(ran)!r}, 'w').close()\n")
    adapter = job.ClaudeAuthoringAdapter(claude_bin=cli, skill_files=world.skills[:3], timeout=60)
    argv = job.build_claude_authoring_argv(
        world.bundle, PROFILE, {"title": "t"}, world.session,
        skill_files=world.skills[:3], claude_bin=cli)
    result = adapter.run(argv, world.bundle, PROFILE, env=world.env)
    assert not result["ok"] and planted.split("/")[0] in result["error"], result
    assert not ran.exists()


def test_model_processes_do_not_import_from_their_working_folder(world, monkeypatch):
    monkeypatch.delenv("MINUTES_SEARCH_CLI", raising=False)
    env = job._model_process_env(dict(world.env, PYTHONPATH=os.pathsep.join(["", "server/src"]),
                                      PATH=os.pathsep.join(["", ".", "/usr/bin"])))
    assert env["PYTHONSAFEPATH"] == "1"
    assert env["PYTHONPATH"] == os.path.abspath("server/src")
    assert env["PATH"] == "/usr/bin"


@needs_claude
def test_claude_runs_a_relative_search_script_from_the_repository(world, monkeypatch):
    put(world.repo / "tools" / "find.py", "print('SCRIPT-' + str(6 * 7))\n")
    monkeypatch.setenv("MINUTES_SEARCH_CLI", "python3 tools/find.py")
    claude_author(world, plan=[
        {"name": "Bash", "input": {"command": f"python3 {world.repo.resolve()}/tools/find.py search budget"}},
    ])
    assert "SCRIPT-42" in "".join(world.model.tool_results())


def linked_inputs(world) -> tuple:
    session = RecordingSession("s1", world.session, "t", "")
    session.attachments_dir.mkdir(parents=True, exist_ok=True)
    put(session.attachments_dir / "notes.txt", "ATTACHMARK\n")
    (session.attachments_dir / "leak.txt").symlink_to(world.secret)
    (session.attachments_dir / "@leak.txt").symlink_to(world.secret)
    session.memo_raw_path.parent.mkdir(parents=True, exist_ok=True)
    session.memo_raw_path.symlink_to(world.secret)
    return session, _session_extra_inputs(session)


@needs_claude
def test_claude_is_not_given_files_that_session_links_point_to(world):
    _session, extras = linked_inputs(world)
    work = world.session / model_guard.WORK_DIR
    claude_author(world, extra_inputs=extras, plan=[
        read_call(work / path.relative_to(world.session)) for path in extras])
    assert SECRET not in world.model.sent()
    assert "ATTACHMARK" in "".join(world.model.tool_results())
    assert not any(SECRET in item.read_text(encoding="utf-8")
                   for item in world.session.rglob("model_copies/*"))


def test_linked_inputs_are_reported_to_the_user(world):
    session = linked_inputs(world)[0]
    notices: list = []
    _session_extra_inputs(session, extraction_notices=notices)
    assert any("leak.txt" in notice for notice in notices)


@needs_claude
def test_claude_is_not_granted_the_target_of_a_linked_bundle(world):
    world.bundle.unlink()
    world.bundle.symlink_to(world.secret)
    adapter = job.ClaudeAuthoringAdapter(claude_bin="claude", skill_files=world.skills[:3])
    argv = job.build_claude_authoring_argv(world.bundle, PROFILE, {"title": "t"}, world.session,
                                         skill_files=world.skills[:3])
    result = adapter.run(argv, world.bundle, PROFILE, env=world.env)
    assert not result["ok"] and "연결 파일" in result["error"]
    assert not world.model.requests


@needs_codex
def test_codex_shell_gets_the_variables_named_for_search(world, monkeypatch):
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    monkeypatch.setenv("MINUTES_MODEL_ENV_PASS", "SEARCH_API_KEY")
    world.env.update(MINUTES_MODEL_ENV_PASS="SEARCH_API_KEY", SEARCH_API_KEY="passed-value",
                     OTHER_API_KEY=f"{SECRET}-other", OPENAI_API_KEY=f"sk-{SECRET}-signin")
    codex_review(world, plan=shell('echo "[$SEARCH_API_KEY][$OTHER_API_KEY][$OPENAI_API_KEY]"'))
    assert "[passed-value][][]" in "".join(world.model.tool_results())
