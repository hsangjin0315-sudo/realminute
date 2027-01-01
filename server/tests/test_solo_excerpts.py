from contextlib import contextmanager
from unittest.mock import patch

import pytest

from realminute import desktop_database
from realminute.desktop_database import UNCONFIRMED_NOTE
from realminute.solo_server import SoloServer
import test_first_run_desktop as first_run
from test_solo_server import GEMINI, MINUTES, Harness, meeting, settled, use_gemini, versions, write
from test_transcript_only_choice import transcriber

SNIPPET = "합성 발췌 7731"
OTHER_SNIPPET = "합성 발췌 9958"
CONNECTION = {"host": "db.example", "dbname": "demo", "user": "reader", "password": "synthetic", "consent": True}


class Documents:
    def __init__(self, connection):
        self.snippet = {"demo": SNIPPET, "other": OTHER_SNIPPET}[connection.dbname]

    def check_read_only(self):
        return ""

    def search(self, query, limit):
        return {"hits": [{"snippet": self.snippet}]}


@contextmanager
def database():
    with patch("realminute.secret_store.database_store", first_run.MemoryStore), \
            patch.object(desktop_database, "_probe_socket", lambda *a: None), \
            patch.object(desktop_database.Databases, "_open_adapter", lambda db, connection: Documents(connection)):
        yield


class Scripted(Harness):
    def __init__(self, check):
        super().__init__(check)
        self.fail_review = False

    def fake_ai(self, system, material):
        self.sent.append((system, material))
        if "<수정 요청>" in material:
            return MINUTES + "\n## 담당\n\n- 김하늘\n"
        if "<확인 답변>" in material and "원문과 대조" not in system:
            return MINUTES.replace("3월", "4월")
        if "원문과 대조" in system:
            if self.fail_review:
                raise RuntimeError("synthetic review failure")
        return MINUTES


def connect(client, dbname=CONNECTION["dbname"]):
    status, answer = client.call("POST", "/api/database", {**CONNECTION, "dbname": dbname})
    assert status == 200, answer


def writer_listing(client):
    _, listing = client.call("GET", "/api/meetings/authoring-choices")
    return listing["choices"][0]


def asks_excerpts(client):
    return writer_listing(client)["asks_excerpts"]


def shown_connection(client):
    return writer_listing(client).get("excerpts_for")


def agreed(client):
    return {**GEMINI, "excerpts": True, "excerpts_for": shown_connection(client)}


def remember(client, shown):
    return client.call("POST", "/api/database", {"remember_send": "gemini", "excerpts_for": shown, "consent": True})


def sent_with(harness, snippet):
    return [i for i, (_, material) in enumerate(harness.sent) if snippet in material]


def revise(client, backend, session, shown):
    status, answer = client.call("POST", "/api/meetings/revise", {
        "session_id": session.session_id, "request_text": "담당자를 적어 주세요", "author_choice": shown})
    assert status in (200, 202), answer
    return settled(backend, answer["job_id"])


def answer_all(client, backend, job, shown):
    status, answer = client.call("POST", "/api/meetings/answer", {
        "job_id": job["job_id"], "author_choice": shown,
        "answers": [{"id": q["id"], "answer": "김하늘"} for q in job["result"]["questions"]]})
    assert status in (200, 202), answer
    return settled(backend, job["job_id"])


def plant_question(backend, session, job):
    questions = [{"id": "q1", "question": "견적 담당자는 누구입니까?"}]
    backend.job_store.update(job["job_id"], stage="awaiting_answer", result={
        **job["result"], "questions": questions, "pending_resume": {}})
    session = backend.session_manager.get_session_for_write(session.session_id)
    session.review_stage, session.pending_questions = "awaiting_answer", questions
    session._save_metadata()
    return backend.job_store.load(job["job_id"])


def test_no_excerpt_leaves_before_a_yes_in_any_writing_action():
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        assert asks_excerpts(client)
        session = meeting(backend)
        harness.fail_review = True
        job = write(client, backend, session, GEMINI)
        assert job["stage"] == "review_pending", job
        assert UNCONFIRMED_NOTE in job["result"]["report_text"]
        harness.fail_review = False
        answer_all(client, backend, plant_question(backend, session, job), GEMINI)
        revise(client, backend, session, GEMINI)
        other = meeting(backend)
        harness.fail_review = True
        write(client, backend, other, GEMINI)
        harness.fail_review = False
        status, answer = client.call("POST", "/api/meetings/review/resume", {
            "session_id": other.session_id, "version": 1, "author_choice": GEMINI})
        assert status in (200, 202), answer
        settled(backend, answer["job_id"])
        kinds = {"draft" if "<기존 회의록>" not in m else "review" if "원문과 대조" in s
                 else "revise" if "<수정 요청>" in m else "answer" for s, m in harness.sent}
        assert kinds == {"draft", "review", "revise", "answer"}
        assert not [m for _, m in harness.sent if SNIPPET in m]

    with database():
        Scripted(check).run()


