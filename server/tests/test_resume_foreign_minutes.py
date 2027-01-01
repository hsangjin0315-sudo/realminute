"""A resume must never delete another meeting's questions before boundary checks pass."""
from __future__ import annotations

import json
from unittest import mock

import pytest

import realminute.job as mmj


@pytest.fixture
def foreign_minutes(tmp_path, monkeypatch):
    agent = tmp_path / "agent"
    (agent / ".git").mkdir(parents=True)
    monkeypatch.setenv("MINUTES_AGENT_DIR", str(agent))
    monkeypatch.setenv("MINUTES_VERIFIED_FILE_ENGINES", "opencode-run claude opencode-serve")
    monkeypatch.delenv("MINUTES_HOSTED_MODE", raising=False)
    a, b = tmp_path / "meeting-a", tmp_path / "meeting-b"
    (a / "inputs").mkdir(parents=True)
    (b / "minutes" / "v1").mkdir(parents=True)
    bundle = a / "bundle.md"
    bundle.write_text("A 번들", encoding="utf-8")
    (a / "minutes").symlink_to(b / "minutes", target_is_directory=True)
    questions = {"questions": [{"id": "q1", "question": "확인?"}]}
    target = b / mmj.PENDING_QUESTIONS_FILENAME
    target.write_text(json.dumps(questions, ensure_ascii=False), encoding="utf-8")
    (b / "minutes" / "v1" / "minutes.md").write_text("# B 회의록\n", encoding="utf-8")
    return a, bundle, target, questions


def _runner(engine):
    if engine == "opencode-run":
        return mmj.OpencodeAuthoringAdapter(opencode_bin="no-such-opencode", skill_files=())
    if engine == "claude":
        return mmj.ClaudeAuthoringAdapter(claude_bin="no-such-claude", skill_files=())
    return mmj.OpencodeServerRunner(server=mock.Mock(), skill_files=())


@pytest.mark.parametrize("engine", ("opencode-run", "claude", "opencode-serve"))
def test_resume_refuses_before_touching_another_meeting(foreign_minutes, engine):
    a, bundle, target, questions = foreign_minutes
    runner = _runner(engine)

    result = runner.resume(bundle, {"usage": "기록형"}, {"title": "A"},
                           [{"id": "q1", "answer": "답"}], "ses_A")

    assert not result["ok"], result
    assert "연결 파일" in result["error"], result
    assert json.loads(target.read_text(encoding="utf-8")) == questions
    assert (a / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8") == "# B 회의록\n"
    if engine == "opencode-serve":
        runner.server.ensure_running.assert_not_called()


@pytest.mark.parametrize("engine", ("opencode-run", "claude", "opencode-serve-reply", "opencode-serve-prompt"))
def test_same_meeting_resume_consumes_its_own_questions(tmp_path, monkeypatch, engine):
    agent = tmp_path / "agent"
    (agent / ".git").mkdir(parents=True)
    monkeypatch.setenv("MINUTES_AGENT_DIR", str(agent))
    monkeypatch.setenv("MINUTES_VERIFIED_FILE_ENGINES", "opencode-run claude opencode-serve")
    monkeypatch.delenv("MINUTES_HOSTED_MODE", raising=False)
    session = tmp_path / "meeting-a"
    (session / "inputs").mkdir(parents=True)
    (session / "minutes").mkdir(parents=True)
    bundle = session / "bundle.md"
    bundle.write_text("A 번들", encoding="utf-8")
    target = session / mmj.PENDING_QUESTIONS_FILENAME
    questions = {"questions": [{"id": "q1", "question": "확인?"}]}
    target.write_text(json.dumps(questions, ensure_ascii=False), encoding="utf-8")

    runner = _runner(engine.split("-")[0] if engine.startswith("opencode-serve") else engine)
    if engine == "opencode-run":
        monkeypatch.setattr(runner, "_run_on_copy", lambda *_args, **_kwargs: {"ok": True})
        answers, session_id = [{"id": "q1", "answer": "답"}], None
    elif engine == "claude":
        monkeypatch.setattr(runner, "_run_claude", lambda *_args, **_kwargs: {"ok": True})
        answers, session_id = [{"id": "q1", "answer": "답"}], None
    elif engine == "opencode-serve-reply":
        monkeypatch.setattr(runner, "_resume_turn", lambda *_args, **_kwargs: {"ok": True})
        answers, session_id = [{"id": "frm_A#0", "answer": "답"}], "ses_A"
    else:
        monkeypatch.setattr(runner, "_run_turn", lambda *_args, **_kwargs: {"ok": True})
        answers, session_id = [{"id": "q1", "answer": "답"}], None

    result = runner.resume(bundle, {"usage": "기록형"}, {"title": "A"}, answers, session_id)

    assert result["ok"], result
    assert not target.exists()
