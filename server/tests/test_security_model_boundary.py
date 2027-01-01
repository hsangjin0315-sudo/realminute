from __future__ import annotations

import base64
import json
import os
import stat
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from realminute import job, model_guard
from realminute.recording import pipeline
from realminute.recording.session import RecordingSession


def put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def world(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="boundary-") as tmp:
        root = Path(tmp).resolve()
        repo = root / "repo"
        session = root / "recordings" / "meeting"
        skills = (put(root / "skills" / "review.md", "synthetic\n"),)
        bundle = put(session / "meeting_input_bundle.md", "bundle\n")
        secret = put(root / "outside_secret.txt", "synthetic secret\n")
        other = put(root / "recordings" / "other_meeting" / "transcript.txt", "synthetic other\n")
        allowed = put(repo / "wiki" / "allowed.md", "synthetic reference\n")
        memo = put(session / "inputs" / "memo.txt", "synthetic memo\n")
        audio = put(session / "audio.webm", "synthetic audio\n")
        link = session / "inputs" / "link.md"
        link.symlink_to(secret)
        hard = repo / "wiki" / "hard.md"
        os.link(secret, hard)
        monkeypatch.setenv("HOME", str(root / "home"))
        monkeypatch.setenv("MINUTES_REPO_ROOT", str(repo))
        monkeypatch.setenv("MINUTES_AGENT_DIR", str(repo))
        for name in ("MINUTES_MARKDOWN_ROOT", "MINUTES_WIKI_ROOT", "MINUTES_REFERENCE_DIRS",
                     "MINUTES_HOSTED_MODE", "MINUTES_CODEX_REVIEW_SANDBOX"):
            monkeypatch.delenv(name, raising=False)
        yield SimpleNamespace(
            root=root, repo=repo, session=session, skills=skills, bundle=bundle, secret=secret,
            other=other, allowed=allowed, memo=memo, audio=audio, link=link, hard=hard,
        )


FORBIDDEN = ("outside_secret.txt", "other_meeting", "link.md", "hard.md", "audio.webm")


def write_receipt(world, sources) -> Path:
    return put(world.session / job.GATE_RECEIPT_FILENAME,
               json.dumps({"1a-0": {"done": True, "note": "n", "sources": sources}}))


def attack_paths(world) -> list:
    return [world.secret, world.other, world.link, world.hard, world.audio]


def review_argvs(world, source_files, extra_inputs):
    common = dict(source_version=1, target_version=2, skill_files=world.skills)
    meta = {"title": "t"}
    yield "opencode", job.build_review_argv(
        world.bundle, {}, meta, world.session, source_files, extra_inputs=extra_inputs, **common)
    for name, build in (("claude", job.build_claude_review_argv), ("codex", job.build_codex_review_argv)):
        yield name, build(world.bundle, {}, meta, world.session, source_files,
                          extra_inputs=extra_inputs, **common)


def test_s1_gate_receipt_outside_paths_never_reach_review_grants(world):
    write_receipt(world, [
        str(world.secret), "../other_meeting/transcript.txt", "inputs/link.md", "wiki/allowed.md",
        "inputs/memo.txt", "wiki/hard.md", "audio.webm",
    ])
    found = job.gate_receipt_source_files(world.session)
    assert sorted(path.resolve() for path in found) == sorted([world.allowed, world.memo])

    source = put(world.session / "minutes" / "v1" / "minutes.md", "# t\n")
    for name, argv in review_argvs(world, (source,), (*found, *attack_paths(world))):
        text = "\n".join(argv)
        assert "allowed.md" in text and "memo.txt" in text, name
        assert [word for word in FORBIDDEN if word in text] == [], name


def test_s1_review_builders_drop_forbidden_source_files(world):
    for name, argv in review_argvs(world, tuple(attack_paths(world)) + (world.allowed,), ()):
        text = "\n".join(argv)
        assert [word for word in (*FORBIDDEN, "allowed.md") if word in text] == [], name


