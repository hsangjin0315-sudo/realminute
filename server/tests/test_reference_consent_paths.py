from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import threading
import tempfile
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest import mock

from realminute import access, authoring_choices as ac
from realminute import desktop_authoring, desktop_cli, job, reference_consent as rc, source_tools, web
from realminute.desktop_authoring import AuthoringError
from realminute.fake_models import FakeAuthoringRunner, FakeReviewRunner, ScenarioFakeAuthoringRunner
from realminute.recording import RecordingServer
from realminute.recording.inputs import prepare_memo_only_bundle

MINUTES = FakeAuthoringRunner()._minutes_raw().replace("# 테스트 회의", "# 합성 회의")
PROFILE = {"usage": "기록형", "style": "민간", "output": "ingest정본형"}
PLACES = {"spark": ["codex", "opencode"], "opus": ["claude"]}
WITH_SOURCES = {"once", "always"}
WITHOUT_SOURCES = {"without", "admin_off"}
ALLOWED = WITH_SOURCES | WITHOUT_SOURCES
STATES = ("none", "without", "other_place", "withdrawn", "admin_off", "once", "always")


class _Switch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for patcher in (
            mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": "spark opus",
                                         "MINUTES_MCP_SEARCH_COMMAND": json.dumps([sys.executable, "-c", "pass"]),
                                         "MINUTES_VOCAB_PROVIDER": "none"}),
            mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"),
            mock.patch.object(job, "MINUTES_RUNNER", "opencode"),
            mock.patch.object(desktop_cli, "write", self.ai_tool),
            mock.patch.object(RecordingServer, "_audio_check_first_pass", lambda s: None),
            mock.patch.object(RecordingServer, "_sweep_loop", lambda s: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ai = FakeReviewRunner(minutes_text=MINUTES, review_fail=True)
        self.runs, self.asks, self.out_of_quota = [], False, set()
        self.server = RecordingServer("127.0.0.1", 0, self.root, bind=False, authoring_runner=self.ai)
        self.addCleanup(self.server.shutdown)
        for target in ("realminute.authoring_choices.build_authoring_runner_for",
                       "realminute.recording.pipeline.build_review_runner",
                       "realminute.recording.server.build_review_runner"):
            patcher = mock.patch(target, lambda *a, **k: self.ai, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ai_tool(self, tool, env, system, material, send, *, model="", source=None, company=False):
        should_cancel, still_on = send.should_cancel, send.permit.allowed
        self.assertTrue(company)
        ticket = None
        if source is not None:
            ticket = source_tools.load_live_ticket(Path(source.with_ticket[-1]))
            self.assertIsNotNone(ticket, "the tool server cannot read the ticket the consent side wrote")
            self.assertIsNone(source_tools.load_live_ticket(Path(source.without_ticket[-1])))
        self.runs.append((tool, None if ticket is None else ticket.place))
        if tool in self.out_of_quota:
            raise AuthoringError("cli_quota")
        if "검토 점검표" in system:
            raise AuthoringError("cli_failed")
        asked = '\n<<<확인 질문>>>\n[{"question": "언제로 정했나요?"}]' if self.asks and len(self.runs) == 1 else ""
        return MINUTES + asked

    def meeting(self, model="spark"):
        session = self.server.session_manager.create_session(
            title="합성 회의", meeting_date="2026-09-16", profile=PROFILE, status="completed", author_model=model)
        session.memo_raw_path.parent.mkdir(parents=True, exist_ok=True)
        session.memo_raw_path.write_text("합성 메모: 일정 협의", encoding="utf-8")
        prepare_memo_only_bundle(session)
        session._save_metadata()
        return session

    def author(self, session, job_id, **kw):
        self.server.job_store.create(job_id, session.session_id, "minutes", {})
        self.server._run_minutes_authoring_phase(
            job_id, session, dry_run=False, profile=PROFILE, meeting_date="2026-09-16", output="",
            transcript_reused=True, memo_only_used=True, mode="live", allow_transcription=False, **kw)
        return self.server.job_store.load(job_id)

    def consent(self, state, places):
        root = self.root
        rc.set_preferences(root, "alice", ["claude", "codex", "opencode"], "ask")
        if state == "none":
            return {}
        if state == "without":
            return {"allow_excerpts": False, "reference_proof": None}
        if state == "other_place":
            return {"allow_excerpts": True, "reference_proof": rc.make_proof("alice", ["gemini"], "once")}
        if state in ("always", "withdrawn"):
            rc.set_preferences(root, "alice", places, "always")
            proof = rc.make_proof("alice", places, "always")
            if state == "withdrawn":
                rc.set_preferences(root, "alice", places, "ask")
            return {"allow_excerpts": True, "reference_proof": proof}
        return {"allow_excerpts": True, "reference_proof": rc.make_proof("alice", places, "once")}

    def admin(self, state, model):
        ac.save(self.root, {"default": model, "items": [
            {"id": model, "on": True, "excerpts": state != "admin_off"}]})

    def sends(self):
        return len(self.runs)


class ConsentWithdrawnDuringARun(_Switch):
    def ai_tool(self, tool, env, system, material, send, **kw):
        self.runs.append(tool)
        withdraw = threading.Timer(0.5, rc.set_preferences, (self.root, "alice", PLACES["spark"], "ask"))
        withdraw.start()
        self.addCleanup(withdraw.join)
        send.process([sys.executable, "-c", "import time; time.sleep(15)"], {}, material, 15)
        return MINUTES

    def test_the_running_program_is_stopped_and_nothing_is_saved(self):
        session = self.meeting()
        began = time.monotonic()

        result = self.author(session, "j", **self.consent("always", PLACES["spark"]))

        self.assertLess(time.monotonic() - began, 8)
        self.assertEqual((result["stage"], self.runs), ("failed", ["opencode"]))
        self.assertFalse((session.session_dir / "minutes" / "index.json").exists())


class ConsentByPathTable(_Switch):
    def check(self, state, before, path):
        sent = self.runs[before:]
        if state in ALLOWED:
            self.assertTrue(sent, f"{path}/{state}: an allowed run did not reach the AI")
            for tool, place in sent:
                self.assertEqual(place, tool if state in WITH_SOURCES else None,
                                 f"{path}/{state}: wrong source access for {tool}")
        else:
            self.assertEqual(sent, [], f"{path}/{state}: the AI ran without consent")
        self.assertEqual((self.ai.calls, self.ai.review_calls), ([], []), f"{path}/{state}: the old runner ran")
        self.assertEqual(list(rc.tickets_dir(self.root).glob("*.json")), [])

    def test_first_authoring(self):
        for model in ("spark", "opus"):
            for state in STATES:
                with self.subTest(model=model, state=state):
                    self.admin(state, model)
                    session = self.meeting(model)
                    kw = self.consent(state, PLACES[model])
                    before = self.sends()
                    record = self.author(session, f"a-{model}-{state}", **kw)
                    self.check(state, before, f"author {model}")
                    if state not in ALLOWED:
                        self.assertEqual(record["stage"], "failed")
                        self.assertIn("녹취와 메모는 그대로", record["error"])

    def test_revise(self):
        for state in STATES:
            with self.subTest(state=state):
                self.admin("once", "spark")
                session = self.meeting()
                setup = "without" if state in WITHOUT_SOURCES else "once"
                self.author(session, f"base-{state}", **self.consent(setup, PLACES["spark"]))
                self.admin(state, "spark")
                kw = self.consent(state, PLACES["spark"])
                before = self.sends()
                with mock.patch.object(self.server.job_runner, "submit",
                                       return_value=({"job_id": "q", "stage": "queued"}, True)) as submit:
                    accepted = self.server.submit_revise_job(session.session_id, "제목을 고쳐 주세요", 1, **kw)
                self.assertEqual((accepted["status"], submit.call_count),
                                 (202, 1) if state in ALLOWED else (409, 0), accepted)
                self.server.job_store.create(f"r-{state}", session.session_id, "minutes", {"kind": "revise"})
                self.server.run_revise_job(f"r-{state}", session.session_id, "제목을 고쳐 주세요", 1, **kw)
                self.check(state, before, "revise")

    def test_answer(self):
        for state in STATES:
            with self.subTest(state=state):
                self.admin("once", "spark")
                session = self.meeting()
                self.asks, self.runs = True, []
                first = self.author(session, f"q-{state}", **self.consent("once", PLACES["spark"]))
                self.assertEqual(first["stage"], "awaiting_answer")
                self.admin(state, "spark")
                kw = self.consent(state, PLACES["spark"])
                before = self.sends()
                result = self.server.resume_minutes_job(f"q-{state}", [{"id": "q1", "answer": "2026-09-16"}], **kw)
                self.check(state, before, "answer")
                if state not in ALLOWED:
                    self.assertEqual(result["status"], 409)
                    self.assertEqual(self.server.job_store.load(f"q-{state}")["stage"], "awaiting_answer")

    def test_review_only(self):
        for state in STATES:
            with self.subTest(state=state):
                self.admin("once", "spark")
                session = self.meeting()
                setup = "without" if state in WITHOUT_SOURCES else "once"
                self.author(session, f"v-{state}", **self.consent(setup, PLACES["spark"]))
                self.admin(state, "spark")
                kw = self.consent(state, ["codex"])
                version = session.minutes_current_version
                sha = self.server._version_file_sha(session, version)
                before = self.sends()
                with mock.patch.object(self.server.job_runner, "submit",
                                       return_value=({"job_id": "q", "stage": "queued"}, True)) as submit:
                    accepted = self.server.submit_review_only_job(session.session_id, version, **kw)
                self.assertEqual(submit.call_count, 1 if state in ALLOWED else 0, accepted)
                self.server.job_store.create(f"o-{state}", session.session_id, "minutes", {"kind": "review_only"})
                self.server.run_review_only_job(f"o-{state}", session.session_id, version, sha, **kw)
                self.check(state, before, "review")


class SwitchOff(_Switch):
    def test_only_confirmed_runs_use_the_old_runner_and_no_run_writes_a_ticket(self):
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}):
            for state in ("none", "without", "once", "always", "admin_off"):
                with self.subTest(state=state):
                    self.runs.clear()
                    self.admin(state, "spark")
                    session = self.meeting()
                    before = len(self.ai.calls)
                    self.author(session, f"off-{state}", **self.consent(state, PLACES["spark"]))
                    self.assertEqual(len(self.ai.calls) > before, state in WITH_SOURCES)
                    self.assertEqual(self.runs, [("opencode", None), ("codex", None)] if state in WITHOUT_SOURCES else [])
                    self.assertFalse(rc.tickets_dir(self.root).exists())

    def test_legacy_does_not_send_if_consent_is_withdrawn_before_the_paid_call(self):
        @contextmanager
        def enter_after_withdrawal():
            rc.set_preferences(self.root, "alice", PLACES["spark"], "ask")
            yield

        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}), \
                mock.patch.object(job, "PAID_MODEL_LOCK", enter_after_withdrawal()):
            record = self.author(self.meeting(), "waited", **self.consent("always", PLACES["spark"]))
        self.assertEqual(record["stage"], "failed")
        self.assertIn("철회", record["error"])
        self.assertEqual(self.ai.calls, [])

    def test_automatic_continuation_rechecks_the_same_consent(self):
        for state, withdrawn in (("once", False), ("once", True), ("always", False), ("always", True)):
            with self.subTest(state=state, withdrawn=withdrawn):
                self.ai.calls.clear()
                session = self.meeting()
                kw = self.consent(state, PLACES["spark"])

                def first_turn(*args, **kwargs):
                    if withdrawn:
                        rc.set_preferences(self.root, "alice", PLACES["spark"], "ask")
                    return {"ok": True, "opencode_session": "synthetic"}

                def finish_turn(*args, **kwargs):
                    return ScenarioFakeAuthoringRunner.continue_unwritten(self.ai, *args, **kwargs)

                with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}), \
                        mock.patch.object(self.ai, "run", side_effect=first_turn), \
                        mock.patch.object(self.ai, "continue_unwritten", side_effect=finish_turn, create=True):
                    record = self.author(session, f"continue-{state}-{withdrawn}", **kw)
                self.assertEqual(any(call.get("continue_unwritten") for call in self.ai.calls), not withdrawn,
                                 record.get("error"))


