from __future__ import annotations

import json
import time
from unittest import mock

import test_access
import test_authoring_choices
import test_access_rollout as rollout
import realminute.recording.server as server
from realminute import access
from realminute.authoring_choices import Choice

A, B = rollout.ids("seojin", "minho")
OLD = "example-conversation-of-the-first-person"
QUESTIONS = [{"id": "q1", "question": "Which date is meant?"}]
ANSWERS = [{"id": "q1", "answer": "the second"}]


class _Runner:
    def __init__(self):
        self.resumed, self.revised, self.answers = [], [], []

    def resume(self, bundle, profile, meta, answers, conversation, **kwargs):
        self.resumed.append(conversation)
        self.answers.append(answers)
        return {"ok": False, "error": "stop"}

    def revise(self, bundle, profile, meta, message, conversation, **kwargs):
        self.revised.append(conversation)
        return {"ok": False, "error": "stop"}

    def review(self, *args, **kwargs):
        return {"ok": False, "error": "stop"}


class RequesterConversationTest(rollout.RolloutCase):
    def setUp(self):
        super().setUp()
        access.change_projects(self.root(), lambda data: data["projects"].update(p1={"members": [A, B]}))
        self.meeting = self.prepare("seojin", project="Demo project", project_source="fixed", project_id="p1")
        folder = self.root() / self.meeting
        (folder / "minutes" / "v1").mkdir(parents=True)
        (folder / "minutes" / "v1" / "minutes.md").write_text(test_access.MINUTES, encoding="utf-8")
        (folder / "minutes" / "index.json").write_text(json.dumps({"current_version": 1}), encoding="utf-8")
        (folder / "transcription_bundle.json").write_text("{}", encoding="utf-8")
        self.runner = _Runner()
        choice = Choice("example")
        test_authoring_choices.settings(self.root(), "spark", spark={"excerpts": False})
        for patch in (mock.patch.object(server, "runner_for", lambda *a: self.runner),
                      mock.patch.object(server, "writer_for", lambda *a: choice),
                      mock.patch.object(self.backend, "_refusal", lambda *a, **k: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def who(self, account):
        return {"id": account, "groups": []}

    def waiting(self, job_id="w1", asked_by=A):
        self.backend.job_store.create(job_id, self.meeting, "minutes", {"requested_by": self.who(asked_by)})
        self.backend.job_store.update(job_id, stage="awaiting_answer", result={
            "questions": QUESTIONS, "opencode_session": OLD, "pending_resume": {"opencode_session": OLD}})

    def done(self):
        self.backend.job_store.create("w0", self.meeting, "minutes", {"requested_by": self.who(A)})
        self.backend.job_store.update("w0", stage="done", result={"opencode_session": OLD, "minutes_version": 1})

    def post(self, user, path, **body):
        status, raw = self.request(user, "POST", "/api/meetings/" + path, {"session_id": self.meeting, **body})
        self.assertLess(status, 300, raw)
        job_id = json.loads(raw)["job_id"]
        for _ in range(200):
            record = self.backend.job_store.load(job_id)
            if record["stage"] not in ("queued", "running", "transcribed", "authoring"):
                return job_id
            time.sleep(0.05)
        self.fail(f"the job did not end: {record['stage']}")

    def revise(self, user):
        self.post(user, "revise", request_text="shorten it")

    def test_another_persons_answer_starts_a_new_conversation(self):
        self.waiting()
        self.backend.resume_minutes_job("w1", ANSWERS, requester=self.who(B))
        self.assertEqual([None], self.runner.resumed)
        self.assertIn("Which date is meant?", self.runner.answers[0][0]["answer"])

    def test_the_same_person_answers_in_their_own_conversation(self):
        self.waiting()
        self.backend.resume_minutes_job("w1", ANSWERS, requester=self.who(A))
        self.assertEqual([OLD], self.runner.resumed)
        self.assertEqual(ANSWERS, self.runner.answers[0])

    def test_a_failed_answer_leaves_no_conversation_to_the_one_who_answered(self):
        self.waiting()
        self.backend.resume_minutes_job("w1", ANSWERS, requester=self.who(B))
        self.revise("minho")
        self.assertEqual([None], self.runner.revised)

    def test_another_person_does_not_answer_over_the_first_persons_search(self):
        self.backend.job_store.create("w1", self.meeting, "minutes", {"requested_by": self.who(A)})
        self.backend.job_store.update("w1", stage="awaiting_answer", result={
            "questions": QUESTIONS, "mcp_project": "p1", "pending_resume": {}})
        self.backend._mcp_attempts["w1"] = mock.Mock(**{"matches.return_value": True})
        self.addCleanup(self.backend._mcp_attempts.clear)
        result = self.backend.resume_minutes_job("w1", ANSWERS, requester=self.who(B))
        self.assertEqual((False, 409), (result["ok"], result.get("status")), result)
        self.assertEqual([], self.runner.resumed)
        self.assertEqual("awaiting_answer", self.backend.job_store.load("w1")["stage"])

    def test_another_persons_change_starts_a_new_conversation(self):
        self.done()
        self.revise("minho")
        self.assertEqual([None], self.runner.revised)

    def test_the_same_person_changes_it_in_their_own_conversation(self):
        self.done()
        self.revise("seojin")
        self.assertEqual([OLD], self.runner.revised)

    def reviewed_then_answered(self, user, account):
        self.done()
        passed = {"records": [{"version": 1, "files": [], "sha256": "x"}],
                  "review": {"version": 1, "current_version": 1}, "notices": []}
        with mock.patch.object(self.backend, "_reviewable_version_record",
                               lambda *a: ({"version": 1, "files": [], "sha256": "x"}, None, None)), \
             mock.patch.object(self.backend, "_version_file_sha", lambda *a: "x"), \
             mock.patch.object(server, "_run_review_pass", lambda **k: passed), \
             mock.patch.object(server, "read_declared_pending_questions", lambda *a: QUESTIONS):
            job_id = self.post(user, "review/resume", version=1)
        self.backend.resume_minutes_job(job_id, ANSWERS, requester=self.who(account))
        return self.runner.resumed

    def test_another_persons_review_carries_no_conversation(self):
        self.assertEqual([None], self.reviewed_then_answered("minho", B))

    def test_the_same_persons_review_keeps_the_conversation(self):
        self.assertEqual([OLD], self.reviewed_then_answered("seojin", A))
