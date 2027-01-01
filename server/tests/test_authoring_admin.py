from __future__ import annotations

from contextlib import contextmanager
import itertools
import json
import os
import time
import unittest
from unittest import mock

import pytest

from realminute import authoring_choices as ac
from realminute import desktop_authoring, desktop_cli, job, local_llm, onboarding, reference_consent as rc, text_authoring, web
import test_authoring_choices
from test_desktop_cli import Stub
from test_authoring_choices import settings
from test_solo_server import GEMINI, MINUTES, NOTHING, Harness, meeting, settled, use_gemini, versions, write

LOCAL = {"url": "http://127.0.0.1:11434", "model": "demo-model"}
QUESTION = '<<<확인 질문>>>\n[{"question": "도입 일정은 3월이 맞나요?"}]'


@pytest.fixture(autouse=True)
def gemini_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-secret-key")


def test_saving_the_admin_view_back_never_changes_where_sources_may_go(tmp_path):
    for excerpts, on, default in itertools.product((None, True, False), (True, False), ("", "opus", "gemini")):
        item = {"on": on, **({} if excerpts is None else {"excerpts": excerpts})}
        settings(tmp_path, default, gemini=item, opus={})

        def facts():
            choice = ac.resolve(tmp_path, "gemini")
            return None if choice is None else (choice.excerpts, choice.admin_allows_sources)

        before = facts(), ac.listing(tmp_path)
        view = ac.admin_view(tmp_path)
        ac.save(tmp_path, {"default": view["default"], "items": [
            {k: entry[k] for k in ("id", "alias", "on", "excerpts", "url", "model") if k in entry}
            for entry in view["items"] if entry["id"] != "local"]})
        assert (facts(), ac.listing(tmp_path)) == before, (excerpts, on, default)
        if on:
            assert facts()[1] is (excerpts is not False), (excerpts, on, default)


def test_the_team_list_offers_local_ai_only_when_it_is_connected_and_on(tmp_path):
    for on, connection in itertools.product((None, True, False), ({}, LOCAL, {**LOCAL, "url": "http://10.0.0.5:11434"},
                                                                 {**LOCAL, "model": ""})):
        item = {**connection, **({} if on is None else {"on": on})}
        settings(tmp_path, "", local=item)
        listed = [c for c in ac.listing(tmp_path)["choices"] if c["id"] == "local"]
        assert bool(listed) == (on is True and connection == LOCAL), item
        if listed:
            assert listed[0]["sends_to"] == []
            choice = ac.writer_for(tmp_path, "local")
            with mock.patch.object(local_llm.LocalModel, "complete", lambda model, *args: model.url):
                assert (choice.places, choice.complete("", "", lambda: False)) == (frozenset(), LOCAL["url"])
            assert ac.runner_for(choice, object()).complete is choice.complete
        else:
            assert ac.writer_for(tmp_path, "local") is None


def test_the_team_admin_connects_local_ai_only_to_this_computer(tmp_path):
    with mock.patch.object(local_llm.LocalModel, "check", lambda self: None):
        for url in ("http://localhost:11434", "http://10.0.0.5:11434", "https://127.0.0.1:1", ""):
            with pytest.raises(ac.SettingsRefused):
                ac.save(tmp_path, {"default": "", "items": [{"id": "local", "on": True, "url": url, "model": "m"}]})
            assert not ac.settings_path(tmp_path).exists()
        ac.save(tmp_path, {"default": "local", "items": [{"id": "local", "on": True, **LOCAL, "alias": "사내 장비"}]})
    listed = ac.listing(tmp_path)
    assert listed["default"] == "local"
    assert [c["name"] for c in listed["choices"]][-2] == "사내 장비"
    assert "url" not in json.dumps(listed)