class MeetingPermission(_Switch):
    def test_editor_permission_controls_proof_and_live_ticket(self):
        session = self.meeting()
        session.owner = "owner1"
        session._save_metadata()
        editor = access.ReferenceEditor(session.session_id, ("synthetic-editors",), True)
        access.set_grant(self.root, session.session_id, "group", "synthetic-editors", "editor")
        for source in ("once", "always"):
            with self.subTest(source=source):
                access.set_grant(self.root, session.session_id, "group", "synthetic-editors", "editor")
                rc.set_preferences(self.root, "alice", PLACES["spark"], "always")
                proof = rc.make_proof("alice", PLACES["spark"], source, editor=editor)
                command = rc.mcp_search_command()
                self.assertTrue(rc.still_granted(self.root, proof, PLACES["spark"]))
                self.assertFalse(rc.still_granted(self.root, proof, PLACES["spark"], session_id="other-meeting"))
                ticket = rc.issue_ticket(self.root, proof, place="opencode", command=command)
                self.assertIsNotNone(source_tools.load_live_ticket(ticket))
                access.set_grant(self.root, session.session_id, "group", "synthetic-editors", "viewer")
                self.assertFalse(rc.still_granted(self.root, proof, PLACES["spark"]))
                self.assertIsNone(source_tools.load_live_ticket(ticket))
                self.assertFalse(ticket.exists())

    def test_guest_owner_confirmation_stops_applying_after_handoff(self):
        session = self.meeting()
        session.owner = "guest1"
        session.handed_to = {"id": "owner1"}
        session._save_metadata()
        proof = rc.make_proof("owner1", PLACES["spark"], "once",
                              editor=access.ReferenceEditor(session.session_id, lead_only=True))
        self.assertTrue(rc.still_granted(self.root, proof, PLACES["spark"]))
        ticket = rc.issue_ticket(self.root, proof, place="opencode", command=rc.mcp_search_command())
        self.assertIsNotNone(source_tools.load_live_ticket(ticket))
        session.handed_to = {"id": "owner2"}
        session._save_metadata()
        self.assertFalse(rc.still_granted(self.root, proof, PLACES["spark"]))
        self.assertIsNone(source_tools.load_live_ticket(ticket))


    def test_a_suspended_account_sends_nothing_more_with_or_without_a_meeting_editor(self):
        session = self.meeting()
        session.owner = "alice"
        session._save_metadata()
        for editor in (None, access.ReferenceEditor(session.session_id)):
            for source in ("once", "always"):
                with self.subTest(editor=bool(editor), source=source):
                    rc.set_preferences(self.root, "alice", PLACES["spark"], "always")
                    proof = rc.make_proof("alice", PLACES["spark"], source, editor=editor)
                    self.assertTrue(rc.still_granted(self.root, proof, PLACES["spark"]))
                    self.runs.clear()
                    with mock.patch.object(access, "_inactive", lambda: ["alice"]):
                        self.assertFalse(rc.still_granted(self.root, proof, PLACES["spark"]))
                        self.author(session, f"suspended-{bool(editor)}-{source}",
                                    allow_excerpts=True, reference_proof=proof)
                    self.assertEqual(self.runs, [])

    def test_an_account_suspended_during_authoring_stops_the_review_send(self):
        session = self.meeting()
        kw = self.consent("always", PLACES["spark"])
        run, inactive = self.ai_tool, []

        def run_then_suspend(*a, **k):
            result = run(*a, **k)
            inactive.append("alice")
            return result

        with mock.patch.object(access, "_inactive", lambda: inactive), \
                mock.patch.object(desktop_cli, "write", run_then_suspend):
            self.author(session, "suspended-midway", **kw)
        self.assertEqual(self.runs, [("opencode", "opencode")])


