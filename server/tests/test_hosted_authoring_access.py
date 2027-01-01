from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import realminute.context as minutes_context
import realminute.job as minutes_job
from opencode_rules import decision

HOSTED_NOTICE = "사업 목록은 이름 선택용이다"


class _Replies:
    def __init__(self):
        self.sent = []

    def permission_reply(self, session_id, request_id, reply):
        self.sent.append(reply)


def _reply_to_external_request(monkeypatch, session_dir: Path, folder: object) -> str:
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "1")
    runner = minutes_job.OpencodeServerRunner.__new__(minutes_job.OpencodeServerRunner)
    client = _Replies()
    runner._handle_permission(
        client,
        {"id": "p1", "action": "external_directory", "resources": [folder]},
        "/agent",
        str(session_dir),
    )
    return client.sent[0]


def test_hosted_run_reaches_its_own_inputs_and_outputs(monkeypatch, tmp_path):
    session = tmp_path / "meeting-a"
    assert _reply_to_external_request(monkeypatch, session, str(session / "minutes/v1/*")) == "once"
    assert _reply_to_external_request(monkeypatch, session, str(session / ".model-work/*")) == "once"
    assert _reply_to_external_request(monkeypatch, session, str(session / "*")) == "reject"


def test_hosted_run_stays_out_of_every_other_folder(monkeypatch, tmp_path):
    session = tmp_path / "meeting-a"
    session.mkdir()
    (session / "link").symlink_to(tmp_path / "secret.txt")
    for outside in (tmp_path / "meeting-b/minutes.md", tmp_path / "meeting-a-copy/x", session / "../secret.txt",
                    session / "link", None):
        assert _reply_to_external_request(monkeypatch, session, None if outside is None else str(outside)) == "reject"


def test_outside_directories_stay_open_off_hosted():
    assert decision({"permissions": minutes_job.agent_permissions({})}, "external_directory") == "allow"


def _fixed_project_clause(monkeypatch, registry) -> str:
    monkeypatch.setenv("MINUTES_HOSTED_MODE", "1")
    monkeypatch.setattr(minutes_context, "resolve_project_registry", lambda *a, **k: registry)
    return minutes_job.project_clause_for({"project_source": "fixed", "project_id": "alpha"})


def test_hosted_host_with_a_registry_gets_project_documents(monkeypatch):
    project = minutes_context.ProjectContext(
        id="alpha", label="alpha", home_doc="/kb/projects/alpha/Home.md",
        docs_dir="/kb/projects/alpha", prior_minutes=(),
    )
    clause = _fixed_project_clause(
        monkeypatch, SimpleNamespace(name="wiki", resolve=lambda _pid: project),
    )
    assert HOSTED_NOTICE not in clause
    assert "/kb/projects/alpha/Home.md" in clause


def test_hosted_host_without_a_registry_keeps_the_limit(monkeypatch):
    clause = _fixed_project_clause(monkeypatch, SimpleNamespace(name="none"))
    assert HOSTED_NOTICE in clause
