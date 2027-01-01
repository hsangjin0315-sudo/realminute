"""Synthetic intent contracts: HTTP persistence, model wire and immutable revisions."""
import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import ANY, patch

import pytest
from realminute import web
from realminute.job import (
    build_prompt_text, build_review_prompt_text, collect_minutes_outputs,
    register_skill_outputs, save_user_edit_version,
)
from realminute.meeting_purpose import clean_agenda, clean_purpose, read_purpose
from realminute.recording import RecordingServer, SessionManager, review_meeting_meta, session_meeting_meta
from reference_consent_fixture import reference_consent_given
from test_web import _Host
from test_recording import FakeAuthoringRunner, VALID_MINUTES_A


@pytest.fixture
def api(tmp_path, monkeypatch):
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    monkeypatch.setattr(web, "_MEET_BACKEND", backend)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path, body):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.request("POST", path, json.dumps(body).encode(),
                     {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
        response = conn.getresponse()
        data = json.loads(response.read())
        conn.close()
        return response.status, data

    yield backend, request
    server.shutdown()
    server.server_close()
    thread.join()
    backend.job_runner.close()


def test_intent_http_roundtrip_prepared_adoption_and_clear(api):
    backend, post = api
    status, data = post("/api/meetings/start", {
        "prepare": True, "agenda": "  Review the demo proposal\nAgree next steps  ",
        "meeting_purpose": "cooperation",
    })
    assert status == 200, data
    sid = data["session_id"]
    session = backend.session_manager.get_session(sid)
    assert session.agenda == "Review the demo proposal\nAgree next steps"
    assert session_meeting_meta(session)["meeting_purpose"] == "cooperation"
    # Device defaults must not overwrite information edited on the prepared meeting.
    status, data = post("/api/meetings/start", {
        "prepared_session_id": sid, "agenda": "stale device copy", "meeting_purpose": "auto",
    })
    assert status == 200 and data["adopted"]
    restored = SessionManager(backend.recordings_dir).get_session(sid)
    assert restored.agenda == session.agenda
    assert restored.to_dict()["meeting_purpose"] == "cooperation"
    assert post("/api/meetings/memo", {"session_id": sid, "agenda": "", "meeting_purpose": "auto"})[0] == 200
    restored = SessionManager(backend.recordings_dir).get_session(sid)
    assert restored.agenda == "" and restored.meeting_purpose == "auto"


def test_invalid_intent_creates_no_session_or_mutation(api):
    backend, post = api
    for bad in ({"agenda": ["bad"]}, {"agenda": "x" * 4001},
                {"meeting_purpose": {}}, {"meeting_purpose": "invented"}):
        before = set(backend.session_manager.sessions)
        assert post("/api/meetings/start", bad)[0] == 400
        assert set(backend.session_manager.sessions) == before
    _, data = post("/api/meetings/start", {"agenda": "Keep me"})
    sid = data["session_id"]
    assert post("/api/meetings/memo", {"session_id": sid, "agenda": {}, "title": "Invalid update"})[0] == 400
    assert backend.session_manager.get_session(sid).agenda == "Keep me"


def test_upload_params_and_existing_session_defaults(api):
    backend, _ = api
    host = object.__new__(_Host)
    params, error = host._meet_upload_new_params({
        "agenda": ["Review synthetic output"], "meeting_purpose": ["advisory"],
    })
    assert error is None
    session, notice = host._meet_create_upload_session(backend, {}, params)
    assert notice == ""
    assert session.to_dict()["agenda"] == "Review synthetic output"
    assert SessionManager(backend.recordings_dir).get_session(session.session_id).meeting_purpose == "advisory"
    assert host._meet_upload_new_params({"meeting_purpose": ["bad"]})[0] is None
    old = backend.session_manager.create_session(title="Demo legacy")
    assert old.agenda == "" and old.meeting_purpose == "auto"


def test_author_and_review_share_intent_without_schema_change(tmp_path):
    meta = {"agenda": "Budget review\nNext steps", "meeting_purpose": "auto"}
    author = build_prompt_text({}, meta, 3, tmp_path)
    reviewer = build_review_prompt_text({}, meta, 3, 4, session_dir=tmp_path)
    for prompt, version in ((author, 3), (reviewer, 4)):
        assert "Budget review\nNext steps" in prompt
        assert "실제 전사·메모를 읽고" in prompt
        assert "기존 회의록 틀과 필수 섹션을 유지" in prompt
        assert "미논의" in prompt
        assert f"minutes/v{version}/meeting_purpose.txt" in prompt
    assert clean_agenda("x" * 4001) is None
    assert clean_purpose(["auto"]) is None
    assert "사용자가 선택한 성격은 progress" in build_prompt_text({}, {"meeting_purpose": "progress"}, 1, tmp_path)


def test_classification_follows_versions_and_human_edits(tmp_path):
    folder = tmp_path / "minutes" / "v1"
    folder.mkdir(parents=True)
    (folder / "minutes.md").write_text(VALID_MINUTES_A)
    (folder / "meeting_purpose.txt").write_text("auto cooperation\n")
    records = register_skill_outputs(tmp_path, collect_minutes_outputs(tmp_path), {}, None)
    assert records[0]["meeting_purpose"] == "cooperation"
    edited = save_user_edit_version(tmp_path, VALID_MINUTES_A + "\nHuman correction.\n", records[0])
    assert edited["meeting_purpose"] == "cooperation"
    assert edited["meeting_purpose_mode"] == "auto"
    assert (folder / "minutes.md").read_text() == VALID_MINUTES_A
    # "unknown" means the classification ran without enough evidence; keep it apart from "never ran".
    (folder / "meeting_purpose.txt").write_text("auto unknown\n")
    assert read_purpose(folder) == {"meeting_purpose": "unknown", "meeting_purpose_mode": "auto"}
    for bad in ("manual invented", "auto", "progress", "x" * 101):
        (folder / "meeting_purpose.txt").write_text(bad)
        assert read_purpose(folder) == {}
    (folder / "meeting_purpose.txt").unlink()
    (folder / "meeting_purpose.txt").symlink_to(folder / "minutes.md")
    assert read_purpose(folder) == {}


def test_purpose_revision_uses_corrected_base_without_transcription(tmp_path):
    class RevisionRunner(FakeAuthoringRunner):
        def revise(self, bundle_path, profile, meeting_meta, message, previous, **kwargs):
            self.meta, self.message = meeting_meta, message
            # The actual saved correction is attached unchanged to the model.
            base = next(p for p in kwargs["extra_inputs"] if str(p).endswith("v2/minutes.md"))
            assert "Human correction: 42 demo units." in base.read_text()
            files = self._write_minutes_file(bundle_path)
            folder = Path(files[0]["path"]).parent
            (folder / "meeting_purpose.txt").write_text("manual progress")
            return {"ok": True, "output_files": files, "report_text": "Synthetic revision", "questions": []}

    runner = RevisionRunner(minutes_text=VALID_MINUTES_A)
    backend = RecordingServer("127.0.0.1", 0, tmp_path, authoring_runner=runner, bind=False)
    try:
        session = backend.session_manager.create_session(title="Demo revision", agenda="Review progress", status="completed")
        folder = session.session_dir / "minutes" / "v1"
        folder.mkdir(parents=True)
        (folder / "minutes.md").write_text(VALID_MINUTES_A)
        records = register_skill_outputs(session.session_dir, collect_minutes_outputs(session.session_dir), {}, None)
        corrected = save_user_edit_version(session.session_dir, VALID_MINUTES_A + "\nHuman correction: 42 demo units.\n", records[0])
        session.minutes_current_version = corrected["version"]
        session.bundle_path.write_text("Synthetic transcript: review demo progress.")
        session._save_metadata()
        original = (folder / "minutes.md").read_bytes()
        corrected_bytes = (folder.parent / "v2/minutes.md").read_bytes()
        backend.job_store.create("purpose_revision", session.session_id, "minutes", {})
        with patch("realminute.recording.subprocess.Popen", side_effect=AssertionError("No transcription")):
            backend.run_revise_job("purpose_revision", session.session_id, "Reorganize", 2, "progress")
        assert runner.meta["meeting_purpose"] == "progress"
        assert runner.meta["agenda"] == "Review progress"
        assert "직접 수정한 사실" in runner.message
        assert "minutes/v2/" in runner.message
        assert (folder / "minutes.md").read_bytes() == original
        assert (folder.parent / "v2/minutes.md").read_bytes() == corrected_bytes
        assert session.minutes_current_version > 2
        assert session.meeting_purpose == "auto"  # request scope, no preference race
        # A newer human-edited version must not be replaced using an older base.
        runner.meta = None
        backend.job_store.create("stale_purpose", session.session_id, "minutes", {})
        backend.run_revise_job("stale_purpose", session.session_id, "Reorganize", 2, "research")
        assert backend.job_store.load("stale_purpose")["stage"] == "failed"
        assert runner.meta is None

    finally:
        backend.job_runner.close()


def test_agenda_only_prepared_meeting_is_not_swept(api):
    backend, post = api
    status, data = post("/api/meetings/start", {"prepare": True, "agenda": "Demo agenda only"})
    assert status == 200
    session = backend.session_manager.get_session(data["session_id"])
    import time
    from realminute.recording import _preparing_is_empty
    assert not _preparing_is_empty(session, time.time() + 7200, 3600)


def test_revision_http_captures_purpose_without_mutating_preferences(api, monkeypatch):
    backend, post = api
    _, data = post("/api/meetings/start", {"meeting_purpose": "research"})
    sid = data["session_id"]
    calls = []
    def capture(session_id, text, base, **kwargs):
        calls.append((session_id, base, kwargs))
        return {"ok": True, "status": 202, "job_id": "demo-queued", "stage": "queued"}
    monkeypatch.setattr(backend, "submit_revise_job", capture)
    assert post("/api/meetings/revise", {"session_id": sid, "request_text": "Reorganize", "base_version": 2, "meeting_purpose": "progress"})[0] == 202
    assert calls == [(sid, 2, {"meeting_purpose": "progress", "allow_excerpts": True, "reference_proof": ANY})]
    assert backend.session_manager.get_session(sid).meeting_purpose == "research"
    assert post("/api/meetings/revise", {"session_id": sid, "request_text": "Reorganize", "meeting_purpose": []})[0] == 400
    assert len(calls) == 1


def test_unknown_classification_is_registered_and_not_inherited_by_review(tmp_path):
    folder = tmp_path / "minutes" / "v1"
    folder.mkdir(parents=True)
    (folder / "minutes.md").write_text(VALID_MINUTES_A)
    (folder / "meeting_purpose.txt").write_text("auto unknown\n")
    records = register_skill_outputs(tmp_path, collect_minutes_outputs(tmp_path), {}, None)
    assert records[0]["meeting_purpose"] == "unknown"
    assert records[0]["meeting_purpose_mode"] == "auto"
    meta = {"meeting_purpose": "auto", "title": "Demo"}
    assert review_meeting_meta({"meeting_purpose": "unknown", "meeting_purpose_mode": "manual"}, meta) is meta
    assert review_meeting_meta({"meeting_purpose": "progress", "meeting_purpose_mode": "auto"}, meta) is meta
    assert review_meeting_meta(
        {"meeting_purpose": "progress", "meeting_purpose_mode": "manual"}, meta)["meeting_purpose"] == "progress"