class DerivedVersionsKeepTheirSourceRecord(_Switch):
    def flag(self, session, version=None):
        return job.version_reference_sources(
            session.session_dir / "minutes", version or session.minutes_current_version)

    def derive(self, session, how):
        if how == "kept":
            return
        version = session.minutes_current_version
        folder = session.session_dir / "minutes"
        base = next(v for v in job._load_minutes_index(folder)["versions"] if v["version"] == version)
        text = (folder / f"v{version}" / "minutes.md").read_text(encoding="utf-8")
        record = job.save_user_edit_version(
            session.session_dir, text.replace("# 합성 회의", f"# 합성 회의 {how}"), base, origin=how)
        session.minutes_current_version = record["version"]
        session._save_metadata()

    def test_a_header_edit_does_not_open_a_sourced_version_to_a_run_without_sources(self):
        for how in ("kept", "user_edit", "info_undo", "info_sync"):
            for setup, sends in (("once", False), ("without", True)):
                for step in ("revise", "review"):
                    with self.subTest(how=how, setup=setup, step=step):
                        session = self.meeting()
                        name = f"{how}-{setup}-{step}"
                        self.author(session, f"base-{name}", **self.consent(setup, PLACES["spark"]))
                        self.derive(session, how)
                        self.derive(session, how)
                        version = session.minutes_current_version
                        self.assertIs(self.flag(session), setup == "once")
                        before = len(self.runs)
                        self.server.job_store.create(name, session.session_id, "minutes", {"kind": step})
                        if step == "revise":
                            self.server.run_revise_job(name, session.session_id, "제목을 고쳐 주세요", version,
                                                       allow_excerpts=False)
                        else:
                            self.server.run_review_only_job(
                                name, session.session_id, version, self.server._version_file_sha(session, version),
                                allow_excerpts=False)
                        self.assertEqual(len(self.runs) > before, sends)

    def test_an_ai_revision_keeps_an_unknown_base_unknown(self):
        session = self.meeting()
        self.author(session, "old", **self.consent("without", PLACES["spark"]))
        folder = session.session_dir / "minutes"
        index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
        for record in index["versions"]:
            record["trace"].pop("reference_sources", None)
        (folder / "index.json").write_text(json.dumps(index), encoding="utf-8")
        self.server.job_store.create("on-old", session.session_id, "minutes", {"kind": "revise"})
        self.server.run_revise_job("on-old", session.session_id, "제목을 고쳐 주세요", 1, allow_excerpts=False)
        self.assertEqual(session.minutes_current_version, 2)
        self.assertIsNone(self.flag(session))

    def test_a_writer_outside_the_consent_table_does_not_clear_a_sourced_base(self):
        session = self.meeting()
        self.author(session, "sourced", **self.consent("once", PLACES["spark"]))
        gemini = replace(ac.CATALOG["gemini"], complete=lambda system, material, stop: MINUTES)
        with mock.patch("realminute.recording.server.writer_for", return_value=gemini):
            self.server.job_store.create("g", session.session_id, "minutes", {"kind": "revise"})
            self.server.run_revise_job("g", session.session_id, "제목을 고쳐 주세요", 1,
                                       **self.consent("once", ["gemini"]))
        self.assertGreater(session.minutes_current_version, 1)
        self.assertIs(self.flag(session), True)


