from __future__ import annotations

from pathlib import Path

import pytest

from realminute.job import (PENDING_QUESTIONS_FILENAME, ClaudeAuthoringAdapter,
                            OpencodeAuthoringAdapter, chat_path)
from realminute.recording import server as recording_server
from realminute.recording.pipeline import _reset_pending_questions
from test_meeting_rebuild import asr_output, meeting, submit, wait_for_job  # noqa: F401
from reference_consent_fixture import reference_consent_given  # noqa: F401
from test_job_server_runner import SESSION_ID, ServerRunnerTestBase, busy, failed


def _run(tmp_path, adapter_type, verb, script, stale=False):
    cli = tmp_path / "writer"
    cli.write_text("#!/bin/sh\n" + script)
    cli.chmod(0o755)
    session = tmp_path / "session"
    session.mkdir()
    if stale:
        (session / "minutes" / "v1").mkdir(parents=True)
        (session / "minutes" / "v1" / "minutes.md").write_text("# old\n")
    _reset_pending_questions(session)
    if adapter_type is ClaudeAuthoringAdapter:
        adapter = adapter_type(claude_bin=str(cli))
    else:
        adapter = adapter_type(opencode_bin=str(cli))
    return adapter.run([str(cli), verb, "prompt", "--verbose"], session / "bundle.md", {}), session


ADAPTERS = [(ClaudeAuthoringAdapter, "-p"), (OpencodeAuthoringAdapter, "run")]


@pytest.mark.parametrize("adapter_type,verb", ADAPTERS)
@pytest.mark.parametrize("script,shown", [
    ("echo 'boom /data/x' >&2; exit 1", "외부 프로그램 오류"),
    ("echo 'Not logged in. Please run /login'; exit 1", "로그인 인증이 필요합니다"),
    ("echo 'Claude usage limit reached'; exit 1", "사용 한도(quota)에 걸렸습니다"),
])
def test_nonzero_exit_fails_with_a_fixed_sentence(tmp_path, adapter_type, verb, script, shown):
    result, _ = _run(tmp_path, adapter_type, verb, script)
    assert result == {"ok": False, "error": f"작성 실행 실패 (returncode=1): {shown}"}


@pytest.mark.parametrize("adapter_type,verb", ADAPTERS)
def test_nonzero_exit_after_asking_a_question_still_waits_for_the_answer(tmp_path, adapter_type, verb):
    asked = '{"questions": [{"question": "When?"}]}'
    result, _ = _run(tmp_path, adapter_type, verb,
                     f"echo '{asked}' > '{tmp_path}/session/{PENDING_QUESTIONS_FILENAME}'; exit 1")
    assert result["ok"] and result["questions"] == [{"question": "When?"}]


WRITE = "mkdir -p '{0}' && echo '# new' > '{0}/minutes.md'; echo 'usage limit reached'; exit 1"


@pytest.mark.parametrize("adapter_type,verb", ADAPTERS)
def test_minutes_written_by_a_run_that_exits_nonzero_are_kept_with_a_warning(
        tmp_path, adapter_type, verb):
    result, _ = _run(tmp_path, adapter_type, verb, WRITE.format(tmp_path / "session" / "minutes" / "v1"))
    assert result["ok"] and [f["rel"] for f in result["output_files"]] == ["minutes/v1/minutes.md"]
    assert "사용 한도" in result["exit_warning"]
    assert result["report_text"] == ""


@pytest.mark.parametrize("adapter_type,verb", ADAPTERS)
def test_minutes_left_by_an_earlier_run_do_not_excuse_the_exit_code(tmp_path, adapter_type, verb):
    result, _ = _run(tmp_path, adapter_type, verb, "exit 1", stale=True)
    assert not result["ok"]


def _run_until_timeout(tmp_path, adapter_type, verb, script):
    cli = tmp_path / "writer"
    cli.write_text("#!/bin/sh\n" + script + "exec sleep 30\n")
    cli.chmod(0o755)
    session = tmp_path / "session"
    session.mkdir()
    _reset_pending_questions(session)
    key = "claude_bin" if adapter_type is ClaudeAuthoringAdapter else "opencode_bin"
    adapter = adapter_type(**{key: str(cli)})
    adapter.timeout = 2
    return adapter.run([str(cli), verb, "prompt", "--verbose"], session / "bundle.md", {})


@pytest.mark.parametrize("adapter_type,verb", ADAPTERS)
def test_a_timeout_with_nothing_written_still_fails(tmp_path, adapter_type, verb):
    result = _run_until_timeout(tmp_path, adapter_type, verb, "")
    assert result == {"ok": False, "error": "작성 실행 시간 초과 (2s)"}


@pytest.mark.parametrize("mcp", [False, True])
def test_meeting_keeps_written_minutes_when_the_writer_exits_nonzero(meeting, monkeypatch, tmp_path, mcp):
    session, author, request = meeting
    if mcp:
        session.project = "Synthetic project"
        session._save_metadata()
        monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    monkeypatch.setattr(recording_server, "_run_cancellable",
                        lambda argv, **_: asr_output(argv, "Synthetic recorded discussion. " * 30))
    write = author.run

    def run(argv, bundle_path, profile, **kwargs):
        written = Path(write(argv, bundle_path, profile, **kwargs)["output_files"][0]["path"]).parent
        draft = written.rename(tmp_path / "draft")
        cli = tmp_path / "opencode"
        cli.write_text(f"#!/bin/sh\nmv '{draft}' '{written}'\necho 'usage limit reached'\nexit 1\n")
        cli.chmod(0o755)
        return OpencodeAuthoringAdapter(opencode_bin=str(cli)).run(
            [str(cli), "run", "prompt"], bundle_path, profile)

    monkeypatch.setattr(author, "run", run)
    done = wait_for_job(request, submit(request, dry_run=False))

    assert done["result"]["review_stage"] == "review_pending"
    assert any("사용 한도" in note for note in done["result"]["needs_confirmation"])
    assert list(Path(session.session_dir).glob("minutes/v*/minutes.md"))



def test_a_folder_the_writer_did_not_read_is_named_in_the_meeting_and_does_not_hold_the_minutes(meeting, monkeypatch):
    session, author, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable",
                        lambda argv, **_: asr_output(argv, "Synthetic recorded discussion. " * 30))
    write = author.run
    monkeypatch.setattr(author, "run", lambda *args, **kwargs: {
        **write(*args, **kwargs), "read_notice": "AI가 wiki 폴더의 일부 항목을 읽지 않았습니다."})

    done = wait_for_job(request, submit(request, dry_run=False))

    chat = chat_path(session.session_dir).read_text(encoding="utf-8")
    assert chat.count("wiki 폴더의 일부 항목") == 1
    assert not any("wiki 폴더" in note for note in done["result"]["needs_confirmation"])


class TestServerRunnerLeavesWrittenMinutes(ServerRunnerTestBase):
    def _failure(self, *tail):
        self.state.script = [[busy(), {"__write_minutes__": True}, *tail]]
        result = self.runner.run(self.argv(), self.bundle_path, {})
        assert not result["ok"] and not result.get("aborted"), result
        assert (self.session_dir / "minutes" / "v1" / "minutes.md").is_file()
        return result["error"]

    def test_after_a_provider_error(self):
        assert "provider.api" in self._failure(failed("provider.api", "usage limit"))

    def test_after_a_timeout(self):
        self.runner.job_timeout = 2
        assert "시간 초과" in self._failure()
        assert SESSION_ID in self.state.aborts
