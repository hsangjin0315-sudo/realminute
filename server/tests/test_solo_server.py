import json
import time
import wave
from pathlib import Path
from unittest.mock import patch

import pytest

import test_first_run_desktop as first_run
from realminute import authoring_choices, desktop_ai, desktop_authoring, local_llm, web
from realminute.press import NEEDS_PRESS
from realminute.solo_server import SoloServer
from test_transcript_only_choice import transcriber

GEMINI = {"choice": "gemini", "sends_to": ["gemini"]}
NOTHING = {"choice": "local", "sends_to": []}
MINUTES = ("# 분기 점검 회의\n\n## 회의 개요\n\n- 목적: 도입 일정 점검\n\n## 핵심 결론\n\n- 도입 일정을 3월로 정했습니다.\n\n"
           "## 결정 사항\n\n- 도입 일정은 3월입니다.\n\n## 할 일\n\n- 김하늘: 견적을 금요일까지 보냅니다.\n")
QUIET = ("queued", "transcribing", "extracting", "authoring", "reviewing")


class Page(first_run.Client):

    def raw(self, method, path, body=None, headers=None):
        return super().raw(method, path, body, {"X-Requested-With": "XMLHttpRequest", **(headers or {})})


class Harness:
    def __init__(self, check):
        self.check = check
        self.sent = []
        self.latest = MINUTES

    def fake_ai(self, system, material):
        self.sent.append((system, material))
        if "<수정 요청>" in material:
            self.latest = MINUTES + "\n## 담당\n\n- 김하늘\n"
        elif "<기존 회의록>" not in material:
            self.latest = MINUTES
        return self.latest

    def run(self):
        made = []

        class Recorded(SoloServer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                made.append(self)

        with patch("realminute.secret_store.default_store", first_run.MemoryStore), \
                patch.object(desktop_ai, "verify_gemini_key", lambda key: None), \
                patch.object(desktop_authoring, "write_gemini",
                             lambda key, system, material, stop: self.fake_ai(system, material)), \
                patch.object(local_llm.LocalModel, "check", lambda self, *a: None), \
                patch.object(local_llm.LocalModel, "complete",
                             lambda model, system, material, stop: self.fake_ai(system, material)), \
                patch("realminute.solo_server.SoloServer", Recorded), \
                patch.object(SoloServer, "_run_transcribe_process",
                             lambda server, cmd, *a: transcriber(cmd)), \
                patch.object(web, "_PUBLISHER", web._PUBLISHER):
            first_run.serve_desktop(lambda data, origin, port, secret: self.check(
                self, data, Page(port, origin, secret), made[0]))


def use_gemini(client):
    assert client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": first_run.KEY})[0] == 200
    assert client.call("POST", "/api/authoring", {"provider": "gemini", "consent": True, "auto": False})[0] == 200


def meeting(backend, choice="spark"):
    session = backend.session_manager.create_session(title="분기 점검 회의", status="completed")
    session.author_model = choice
    with wave.open(str(session.audio_path), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 16000)
    session.duration_seconds = 1
    session._save_metadata()
    return session


def settled(backend, job_id, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = backend.job_store.load(job_id)
        if job["stage"] not in QUIET and not backend.job_store.find_active(job["session_id"], "minutes"):
            time.sleep(0.2)
            return backend.job_store.load(job_id)
        time.sleep(0.1)
    raise AssertionError(f"job did not finish: {job}")


def write(client, backend, session, shown):
    body = {"session_id": session.session_id, "dry_run": False, "audience": "internal",
            **({"author_choice": shown} if shown else {})}
    status, answer = client.call("POST", "/api/meetings/transcribe", body)
    assert status == 202, answer
    return settled(backend, answer["job_id"])


def versions(session):
    return sorted(path.parent.name for path in (session.session_dir / "minutes").glob("v*/minutes.md"))


def test_authoring_under_a_symlinked_data_parent(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(storage, target_is_directory=True)

    def check(harness, data, client, backend):
        use_gemini(client)
        session = meeting(backend, "gemini")
        result = write(client, backend, session, GEMINI)
        assert result["stage"] in ("review_pending", "completed"), result
        assert versions(session) == ["v1", "v2"]

    with patch("tempfile.tempdir", str(alias)):
        Harness(check).run()


def test_the_written_meeting_goes_all_the_way_to_the_chosen_wiki_folder(tmp_path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()

    def check(harness, data, client, backend):
        use_gemini(client)
        assert 'data-features="review materials wiki' in client.page
        _, listing = client.call("GET", "/api/meetings/authoring-choices")
        assert (listing["default"], listing["require_press"]) == ("gemini", True)
        assert [c["name"] for c in listing["choices"]][0] == "Gemini"

        session = meeting(backend)
        attached = session.attachments_dir
        attached.mkdir(parents=True, exist_ok=True)
        (attached / "agenda.txt").write_text("첨부로 붙인 안건 목록", encoding="utf-8")
        job = write(client, backend, session, GEMINI)
        assert job["stage"] in ("review_pending", "completed"), job
        assert len(versions(session)) == 2, "the draft and its review"
        assert "첨부로 붙인 안건 목록" in harness.sent[0][1]

        before = len(harness.sent)
        status, answer = client.call("POST", "/api/meetings/revise", {
            "session_id": session.session_id, "request_text": "담당자를 적어 주세요", "author_choice": GEMINI})
        assert status in (200, 202), answer
        assert settled(backend, answer["job_id"])["stage"] in ("review_pending", "completed", "authored_unverified")
        assert "담당자를 적어 주세요" in harness.sent[before][1]

        assert client.call("GET", "/api/wiki-folder") == (200, {"ok": True, "dir": ""})
        body = {"session_id": session.session_id, "confirmed": True, "meeting_date": "2026-12-01"}
        status, answer = client.call("POST", "/api/meetings/minutes/confirm", body)
        assert status == 200, answer
        status, answer = client.call("POST", "/api/meetings/wiki/request", body)
        assert status >= 400 and "위키 폴더" in answer["error"], answer

        assert client.call("POST", "/api/wiki-folder", {"dir": str(data)})[0] == 400
        assert client.call("POST", "/api/wiki-folder", {"dir": "wiki"})[0] == 400
        assert client.call("POST", "/api/wiki-folder", {"dir": str(wiki)}, csrf=False)[0] == 403
        assert client.call("POST", "/api/wiki-folder", {"dir": str(wiki)})[0] == 200
        status, answer = client.call("POST", "/api/meetings/wiki/request", body)
        assert status in (200, 202), answer
        deadline = time.monotonic() + 20
        while not list(wiki.glob("meetings/**/*.md")) and time.monotonic() < deadline:
            time.sleep(0.1)
        published = list(wiki.glob("meetings/**/*.md"))
        assert published and "도입 일정은 3월입니다" in published[0].read_text(encoding="utf-8")

    Harness(check).run()


@pytest.mark.parametrize("shown", [None, {"choice": "gemini", "sends_to": []}, NOTHING])
def test_nothing_is_sent_without_a_press_that_showed_the_place(shown):
    def check(harness, data, client, backend):
        use_gemini(client)
        session = meeting(backend)
        job = write(client, backend, session, shown)
        assert job["stage"] == "failed", job
        assert harness.sent == [] and versions(session) == []
        if shown is None:
            assert job["error"] == NEEDS_PRESS

    Harness(check).run()


def test_every_later_writing_action_asks_for_its_own_press():
    def check(harness, data, client, backend):
        use_gemini(client)
        session = meeting(backend)
        write(client, backend, session, GEMINI)
        before, made = len(harness.sent), versions(session)
        status, answer = client.call("POST", "/api/meetings/revise", {
            "session_id": session.session_id, "request_text": "줄여 주세요"})
        assert (status, answer["error"]) == (409, NEEDS_PRESS)
        assert client.call("POST", "/api/meetings/review/resume", {"session_id": session.session_id})[0] >= 400
        assert (len(harness.sent), versions(session)) == (before, made)

    Harness(check).run()


def test_without_ai_a_meeting_gets_a_transcript_only():
    def check(harness, data, client, backend):
        session = meeting(backend)
        _, listing = client.call("GET", "/api/meetings/authoring-choices")
        assert listing["default"] == "none"
        job = write(client, backend, session, {"choice": "none", "sends_to": []})
        assert job["stage"] == "transcript_completed", job
        assert harness.sent == [] and versions(session) == []

    Harness(check).run()


def test_a_local_ai_writes_without_anything_leaving():
    def check(harness, data, client, backend):
        payload = {"provider": "local-llm", "url": "http://127.0.0.1:11434", "model": "demo-model", "auto": False}
        status, state = client.call("POST", "/api/authoring", payload)
        assert status == 200, state
        _, state = client.call("GET", "/api/onboarding")
        assert state["sends_text"] == ""
        assert client.call("POST", "/api/authoring", {**payload, "url": "http://example.com:80"})[0] == 400
        _, listing = client.call("GET", "/api/meetings/authoring-choices")
        assert (listing["default"], listing["choices"][0]["sends_to"], listing["voice"]) == ("local", [], [])
        session = meeting(backend)
        job = write(client, backend, session, NOTHING)
        assert job["stage"] in ("review_pending", "completed"), job
        assert harness.sent and versions(session)

    Harness(check).run()


def test_an_answered_question_is_written_into_a_new_version():
    def check(harness, data, client, backend):
        use_gemini(client)
        session = meeting(backend)
        job_id = write(client, backend, session, GEMINI)["job_id"]
        job = backend.job_store.load(job_id)
        questions = [{"id": "q1", "question": "견적 담당자는 누구입니까?"}]
        backend.job_store.update(job["job_id"], stage="awaiting_answer", result={
            **job["result"], "questions": questions, "pending_resume": {}})
        session = backend.session_manager.get_session_for_write(session.session_id)
        session.review_stage, session.pending_questions = "awaiting_answer", questions
        session._save_metadata()
        (session.attachments_dir).mkdir(parents=True, exist_ok=True)
        (session.attachments_dir / "plan.bin").write_bytes(b"synthetic")
        body = {"job_id": job["job_id"], "answers": [{"id": "q1", "answer": "김하늘"},
                                                     {"id": "note", "answer": "덧붙이는 말"}]}
        before = len(harness.sent)
        status, answer = client.call("POST", "/api/meetings/answer", body)
        assert (status, answer["error"]) == (409, NEEDS_PRESS)
        status, answer = client.call("POST", "/api/meetings/answer", {**body, "author_choice": GEMINI})
        assert status in (200, 202), answer
        assert settled(backend, job_id)["stage"] != "failed"
        assert "견적 담당자는 누구입니까?" in harness.sent[before][1] and "덧붙이는 말" in harness.sent[before][1]
        report = backend.job_store.load(job_id)["result"]["report_text"]
        assert "plan.bin" in report and "덧붙이는 말" not in report, report

    Harness(check).run()


def test_a_wiki_folder_may_not_hold_the_meetings(tmp_path):
    from realminute.solo_wiki import folder_problem

    data = tmp_path / "data"
    (data / "recordings").mkdir(parents=True)
    assert folder_problem(data, str(data / "recordings"))
    assert folder_problem(data, str(tmp_path))
    assert folder_problem(data, str(tmp_path / "missing"))
    (tmp_path / "wiki").mkdir()
    assert folder_problem(data, str(tmp_path / "wiki")) == ""


def use_google_transcription(client):
    assert client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": first_run.KEY})[0] == 200
    status, answer = client.call("POST", "/api/onboarding",
                                 {"ai": {"transcription": {"mode": "api", "provider": "gemini"}}})
    assert status == 200, answer


def use_local_ai(client):
    status, answer = client.call("POST", "/api/authoring", {
        "provider": "local-llm", "url": "http://127.0.0.1:11434", "model": "demo-model", "auto": False})
    assert status == 200, answer


def test_writing_from_the_kept_transcript_never_sends_the_audio_again():
    def check(harness, data, client, backend):
        use_google_transcription(client)
        use_local_ai(client)
        session = meeting(backend)
        with_voice = {"choice": "local", "sends_to": ["gemini"]}
        write(client, backend, session, with_voice)
        runs = []

        def counted(server, cmd, *a):
            runs.append(cmd)
            return transcriber(cmd)

        def use_this_transcript(shown, language):
            status, answer = client.call("POST", "/api/meetings/transcribe", {
                "session_id": session.session_id, "dry_run": False, "audience": "internal",
                "reuse_transcript": True, "accept_low_transcript": True, "speech_language": language,
                "author_choice": shown})
            assert status == 202, answer
            return settled(backend, answer["job_id"])

        with patch.object(SoloServer, "_run_transcribe_process", counted):
            kept = use_this_transcript(NOTHING, "ko")
            assert kept["stage"] in ("review_pending", "completed") and runs == [], kept
            changed = use_this_transcript(NOTHING, "ko-mn")
            assert changed["stage"] == "failed" and runs == [], changed
            use_this_transcript(with_voice, "ko-mn")
            assert len(runs) == 1

    Harness(check).run()


def test_a_key_added_while_the_audio_is_checked_does_not_send_it():
    def check(harness, data, client, backend):
        session = meeting(backend)
        runs = []
        measured = SoloServer.check_session_audio

        def add_a_key_meanwhile(server, checked):
            use_google_transcription(client)
            return measured(server, checked)

        def counted(server, cmd, *a):
            runs.append(cmd)
            return transcriber(cmd)

        with patch.object(SoloServer, "check_session_audio", add_a_key_meanwhile), \
                patch.object(SoloServer, "_run_transcribe_process", counted):
            job = write(client, backend, session, {"choice": "none", "sends_to": []})
        assert job["stage"] == "failed" and runs == [], job

    Harness(check).run()


def test_excerpts_are_looked_up_for_the_ai_the_job_chose(tmp_path):
    asked = []

    def reference(query, provider, cancel):
        asked.append(provider)
        return "", ""

    (tmp_path / "recordings").mkdir()
    now = authoring_choices.HostAI("claude", "Claude", frozenset({"claude"}), None)
    server = SoloServer(tmp_path / "recordings", tmp_path / "model.bin", data=tmp_path,
                        ai=lambda: now, reference=reference)
    session = server.session_manager.create_session(title="분기 점검 회의", status="completed")
    chosen = authoring_choices.Choice("gemini", places=frozenset({"gemini"}))
    try:
        authoring_choices.host_for(tmp_path / "recordings").inputs(session, lambda: False, chosen)
    finally:
        authoring_choices.set_host(tmp_path / "recordings", None)
    assert asked == ["gemini"]