class _Meetings(_Switch):
    SOURCED = "사내 자료에서 온 합성 문장"
    FLAGS = (True, False, None)

    def setUp(self):
        super().setUp()
        self.sent, self.body, self.question = [], "", ""
        patcher = mock.patch.object(desktop_cli, "write", self.write)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, tool, env, system, material, send, **kw):
        should_cancel, still_on = send.should_cancel, send.permit.allowed
        self.sent.append(material)
        if "검토 점검표" in system:
            raise AuthoringError("cli_failed")
        asked = f'\n<<<확인 질문>>>\n[{{"question": "{self.question}"}}]' if self.question else ""
        return f"{MINUTES}\n- {self.body}\n{asked}"

    def flag(self, session, version=None):
        return job.version_reference_sources(
            session.session_dir / "minutes", version or session.minutes_current_version)

    def text(self, session, version):
        return (session.session_dir / "minutes" / f"v{version}" / "minutes.md").read_text(encoding="utf-8")

    def version(self, session, name, sourced):
        self.body = self.SOURCED if sourced else f"자료 없이 쓴 합성 문장 {name}"
        self.author(session, name, **self.consent("once" if sourced else "without", PLACES["spark"]))
        if sourced is None:
            index = session.session_dir / "minutes" / "index.json"
            versions = json.loads(index.read_text(encoding="utf-8"))
            versions["versions"][-1]["trace"].pop("reference_sources")
            index.write_text(json.dumps(versions, ensure_ascii=False), encoding="utf-8")
        self.assertIs(self.flag(session), sourced)
        return session.minutes_current_version


class SavedTextKeepsItsOrigin(_Meetings):
    def save(self, session, base, text, **kw):
        saved = self.server.backfill_user_edit(session.session_id, base, text, **kw)
        self.assertTrue(saved["ok"], saved)
        return saved["version"]

    def run_without_sources(self, session, name, step):
        self.sent.clear()
        version = session.minutes_current_version
        self.server.job_store.create(name, session.session_id, "minutes", {"kind": step})
        if step == "revise":
            self.server.run_revise_job(name, session.session_id, "제목을 고쳐 주세요", version, allow_excerpts=False)
        else:
            self.server.run_review_only_job(
                name, session.session_id, version, self.server._version_file_sha(session, version),
                allow_excerpts=False)
        return list(self.sent)

    def test_every_pair_of_origin_and_base(self):
        for origin, base in itertools.product(self.FLAGS, self.FLAGS):
            for told in (True, False):
                with self.subTest(origin=origin, base=base, told=told):
                    session = self.meeting()
                    name = f"{origin}-{base}-{told}"
                    first = self.version(session, f"{name}-1", origin)
                    draft = self.text(session, first).replace("# 합성 회의", "# 합성 회의 고침")
                    second = self.version(session, f"{name}-2", base)
                    self.save(session, second, draft, **({"origin_versions": [first]} if told else {}))
                    pair = {origin, base}
                    self.assertIs(self.flag(session), True if True in pair else None if None in pair else False)
                    for step in ("revise", "review_only"):
                        sent = self.run_without_sources(session, f"{name}-{step}", step)
                        self.assertEqual(bool(sent), True not in pair, step)
                        self.assertFalse(any(self.SOURCED in material for material in sent))

    def test_a_sourced_draft_saved_over_a_later_version_is_left_out_of_an_answer(self):
        session = self.meeting()
        first = self.version(session, "sourced", True)
        draft = self.text(session, first).replace("# 합성 회의", "# 합성 회의 고침")
        second = self.version(session, "clean", False)
        self.server.job_store.update("clean", stage="awaiting_answer")
        self.save(session, second, draft, origin_versions=[first])
        self.sent.clear()
        result = self.server.resume_minutes_job("clean", [{"id": "note", "answer": "금요일"}], allow_excerpts=False)
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.sent)
        self.assertFalse(any(self.SOURCED in material for material in self.sent))

    def test_text_that_only_passed_through_versions_without_sources_stays_so_in_a_meeting_that_used_them(self):
        session = self.meeting()
        self.version(session, "sourced", True)
        second = self.version(session, "clean", False)
        text = self.text(session, second).replace("# 합성 회의", "# 합성 회의 고침")
        third = self.save(session, second, text, origin_versions=[second])
        self.assertIs(self.flag(session), False)
        self.save(session, third, text + "\n- 덧붙임\n", origin_versions=[second])
        self.assertIs(self.flag(session), False)
        self.assertTrue(self.run_without_sources(session, "again", "revise"))

    def test_an_origin_that_cannot_be_checked_counts_as_the_most_restricted_version(self):
        for origins in (None, [], [99], ["1"], [True], "1", {"1": 1}):
            with self.subTest(origins=origins):
                session = self.meeting()
                self.version(session, f"sourced-{origins}", True)
                second = self.version(session, f"clean-{origins}", False)
                text = self.text(session, second).replace("# 합성 회의", "# 합성 회의 고침")
                self.save(session, second, text, origin_versions=origins)
                self.assertIs(self.flag(session), False if origins == [] else True)

    def test_a_save_repeated_after_an_interruption_does_not_reuse_a_looser_record(self):
        session = self.meeting()
        first = self.version(session, "sourced", True)
        draft = self.text(session, first).replace("# 합성 회의", "# 합성 회의 고침")
        second = self.version(session, "clean", False)
        index = session.session_dir / "minutes" / "index.json"
        before = index.read_bytes()
        self.save(session, second, draft, origin_versions=[second])
        index.write_bytes(before)
        self.save(session, second, draft, origin_versions=[first, second])
        self.assertIs(self.flag(session), True)

    def test_the_save_request_carries_the_origin(self):
        session = self.meeting()
        first = self.version(session, "sourced", True)
        draft = self.text(session, first).replace("# 합성 회의", "# 합성 회의 고침")
        second = self.version(session, "clean", False)
        sent = []
        handler = object.__new__(web.MeetingsHandlerMixin)
        handler._write_json = lambda status, payload, **kw: sent.append((int(status), payload))
        handler._meet_identity = lambda: {"id": "alice", "name": "alice"}
        handler._meet_backend_or_503 = lambda: self.server
        handler._meet_session = lambda backend, sid: session
        for origins, flag in (([second], False), ([first], True)):
            base = session.minutes_current_version
            handler._meet_read_json = lambda limit=None: {
                "session_id": session.session_id, "base_version": base, "minutes": f"{draft}\n- {flag}\n",
                "origin_versions": origins}
            handler._handle_meet_minutes_edit()
            self.assertEqual(sent[-1][0], 200, sent[-1])
            self.assertIs(self.flag(session), flag)


