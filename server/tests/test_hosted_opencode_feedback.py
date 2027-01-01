import subprocess
import sys
from http.server import ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock

import pytest

from realminute import job
from test_job_server_runner import FakeOpencodeHandler, FakeOpencodeState, SESSION_ID, busy, event, idle, permission


@pytest.fixture
def hosted_runner(monkeypatch):
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "1")
    monkeypatch.setenv("MINUTES_SEARCH_CLI", "synthetic-context")
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    monkeypatch.setattr(job, "SERVER_AUTO_PERMISSION", True)
    engine_state = FakeOpencodeState()

    class HostedEngine(FakeOpencodeHandler):
        state = engine_state

    with ThreadingHTTPServer(("127.0.0.1", 0), HostedEngine) as httpd:
        worker = Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        process = job.OpencodeServerProcess(opencode_bin="/synthetic/bin", port=httpd.server_port)
        runner = job.OpencodeServerRunner(server=process, job_timeout=5)
        try:
            yield runner, engine_state
        finally:
            runner.close()
            httpd.shutdown()
            worker.join(timeout=2)


def failed_read(call: str, error: str) -> list:
    return [
        event("session.tool.input.started", id=call, name="read"),
        event("session.tool.called", id=call, input={"path": "/synthetic/private-notes.txt"}),
        event("session.tool.failed", id=call, error={"type": error, "message": "synthetic-private-model-content"}),
    ]


def test_hosted_turn_records_guard_rejections_and_engine_errors_separately(
    hosted_runner, tmp_path, capsys,
):
    runner, state = hosted_runner
    session_dir = tmp_path / "synthetic-private-meeting"
    session_dir.mkdir()
    state.session_dir = session_dir
    bundle = session_dir / "meeting_input_bundle.md"
    bundle.write_text("# Synthetic meeting", encoding="utf-8")
    outside = tmp_path / "synthetic-private-folder" / "notes.txt"
    allowed = "synthetic-context project list"
    state.script = [[
        busy(),
        permission("private-allow-cli", "shell", allowed),
        permission("private-allow-path", "external_directory", f"{session_dir / 'minutes'}/*"),
        permission("private-git", "shell", "git status synthetic-private-path"),
        permission("private-unknown", "synthetic-private-tool", "synthetic-private-actor"),
        permission("private-path", "external_directory", f"{outside.parent}/*"),
        *failed_read("call-1", "unknown"), idle(),
    ], [
        busy(),
        permission("private-context", "shell", allowed, "synthetic-context glossary learn synthetic-private-argument"),
        {**permission("private-read", "read", str(outside)),
         "data": {**permission("private-read", "read", str(outside))["data"], "source": {"id": "call-2"}}},
        *failed_read("call-2", "permission.rejected"),
        idle(),
    ]]
    write_argv = job.build_authoring_argv(bundle, {}, {}, session_dir, opencode_session=SESSION_ID)
    assert runner.run(write_argv, bundle, {})["ok"]
    review_argv = job.build_review_argv(bundle, {}, {}, session_dir, (bundle,), 1, 2)
    assert runner.run(review_argv, bundle, {})["ok"]

    replies = {reply["id"]: reply["decision"] for reply in state.permission_replies}
    assert replies == {
        "private-allow-cli": "once", "private-allow-path": "once", "private-git": "reject",
        "private-unknown": "reject", "private-path": "reject", "private-context": "reject",
        "private-read": "reject",
    }
    stderr = capsys.readouterr().err
    assert "private" not in stderr
    assert SESSION_ID not in stderr
    assert stderr.splitlines() == [
        "[authoring-permission] source=server role=writer stage=continuation tool=shell "
        "command=git operation=status reason=outside_context_cli reply=confirmed",
        "[authoring-permission] source=server role=writer stage=continuation tool=unknown "
        "command=none operation=none reason=tool_policy reply=confirmed",
        "[authoring-permission] source=server role=writer stage=continuation tool=external_directory "
        "command=none operation=none reason=session_path_scope reply=confirmed",
        "[authoring-permission] source=engine role=writer stage=continuation tool=read "
        "command=none operation=none reason=tool_error reply=none",
        "[authoring-permission] source=server role=reviewer stage=initial tool=shell "
        "command=context_cli operation=glossary_learn reason=context_arguments reply=confirmed",
        "[authoring-permission] source=server role=reviewer stage=initial tool=read "
        "command=none operation=none reason=session_path_scope reply=confirmed",
    ]


def test_hosted_permission_feedback_is_best_effort(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "1")
    client = Mock()
    client.permission_reply.return_value = (404, "synthetic-private-reply")
    runner = job.OpencodeServerRunner()
    props = permission("private-id", "subagent", "general")["data"]
    runner._handle_permission(client, props, "synthetic-workdir", str(tmp_path))
    stderr = capsys.readouterr().err
    assert stderr.endswith("reason=tool_policy reply=unconfirmed\n")
    assert "private" not in stderr

    sink = Mock()
    sink.write.side_effect = OSError("synthetic stderr failure")
    with monkeypatch.context() as context:
        context.setattr(job.sys, "stderr", sink)
        runner._handle_permission(client, props, "synthetic-workdir", str(tmp_path))
    assert client.permission_reply.call_count == 2
    client.permission_reply.assert_called_with(SESSION_ID, "private-id", "reject")
    sink.write.assert_called_once()

    monkeypatch.delenv("MINUTES_HOSTED_MODE")
    runner._handle_permission(client, props, "synthetic-workdir", str(tmp_path))
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("via_file", [False, True])
def test_feedback_report_accepts_only_complete_known_records(tmp_path, via_file):
    decision = (
        "[authoring-permission] source=server role=writer stage=initial tool=shell "
        "command=wc operation=none reason=outside_context_cli reply=confirmed"
    )
    tool_error = (
        "[authoring-permission] source=engine role=writer stage=initial tool=shell "
        "command=wc operation=none reason=tool_error reply=none"
    )
    stderr = "\n".join([
        "synthetic private stderr outside feedback", decision,
        decision + " synthetic-private-content", decision.replace("tool=shell", "tool=private-tool"),
        decision.replace("command=wc", "command=private-program"),
        decision.replace("reply=confirmed", "reply=private-reply"),
        decision + "x" * 4096 + decision, tool_error, decision, decision,
    ])
    cmd = [sys.executable, "-m", "realminute.authoring_feedback"]
    if via_file:
        log = tmp_path / "stderr.log"
        log.write_text(stderr, encoding="utf-8")
        with log.open(encoding="utf-8") as stream:
            report = subprocess.run(cmd, stdin=stream, capture_output=True, text=True, check=True)
    else:
        report = subprocess.run(cmd, input=stderr, capture_output=True, text=True, check=True)

    assert report.stdout.splitlines() == [f"      2 {decision}", f"      1 {tool_error}"]
    assert report.stderr == ""
