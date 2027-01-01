from __future__ import annotations

import itertools
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import authoring_choices as ac
from realminute import job, press, reference_consent as rc, web
from realminute.recording import RecordingServer, SessionManager


START_DOMAIN = {
    "press": ("editor", "guest_stop", "none"),
    "ai": ("tools", "no_tools", "none"),
    "admin": (True, False),
    "locked": (True, False),
    "answer": ("once", "always", "refuse", "other_place", "unanswered"),
}


COMMAND = json.dumps([sys.executable, "-c", "pass"])


def _check_table_s(decide_fn):
    bad = []
    seen = set()
    total = 0
    for values in itertools.product(*START_DOMAIN.values()):
        case = dict(zip(START_DOMAIN, values))
        row, out = decide_fn(
            press=case["press"],
            ai=case["ai"],
            admin_excerpts=case["admin"],
            tools_locked=case["locked"],
            answer=case["answer"],
        )
        seen.add(row)
        total += 1
        may_with = (
            case["press"] != "none"
            and case["ai"] == "tools"
            and case["admin"]
            and case["locked"]
            and (case["answer"] == "always" or (case["press"] == "editor" and case["answer"] == "once"))
        )
        if (out == "with") != may_with:
            bad.append((case, row, out, "with-mismatch"))
        if (
            case["press"] == "guest_stop"
            and case["ai"] == "tools"
            and case["admin"]
            and case["locked"]
            and out == "without"
        ):
            bad.append((case, row, out, "guest-without"))
    return bad, seen, total


class TableSLogicCheck(unittest.TestCase):
    def test_all_180_combinations_hold_invariants_and_hit_all_rows(self):
        bad, seen, total = _check_table_s(rc.decide_start)
        self.assertEqual(total, 180)
        self.assertEqual(bad, [])
        self.assertEqual(seen, {f"S{i}" for i in range(1, 9)})

    def test_breaking_each_rule_is_caught_by_invariants(self):
        mutations = {
            "admin": lambda **kw: rc.decide_start(**{**kw, "admin_excerpts": True}),
            "locked": lambda **kw: rc.decide_start(**{**kw, "tools_locked": True}),
            "place": lambda **kw: ("S5", "with") if kw["answer"] == "other_place" and kw["press"] != "none" and kw["ai"] == "tools" and kw["admin_excerpts"] and kw["tools_locked"] else rc.decide_start(**kw),
            "guest_without": lambda **kw: ("S8", "without") if rc.decide_start(**kw) == ("S8", "hold") else rc.decide_start(**kw),
            "guest_answer": lambda **kw: rc.decide_start(**{**kw, "press": "editor"}) if kw["press"] == "guest_stop" else rc.decide_start(**kw),
        }
        for name, broken_fn in mutations.items():
            with self.subTest(mutation=name):
                bad, _, _ = _check_table_s(broken_fn)
                self.assertTrue(bad, f"mutation {name} was not caught")