class SourcedVersionToAnotherWriter(_Meetings):
    QUESTION = "사내 자료를 인용한 합성 질문"

    def setUp(self):
        super().setUp()
        self.to_gemini = []
        for patcher in (
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic-key"}),
            mock.patch.object(desktop_authoring, "write_gemini", self.gemini),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def gemini(self, key, system, material, send):
        self.to_gemini.append(material)
        return MINUTES

    def switch_writer(self, session):
        ac.save(self.root, {"default": "spark", "items": [{"id": "gemini", "on": True}]})
        session.author_model = "gemini"
        session._save_metadata()

    def use(self, session, name, step, **kw):
        self.to_gemini.clear()
        version = session.minutes_current_version
        if step == "answer":
            return self.server.resume_minutes_job(name, [{"id": "q1", "answer": "금요일"}], **kw)
        job_id = f"{name}-{step}"
        self.server.job_store.create(job_id, session.session_id, "minutes", {"kind": step})
        if step == "revise":
            self.server.run_revise_job(job_id, session.session_id, "제목을 고쳐 주세요", version, **kw)
        else:
            self.server.run_review_only_job(
                job_id, session.session_id, version, self.server._version_file_sha(session, version), **kw)
        return self.server.job_store.load(job_id)

    def test_sourced_text_is_sent_only_after_consent(self):
        for sourced in self.FLAGS:
            for state in ("none", "without", "other_place", "withdrawn", "once", "always"):
                if state == "other_place":
                    kw = {"allow_excerpts": True, "reference_proof": rc.make_proof("alice", ["opencode"], "once")}
                else:
                    kw = self.consent(state, ["gemini"])
                for step in ("revise", "review_only", "answer"):
                    with self.subTest(sourced=sourced, state=state, step=step):
                        session = self.meeting()
                        name = f"{sourced}-{state}-{step}"
                        self.question = self.QUESTION if step == "answer" else ""
                        self.version(session, name, sourced)
                        self.switch_writer(session)
                        result = self.use(session, name, step, **kw)
                        allowed = sourced is not True or state in WITH_SOURCES
                        self.assertEqual(bool(self.to_gemini), allowed or step == "answer", result)
                        if sourced:
                            self.assertEqual(any(self.SOURCED in m for m in self.to_gemini), allowed)
                            self.assertEqual(any(self.QUESTION in m for m in self.to_gemini),
                                             allowed and step == "answer")
                            if not allowed and step == "revise":
                                self.assertEqual(result["stage"], "failed")
                                self.assertIn("사내 자료", result["error"])
                        if self.to_gemini and allowed:
                            self.assertIn("<기존 회의록>", self.to_gemini[0])

    def test_a_question_from_a_sourced_run_stays_out_of_an_unconfirmed_request(self):
        session = self.meeting()
        self.version(session, "sourced", True)
        self.server._chat(session, "user", "revise_request", f"질문: {self.QUESTION}\n답변: 목요일")
        self.version(session, "clean", False)
        self.switch_writer(session)
        self.use(session, "clean", "revise")
        self.assertTrue(self.to_gemini)
        self.assertFalse(any(self.QUESTION in material for material in self.to_gemini))

    def test_consent_withdrawn_while_waiting_for_the_paid_call_sends_nothing(self):
        @contextmanager
        def enter_after_withdrawal():
            rc.set_preferences(self.root, "alice", ["gemini"], "ask")
            yield

        for step in ("revise", "review_only", "answer"):
            with self.subTest(step=step):
                session = self.meeting()
                self.question = self.QUESTION if step == "answer" else ""
                self.version(session, f"wait-{step}", True)
                self.switch_writer(session)
                kw = self.consent("always", ["gemini"])
                with mock.patch.object(job, "PAID_MODEL_LOCK", enter_after_withdrawal()):
                    self.use(session, f"wait-{step}", step, **kw)
                self.assertEqual(self.to_gemini, [])

    def test_the_screen_is_asked_only_for_a_version_that_used_sources(self):
        def request(session, handler, **body):
            sent = []
            page = object.__new__(web.MeetingsHandlerMixin)
            page._write_json = lambda status, payload, **kw: sent.append((int(status), payload))
            page._meet_identity = lambda: {"id": "alice", "name": "alice"}
            page._meet_backend_or_503 = lambda: self.server
            page._meet_session = lambda backend, sid: session
            page._meet_read_json = lambda limit=None: {"session_id": session.session_id, **body}
            getattr(page, handler)()
            return sent[0]

        for sourced in self.FLAGS:
            session = self.meeting()
            self.question = self.QUESTION
            version = self.version(session, f"asked-{sourced}", sourced)
            self.switch_writer(session)
            for handler, backend_call, body in (
                ("_handle_meet_revise", "submit_revise_job", {"request_text": "고쳐 주세요"}),
                ("_handle_meet_revise", "submit_revise_job", {"request_text": "고쳐 주세요", "base_version": version}),
                ("_handle_meet_review_resume", "submit_review_only_job", {"version": version}),
                ("_handle_meet_answer", "resume_minutes_job",
                 {"job_id": f"asked-{sourced}", "answers": [{"id": "q1", "answer": "금요일"}]}),
            ):
                with self.subTest(sourced=sourced, handler=handler, body=body), \
                        mock.patch.object(self.server, backend_call,
                                          return_value={"ok": True, "job_id": "j", "stage": "queued",
                                                        "session_id": session.session_id}) as call:
                    status, payload = request(session, handler, **body)
                    if sourced:
                        self.assertEqual((status, payload["block"], payload["places"]),
                                         (409, "reference-consent-required", ["gemini"]))
                        call.assert_not_called()
                        request(session, handler, **body,
                                reference_consent={"decision": "once", "places": ["gemini"]})
                        self.assertTrue(rc.still_granted(
                            self.root, call.call_args.kwargs["reference_proof"], ["gemini"]))
                    else:
                        call.assert_called_once()
                        self.assertNotIn("reference_proof", call.call_args.kwargs)

    def test_a_first_draft_needs_no_consent(self):
        session = self.meeting()
        self.switch_writer(session)
        page = object.__new__(web.MeetingsHandlerMixin)
        page._meet_identity = lambda: {"id": "alice"}
        self.assertEqual(page._meet_reference_consent_gate(self.server, session, {}), ({}, None))
        self.author(session, "gemini-first")
        self.assertTrue(self.to_gemini)


class AdminSwitchAcrossWriters(_Meetings):
    WRITERS = {**PLACES, "gemini": ["gemini"]}
    STEPS = ("revise", "review_only", "answer")
    QUESTION = SourcedVersionToAnotherWriter.QUESTION
    use = SourcedVersionToAnotherWriter.use

    def setUp(self):
        super().setUp()
        self.to_gemini, self.with_source = [], []
        for patcher in (
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic-key"}),
            mock.patch.object(desktop_authoring, "write_gemini",
                              lambda key, *args: self.write("gemini", {}, *args)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, tool, env, system, material, send, *, source=None, **kw):
        should_cancel, still_on = send.should_cancel, send.permit.allowed
        if not still_on():
            raise AuthoringError("withdrawn")
        self.with_source.append(source is not None)
        return super().write(tool, env, system, material, send, **kw)

    def admin_sets(self, writer, excerpts):
        item = {"id": writer, "on": True}
        ac.save(self.root, {"default": "spark", "items": [
            item if excerpts is None else {**item, "excerpts": excerpts}]})

    def sourced_meeting(self, name, step, writer):
        session = self.meeting()
        self.question = self.QUESTION if step == "answer" else ""
        self.admin_sets("spark", None)
        self.version(session, name, True)
        session.author_model = writer
        session._save_metadata()
        return session

    def places(self, writer, step):
        return ["codex"] if (writer, step) == ("spark", "review_only") else self.WRITERS[writer]

    def asked_for(self, session, writer, step, confirmed):
        page = object.__new__(web.MeetingsHandlerMixin)
        page._meet_identity = lambda: {"id": "alice"}
        body = {"reference_consent": {"decision": "once", "places": self.places(writer, step)}} if confirmed else {}
        return page._meet_reference_consent_gate(
            self.server, session, body, review_only=step == "review_only",
            base_version=session.minutes_current_version)

    def sent_sources(self):
        return (any(text in material for material in self.sent for text in (self.SOURCED, self.QUESTION))
                or any(self.with_source))

    def clear(self):
        self.body = self.question = ""
        self.sent.clear()
        self.with_source.clear()

    def test_no_sender_checks_the_person_without_the_admin(self):
        source = Path(ac.__file__).parent
        askers = {path.name for path in source.rglob("*.py") if "still_granted(" in path.read_text(encoding="utf-8")}
        self.assertEqual(askers, {"reference_consent.py", "authoring_choices.py"})

    def test_spark_sends_sources_only_when_admin_allows_and_person_confirmed(self):
        self.check_every_setting("spark")

    def test_opus_sends_sources_only_when_admin_allows_and_person_confirmed(self):
        self.check_every_setting("opus")

    def test_gemini_sends_sources_only_when_admin_allows_and_person_confirmed(self):
        self.check_every_setting("gemini")

    def check_every_setting(self, writer):
        for admin, confirmed, step, entry in itertools.product(
                (None, True, False), (False, True), self.STEPS, ("request", "accepted run")):
            with self.subTest(admin=admin, confirmed=confirmed, step=step, entry=entry):
                name = f"{writer}-{admin}-{confirmed}-{step}-{entry[0]}"
                session = self.sourced_meeting(name, step, writer)
                self.admin_sets(writer, admin)
                self.clear()
                if entry == "request":
                    kw, conflict = self.asked_for(session, writer, step, confirmed)
                    self.assertEqual(conflict is not None, admin is not False and not confirmed)
                else:
                    kw, conflict = self.consent("once" if confirmed else "none", self.places(writer, step)), None
                if conflict is None:
                    self.use(session, name, step, **kw)
                self.assertEqual(self.sent_sources(), admin is not False and confirmed)

    def test_writers_without_the_search_tool_follow_the_same_switch(self):
        for writer, admin, confirmed, step in itertools.product(
                PLACES, (None, True, False), (False, True), self.STEPS):
            with self.subTest(writer=writer, admin=admin, confirmed=confirmed, step=step):
                name = f"old-{writer}-{admin}-{confirmed}-{step}"
                session = self.sourced_meeting(name, step, writer)
                self.admin_sets(writer, admin)
                self.clear()
                received = mock.Mock(return_value={"ok": False, "error": "합성 중단", "review_model": "fake/review"})
                with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}), \
                        mock.patch.multiple(self.ai, run=received, resume=received, review=received):
                    self.use(session, name, step, **self.consent(
                        "once" if confirmed else "none", self.places(writer, step)))
                self.assertEqual(self.sent_sources() or received.called, admin is not False and confirmed)

    def test_an_admin_who_turns_it_off_while_the_paid_call_waits_stops_the_send(self):
        for writer, step in itertools.product(self.WRITERS, self.STEPS):
            for turns_off in (False, True):
                with self.subTest(writer=writer, step=step, turns_off=turns_off):
                    name = f"wait-{writer}-{step}-{turns_off}"
                    session = self.sourced_meeting(name, step, writer)
                    self.admin_sets(writer, None)
                    self.clear()

                    @contextmanager
                    def paid_call_lock():
                        self.admin_sets(writer, not turns_off)
                        yield

                    with mock.patch.object(job, "PAID_MODEL_LOCK", paid_call_lock()):
                        self.use(session, name, step, **self.consent("once", self.places(writer, step)))
                    self.assertEqual(self.sent_sources(), not turns_off)


