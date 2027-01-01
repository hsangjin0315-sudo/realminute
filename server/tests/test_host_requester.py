from __future__ import annotations

import socket
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from realminute import authoring_choices as choices, job, solo_setup, source_writer, web
from realminute.ai import catalog
from realminute.job import SingleJobRunner
from realminute.recording import server as recording
from realminute.solo_server import SoloServer
import test_authoring_choices
import test_restart_transcribe_retry_508 as restart
from test_transcript_only_choice import transcriber


ACCOUNTS = ("demo-member", "demo-member@example.com")
PRESS = {"choice": "gemini", "sends_to": ["gemini"]}


@pytest.fixture
def meeting(monkeypatch):
    team = test_authoring_choices.TeamServer()
    team.setUp()
    calls = []

    def connected(account_id=None):
        calls.append(("writer", account_id))
        return "gemini", {"gemini": choices.HostAI("gemini", "Gemini", frozenset({"gemini"}), Mock())}

    def voice(account_id=None):
        calls.append(("voice", account_id))
        return frozenset({"gemini"})

    def offline(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket.socket, "connect", offline)
    choices.set_host(team.root, choices.Host(connected=connected, voice=voice, inputs=lambda *_: {}))
    try:
        yield team.server, team.session("gemini", project=""), calls
    finally:
        choices.set_host(team.root, None)
        team.doCleanups()


def assert_account(calls, account_id, *kinds):
    assert {kind for kind, _ in calls} >= set(kinds)
    assert {seen for _, seen in calls} == {account_id}
    calls.clear()


def create(server, session, job_id, account_id):
    request = {"requested_by": {"id": account_id}} if account_id else {}
    server.job_store.create(job_id, session.session_id, "minutes", request)


@pytest.mark.parametrize("account_id", ACCOUNTS)
def test_revise_requires_the_same_login_at_admission(meeting, monkeypatch, account_id):
    server, session, calls = meeting
    session.owner = account_id
    session._save_metadata()
    root = server.session_manager.base_dir
    create(server, session, "pending", account_id)
    server.job_store.update("pending", stage="awaiting_answer", result={"questions": [{"id": "q1"}]})
    pending = server.job_store.load("pending")
    job.append_chat_message(session.session_dir, role="agent", kind="question", text="Which date?")
    chat = job.chat_path(session.session_dir)
    original_chat = chat.read_bytes()

    identity = {"id": account_id, "groups": ["user"]}
    monkeypatch.setattr(web, "_ACCESS", True)
    monkeypatch.setattr(web, "_IDENTITY", lambda _: identity)
    handler = web.MeetingsHandlerMixin()
    handler.command = "POST"
    handler.path = "/api/meetings/revise"
    handler._meet_backend_or_503 = lambda: server
    handler._meet_read_json = lambda: {"session_id": session.session_id, "request_text": "Shorten the agenda"}
    handler._write_json = Mock()
    submit = Mock(return_value={"ok": True, "job_id": "revised", "stage": "queued"})
    monkeypatch.setattr(server, "submit_revise_job", submit)
    connected = choices.host_for(root).connected

    def change_login(who):
        identity["id"] = next_id
        return connected(who)

    choices.set_host(root, choices.Host(connected=change_login, voice=frozenset, inputs=lambda *_: {}))
    for next_id in (None, "demo-other@example.com", account_id):
        identity["id"] = account_id
        handler._handle_meet_revise()
        assert_account(calls, account_id, "writer")
        if next_id != account_id:
            submit.assert_not_called()
            assert handler._write_json.call_args.args[0] == HTTPStatus.UNAUTHORIZED
            assert chat.read_bytes() == original_chat

    submit.assert_called_once_with(session.session_id, "Shorten the agenda", None, requester=identity)
    assert handler._write_json.call_args.args[0] == HTTPStatus.ACCEPTED
    assert server.job_store.load("pending") == pending