def test_a_personal_install_resolves_only_to_a_connected_and_switched_on_ai(tmp_path):
    ais = {name: ac.HostAI(name, name, frozenset() if name == "local" else frozenset({name}), lambda *a: "")
           for name in ("gemini", "claude", "local")}
    stored_values = ("", "spark", "gemini", "claude", "local", "codex")
    try:
        for connected, chosen, file_default, off, stored in itertools.product(
                ((), ("gemini",), ("local",), ("gemini", "claude", "local")), ("", "gemini", "local"),
                ("", "claude"), ((), ("claude",), ("gemini",)), stored_values):
            found = {name: ais[name] for name in connected}
            ac.set_host(tmp_path, ac.Host(connected=lambda: (chosen if chosen in found else "", found),
                                          voice=frozenset, inputs=lambda *a: {}))
            settings(tmp_path, file_default, **{name: {"on": False} for name in off})
            on = [name for name in connected if name not in off]
            wanted = ("" if stored == "spark" else stored) or file_default or (chosen if chosen in found else "")
            choice = ac.resolve(tmp_path, stored)
            row = (connected, chosen, file_default, off, stored)
            if stored in ("", "spark") and not on:
                assert choice.id == "none", row
            elif wanted in on:
                assert (choice.id, choice.places) == (wanted, ais[wanted].places), row
                assert choice.excerpts is False, row
            else:
                assert choice is None, row
    finally:
        ac.set_host(tmp_path, None)


def test_connecting_and_disconnecting_never_swaps_in_another_default(tmp_path):
    def now():
        state = onboarding.load_onboarding(tmp_path)
        consent = onboarding.consented_writer(state)
        return consent and consent["provider"], onboarding.connected_writers(state)

    onboarding.set_authoring_consent(tmp_path, "gemini")
    onboarding.set_authoring_consent(tmp_path, "claude")
    assert now() == ("claude", ["claude", "gemini"])
    onboarding.update_onboarding(tmp_path, {"ai": {"transcription": {"mode": "local"}}})
    assert now() == ("claude", ["claude", "gemini"])
    onboarding.disconnect_writer(tmp_path, "claude")
    assert now() == (None, ["gemini"])
    onboarding.set_authoring_consent(tmp_path, "local-llm")
    onboarding.disconnect_writer(tmp_path, "gemini")
    assert now() == ("local-llm", ["local-llm"])
    onboarding.set_authoring_consent(tmp_path, "extractive")
    assert now() == (None, [])
    assert "connected_writers" not in json.loads(onboarding.onboarding_path(tmp_path).read_text("utf-8"))


def connect_local(client):
    status, state = client.call("POST", "/api/authoring", {"provider": "local-llm", "auto": False, **LOCAL})
    assert status == 200, state


def test_a_personal_install_offers_every_connected_ai_and_sends_only_to_the_picked_one():
    def check(harness, data, client, backend):
        use_gemini(client)
        connect_local(client)
        status, listing = client.call("GET", "/api/meetings/authoring-choices")
        assert [c["id"] for c in listing["choices"]] == ["local", "gemini", "none"]
        assert listing["default"] == "local"
        assert [e["id"] for e in listing["settings"]["items"]] == ["local", "gemini"]

        status, saved = client.call("POST", "/api/meetings/authoring-choices", {
            "default": "gemini", "items": [{"id": "gemini", "alias": "빠른 작성", "on": True},
                                           {"id": "local", "on": True}]})
        assert status == 200, saved
        assert (saved["default"], saved["choices"][1]["name"]) == ("gemini", "빠른 작성")

        with mock.patch.object(local_llm.LocalModel, "complete",
                               lambda model, system, material, stop: MINUTES), \
                mock.patch("realminute.desktop_authoring.write_gemini",
                           side_effect=AssertionError("Gemini was not picked")):
            job = write(client, backend, meeting(backend, "local"), NOTHING)
        assert job["stage"] in ("review_pending", "completed"), job

        session = meeting(backend, "gemini")
        before = len(harness.sent)
        assert write(client, backend, session, GEMINI)["stage"] in ("review_pending", "completed")
        assert len(harness.sent) > before

        assert client.call("POST", "/api/authoring", {"provider": "gemini", "disconnect": True})[0] == 200
        _, listing = client.call("GET", "/api/meetings/authoring-choices")
        assert [c["id"] for c in listing["choices"]] == ["local", "none"]
        assert listing["default"] == "", "no other AI takes its place"
        before = len(harness.sent)
        assert write(client, backend, meeting(backend, "gemini"), GEMINI)["stage"] == "failed"
        assert len(harness.sent) == before

    Harness(check).run()