class AnswerWithoutSources(_Switch):
    BODY, QUESTION = "처음 쓴 합성 결정 문장", "언제로 정했나요?"

    def setUp(self):
        super().setUp()
        self.sent, self.ask_again = [], True
        patcher = mock.patch.object(desktop_cli, "write", self.answer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, tool, env, system, material, send, *, source=None, **kw):
        should_cancel, still_on = send.should_cancel, send.permit.allowed
        self.sent.append((source is not None, material))
        if "검토 점검표" in system:
            raise AuthoringError("cli_failed")
        asks = "<<<확인 질문>>>" in system and self.ask_again
        return f"{MINUTES}\n- {self.BODY}\n" + (
            f'\n<<<확인 질문>>>\n[{{"question": "{self.QUESTION}"}}]' if asks else "")

    def resume(self, job_id, **kw):
        self.sent.clear()
        result = self.server.resume_minutes_job(job_id, [{"id": "q1", "answer": "금요일"}], **kw)
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.sent)
        self.assertFalse(any(sourced for sourced, _ in self.sent))
        return self.sent[0][1]

    def test_only_an_answer_to_a_draft_made_without_sources_keeps_the_draft_and_the_question(self):
        for switch in ("spark opus", ""):
            for setup in ("without", "once"):
                with self.subTest(switch=switch, setup=setup), \
                        mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": switch}):
                    if setup == "once" and not switch:
                        continue
                    session = self.meeting()
                    name = f"{setup}-{bool(switch)}"
                    first = self.author(session, name, **self.consent(setup, PLACES["spark"]))
                    self.assertEqual(first["stage"], "awaiting_answer")
                    material = self.resume(name, allow_excerpts=False)
                    kept = setup == "without"
                    self.assertEqual("<기존 회의록>" in material and self.BODY in material, kept)
                    self.assertEqual(self.QUESTION in material, kept)
                    self.assertIn("금요일", material)
                    self.assertIs(job.version_reference_sources(
                        session.session_dir / "minutes", session.minutes_current_version), False)

    def test_an_edited_sourced_draft_is_still_left_out_of_the_answer(self):
        session = self.meeting()
        self.author(session, "edited", **self.consent("once", PLACES["spark"]))
        DerivedVersionsKeepTheirSourceRecord.derive(self, session, "user_edit")
        material = self.resume("edited", allow_excerpts=False)
        self.assertNotIn(self.BODY, material)
        self.assertNotIn(self.QUESTION, material)

    def test_a_sourced_version_registered_after_the_question_is_left_out_of_the_answer(self):
        session = self.meeting()
        self.author(session, "clean", **self.consent("without", PLACES["spark"]))
        index = session.session_dir / "minutes" / "index.json"
        versions = json.loads(index.read_text(encoding="utf-8"))
        for record in versions["versions"]:
            record["trace"]["reference_sources"] = True
        index.write_text(json.dumps(versions, ensure_ascii=False), encoding="utf-8")
        self.assertNotIn(self.BODY, self.resume("clean", allow_excerpts=False))

    def test_a_sourced_question_does_not_come_back_in_a_later_run_without_sources(self):
        session = self.meeting()
        self.author(session, "first", **self.consent("once", PLACES["spark"]))
        self.server._chat(session, "user", "revise_request", f"질문: {self.QUESTION}\n둘째 줄\n답변: 목요일\n\n"
                          "질문: 다른 합성 질문\n답변: 회의실")
        self.assertNotIn("다른 합성 질문", self.resume("first", allow_excerpts=False))
        self.ask_again = False
        version = session.minutes_current_version
        self.sent.clear()
        self.server.job_store.create("later", session.session_id, "minutes", {"kind": "revise"})
        self.server.run_revise_job("later", session.session_id, "제목을 고쳐 주세요", version, allow_excerpts=False)
        self.assertTrue(self.sent)
        for _, material in self.sent:
            self.assertNotIn(self.QUESTION, material)
            self.assertNotIn("다른 합성 질문", material)
            self.assertIn("목요일", material)