@pytest.mark.parametrize("account_id", (*ACCOUNTS, None))
def test_listing(meeting, monkeypatch, account_id):
    server, _, calls = meeting
    handler = object.__new__(web.MeetingsHandlerMixin)
    handler._meet_backend_or_503 = lambda: server
    monkeypatch.setattr(web, "_IDENTITY", lambda _: {"id": account_id})
    handler._meet_guest = lambda: False
    handler._meet_may_set_choices = lambda: True
    handler._write_json = Mock()
    monkeypatch.setattr(web, "_ACCESS", bool(account_id))
    assert handler._route_meetings_get("/api/meetings/authoring-choices", {}, None)
    assert handler._write_json.call_args.args[0] == 200
    assert_account(calls, account_id, "voice", "writer")


@pytest.mark.parametrize("account_id", (*ACCOUNTS, None))
def test_transcript(meeting, monkeypatch, account_id):
    server, session, calls = meeting
    handler = web.MeetingsHandlerMixin()
    handler._write_json = Mock()
    monkeypatch.setattr(web, "_ACCESS", bool(account_id))
    monkeypatch.setattr(web, "_IDENTITY", lambda _: {"id": account_id})
    queued = []

    def submit(sid, phase, request, factory, on_accept):
        on_accept()
        server.job_store.create("hear", sid, phase, request)
        queued.append(factory("hear"))
        return server.job_store.load("hear"), True

    monkeypatch.setattr(server.job_runner, "submit", submit)
    monkeypatch.setattr(recording, "_run_cancellable", transcriber)
    handler._meet_queue_transcription(
        server, session, {"operation": "transcript_only", "dry_run": False, "reuse_transcript": False}, [],
        press_kw={"press": {"sends_to": ["gemini"]}})
    assert handler._write_json.call_args.args[0] == 202
    monkeypatch.setattr(web, "_IDENTITY", lambda _: {"id": "different@example.com"})
    queued[0]()
    done = server.job_store.load("hear")
    assert done["stage"] == "transcript_completed", done
    assert_account(calls, account_id, "voice")


@pytest.mark.parametrize("account_id", (*ACCOUNTS, None))
@pytest.mark.parametrize("event", ("write", "revise", "answer", "review", "restart"))
def test_work_uses_its_requester(meeting, monkeypatch, account_id, event):
    server, session, calls = meeting
    other = next(account for account in ACCOUNTS if account != account_id)
    create(server, session, "job", other if event == "answer" else account_id)
    if event in ("write", "restart"):
        def pipeline(*, choice, gate, **kwargs):
            assert_account(calls, account_id, "writer", "voice")
            assert choice.still_on()
            assert gate() is None
            assert_account(calls, account_id, "writer", "voice")
            return {}

        monkeypatch.setattr(recording, "trigger_meeting_pipeline_integration", pipeline)
        monkeypatch.setattr(recording, "_run_cancellable", transcriber)
        monkeypatch.setattr(server, "_hold_for_low_transcript", lambda *_: False)
        if event == "write":
            server.run_minutes_job("job", session.session_id, False, None, None, memo_only=True, press=PRESS)
        else:
            session.transcribe_status = "transcribing"
            session._save_metadata()
            server.job_store.update("job", stage="running", owner_pid=2 ** 30, claimed_by=2 ** 30, attempts=1,
                                    request={**server.job_store.load("job")["request"],
                                             "press": PRESS, "memo_only": True})
            root = server.session_manager.base_dir
            server.shutdown()
            queued = []

            def submit(runner, sid, phase, request, factory, **kwargs):
                queued.append((sid, phase, request, factory("retry")))
                return {"job_id": "retry", "stage": "queued"}, True

            monkeypatch.setattr(SingleJobRunner, "submit", submit)
            restarted = restart._quiet_server(root)
            try:
                [(sid, phase, request, run)] = queued
                assert request["auto_restart_of"] == "job"
                restarted.job_store.create("retry", sid, phase, request)
                run()
            finally:
                restarted.shutdown()
        assert not calls, calls
        return

    runner = Mock()
    runner.revise.return_value = {"ok": False, "error": "Synthetic writer stopped"}

    def outbound(choice, _):
        assert_account(calls, account_id, "writer", "voice")
        assert choice.still_on()
        assert_account(calls, account_id, "writer")
        return runner if event == "revise" else None

    checked = Mock(side_effect=outbound)
    monkeypatch.setattr(recording, "runner_for", checked)
    if event == "revise":
        server.run_revise_job("job", session.session_id, "Shorten the agenda", None, press=PRESS)
    elif event == "answer":
        server.job_store.update("job", stage="awaiting_answer", result={})
        server.resume_minutes_job("job", [{"id": "q1", "answer": "Tuesday"}],
                                  requester={"id": account_id} if account_id else None, press=PRESS)
        if account_id:
            assert server.job_store.load("job")["request"]["requested_by"]["id"] == account_id
    else:
        monkeypatch.setattr(server, "_reviewable_version_record",
                            lambda *_: ({"version": 1, "sha256": "synthetic"}, None, None))
        monkeypatch.setattr(server, "_version_file_sha", lambda *_: "synthetic")
        server.run_review_only_job("job", session.session_id, 1, "synthetic", press=PRESS)
    checked.assert_called_once()