class ConsentStoreAndTicketSlot(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_store_is_scoped_by_account_and_place(self):
        self.assertEqual(rc.account_preferences(self.root, "alice"), {})
        rc.set_preferences(self.root, "alice", ["opencode"], "always")
        self.assertEqual(rc.account_preferences(self.root, "alice"), {"opencode": "always"})
        self.assertEqual(rc.account_preferences(self.root, "bob"), {})
        self.assertEqual(rc.missing_places(self.root, "alice", ["opencode"]), [])
        self.assertEqual(rc.missing_places(self.root, "alice", ["codex", "opencode"]), ["codex"])
        self.assertEqual(rc.missing_places(self.root, "bob", ["opencode"]), ["opencode"])

    def test_corrupt_store_fails_closed(self):
        (self.root / "reference_consent.json").write_text("{broken json", encoding="utf-8")
        self.assertEqual(rc.account_preferences(self.root, "alice"), {})
        self.assertEqual(rc.missing_places(self.root, "alice", ["opencode"]), ["opencode"])

    def test_an_explicit_no_sources_request_overrides_standing_consent(self):
        rc.set_preferences(self.root, "alice", ["opencode"], "always")
        answer = {"decision": "without", "places": ["opencode"]}
        self.assertEqual(rc.parse_request_answer(self.root, "alice", ["opencode"], answer, is_guest=False),
                         ("refuse", "without"))
        self.assertEqual(rc.parse_request_answer(self.root, "alice", ["opencode"], answer, is_guest=True),
                         ("always", None))

    def test_ticket_requires_proof_and_uses_0700_dir(self):
        self.assertIsNone(rc.issue_ticket(self.root, None, place="opencode", command=COMMAND))
        proof = rc.ConsentProof(
            account_id="alice",
            places=frozenset({"opencode"}),
            source="once",
            granted_at="2026-12-25T00:00:00+00:00",
        )
        self.assertIsNone(rc.issue_ticket(self.root, proof, place="codex", command=COMMAND))
        self.assertIsNone(rc.issue_ticket(self.root, proof, place="opencode", command=""))

        ticket = rc.issue_ticket(self.root, proof, place="opencode", command=COMMAND, ttl_seconds=60)
        self.assertIsNotNone(ticket)
        assert ticket is not None
        self.assertTrue(ticket.is_file())
        self.assertEqual(ticket.parent.stat().st_mode & 0o777, 0o700)
        payload = json.loads(ticket.read_text(encoding="utf-8"))
        self.assertEqual(payload["place"], "opencode")
        self.assertEqual(payload["command"], json.loads(COMMAND))
        self.assertEqual(payload["account_id"], "alice")
        self.assertGreater(payload["expires_at"], 0)

        removed = rc.revoke_account_tickets(self.root, "alice", ["opencode"])
        self.assertEqual(removed, 1)
        self.assertFalse(ticket.exists())

    def test_setting_ask_revokes_active_tickets_for_that_account_and_place(self):
        rc.set_preferences(self.root, "alice", ["opencode", "codex"], "always")
        proof = rc.ConsentProof(
            account_id="alice",
            places=frozenset({"opencode", "codex"}),
            source="always",
            granted_at="2026-12-25T00:00:00+00:00",
        )
        t_open = rc.issue_ticket(self.root, proof, place="opencode", command=COMMAND)
        t_codex = rc.issue_ticket(self.root, proof, place="codex", command=COMMAND)
        assert t_open is not None and t_codex is not None
        rc.set_preferences(self.root, "alice", ["opencode"], "ask")
        self.assertFalse(t_open.exists())
        self.assertTrue(t_codex.exists())
        rc.revoke_all_tickets(self.root)
        self.assertFalse(t_codex.exists())


class WebConsentAndGuestStop(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.backend = RecordingServer("127.0.0.1", 0, self.root, bind=False)
        self.sm = self.backend.session_manager
        self.addCleanup(self.backend.server_close)

    def _make_handler(self, *, who: dict | None = None, guest: bool = False):
        handler = object.__new__(web.MeetingsHandlerMixin)
        handler.command = "POST"
        handler.path = "/api/meetings/transcribe"
        sent = []
        handler._write_json = lambda status, payload, **kw: sent.append((int(status), payload))
        handler._err = lambda status, msg, **kw: sent.append((int(status), {"ok": False, "error": msg}))
        handler._meet_backend_or_503 = lambda: self.backend
        handler._meet_identity = lambda: dict(who or {})
        handler._meet_guest = lambda: guest
        handler._meet_is_admin = lambda: False
        handler._meet_access_level = lambda b, s: 3
        return handler, sent

    def test_authoring_choices_exposes_mcp_writers_and_account_preferences(self):
        handler, sent = self._make_handler(who={"id": "alice", "name": "Alice"})
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": "spark", "MINUTES_MCP_SEARCH_COMMAND": "fake-qw"}):
            rc.set_preferences(self.root, "alice", ["opencode"], "always")
            handler._route_meetings_get("/api/meetings/authoring-choices", {}, None)
        status, payload = sent[0]
        self.assertEqual(status, 200)
        self.assertEqual(payload["mcp_writers"], ["spark"])
        self.assertEqual(payload["reference_consent"], {"opencode": "always"})

    def test_reference_consent_route_updates_for_user_and_blocks_guest(self):
        self.assertIn("/api/meetings/reference-consent", web._ACCESS_WRITE)
        self.assertNotIn("/api/meetings/reference-consent", web._ACCESS_AUTHORING)
        guest_handler, guest_sent = self._make_handler(who={"id": "g1", "groups": ["guest"]}, guest=True)
        guest_handler._meet_read_json = lambda limit=None: {"places": ["opencode"], "mode": "always"}
        guest_handler._handle_meet_reference_consent()
        self.assertEqual(guest_sent[0][0], 403)

        user_handler, user_sent = self._make_handler(who={"id": "alice"})
        user_handler._meet_read_json = lambda limit=None: {"places": ["codex", "opencode"], "mode": "always"}
        user_handler._handle_meet_reference_consent()
        self.assertEqual(user_sent[0][0], 200)
        self.assertEqual(rc.account_preferences(self.root, "alice"), {"codex": "always", "opencode": "always"})

    def test_transcribe_returns_409_without_consent_and_accepts_three_choices(self):
        session = self.sm.create_session(title="테스트", author_model="spark")
        session.audio_path.write_bytes(b"synthetic-audio")
        session.status = "completed"
        session.duration_seconds = 60
        session._save_metadata()

        env = {"MINUTES_MCP_WRITERS": "spark", "MINUTES_MCP_SEARCH_COMMAND": "fake-qw"}
        with mock.patch.dict(os.environ, env), mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                mock.patch.object(job, "MINUTES_RUNNER", "opencode"):
            h1, s1 = self._make_handler(who={"id": "alice"})
            with mock.patch.object(h1, "_meet_queue_transcription") as queue_mock:
                h1._handle_meet_transcribe(body={"session_id": session.session_id, "dry_run": False})
                queue_mock.assert_not_called()
            self.assertEqual(s1[0][0], 409)
            self.assertEqual(s1[0][1]["block"], "reference-consent-required")
            self.assertEqual(s1[0][1]["places"], ["codex", "opencode"])

            h2, s2 = self._make_handler(who={"id": "alice"})
            with mock.patch.object(h2, "_meet_queue_transcription") as queue_mock:
                h2._handle_meet_transcribe(body={
                    "session_id": session.session_id,
                    "dry_run": False,
                    "reference_consent": {"decision": "once", "places": ["opencode"]},
                })
                queue_mock.assert_not_called()
            self.assertEqual(s2[0][0], 409)

            h3, _ = self._make_handler(who={"id": "alice"})
            with mock.patch.object(h3, "_meet_queue_transcription") as queue_mock:
                h3._handle_meet_transcribe(body={
                    "session_id": session.session_id,
                    "dry_run": False,
                    "reference_consent": {"decision": "once", "places": ["codex", "opencode"]},
                })
                queue_mock.assert_called_once()
                ref_kw = queue_mock.call_args.kwargs["reference_kw"]
                self.assertTrue(ref_kw["allow_excerpts"])
                self.assertIsNotNone(ref_kw["reference_proof"])
            self.assertEqual(rc.account_preferences(self.root, "alice"), {})

            h4, _ = self._make_handler(who={"id": "alice"})
            with mock.patch.object(h4, "_meet_queue_transcription") as queue_mock:
                h4._handle_meet_transcribe(body={
                    "session_id": session.session_id,
                    "dry_run": False,
                    "reference_consent": {"decision": "without", "places": ["codex", "opencode"]},
                })
                queue_mock.assert_called_once()
                ref_kw = queue_mock.call_args.kwargs["reference_kw"]
                self.assertFalse(ref_kw["allow_excerpts"])
                self.assertIsNone(ref_kw["reference_proof"])

            h5, _ = self._make_handler(who={"id": "alice"})
            with mock.patch.object(h5, "_meet_queue_transcription") as queue_mock:
                h5._handle_meet_transcribe(body={
                    "session_id": session.session_id,
                    "dry_run": False,
                    "reference_consent": {"decision": "always", "places": ["codex", "opencode"]},
                })
                queue_mock.assert_called_once()
            self.assertEqual(rc.account_preferences(self.root, "alice"), {"codex": "always", "opencode": "always"})

            h6, _ = self._make_handler(who={"id": "alice"})
            with mock.patch.object(h6, "_meet_queue_transcription") as queue_mock:
                h6._handle_meet_transcribe(body={"session_id": session.session_id, "dry_run": False})
                queue_mock.assert_called_once()
                self.assertTrue(queue_mock.call_args.kwargs["reference_kw"]["allow_excerpts"])

            hbob, sbob = self._make_handler(who={"id": "bob"})
            with mock.patch.object(hbob, "_meet_queue_transcription") as queue_mock:
                hbob._handle_meet_transcribe(body={"session_id": session.session_id, "dry_run": False})
                queue_mock.assert_not_called()
            self.assertEqual(sbob[0][0], 409)

    def test_switch_off_still_requires_consent_before_sending_legacy_sources(self):
        session = self.sm.create_session(title="테스트", author_model="spark")
        session.audio_path.write_bytes(b"synthetic-audio")
        session.status = "completed"
        session.duration_seconds = 60
        session._save_metadata()
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": "", "MINUTES_MCP_SEARCH_COMMAND": "fake-qw"}):
            h, s = self._make_handler(who={"id": "alice"})
            with mock.patch.object(h, "_meet_queue_transcription") as queue_mock:
                h._handle_meet_transcribe(body={"session_id": session.session_id, "dry_run": False})
                queue_mock.assert_not_called()
            self.assertEqual(s[0][0], 409)
            self.assertEqual(s[0][1]["block"], "reference-consent-required")

    def test_the_personal_local_backend_keeps_its_existing_authoring_path(self):
        session = self.sm.create_session(title="합성 회의", author_model="spark")
        h, _ = self._make_handler(who={"id": "alice"})
        with mock.patch.object(self.backend, "takes_press", False):
            self.assertEqual(h._meet_reference_consent_gate(self.backend, session, {}), ({}, None))

    def test_admin_excerpts_false_keeps_the_no_sources_choice_with_either_switch(self):
        ac.save(self.root, {"default": "spark", "items": [{"id": "spark", "on": True, "excerpts": False}]})
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": "spark", "MINUTES_MCP_SEARCH_COMMAND": "fake-qw"}):
            choice = ac.resolve(self.root, "spark")
            self.assertIsNotNone(choice)
            assert choice is not None
            self.assertFalse(choice.excerpts)
        with mock.patch.dict(os.environ, {"MINUTES_MCP_WRITERS": ""}):
            self.assertFalse(ac.resolve(self.root, "spark").excerpts)

    def test_guest_stop_follows_table_s_and_leaks_nothing(self):
        session = self.sm.create_session(title="게스트 회의", author_model="spark")
        session.audio_path.write_bytes(b"synthetic-audio")
        session.status = "completed"
        session.duration_seconds = 60
        session.prepared_by = {"id": "owner1", "name": "Owner"}
        session._save_metadata()

        env = {"MINUTES_MCP_WRITERS": "spark", "MINUTES_MCP_SEARCH_COMMAND": "fake-qw"}
        with mock.patch.dict(os.environ, env), mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                mock.patch.object(job, "MINUTES_RUNNER", "opencode"):
            h, _ = self._make_handler(who={"id": "guest1", "groups": ["guest"]}, guest=True)
            captured = []

            def fake_queue(backend, sess, req, warnings, **kw):
                captured.append((req, kw))
                h._write_json(202, {"ok": True})

            with mock.patch.object(h, "_meet_queue_transcription", side_effect=fake_queue):
                res = h._meet_guest_minutes(
                    self.backend,
                    session,
                    {"reference_consent": {"decision": "once", "places": ["codex", "opencode"]}},
                    None,
                )
            self.assertEqual(res, "requested")
            self.assertEqual(captured[0][0]["operation"], "transcript_only")
            self.assertTrue(captured[0][0]["awaiting_reference_consent"])

            rc.set_preferences(self.root, "owner1", ["codex", "opencode"], "always")
            captured.clear()
            with mock.patch.object(h, "_meet_queue_transcription", side_effect=fake_queue):
                res2 = h._meet_guest_minutes(self.backend, session, {}, None)
            self.assertEqual(res2, "requested")
            self.assertNotEqual(captured[0][0].get("operation"), "transcript_only")
            ref_kw = captured[0][1]["reference_kw"]
            self.assertTrue(ref_kw["allow_excerpts"])
            self.assertEqual(ref_kw["reference_proof"].account_id, "owner1")

        leaked = web._guest_reply({
            "ok": True,
            "minutes": "requested",
            "reference_consent": {"opencode": "always"},
            "places": ["codex", "opencode"],
            "mcp_writers": ["spark"],
        })
        self.assertEqual(leaked, {"ok": True, "minutes": "requested"})

    def test_a_guest_stop_press_without_owner_consent_writes_the_transcript_only(self):
        session = self.sm.create_session(title="합성 게스트 회의", author_model="spark")
        session.audio_path.write_bytes(b"synthetic-audio")
        session.status = "completed"
        session.duration_seconds = 60
        session.prepared_by = {"id": "owner1"}
        session._save_metadata()
        self.backend.require_press = True
        handler, _ = self._make_handler(who={"id": "guest1", "groups": ["guest"]}, guest=True)

        def queue(backend, session, request, warnings, **kw):
            self.assertEqual(request["operation"], "transcript_only")
            self.assertIsNone(backend._refusal(session, kw["press_kw"]["press"], write=False, transcribe=True))
            self.assertEqual(kw["reference_kw"], {})
            handler._write_json(202, {"ok": True})

        with mock.patch.object(handler, "_meet_queue_transcription", side_effect=queue) as queued:
            self.backend.note_record_press(session.session_id, {"sends_to": ["gemini"]})
            self.assertEqual(handler._meet_guest_minutes(self.backend, session, {}, None), "skipped")
            shown = {"choice": "spark", "sends_to": sorted(press.writer_places("spark") | {"gemini"})}
            self.assertEqual(handler._meet_guest_minutes(
                self.backend, session, {"author_choice": shown}, None), "requested")
        queued.assert_called_once()

    def test_revise_answer_and_review_resume_require_consent_when_switch_on(self):
        session = self.sm.create_session(title="편집 테스트", author_model="spark")
        session.audio_path.write_bytes(b"synthetic-audio")
        session.status = "completed"
        session._save_metadata()
        job_rec = self.backend.job_store.create("job-answer-1", session.session_id, "minutes", {"mode": "live"})
        self.backend.job_store.update(job_rec["job_id"], stage="awaiting_answer")

        env = {"MINUTES_MCP_WRITERS": "spark", "MINUTES_MCP_SEARCH_COMMAND": "fake-qw"}
        with mock.patch.dict(os.environ, env), mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                mock.patch.object(job, "MINUTES_RUNNER", "opencode"):
            hr, sr = self._make_handler(who={"id": "alice"})
            hr._meet_read_json = lambda limit=None: {
                "session_id": session.session_id, "request_text": "수정해 주세요",
            }
            with mock.patch.object(self.backend, "submit_revise_job") as rev_mock:
                hr._handle_meet_revise()
                rev_mock.assert_not_called()
            self.assertEqual(sr[0][0], 409)
            self.assertEqual(sr[0][1]["block"], "reference-consent-required")
            self.assertEqual(sr[0][1]["places"], ["codex", "opencode"])

            ha, sa = self._make_handler(who={"id": "alice"})
            ha._meet_read_json = lambda limit=None: {
                "job_id": job_rec["job_id"], "answers": [{"id": "q1", "answer": "네"}],
            }
            with mock.patch.object(self.backend, "resume_minutes_job") as res_mock:
                ha._handle_meet_answer()
                res_mock.assert_not_called()
            self.assertEqual(sa[0][0], 409)
            self.assertEqual(sa[0][1]["block"], "reference-consent-required")

            hv, sv = self._make_handler(who={"id": "alice"})
            hv._meet_read_json = lambda limit=None: {"session_id": session.session_id, "version": 1}
            with mock.patch.object(self.backend, "submit_review_only_job") as rev_only_mock:
                hv._handle_meet_review_resume()
                rev_only_mock.assert_not_called()
            self.assertEqual(sv[0][0], 409)
            self.assertEqual(sv[0][1]["block"], "reference-consent-required")
            self.assertEqual(sv[0][1]["places"], ["codex"])

    def test_recording_server_sends_zero_excerpts_without_proof_and_revokes_tickets(self):
        session = self.sm.create_session(title="직접 호출 테스트", author_model="spark")
        session.project = "demo-proj"
        session.project_id = "demo-proj"
        session.project_source = "wiki"
        session._save_metadata()
        session.bundle_path.write_text("# 전사\n발언 내용\n", encoding="utf-8")

        env = {"MINUTES_MCP_WRITERS": "spark", "MINUTES_MCP_SEARCH_COMMAND": "fake-qw"}
        with mock.patch.dict(os.environ, env), mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                mock.patch.object(job, "MINUTES_RUNNER", "opencode"):
            seen_choices = []

            def fake_pipeline(**kw):
                seen_choices.append(kw["choice"])
                return {"ok": True, "minutes_versions": [1], "review_stage": "done"}

            j1 = self.backend.job_store.create("job-direct-1", session.session_id, "minutes", {"mode": "live"})
            with mock.patch("realminute.recording.server.authoring_reference") as ref_mock, \
                    mock.patch("realminute.recording.server.trigger_meeting_pipeline_integration", side_effect=fake_pipeline), \
                    mock.patch("realminute.recording.server.session_inputs_bundle_is_complete", return_value=True):
                self.backend._run_minutes_authoring_phase(
                    j1["job_id"], session, dry_run=False, profile=None, meeting_date=None,
                    output="", transcript_reused=True, memo_only_used=False, mode="live",
                )
                ref_mock.assert_not_called()
            self.assertFalse(seen_choices[-1].excerpts)
            self.assertIsNone(seen_choices[-1].tools)

            proof = rc.make_proof("alice", ["codex", "opencode"], "once")
            j2 = self.backend.job_store.create("job-direct-2", session.session_id, "minutes", {"mode": "live"})
            with mock.patch("realminute.recording.server.authoring_reference") as ref_mock, \
                    mock.patch("realminute.recording.server.trigger_meeting_pipeline_integration", side_effect=fake_pipeline), \
                    mock.patch("realminute.recording.server.session_inputs_bundle_is_complete", return_value=True):
                self.backend._run_minutes_authoring_phase(
                    j2["job_id"], session, dry_run=False, profile=None, meeting_date=None,
                    output="", transcript_reused=True, memo_only_used=False, mode="live",
                    allow_excerpts=True, reference_proof=proof,
                )
                ref_mock.assert_not_called()
            self.assertTrue(seen_choices[-1].excerpts)
            self.assertIs(seen_choices[-1].tools.search_consent, proof)
            self.assertEqual(list(rc.tickets_dir(self.root).glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