class SwitchOffFollowups(_Switch):
    def test_revise_answer_and_review_reach_no_tool_run(self):
        self.asks = True
        asked = self.meeting()
        self.author(asked, "held", **self.consent("once", PLACES["spark"]))
        self.runs = []
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}):
            with mock.patch.object(self.ai, "resume", return_value={"ok": False, "error": "합성 중단"}) as resumed:
                self.server.resume_minutes_job(
                    "held", [{"id": "q1", "answer": "2026-09-16"}], **self.consent("once", PLACES["spark"]))
            resumed.assert_called_once()
            session = self.meeting()
            self.author(session, "base", **self.consent("once", PLACES["spark"]))
            version = session.minutes_current_version
            sha = self.server._version_file_sha(session, version)
            for job_id, kind, run in (
                ("o", "review_only", lambda kw: self.server.run_review_only_job(
                    "o", session.session_id, version, sha, **kw)),
                ("r", "revise", lambda kw: self.server.run_revise_job(
                    "r", session.session_id, "제목을 고쳐 주세요", version, **kw)),
            ):
                self.server.job_store.create(job_id, session.session_id, "minutes", {"kind": kind})
                run(self.consent("once", PLACES["spark"]))
        self.assertEqual(self.runs, [])
        self.assertEqual(list(rc.tickets_dir(self.root).glob("*.json")), [])

    def test_without_sources_answers_without_the_old_sources_questions_or_session(self):
        from realminute.recording import server as recording_server

        session = self.meeting()
        session.project = "합성 사업"
        session._save_metadata()
        self.ai._ask_first = True
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}), \
                mock.patch.object(recording_server, "authoring_reference", return_value="SYNTHETIC-OLD-SOURCE"):
            record = self.author(session, "held-old", **self.consent("once", PLACES["spark"]))
            self.assertEqual(record["stage"], "awaiting_answer")
            attempt = self.server._mcp_attempts["held-old"]
            calls = []

            def write(tool, env, system, material, send, **kw):
                should_cancel, still_on = send.should_cancel, send.permit.allowed
                self.assertIsNone(kw.get("source"))
                calls.append(material)
                return MINUTES

            with mock.patch.object(desktop_cli, "write", write):
                result = self.server.resume_minutes_job(
                    "held-old", [{"id": "q1", "answer": "금요일"}], allow_excerpts=False,
                )
        self.assertEqual(result["stage"], "review_pending")
        self.assertTrue(calls)
        for material in calls:
            self.assertNotIn("SYNTHETIC-OLD-SOURCE", material)
            self.assertNotIn("회의 일시를 알려주세요", material)
            self.assertIn("금요일", material)
        self.assertFalse(attempt.reference.exists())
        self.assertFalse(any(call.get("resume") for call in self.ai.calls))

    def test_no_sources_does_not_reuse_a_version_known_to_have_used_sources(self):
        session = self.meeting()
        self.author(session, "source-base", **self.consent("once", PLACES["spark"]))
        before = len(self.runs)
        self.server.job_store.create("redraft", session.session_id, "minutes", {"kind": "revise"})
        self.server.run_revise_job("redraft", session.session_id, "제목을 고쳐 주세요", 1, allow_excerpts=False)
        self.assertEqual(len(self.runs), before)
        self.assertEqual(self.server.job_store.load("redraft")["stage"], "failed")