def test_a_personal_install_asks_check_questions_and_writes_again_with_the_answer():
    def check(harness, data, client, backend):
        connect_local(client)
        session = meeting(backend, "local")
        with mock.patch.object(local_llm.LocalModel, "complete", lambda model, system, material, stop: (
                harness.sent.append((system, material)) or f"{MINUTES}\n{QUESTION}")):
            status, started = client.call("POST", "/api/meetings/transcribe", {
                "session_id": session.session_id, "dry_run": False, "audience": "internal", "author_choice": NOTHING})
            assert status == 202, started
            deadline = time.monotonic() + 30
            while (job := backend.job_store.load(started["job_id"]))["stage"] != "awaiting_answer":
                assert time.monotonic() < deadline, job["stage"]
                time.sleep(0.1)
        assert "<<<확인 질문>>>" in harness.sent[0][0]
        assert [q["question"] for q in job["result"]["questions"]] == ["도입 일정은 3월이 맞나요?"]
        assert all("<<<" not in (session.session_dir / "minutes" / v / "minutes.md").read_text("utf-8")
                   for v in versions(session))

        status, answer = client.call("POST", "/api/meetings/answer", {
            "job_id": started["job_id"], "author_choice": NOTHING,
            "answers": [{"id": "q1", "answer": "네, 3월입니다"}]})
        assert status in (200, 202), answer
        assert settled(backend, answer["job_id"])["stage"] in ("review_pending", "completed", "authored_unverified")
        assert any("네, 3월입니다" in material for _, material in harness.sent)

    Harness(check).run()


def test_the_phone_listener_cannot_change_the_list():
    from realminute.solo import PhoneHandler, SoloHandler

    assert SoloHandler._meet_may_set_choices(None) is True
    assert PhoneHandler._meet_may_set_choices(None) is False
    assert web.MeetingsHandlerMixin._meet_may_set_choices is not SoloHandler._meet_may_set_choices


class TeamLocalWriting(unittest.TestCase):
    session = test_authoring_choices.TeamServer.session
    run_job = test_authoring_choices.TeamServer.run_job

    def setUp(self):
        test_authoring_choices.TeamServer.setUp(self)

    def test_a_team_job_on_local_ai_writes_and_reviews_there_alone(self):
        settings(self.root, local={"on": True, **LOCAL})
        asked = []
        with mock.patch.object(local_llm.LocalModel, "complete",
                               lambda model, system, material, stop: asked.append(model.url)
                               or MINUTES.replace("분기 점검 회의", "합성 회의")), \
                mock.patch.object(job.CodexReviewAdapter, "review", side_effect=AssertionError("codex")), \
                mock.patch.object(job.ClaudeReviewAdapter, "review", side_effect=AssertionError("claude")):
            done = self.run_job(self.session("local"), memo_only=True)
        self.assertEqual(done["stage"], "review_pending", (done.get("error"), done.get("result")))
        self.assertEqual(asked, [LOCAL["url"]] * 2)
        self.assertEqual(self.runner.argvs, [])


@contextmanager
def turned_off_while_waiting(turn_off, call=1):
    lock, calls = job.PAID_MODEL_LOCK, itertools.count(1)

    class Waited:
        def __enter__(self):
            if next(calls) == call:
                turn_off()
            return lock.__enter__()

        def __exit__(self, *exc):
            return lock.__exit__(*exc)

    with mock.patch.object(job, "PAID_MODEL_LOCK", Waited()):
        yield


@pytest.mark.parametrize("picked", ["gemini", "local"])
def test_a_personal_job_that_waited_sends_nothing_to_an_ai_turned_off_meanwhile(picked):
    def check(harness, data, client, backend):
        use_gemini(client)
        connect_local(client)

        def turn_off():
            status, saved = client.call("POST", "/api/meetings/authoring-choices",
                                        {"items": [{"id": picked, "on": False}]})
            assert status == 200, saved

        with turned_off_while_waiting(turn_off):
            done = write(client, backend, meeting(backend, picked), GEMINI if picked == "gemini" else NOTHING)
        assert (done["stage"], harness.sent) == ("failed", [])

    Harness(check).run()