@pytest.mark.parametrize("kind, in_session, in_reference", [
    ("regular", True, True),
    ("symlink", False, False),
    ("hardlink", False, False),
    ("recording", False, False),
])
def test_s1_allowed_reference_file_table(world, kind, in_session, in_reference):
    folders = (world.repo / "wiki",)
    for folder, expected in ((world.session, in_session), (world.repo / "wiki", in_reference)):
        item = folder / ("item.M4A" if kind == "recording" else "item.md")
        if kind == "symlink":
            item.symlink_to(world.memo)
        elif kind == "hardlink":
            os.link(world.memo, item)
        else:
            put(item, "x")
        assert model_guard.is_allowed_reference_file(item, world.session, folders) is expected, folder
        item.unlink()
    assert not model_guard.is_allowed_reference_file(world.secret, world.session, folders)
    assert not model_guard.is_allowed_reference_file(world.session, world.session, folders)


def test_s1_linked_gate_receipt_is_not_attached_to_the_review(world):
    session = RecordingSession("meeting", world.session, "t", "p")
    put(world.session / "minutes" / "v1" / "minutes.md", "# t\n")
    put(world.secret, json.dumps({"1a-0": {"done": True, "note": "n", "sources": []}}))
    (world.session / job.GATE_RECEIPT_FILENAME).symlink_to(world.secret)
    given = []

    class Runner:
        def review(self, *args, extra_inputs=(), **kwargs):
            given.extend(extra_inputs)
            return {"ok": False, "error": "synthetic"}

    runner = Runner()
    with mock.patch.object(pipeline, "build_review_runner", return_value=runner):
        pipeline._run_review_pass(
            session, runner, [{"version": 1}], {}, {}, (world.memo,), None, [], {},
            choice=SimpleNamespace(review=None, excerpts=True, legacy_reference_confirmed=True,
                                   may_send_sourced_text=True, tools=None, still_on=None),
        )
    assert given == [world.memo]


ADAPTERS = {
    "opencode": lambda world: job.OpencodeAuthoringAdapter(
        opencode_bin=str(world.root / "no-cli"), review_skill_files=world.skills),
    "claude": lambda world: job.ClaudeReviewAdapter(
        claude_bin=str(world.root / "no-cli"), review_skill_files=world.skills),
    "codex": lambda world: job.CodexReviewAdapter(
        codex_bin=str(world.root / "no-cli"), review_skill_files=world.skills),
}
PATH_REFUSED = "검토 대상 작성본 파일 경로가 올바르지 않습니다."


def refused(world, adapter, name) -> dict:
    record = {"version": 1, "files": [{"kind": "external", "name": name}]}
    return ADAPTERS[adapter](world).review(world.bundle, {}, {}, record)


@pytest.mark.parametrize("adapter", ADAPTERS)
@pytest.mark.parametrize("case", ["absolute", "traversal", "backslash", "not markdown",
                                  "symlink", "hardlink", "linked minutes"])
def test_s3_review_rejects_external_path_traversal_and_symlinks(world, adapter, case):
    secret = put(world.root / "outside_secret.md", "synthetic secret\n")
    version = world.session / "minutes" / "v1"
    minutes = put(version / "minutes.md", "# t\n")
    name = "v1-e.md"
    if case == "absolute":
        name = str(secret)
    elif case == "traversal":
        name = "../../../../outside_secret.md"
    elif case == "backslash":
        name = "..\\v1-e.md"
        put(version / name, "x")
    elif case == "not markdown":
        name = "notes.txt"
        put(version / name, "x")
    elif case == "symlink":
        (version / name).symlink_to(secret)
    elif case == "hardlink":
        os.link(secret, version / name)
    else:
        put(version / name, "x")
        minutes.unlink()
        minutes.symlink_to(secret)
    with mock.patch.object(job.subprocess, "Popen") as popen, \
            mock.patch.object(job.subprocess, "run") as run:
        result = refused(world, adapter, name)
    assert result == {"ok": False, "error": PATH_REFUSED}
    assert not popen.called and not run.called


@pytest.mark.parametrize("adapter", ADAPTERS)
def test_s3_plain_external_file_passes_the_path_check(world, adapter):
    put(world.session / "minutes" / "v1" / "minutes.md", "# t\n")
    put(world.session / "minutes" / "v1" / "v1-e.md", "# t\n")
    assert refused(world, adapter, "v1-e.md").get("error") != PATH_REFUSED