@pytest.mark.parametrize("account_id", (*ACCOUNTS, None))
def test_solo_transcription_configuration(tmp_path, monkeypatch, account_id):
    key_request = Mock(return_value=None)
    with monkeypatch.context() as quiet:
        quiet.setattr(SoloServer, "_sweep_loop", lambda *_: None)
        quiet.setattr(SoloServer, "_audio_check_first_pass", lambda *_: None)
        solo = SoloServer(tmp_path / "recordings", "synthetic-model", data=tmp_path, api_key=key_request)
    try:
        team = SimpleNamespace(server=solo)
        session = test_authoring_choices.TeamServer.session(team, "gemini", project="")
        create(solo, session, "solo", account_id)
        monkeypatch.setattr(recording, "_run_cancellable", transcriber)
        solo.run_minutes_job("solo", session.session_id, False, None, None,
                             operation="transcript_only", press={"sends_to": []})
        done = solo.job_store.load("solo")
        assert done["stage"] == "transcript_completed", done
        assert done["result"]["transcript_receipt"]["engine"] == "whisper"
        assert key_request.call_count >= 4
        assert {call.args for call in key_request.call_args_list} == {(account_id,)}
    finally:
        solo.shutdown()


@pytest.mark.parametrize("account_id", ACCOUNTS)
def test_source_writer_rechecks_the_choice_before_send(meeting, monkeypatch, account_id):
    server, session, calls = meeting
    root = session.session_dir.parent

    def connected(who=None):
        calls.append(("writer", who))
        return "opus", {"opus": choices.HostAI("opus", "Claude Opus", frozenset({"claude"}), Mock())}

    choices.set_host(root, choices.Host(connected=connected, voice=frozenset, inputs=lambda *_: {}))
    choice = choices.resolve(root, "opus", account_id)
    run, _, _ = server._effective_reference_choice(
        choice, allow_excerpts=False, reference_proof=None, job_id="example", session_id=session.session_id)
    assert_account(calls, account_id, "writer")

    def fake_writer(system, material, outbound):
        outbound.check()
        return "Synthetic minutes"

    monkeypatch.setattr(source_writer.engines, "writer", lambda *args, **kwargs: fake_writer)
    complete = source_writer._Complete(run.tools, catalog.uses("opus")[0])
    assert complete("System", "Synthetic input", lambda: False) == "Synthetic minutes"
    assert_account(calls, account_id, "writer")


@pytest.mark.parametrize("account_id", ACCOUNTS)
def test_solo_writer_refreshes_the_same_account_at_send(monkeypatch, account_id):
    app = SimpleNamespace(tool_env={})
    monkeypatch.setattr(solo_setup, "_onboarding_state", lambda _: {})
    monkeypatch.setattr(solo_setup.onboarding, "consented_writer", lambda _: {"provider": "codex", "auto": False})
    monkeypatch.setattr(solo_setup.onboarding, "connected_writers", lambda _: ["codex"])

    def fake_writer(system, material, outbound):
        outbound.check()
        return "Synthetic minutes"

    monkeypatch.setattr(solo_setup.engines, "writer", lambda *args, **kwargs: fake_writer)
    observed = Mock(wraps=solo_setup.authoring_writer)
    monkeypatch.setattr(solo_setup, "authoring_writer", observed)
    _, available = solo_setup.authoring_ai(app, account_id)
    assert available["codex"].complete("System", "Synthetic input", lambda: False) == "Synthetic minutes"
    assert [call.args for call in observed.call_args_list] == [(app, "codex", account_id)] * 3