class TeamTurnedOff(unittest.TestCase):
    session = test_authoring_choices.TeamServer.session
    run_job = test_authoring_choices.TeamServer.run_job

    def setUp(self):
        test_authoring_choices.TeamServer.setUp(self)
        self.sent = []

    def answer(self, *args):
        self.sent.append(args)
        return MINUTES.replace("분기 점검 회의", "합성 회의")

    @contextmanager
    def senders(self):
        with mock.patch.object(desktop_authoring, "write_gemini", self.answer), \
                mock.patch.object(local_llm.LocalModel, "complete", self.answer):
            yield

    def turned_off_job(self, choice, call=1):
        on = {"on": True, **(LOCAL if choice == "local" else {})}
        settings(self.root, **{choice: on})
        with self.senders(), turned_off_while_waiting(lambda: settings(self.root, **{choice: {**on, "on": False}}), call):
            return self.run_job(self.session(choice), memo_only=True)

    def test_a_waiting_draft_sends_nothing(self):
        for choice in ("gemini", "local"):
            with self.subTest(choice):
                self.sent.clear()
                self.assertEqual((self.turned_off_job(choice)["stage"], self.sent), ("failed", []))

    def test_a_waiting_review_sends_nothing(self):
        for choice in ("gemini", "local"):
            with self.subTest(choice):
                self.sent.clear()
                self.turned_off_job(choice, call=2)
                self.assertEqual(len(self.sent), 1, "only the draft made before the switch")

    def test_an_ai_left_on_writes_and_reviews(self):
        for choice in ("gemini", "local"):
            with self.subTest(choice):
                self.sent.clear()
                settings(self.root, **{choice: {"on": True, **(LOCAL if choice == "local" else {})}})
                with self.senders():
                    done = self.run_job(self.session(choice), memo_only=True)
                self.assertEqual((done["stage"], len(self.sent)), ("review_pending", 2), done.get("error"))

    def test_waiting_opus_without_sources_never_starts_the_cli(self):
        tools = self.root / "bin"
        tools.mkdir()
        stub = Stub(tools)
        settings(self.root, opus={"on": True, "excerpts": False})
        with mock.patch.object(desktop_cli, "tool_environment", lambda env: stub.env), \
                mock.patch.object(desktop_cli, "_managed_paths", lambda env: []), \
                turned_off_while_waiting(lambda: settings(self.root, opus={"on": False})):
            done = self.run_job(self.session("opus"), memo_only=True)
        self.assertEqual((done["stage"], stub.ran()), ("failed", None))

    def test_waiting_opus_with_confirmed_sources_is_not_called(self):
        places = ["claude"]
        rc.set_preferences(self.root, "alice", places, "always")
        proof = rc.make_proof("alice", places, "always")
        settings(self.root, opus={"on": True})
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}), \
                mock.patch.object(job.ClaudeAuthoringAdapter, "run", side_effect=AssertionError("claude")) as run, \
                turned_off_while_waiting(lambda: settings(self.root, opus={"on": False})):
            done = self.run_job(self.session("opus"), memo_only=True, allow_excerpts=True, reference_proof=proof)
        self.assertEqual((done["stage"], run.call_count), ("failed", 0), done.get("error"))

    def test_a_local_ai_says_it_did_not_read_the_attachment(self):
        settings(self.root, local={"on": True, **LOCAL})
        session = self.session("local")
        session.attachments_dir.mkdir(parents=True, exist_ok=True)
        (session.attachments_dir / "plan.txt").write_text("합성 첨부", encoding="utf-8")
        with self.senders():
            done = self.run_job(session, memo_only=True)
        self.assertIn(text_authoring.SKIPPED_ATTACHMENTS, json.dumps(done["result"], ensure_ascii=False))
        self.assertNotIn("합성 첨부", json.dumps([a[1:] for a in self.sent], default=str, ensure_ascii=False))
