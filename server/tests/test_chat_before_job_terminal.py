from __future__ import annotations

import json
from threading import Event, Thread

import pytest

from realminute.job import chat_path
from realminute.recording import server as recording_server
from test_meeting_rebuild import asr_output, meeting, submit, wait_for_job
from reference_consent_fixture import reference_consent_given  # noqa: F401

SETTLED = {"awaiting_answer", "review_pending", "validation_failed", "failed", "cancelled"}


def chat_kinds(session):
    path = chat_path(session.session_dir)
    if not path.exists():
        return []
    return [json.loads(line)["kind"] for line in path.read_text(encoding="utf-8").splitlines() if line]


@pytest.mark.parametrize("asks_first", [False, True])
def test_chat_is_stored_before_the_job_settles(meeting, monkeypatch, asks_first):
    from realminute import web

    session, author, request = meeting
    backend = web._MEET_BACKEND
    monkeypatch.delenv("MINUTES_MCP_SEARCH_COMMAND", raising=False)
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    author._ask_first = asks_first
    seen = {}
    update = backend.job_store.update

    def spy(job_id, **fields):
        if fields.get("stage") in SETTLED:
            seen.setdefault(fields["stage"], chat_kinds(session))
        return update(job_id, **fields)

    monkeypatch.setattr(backend.job_store, "update", spy)
    record = submit(request, dry_run=False)
    if asks_first:
        assert wait_for_job(request, record)["stage"] == "awaiting_answer"
        assert "question" in seen["awaiting_answer"]
        status, answered = request("answer", {
            "job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Synthetic answer"}],
        })
        assert status == 202 and answered["accepted"], answered
    assert wait_for_job(request, record)["stage"] == "review_pending"
    assert "report" in seen["review_pending"]


def test_mcp_job_reads_settled_only_with_its_chat(meeting, monkeypatch):
    from realminute import web

    session, _, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    backend = web._MEET_BACKEND
    monkeypatch.delenv("MINUTES_MCP_SEARCH_COMMAND", raising=False)
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    entered, release, answered = Event(), Event(), Event()
    chat = backend._chat_for_result
    observed = {}

    def pause_chat(*args, **kwargs):
        entered.set()
        assert release.wait(15)
        return chat(*args, **kwargs)

    def read_job():
        status, payload = request(f"job?job_id={record['job_id']}")
        observed.update(status=status, stage=payload["job"]["stage"])
        answered.set()

    monkeypatch.setattr(backend, "_chat_for_result", pause_chat)
    record = submit(request, dry_run=False)
    reader = Thread(target=read_job)
    try:
        assert entered.wait(15)
        reader.start()
        early = answered.wait(0.5)
    finally:
        release.set()
        reader.join(5)
    assert wait_for_job(request, record)["stage"] == "review_pending"
    assert observed["status"] == 200
    if early:
        assert observed["stage"] not in SETTLED, observed
