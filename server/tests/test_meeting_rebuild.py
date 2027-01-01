from __future__ import annotations

import http.client
import json
import threading
import time
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from realminute import job, web
from realminute.fake_models import FakeAuthoringRunner, FakeReviewRunner
from realminute.recording import RecordingServer
from realminute.recording import server as recording_server
from reference_consent_fixture import reference_consent_given
from test_web import _Host


@pytest.fixture
def meeting(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("MINUTES_PRETRANSCRIBE", "0")
    monkeypatch.setattr(job, "MINUTES_REVIEW_RUNNER", "")
    author = FakeAuthoringRunner()
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", authoring_runner=author, bind=False)
    monkeypatch.setattr(web, "_MEET_BACKEND", backend)
    monkeypatch.setattr(backend, "check_session_audio", lambda session: False)
    session = backend.session_manager.create_session(
        title="Example meeting", title_source="explicit", meeting_date="2026-10-29"
    )
    session.audio_path.write_bytes(b"Example synthetic audio")
    session.stop(duration_seconds=120)
    http_server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    serving = threading.Thread(target=http_server.serve_forever, daemon=True)
    serving.start()

    def request(path, data=None, **headers):
        with closing(http.client.HTTPConnection("127.0.0.1", http_server.server_port, timeout=5)) as conn:
            method = "GET" if data is None else "POST"
            conn.request(method, f"/api/meetings/{path}",
                         None if data is None else json.dumps({"session_id": session.session_id, **data}),
                         headers={"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest",
                                  **headers})
            response = conn.getresponse()
            return response.status, json.load(response)

    try:
        yield session, author, request
    finally:
        http_server.shutdown()
        http_server.server_close()
        serving.join(timeout=5)
        backend.shutdown()


def wait_for_job(request, record):
    for _ in range(150):
        status, payload = request(f"job?job_id={record['job_id']}")
        assert status == 200
        result = payload["job"]
        if result["stage"] not in ("queued", "running", "authoring", "transcribed"):
            return result
        time.sleep(0.02)
    pytest.fail(f"Job did not finish: {result}")


def save_info(request, session, unit, value, write):
    status, old = request(f"inputs?session_id={session.session_id}&part=info")
    assert status == 200
    status, saved = request("memo", {
        "info_cas": {unit: {"value": value, "base": old["info"][unit]["token"], "write": write}},
    }, **{"X-Meeting-Revision": session.note_revision})
    assert status == 200
    assert saved["info_results"][unit]["status"] == "ok"


def details(request, session):
    status, data = request(f"session?id={session.session_id}")
    assert status == 200
    return data["session"]["rebuild_recommendations"]


def submit(request, **kwargs):
    status, response = request("transcribe", kwargs)
    assert status == 202, response
    return response


def asr_output(argv, text, *, language="ko"):
    bundle = Path(argv[argv.index("--output-md") + 1])
    transcript = Path(argv[argv.index("--output-json") + 1])
    bundle.write_text(f"# Example transcript\n\n## [상세 전사 세그먼트]\n\n"
                      f"**[spk_1] 00:00:00 ~ 00:01:30**\n{text}\n", encoding="utf-8")
    transcript.write_text(json.dumps({
        "segments": [{"speaker": "spk_1", "start": "00:00:00", "end": "00:01:30",
                      "start_sec": 0, "end_sec": 90, "text": text}],
        "metadata": {"transcribed_language": language},
    }), encoding="utf-8")
    return CompletedProcess(argv, 0, stdout="", stderr="")


def test_rebuild_uses_only_selected_model_and_inputs(meeting, monkeypatch):
    session, author, request = meeting
    asr_languages = []
    transcribing = threading.Event()
    finish_asr = threading.Event()

    def transcribe(argv, **_):
        language = argv[argv.index("--languages") + 1] if "--languages" in argv else "ko"
        asr_languages.append(language)
        if len(asr_languages) == 2:
            transcribing.set()
            assert finish_asr.wait(5)
        return asr_output(argv, f"Example recorded discussion in {language}. " * 20, language=language)

    monkeypatch.setattr(recording_server, "_run_cancellable", transcribe)
    initial = wait_for_job(request, submit(request, dry_run=False))
    assert initial["stage"] == "review_pending", initial
    assert len(author.calls) == 1
    v1 = initial["result"]["minutes_version"]
    status, original = request(f"minutes?session_id={session.session_id}&version={v1}")
    assert status == 200
    assert details(request, session)["transcript_changed"] is False

    save_info(request, session, "speech_language", "en", "language")
    save_info(request, session, "agenda", "Example decisions", "agenda")
    assert details(request, session)["speech_language_changed"] is True
    assert details(request, session)["meeting_info_changed"] is True
    rewrite = wait_for_job(request, submit(request, operation="author_only"))
    assert rewrite["stage"] == "review_pending", rewrite
    v2 = rewrite["result"]["minutes_version"]
    assert v2 > v1
    assert rewrite["result"]["minutes_sha256"] == initial["result"]["minutes_sha256"]
    assert asr_languages == ["ko"]
    assert len(author.calls) == 2
    assert details(request, session)["meeting_info_changed"] is False
    assert details(request, session)["speech_language_changed"] is True

    action = submit(request, operation="transcript_only")
    try:
        assert transcribing.wait(5)
        duplicate = submit(request, operation="transcript_only")
        assert duplicate["is_new"] is False and duplicate["job_id"] == action["job_id"]
        status, conflict = request("transcribe", {"operation": "author_only"})
        assert status == 409 and conflict["block"] == "job-active"
        save_info(request, session, "speech_language", "fr", "language-in-flight")
        status, different = request("transcribe", {"operation": "transcript_only"})
        assert status == 409 and different["block"] == "job-active"
    finally:
        finish_asr.set()
    job_result = wait_for_job(request, action)
    assert job_result["stage"] == "transcript_completed", job_result
    assert job_result["result"]["transcript_receipt"]["speech_language"] == "en"
    assert asr_languages == ["ko", "en"]
    assert len(author.calls) == 2
    status, versions = request(f"minutes/versions?session_id={session.session_id}")
    assert status == 200 and versions["index"]["current_version"] == v2
    status, historical = request(f"minutes?session_id={session.session_id}&version={v1}")
    assert status == 200 and historical["minutes"] == original["minutes"]
    assert details(request, session)["speech_language_changed"] is True
    assert details(request, session)["transcript_changed"] is True

    original_run = author.run
    authoring = threading.Event()
    finish_author = threading.Event()

    def pause_authoring(*args, **kwargs):
        authoring.set()
        assert finish_author.wait(5)
        return original_run(*args, **kwargs)

    monkeypatch.setattr(author, "run", pause_authoring)
    action = submit(request, operation="author_only")
    try:
        assert authoring.wait(5)
        save_info(request, session, "agenda", "Example next steps", "agenda-in-flight")
    finally:
        finish_author.set()
    rewrite = wait_for_job(request, action)
    assert rewrite["stage"] == "review_pending", rewrite
    assert len(author.calls) == 3 and asr_languages == ["ko", "en"]
    assert details(request, session)["transcript_changed"] is False
    assert details(request, session)["speech_language_changed"] is True
    assert details(request, session)["meeting_info_changed"] is True


@pytest.mark.parametrize("failure", ["partial", "publish"])
def test_retranscription_failure_keeps_transcript_and_minutes(meeting, monkeypatch, failure):
    session, author, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example recorded discussion. " * 30))
    initial = wait_for_job(request, submit(request, dry_run=False))
    assert initial["stage"] == "review_pending", initial
    sid = session.session_id
    old_transcript = request(f"transcript?session_id={sid}")
    old_segments = request(f"transcript/segments?session_id={sid}")
    old_versions = request(f"minutes/versions?session_id={sid}")
    old_receipt = request(f"session?id={sid}")[1]["session"]["last_transcript_receipt"]

    def transcribe(argv, **_):
        if failure == "partial":
            Path(argv[argv.index("--output-md") + 1]).write_text("Half of the result")
            return CompletedProcess(argv, 1, stdout="", stderr="Example failure")
        return asr_output(argv, "Example replacement discussion. " * 30)

    atomic_write = recording_server.atomic_write_bytes

    def break_second_file(path, data, **kwargs):
        if path.name == "transcription_bundle.json":
            raise OSError("Example failure during publication")
        atomic_write(path, data, **kwargs)

    monkeypatch.setattr(recording_server, "_run_cancellable", transcribe)
    if failure == "publish":
        monkeypatch.setattr(recording_server, "atomic_write_bytes", break_second_file)
    failed = wait_for_job(request, submit(request, operation="transcript_only"))
    assert failed["stage"] == "failed", failed
    assert len(author.calls) == 1
    assert request(f"transcript?session_id={sid}") == old_transcript
    assert request(f"transcript/segments?session_id={sid}") == old_segments
    assert request(f"minutes/versions?session_id={sid}") == old_versions
    assert request(f"session?id={sid}")[1]["session"]["last_transcript_receipt"] == old_receipt


def test_author_only_rejects_changed_audio_without_calling_a_model(meeting, monkeypatch):
    session, author, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example recorded discussion. " * 30))
    initial = wait_for_job(request, submit(request, dry_run=False))
    assert initial["stage"] == "review_pending"
    session.audio_path.write_bytes(b"New example synthetic audio")

    def unexpected(*_, **__):
        pytest.fail("Author-only must never call ASR")

    monkeypatch.setattr(recording_server, "_run_cancellable", unexpected)
    result = wait_for_job(request, submit(request, operation="author_only"))
    assert result["stage"] == "failed"
    assert result["result"]["failure_kind"] == "transcript_unavailable"
    assert len(author.calls) == 1


def test_legacy_inputs_can_be_reused_and_saved_edit_reverts(meeting, monkeypatch):
    session, author, request = meeting
    transcribe = lambda argv, **_: asr_output(argv, "Example recorded discussion. " * 30)
    monkeypatch.setattr(recording_server, "_run_cancellable", transcribe)
    first = wait_for_job(request, submit(request, operation="transcript_only"))
    assert first["stage"] == "transcript_completed"
    session.last_transcript_receipt.pop("transcript_json_sha256")
    record = job.save_minutes_version(
        session.session_dir, author._minutes(), session.doc_profile, session.meeting_date, [], "review_pending",
    )
    session.minutes_current_version = record["version"]
    session._save_metadata()
    state = details(request, session)
    assert state["can_rewrite"] is True
    assert state["meeting_info_changed"] is None

    save_info(request, session, "venue", "Example room", "legacy-edit")
    assert details(request, session)["meeting_info_changed"] is True
    save_info(request, session, "venue", "", "legacy-revert")
    assert details(request, session)["meeting_info_changed"] is False

    def unexpected(*_, **__):
        pytest.fail("Legacy author-only must not call ASR")

    monkeypatch.setattr(recording_server, "_run_cancellable", unexpected)
    result = wait_for_job(request, submit(request, operation="author_only"))
    assert result["stage"] == "review_pending", result
    assert len(author.calls) == 1
    assert details(request, session)["transcript_changed"] is False


def test_startup_recovers_interrupted_transcript_publication(meeting, monkeypatch):
    session, author, request = meeting
    backend = web._MEET_BACKEND

    def initial_asr(argv, **_):
        return asr_output(argv, "Example old discussion. " * 30)

    monkeypatch.setattr(recording_server, "_run_cancellable", initial_asr)
    initial = wait_for_job(request, submit(request, dry_run=False))
    assert initial["stage"] == "review_pending", initial
    sid = session.session_id
    prior_bundle = request(f"transcript?session_id={sid}")
    prior_segments = request(f"transcript/segments?session_id={sid}")
    prior_minutes = request(f"minutes/versions?session_id={sid}")
    prior_receipt = request(f"session?id={sid}")[1]["session"]["last_transcript_receipt"]

    def new_asr(argv, **_):
        return asr_output(argv, "Example new discussion. " * 30)

    atomic_write = recording_server.atomic_write_bytes

    def interrupted(path, data, **kwargs):
        if path.name == "transcription_bundle.json":
            raise SystemExit("Example process interruption")
        atomic_write(path, data, **kwargs)

    monkeypatch.setattr(recording_server, "_run_cancellable", new_asr)
    monkeypatch.setattr(recording_server, "atomic_write_bytes", interrupted)
    request_info = {"operation": "transcript_only", "speech_language": "ko"}
    backend.job_store.create("minutes_interrupted_example", sid, "minutes", request_info)
    with pytest.raises(SystemExit, match="Example process interruption"):
        backend.run_minutes_job("minutes_interrupted_example", sid, False, None, None, **request_info)
    assert request(f"transcript?session_id={sid}") != prior_bundle
    save_info(request, session, "agenda", "Example agenda saved after interruption", "saved-after-interruption")

    recovered = RecordingServer("127.0.0.1", 0, backend.recordings_dir, authoring_runner=author, bind=False)
    monkeypatch.setattr(web, "_MEET_BACKEND", recovered)
    try:
        assert request(f"transcript?session_id={sid}") == prior_bundle
        assert request(f"transcript/segments?session_id={sid}") == prior_segments
        assert request(f"minutes/versions?session_id={sid}") == prior_minutes
        restored = request(f"session?id={sid}")[1]["session"]
        assert restored["last_transcript_receipt"] == prior_receipt
        assert restored["agenda"] == "Example agenda saved after interruption"
        assert len(author.calls) == 1
    finally:
        recovered.shutdown()



def test_participant_save_after_bundle_refresh_still_needs_rewrite(meeting, monkeypatch):
    session, author, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example recorded discussion. " * 30))
    first = wait_for_job(request, submit(request, dry_run=False))
    assert first["stage"] == "review_pending"
    save_info(request, session, "participants", {"text": "Example: Earlier guest", "status": ""}, "roster")
    refreshed = threading.Event()
    continue_authoring = threading.Event()
    pipeline = recording_server.trigger_meeting_pipeline_integration

    def after_refresh(**kwargs):
        refreshed.set()
        assert continue_authoring.wait(5)
        return pipeline(**kwargs)

    monkeypatch.setattr(recording_server, "trigger_meeting_pipeline_integration", after_refresh)
    action = submit(request, operation="author_only")
    try:
        assert refreshed.wait(5)
        save_info(request, session, "participants",
                  {"text": "Example: Later guest", "status": ""}, "roster-in-flight")
    finally:
        continue_authoring.set()
    outcome = wait_for_job(request, action)
    assert outcome["stage"] == "review_pending", outcome
    bundle = request(f"transcript?session_id={session.session_id}")[1]["transcript"]
    assert "Earlier guest" in bundle and "Later guest" not in bundle
    assert details(request, session)["meeting_info_changed"] is True
    assert len(author.calls) == 2


def test_rendered_ai_info_updates_only_the_affected_version_and_fields(meeting, monkeypatch):
    session, author, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example recorded discussion. " * 30))
    authoring = threading.Event()
    finish_author = threading.Event()
    original_run = author.run
    reviewer = FakeReviewRunner()

    def add_update(result, **fields):
        output = Path(result["output_files"][0]["path"])
        output.with_name("info_update.json").write_text(json.dumps(fields), encoding="utf-8")
        return result

    def author_run(*args, **kwargs):
        authoring.set()
        assert finish_author.wait(5)
        return add_update(original_run(*args, **kwargs), venue="Example author room",
                          project="Example AI project")

    def review_run(*args, **kwargs):
        return add_update(reviewer.review(*args, **kwargs), venue="Example reviewed room")

    monkeypatch.setattr(author, "run", author_run)
    monkeypatch.setattr(author, "review", review_run, raising=False)
    action = submit(request, dry_run=False)
    try:
        assert authoring.wait(5)
        save_info(request, session, "agenda", "Example late agenda", "late-agenda")
        save_info(request, session, "project",
                  {"project": "Example saved project", "project_source": "etc", "project_id": ""},
                  "late-project")
    finally:
        finish_author.set()
    result = wait_for_job(request, action)
    assert result["stage"] == "review_pending", result
    sid = session.session_id
    author_version, review_version = result["result"]["minutes_versions"]
    assert "Example author room" in request(f"minutes?session_id={sid}&version={author_version}")[1]["minutes"]
    assert "Example reviewed room" in request(f"minutes?session_id={sid}&version={review_version}")[1]["minutes"]
    state = request(f"session?id={sid}")[1]["session"]
    assert state["project"] == "Example saved project"
    assert state["rebuild_recommendations"]["meeting_info_changed"] is True
    save_info(request, session, "agenda", "", "revert-agenda")
    save_info(request, session, "project",
              {"project": "", "project_source": "", "project_id": ""}, "revert-project")
    assert details(request, session)["meeting_info_changed"] is False


def test_transcript_reader_waits_for_terminal_record_or_rollback(meeting, monkeypatch):
    session, _, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example earlier discussion. " * 30))
    first = wait_for_job(request, submit(request, operation="transcript_only"))
    assert first["stage"] == "transcript_completed"
    path = f"transcript/segments?session_id={session.session_id}"
    previous = request(path)
    store = web._MEET_BACKEND.job_store
    update = store.update
    publishing = threading.Event()
    ready_to_rollback = threading.Event()
    entering_read = threading.Event()
    read_done = threading.Event()
    observed = []
    read_segments = _Host._meet_read_transcript_segments

    def terminal_failure(job_id, **fields):
        if fields.get("stage") == "transcript_completed":
            publishing.set()
            assert ready_to_rollback.wait(5)
            raise OSError("Example terminal storage error")
        return update(job_id, **fields)

    def observe_read(self, backend, session):
        entering_read.set()
        return read_segments(self, backend, session)

    def get_segments():
        observed.append(request(path))
        read_done.set()

    monkeypatch.setattr(store, "update", terminal_failure)
    monkeypatch.setattr(_Host, "_meet_read_transcript_segments", observe_read)
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example uncommitted discussion. " * 30))
    action = submit(request, operation="transcript_only")
    reader = threading.Thread(target=get_segments)
    try:
        assert publishing.wait(5)
        reader.start()
        assert entering_read.wait(5)
        assert not read_done.wait(0.1)
    finally:
        ready_to_rollback.set()
        if reader.ident is not None:
            reader.join(timeout=5)
    assert wait_for_job(request, action)["stage"] == "failed"
    assert observed == [previous]


def test_author_only_cannot_fall_back_to_asr_after_bundle_is_lost(meeting, monkeypatch):
    from realminute.recording import pipeline

    session, author, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example recorded discussion. " * 30))
    assert wait_for_job(request, submit(request, dry_run=False))["stage"] == "review_pending"
    transmit = recording_server.trigger_meeting_pipeline_integration
    asr_calls = []

    def lose_bundle(**kwargs):
        session.bundle_path.unlink()
        return transmit(**kwargs)

    def unexpected_asr():
        asr_calls.append(True)
        raise OSError("Unexpected ASR")

    monkeypatch.setattr(recording_server, "trigger_meeting_pipeline_integration", lose_bundle)
    monkeypatch.setattr(pipeline, "_transcriber", unexpected_asr)
    result = wait_for_job(request, submit(request, operation="author_only"))
    assert result["stage"] == "failed", result
    assert asr_calls == []
    assert len(author.calls) == 1


@pytest.mark.parametrize("asks_first", [False, True])
def test_partial_revise_preserves_pending_transcript_and_meeting_info(meeting, monkeypatch, asks_first):
    session, author, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example recorded discussion. " * 30))
    before = wait_for_job(request, submit(request, dry_run=False))
    assert before["stage"] == "review_pending"
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Example new recorded discussion. " * 30))
    assert wait_for_job(request, submit(request, operation="transcript_only"))["stage"] == "transcript_completed"
    save_info(request, session, "agenda", "Example pending agenda", "pending-agenda")

    author._ask_first = asks_first
    status, submitted = request("revise", {"request_text": "Shorten the summary.",
                                          "base_version": before["result"]["minutes_version"]})
    assert status == 202, submitted
    revised = wait_for_job(request, submitted)
    if asks_first:
        assert revised["stage"] == "awaiting_answer", revised
        status, answered = request("answer", {
            "job_id": revised["job_id"], "answers": [{"id": "q1", "answer": "Example answer"}],
        })
        assert status == 202 and answered["accepted"], answered
        revised = wait_for_job(request, submitted)
    assert revised["stage"] == "review_pending", revised
    assert details(request, session)["transcript_changed"] is True
    assert details(request, session)["meeting_info_changed"] is True
