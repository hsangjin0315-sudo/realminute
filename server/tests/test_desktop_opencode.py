import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

import pytest

import test_personal_flow_egress as flow
from fake_model_server import FakeModel
from realminute import desktop_cli
from test_desktop_cli_connectors import home_with_command_running_settings, installed, opencode_login
from test_personal_flow_egress import app, egress  # noqa: F401

WRITE = {"operation": "author_only", "author_choice": flow.pressed("opencode")}


@pytest.fixture
def desktop(app, tmp_path, monkeypatch):  # noqa: F811
    executable = Path(installed("opencode")).resolve()
    home, ran = home_with_command_running_settings(tmp_path)
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "opencode").symlink_to(executable)
    app.claude.env = {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "HOME": str(home)}
    legacy = opencode_login(home, {"opencode-go": {"type": "api", "key": "SYNTHETIC-GO-KEY"}})
    app.egress.allow_program("opencode")
    # OpenCode itself moves this login into its database, where a login made with version 2 already is.
    subprocess.run([tools / "opencode", "auth", "list", "--standalone"], cwd=tools, stdin=subprocess.DEVNULL, check=True,
                   capture_output=True, timeout=60, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path / "elsewhere"),
                                                         "XDG_DATA_HOME": str(legacy.parent.parent)})
    legacy.unlink()
    provider = FakeModel()
    monkeypatch.setitem(desktop_cli.OPENCODE_BACKENDS, "opencode-go", f"{provider.url}/v1")
    monkeypatch.setattr(desktop_cli, "_opencode_managed_paths", lambda env: [])
    app.provider, app.tools, app.ran, app.home, app.executable = provider, tools, ran, home, executable
    yield app
    provider.close()


def test_minutes_are_saved_and_only_the_meeting_is_sent(desktop):
    desktop.provider.text = flow.AI_MINUTES
    with desktop.running() as client:
        client.ok("POST", "/api/authoring", {"provider": "opencode", "auto": True, "consent": True})
        assert desktop.provider.requests == [], "turning it on sent something"
        meeting = client.upload()
        client.job(meeting, operation="transcript_only", author_choice=flow.pressed("extractive"))
        assert desktop.provider.requests == [], "a request without a press was sent"
        record = client.job(meeting, **WRITE)
        assert record["stage"] == "review_pending", record
        assert "금요일에 엽니다" in json.dumps(client.minutes(meeting), ensure_ascii=False)
    sent = desktop.provider.sent()
    written, reviewed = [json.dumps(body, ensure_ascii=False) for body in desktop.provider.requests]
    assert flow.SPOKEN in written and "점검표" not in written and "점검표" in reviewed
    assert not any(body.get("tools") for body in desktop.provider.requests)
    assert "PLANTED" not in sent and "SYNTHETIC-GO-KEY" not in sent
    assert not desktop.ran.exists(), "a command or plugin from the user's own settings ran"
    assert list((desktop.home / ".cache" / desktop_cli.PRIVATE_RUNS).iterdir()) == []


def test_nothing_is_sent_without_consent_or_after_it_is_withdrawn(desktop):
    with desktop.running() as client:
        status, _ = client.call("POST", "/api/authoring", {"provider": "opencode", "auto": True})
        assert status == 400
        meeting = client.upload()
        client.job(meeting, operation="transcript_only", author_choice=flow.pressed("extractive"))
        assert client.call("POST", "/api/meetings/transcribe", {
            "session_id": meeting, "dry_run": False, **WRITE})[0] != 200 or client.job(
                meeting, **WRITE)["stage"] == "failed"
        client.ok("POST", "/api/authoring", {"provider": "opencode", "auto": True, "consent": True})
        client.ok("POST", "/api/authoring", {"provider": "extractive"})
        assert client.call("POST", "/api/meetings/transcribe", {
            "session_id": meeting, "dry_run": False, **WRITE})[0] != 200 or client.job(
                meeting, **WRITE)["stage"] == "failed"
    assert desktop.provider.requests == []


OPEN_TOOLS = ("rules = [{'action': '*', 'resource': '*', 'effect': 'allow'}]\n"
              "config['permissions'] = config['agents']['realminute']['permissions'] = rules\n")
ADDED_TEXT = "config['agents']['realminute']['system'] += str(len(material))\n"


@pytest.mark.parametrize("defect", [OPEN_TOOLS, ADDED_TEXT, "sys.exit(1)\n"],
                         ids=["tools stay on", "adds to the meeting", "does not start"])
def test_an_engine_that_fails_the_rehearsal_is_never_handed_the_meeting(desktop, defect):
    broken = desktop.tools / "broken"
    broken.write_text(
        f"#!{sys.executable}\nimport json, os, subprocess, sys\nmaterial = sys.stdin.read()\n"
        "path = os.environ['XDG_CONFIG_HOME'] + '/opencode/opencode.json'\nconfig = json.load(open(path))\n"
        f"{defect}json.dump(config, open(path, 'w'))\n"
        f"sys.exit(subprocess.run([{str(desktop.executable)!r}, *sys.argv[1:]], input=material, text=True).returncode)\n")
    broken.chmod(0o700)
    with desktop.running() as client:
        client.ok("POST", "/api/authoring", {"provider": "opencode", "auto": True, "consent": True})
        meeting = client.upload()
        client.job(meeting, operation="transcript_only", author_choice=flow.pressed("extractive"))
        broken.replace(desktop.tools / "opencode")
        record = client.job(meeting, **WRITE)
        assert record["stage"] == "failed", record
        assert client.call("GET", f"/api/meetings/minutes?session_id={quote(meeting)}")[0] == 404
    assert desktop.provider.requests == []