def test_one_yes_covers_one_press_and_not_asking_again_lasts_until_the_connection_changes():
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        session = meeting(backend)
        write(client, backend, session, agreed(client))
        assert len(harness.sent) == 2 and all(SNIPPET in m for _, m in harness.sent)

        harness.sent.clear()
        revise(client, backend, session, GEMINI)
        assert harness.sent and not [m for _, m in harness.sent if SNIPPET in m]

        status, state = remember(client, shown_connection(client))
        assert status == 200 and state["remembered"], state
        assert not asks_excerpts(client)
        harness.sent.clear()
        revise(client, backend, session, GEMINI)
        assert SNIPPET in harness.sent[0][1]

        connect(client)
        assert asks_excerpts(client)
        harness.sent.clear()
        revise(client, backend, session, GEMINI)
        assert harness.sent and not [m for _, m in harness.sent if SNIPPET in m]

    with database():
        Scripted(check).run()


@pytest.mark.parametrize("route", ["answer", "review/resume", "transcribe"])
def test_an_earlier_yes_does_not_carry_into_the_next_press(route):
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        session = meeting(backend)
        harness.fail_review = True
        job = write(client, backend, session, agreed(client))
        assert any(SNIPPET in m for _, m in harness.sent)
        harness.fail_review = False
        harness.sent.clear()
        if route == "answer":
            answer_all(client, backend, plant_question(backend, session, job), GEMINI)
        elif route == "transcribe":
            write(client, backend, session, GEMINI)
        else:
            status, answer = client.call("POST", "/api/meetings/review/resume", {
                "session_id": session.session_id, "version": 1, "author_choice": GEMINI})
            assert status in (200, 202), answer
            settled(backend, answer["job_id"])
        assert harness.sent and not [m for _, m in harness.sent if SNIPPET in m]

    with database():
        Scripted(check).run()


def test_saving_a_connection_cannot_carry_the_confirmation_in():
    def check(harness, data, client, backend):
        use_gemini(client)
        status, state = client.call("POST", "/api/database", {**CONNECTION, "remember": "gemini"})
        assert status == 200 and not state["remembered"], state

    with database():
        Scripted(check).run()


@pytest.mark.parametrize("moment", ["transcribing", "between_draft_and_review"])
def test_a_yes_does_not_reach_a_connection_saved_while_the_job_runs(moment):
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        press = agreed(client)
        session = meeting(backend)
        real_ai, swapped = harness.fake_ai, []

        def swap():
            if not swapped:
                swapped.append(True)
                connect(client, "other")

        def slow(server, cmd, *args):
            swap()
            return transcriber(cmd)

        def ai(system, material):
            answer = real_ai(system, material)
            swap()
            return answer

        if moment == "transcribing":
            with patch.object(SoloServer, "_run_transcribe_process", slow):
                job = write(client, backend, session, press)
        else:
            harness.fake_ai = ai
            job = write(client, backend, session, press)
            assert sent_with(harness, SNIPPET) == [0]
        assert swapped and len(harness.sent) == 2
        assert sent_with(harness, OTHER_SNIPPET) == []
        assert (UNCONFIRMED_NOTE in job["result"]["report_text"]) == (moment == "transcribing")

    with database():
        Scripted(check).run()


def test_a_connection_saved_as_the_search_starts_is_not_searched():
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        press = agreed(client)
        real, swapped = desktop_database.Databases.reference, []

        def swap_then_search(databases, *args, **kwargs):
            if not swapped:
                swapped.append(True)
                connect(client, "other")
            return real(databases, *args, **kwargs)

        with patch.object(desktop_database.Databases, "reference", swap_then_search):
            write(client, backend, meeting(backend), press)
        assert swapped and harness.sent
        assert sent_with(harness, OTHER_SNIPPET) == []

    with database():
        Scripted(check).run()


@pytest.mark.parametrize("keep", [False, True])
def test_a_yes_for_the_saved_connection_sends_to_the_draft_and_the_review(keep):
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        press = agreed(client)
        if keep:
            status, state = remember(client, press["excerpts_for"])
            assert status == 200, state
        write(client, backend, meeting(backend), press)
        assert sent_with(harness, SNIPPET) == [0, 1]

    with database():
        Scripted(check).run()


@pytest.mark.parametrize("how", ["replaced", "resaved", "unnamed"])
def test_not_asking_again_only_marks_the_connection_that_was_shown(how):
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        shown = shown_connection(client)
        connect(client, "demo" if how == "resaved" else "other")
        status, answer = remember(client, None if how == "unnamed" else shown)
        assert status == 400, answer
        assert asks_excerpts(client)
        write(client, backend, meeting(backend), GEMINI)
        assert harness.sent and sent_with(harness, SNIPPET) == sent_with(harness, OTHER_SNIPPET) == []

    with database():
        Scripted(check).run()


def test_confirming_the_connection_again_asks_again():
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        status, state = remember(client, shown_connection(client))
        assert status == 200, state
        status, state = client.call("POST", "/api/database", {"reconfirm": "gemini", "consent": True})
        assert status == 200 and not state["remembered"], state
        assert asks_excerpts(client)
        write(client, backend, meeting(backend), GEMINI)
        assert harness.sent and sent_with(harness, SNIPPET) == []

    with database():
        Scripted(check).run()


@pytest.mark.parametrize("value", ["true", 1, "yes", [True], {"gemini": True}, False, None])
def test_only_a_literal_yes_sends_excerpts(value):
    def check(harness, data, client, backend):
        use_gemini(client)
        connect(client)
        write(client, backend, meeting(backend), {**agreed(client), "excerpts": value})
        assert harness.sent and sent_with(harness, SNIPPET) == []

    with database():
        Scripted(check).run()