FAKE_SERVE = """
import base64, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
password = os.environ.get("OPENCODE_SERVER_PASSWORD", "")
expected = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if password and self.headers.get("Authorization") == expected else 401)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass

HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), Handler).serve_forever()
"""


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize("configured", [None, "synthetic-configured-password"])
def test_b3_spawned_opencode_server_gets_random_password_and_rejects_unauth(world, monkeypatch, configured):
    if configured:
        monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", configured)
    else:
        monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    fake = put(world.root / "opencode", f"#!{sys.executable}\n{FAKE_SERVE}")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    process = job.OpencodeServerProcess(opencode_bin=str(fake), port=free_port(), startup_timeout=10)
    try:
        client = process.ensure_running()
        header = client._auth_header()["Authorization"]
        password = base64.b64decode(header.split()[1]).decode().partition(":")[2]
        if configured:
            assert password == configured
        else:
            assert len(password) >= 32
            assert "OPENCODE_SERVER_PASSWORD" not in os.environ
            assert password not in job._model_process_env(None).values()
        assert client.healthy()
        with pytest.raises(urllib.error.HTTPError) as unauthorized:
            urllib.request.urlopen(f"{process.base_url}/api/info", timeout=5)
        assert unauthorized.value.code == 401
    finally:
        process.stop()


def test_b3_event_stream_reads_the_password_of_the_restarted_server(monkeypatch):
    seen = []
    second = threading.Event()

    class Refusing(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            client.password = "second"
            if len(seen) == 2:
                second.set()
            self.send_error(401)

        def log_message(self, *args):
            pass

    monkeypatch.setattr(job.time, "sleep", lambda _seconds: None)
    with ThreadingHTTPServer(("127.0.0.1", 0), Refusing) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        client = job.OpencodeServerClient(f"http://127.0.0.1:{httpd.server_port}", password="first")
        stream = job.OpencodeEventStream(client)
        assert second.wait(10)
        stream.close()
        stream._thread.join(5)
        httpd.shutdown()
    assert len(set(seen)) == 2


UNLISTED_SECRETS = (
    "GH_PAT", "POSTGRES_URL", "REDIS_URL", "DEEPL_AUTH_KEY", "CLOUDFLARE_API_TOKEN", "CUSTOM_CORP_KEY",
    "REALMINUTE_PROXY_SECRET", "OPENCODE_SERVER_PASSWORD", "MINUTES_INTAKE_PULL_TOKEN",
    "MINUTES_INTAKE_KEY_SECRET",
)
AX_WIKI_RUNTIME_VARS = (
    "AX_REPO_ROOT", "AX_ENGINE_ROOT", "AX_WIKI_ROOT",
    "AX_CACHE_HOME", "AX_STATE_HOME", "AX_WIKI_RUNTIME_DIR",
)
BLOCKED_AX_VARS = (
    "AX_OPS_TELEGRAM_SEND", "AX_OTHER_SETTING", "AX_API_KEY", "AX_SECRET",
)
KEPT = (
    "PATH", "HOME", "XDG_CONFIG_HOME", "LC_ALL", "SYSTEMROOT", "HTTPS_PROXY", "https_proxy",
    "NODE_EXTRA_CA_CERTS", "ANTHROPIC_API_KEY", "CODEX_HOME", "OPENCODE_API_KEY", "MAX_THINKING_TOKENS",
    "MINUTES_WIKI_ROOT", "GEMINI_API_KEY", "SEARCH_PLAIN_SETTING", "MINUTES_MODEL_ENV_PASS",
)


def test_b9_model_env_allowlist_drops_unlisted_secrets_and_keeps_runtime():
    env = {name: "synthetic" for name in (*UNLISTED_SECRETS, *KEPT, "UNLISTED_PLAIN_SETTING")}
    env["MINUTES_MODEL_ENV_PASS"] = "SEARCH_PLAIN_SETTING OPENCODE_SERVER_PASSWORD"
    assert sorted(model_guard.model_env(env, ("google/model",))) == sorted(KEPT)


def test_b9_model_env_keeps_exact_six_ax_wiki_vars_and_drops_other_ax_vars(monkeypatch):
    for name in (*AX_WIKI_RUNTIME_VARS, *BLOCKED_AX_VARS, "GH_PAT", "POSTGRES_URL"):
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.delenv("MINUTES_MODEL_ENV_PASS", raising=False)
    for built in (job._model_process_env(None), job._server_authoring_env()):
        for name in AX_WIKI_RUNTIME_VARS:
            assert built.get(name) == "synthetic"
        for name in (*BLOCKED_AX_VARS, "GH_PAT", "POSTGRES_URL"):
            assert name not in built