class GuestPressFlow(_Switch):
    def test_guest_transcript_is_saved_and_owner_can_author_without_retranscribing(self):
        session = self.meeting()
        session.duration_seconds = 90
        session.owner = "guest1"
        session.prepared_by = {"id": "owner1"}
        session.audio_path.write_bytes(b"synthetic audio")
        session._save_metadata()
        self.server.require_press = True
        self.server.note_record_press(session.session_id, {"sends_to": ["gemini"]})
        transcribed = "합성 회의에서 금요일 일정과 확인할 항목을 논의했습니다. " * 25

        def speech(argv, *args):
            Path(argv[argv.index("--output-md") + 1]).write_text(
                f"# 합성 녹취\n\n## [상세 전사 세그먼트]\n\n**[spk_1] 00:00:00 ~ 00:01:30**\n{transcribed}\n",
                encoding="utf-8")
            Path(argv[argv.index("--output-json") + 1]).write_text(json.dumps({
                "segments": [{"speaker": "spk_1", "start": "00:00:00", "end": "00:01:30",
                              "start_sec": 0, "end_sec": 90, "text": transcribed}],
                "metadata": {"transcribed_language": "ko"},
            }), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        handler = object.__new__(web.MeetingsHandlerMixin)
        handler._meet_identity = lambda: {"id": "guest1", "groups": ["guest"]}
        handler._write_json = lambda *args, **kw: None
        handler._meet_transcribe_blocked = lambda s: None

        def run_guest(backend, session, request, warnings, *, press_kw, **kw):
            backend.job_store.create("guest-transcript", session.session_id, "minutes", request)
            backend.run_minutes_job("guest-transcript", session.session_id, False, None, None,
                                    operation=request["operation"], **press_kw)
            handler._write_json(202, {"ok": True})

        with mock.patch.object(handler, "_meet_queue_transcription", side_effect=run_guest), \
                mock.patch.object(session, "check_transcription_audio"), \
                mock.patch.object(self.server, "check_session_audio"), \
                mock.patch.object(self.server, "_run_transcribe_process", side_effect=speech) as transcribe:
            shown = {"choice": "spark", "sends_to": sorted({*PLACES["spark"], "gemini"})}
            self.assertEqual(handler._meet_guest_minutes(
                self.server, session, {"author_choice": shown}, None), "requested")
            record = self.server.job_store.load("guest-transcript")
            self.assertEqual(record["stage"], "transcript_completed", record)
            self.assertIn(transcribed.strip(), session.bundle_path.read_text(encoding="utf-8"))
            self.assertEqual(self.runs, [])
            owner = object.__new__(web.MeetingsHandlerMixin)
            owner._meet_identity = lambda: {"id": "owner1"}
            with mock.patch.object(web, "_ACCESS", True):
                _, conflict = owner._meet_reference_consent_gate(self.server, session, {})
                self.assertEqual(conflict["block"], "reference-consent-required")
                reference, conflict = owner._meet_reference_consent_gate(self.server, session, {
                    "reference_consent": {"decision": "without", "places": PLACES["spark"]},
                })
                self.assertIsNone(conflict)
            self.server.job_store.create("owner-write", session.session_id, "minutes", {"operation": "author_only"})
            self.server.run_minutes_job("owner-write", session.session_id, False, None, None, operation="author_only",
                                        press={"choice": "spark", "sends_to": PLACES["spark"]}, **reference)
        transcribe.assert_called_once()
        record = self.server.job_store.load("owner-write")
        self.assertIn(record["stage"], ("review_pending", "completed"), record)
        self.assertEqual(self.runs[0], ("opencode", None))


class ReviewDestinations(_Switch):
    def review_with_codex_out_of_quota(self, places):
        session = self.meeting()
        self.out_of_quota = {"codex"}
        self.author(session, "base", **self.consent("once", PLACES["spark"]))
        version = session.minutes_current_version
        self.runs, self.out_of_quota = [], {"codex"}

        self.server.job_store.create("p2", session.session_id, "minutes", {"kind": "review_only"})
        self.server.run_review_only_job(
            "p2", session.session_id, version, self.server._version_file_sha(session, version),
            allow_excerpts=True, reference_proof=rc.make_proof("alice", places, "once"))
        self.assertEqual(self.runs[0], ("codex", "codex"))
        return len(self.runs[1:])

    def test_quota_fallback_stays_inside_the_agreed_places(self):
        self.assertEqual(self.review_with_codex_out_of_quota(["codex"]), 0)

    def test_quota_fallback_runs_when_its_place_is_agreed(self):
        self.assertEqual(self.review_with_codex_out_of_quota(["codex", "opencode"]), 1)

    def test_withdrawal_during_authoring_stops_the_review_send(self):
        session = self.meeting()
        kw = self.consent("always", PLACES["spark"])
        run = self.ai_tool

        def run_then_withdraw(*a, **k):
            result = run(*a, **k)
            rc.set_preferences(self.root, "alice", PLACES["spark"], "ask")
            return result

        with mock.patch.object(desktop_cli, "write", run_then_withdraw):
            self.author(session, "w", **kw)
        self.assertEqual(self.runs, [("opencode", "opencode")])


class HeldTranscriptLanguageChange(_Switch):
    def test_consent_after_409_still_replaces_the_held_job(self):
        session = self.meeting()
        session.audio_path.write_bytes(b"synthetic")
        session.duration_seconds = 60
        session._save_metadata()
        store = self.server.job_store
        store.create("low", session.session_id, "minutes", {"mode": "live"})
        store.update("low", stage="transcript_low")
        ran, sent = [], []
        handler = object.__new__(web.MeetingsHandlerMixin)
        handler.command, handler.path = "POST", "/api/meetings/transcribe"
        handler._write_json = handler._err = lambda status, payload, **k: sent.append((int(status), payload))
        handler._meet_backend_or_503 = lambda: self.server
        handler._meet_identity = lambda: {"id": "alice"}
        handler._meet_guest = lambda: False
        handler._meet_access_level = lambda backend, s: 3
        body = {"session_id": session.session_id, "dry_run": False, "speech_language": "en"}
        with mock.patch.object(web, "MIN_AUDIO_SEC", 0), \
                mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked", lambda s, x: None), \
                mock.patch.object(self.server, "run_minutes_job", lambda **k: ran.append(k["job_id"])):
            handler._handle_meet_transcribe(body=dict(body))
            self.assertEqual((sent[-1][0], session.speech_language), (409, "ko"))
            handler._handle_meet_transcribe(body={
                **body, "reference_consent": {"decision": "once", "places": PLACES["spark"]}})
            deadline = time.monotonic() + 5
            while not ran and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertEqual(sent[-1][0], 202)
        self.assertNotEqual(sent[-1][1]["job_id"], "low")
        self.assertEqual(ran, [sent[-1][1]["job_id"]])
        self.assertEqual(session.speech_language, "en")


if __name__ == "__main__":
    unittest.main()
