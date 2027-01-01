import io
import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

import test_access_rollout as rollout
from realminute import access, job, press, prior_minutes, search_scope, source_writer
from realminute import reference_consent
from realminute.fake_models import FakeReviewRunner
from realminute.recording import pipeline


COMMON = "SYNTH_COMMON_MINUTES"
RESTRICTED = "SYNTH_RESTRICTED_MINUTES"
EXISTING = "SYNTH_EXISTING_MINUTES"
MEMO = "SYNTH_TARGET_MEMO"
MARKERS = (COMMON, RESTRICTED)


class CapturingRunner(FakeReviewRunner):
    def __init__(self):
        super().__init__()
        self.inputs = []

    def run(self, argv, bundle_path, profile, should_cancel=None):
        with job.model_inputs(bundle_path.parent, bundle_path) as work:
            copied = prior_minutes.input_file(work)
            data = copied.read_text() if copied.is_file() else ""
            flags = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "-f"]
            assert copied.is_file() == any(Path(flag).name == copied.name for flag in flags)
            assert MEMO in (work / "inputs" / "memo_raw.txt").read_text()
        used = tuple(marker for marker in MARKERS if marker in data)
        self.inputs.append(("write", used))
        self._minutes_text = FakeReviewRunner()._minutes_raw() + "".join(f"\n- {marker}" for marker in used)
        return super().run(argv, bundle_path, profile, should_cancel=should_cancel)

    def review(self, bundle_path, profile, meeting_meta, source_record, extra_inputs=(), should_cancel=None):
        paths = [Path(source_record["path"]), *(p for p in extra_inputs if p.name == prior_minutes.INPUT_NAME)]
        data = "".join(path.read_text() for path in paths)
        self.inputs.append(("review", tuple(marker for marker in MARKERS if marker in data)))
        return super().review(bundle_path, profile, meeting_meta, source_record, extra_inputs,
                              should_cancel=should_cancel)


class PriorMinutesPublicationTest(rollout.RolloutCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.backend.shutdown)

    def seed_minutes(self, day, marker):
        sid = self.prepare("seojin", title=f"Demo session {day}", meeting_date=f"2026-01-{day}",
                           project="Demo project", project_source="fixed", project_id="p1", author_model="spark")
        session = self.backend.session_manager.get_session(sid)
        session.status = "completed"
        saved = job.save_minutes_version(session.session_dir, f"# Demo meeting\n\n- {marker}\n",
                                         {"title": "Demo meeting"}, f"2026-01-{day}", [], "review_pending")
        session.minutes_current_version = saved["version"]
        session._save_metadata()
        return session

    def grant_reader(self, session, role, **extra):
        return self.request("admin", "POST", "/api/meetings/access", {
            "session_id": session.session_id, "user": rollout.ids("yuna")[0], "role": role, **extra,
        })

    def get_minutes(self, session, version="current"):
        return self.request("yuna", "GET", f"/api/meetings/minutes?session_id={session.session_id}&version={version}")

    def setup_meetings(self):
        access.change_projects(self.root(), lambda data: data["projects"].update(
            {"p1": {"members": rollout.ids(*rollout.STAFF)}}))
        common = self.seed_minutes("01", COMMON)
        restricted = self.seed_minutes("02", RESTRICTED)
        target = self.seed_minutes("03", EXISTING)
        self.assertEqual(200, self.grant_reader(restricted, None)[0])
        self.assertEqual(200, self.grant_reader(target, None)[0])
        target.referenced_meetings = [prior_minutes._reference_id(common.session_id)]
        target._save_metadata()
        return common, restricted, target

    def submit(self, target, consent="once"):
        places = sorted(press.writer_places("spark"))
        status, raw = self.request("seojin", "POST", "/api/meetings/transcribe", {
            "session_id": target.session_id, "dry_run": False, "memo_only": True,
            "force_short": True, "memo_text": MEMO,
            "author_choice": {"choice": "spark", "sends_to": places},
            "reference_consent": {"decision": consent, "places": places},
        })
        self.assertEqual(202, status, raw)
        return json.loads(raw)["job_id"]

    def wait_job(self, target, job_id):
        import time
        deadline = time.monotonic() + 10
        while self.backend.job_runner.session_running(target.session_id) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(self.backend.job_runner.session_running(target.session_id))
        return self.backend.job_store.load(job_id)

    def test_reader_added_while_writer_waits_uses_only_common_minutes(self):
        common, restricted, target = self.setup_meetings()
        original = {p: p.read_bytes() for session in (common, restricted)
                    for p in (session.session_dir / "minutes").rglob("*") if p.is_file()}
        existing_path = target.session_dir / "minutes" / "v1" / "minutes.md"
        existing = existing_path.read_bytes()
        runner = CapturingRunner()
        waiting = threading.Event()
        paid = pipeline.call_paid_model

        def signal(fn, *args, **kwargs):
            if fn == runner.run:
                waiting.set()
            return paid(fn, *args, **kwargs)

        with patch.object(self.backend, "authoring_runner", runner), \
                patch.object(pipeline, "call_paid_model", signal), \
                patch.object(pipeline, "build_review_runner", return_value=runner), \
                patch.object(source_writer, "runner", return_value=runner):
            with job.PAID_MODEL_LOCK:
                job_id = self.submit(target)
                self.assertTrue(waiting.wait(5), self.backend.job_store.load(job_id))
                status, body = self.grant_reader(target, "viewer")
                self.assertEqual((409, "new_viewers"), (status, json.loads(body).get("block")))
                self.assertEqual(200, self.grant_reader(target, "viewer", confirm_viewers=True)[0])
                self.assertEqual(404, self.get_minutes(restricted)[0])
                self.assertEqual(404, self.get_minutes(target, "2")[0])
            self.assertEqual("review_pending", self.wait_job(target, job_id)["stage"])
        self.assertEqual([("write", (COMMON,)), ("review", (COMMON,))], runner.inputs)
        self.assertEqual(original, {path: path.read_bytes() for path in original})
        self.assertEqual(existing, existing_path.read_bytes())
        for version in ("2", "3", "current"):
            status, body = self.get_minutes(target, version)
            self.assertEqual(200, status, body)
            self.assertIn(COMMON, body)
            self.assertNotIn(RESTRICTED, body)

    def watch_run(self, runner, pause, entered, release):
        from contextlib import ExitStack
        from realminute.recording.mcp_attempt import McpAuthoringAttempt

        paid = pipeline.call_paid_model
        publish = McpAuthoringAttempt._prepare_publication

        def wait():
            entered.set()
            if not release.wait(7):
                raise TimeoutError("test did not release authoring")

        def hold_call(fn, *args, **kwargs):
            if pause == "review" and fn == runner.review:
                wait()
            return paid(fn, *args, **kwargs)

        def hold_publication(attempt, *args):
            if pause == "publication_first":
                wait()
            return publish(attempt, *args)

        checks = ExitStack()
        checks.enter_context(patch.object(self.backend, "authoring_runner", runner))
        checks.enter_context(patch.object(pipeline, "call_paid_model", hold_call))
        checks.enter_context(patch.object(pipeline, "build_review_runner", return_value=runner))
        checks.enter_context(patch.object(source_writer, "runner", return_value=runner))
        checks.enter_context(patch.object(McpAuthoringAttempt, "_prepare_publication", hold_publication))
        if pause == "save":
            commit = self.backend._commit_mcp_attempt

            def hold_commit(*args, **kwargs):
                wait()
                return commit(*args, **kwargs)

            checks.enter_context(patch.object(self.backend, "_commit_mcp_attempt", hold_commit))
            checks.enter_context(patch.object(pipeline, "_harvest_review_glossary",
                                              side_effect=AssertionError("work was not published")))
            checks.enter_context(patch.object(pipeline, "_export_authoring_traces",
                                              side_effect=AssertionError("work was not published")))
        if pause == "copy":
            model_inputs = job.model_inputs

            def hold_copy(*args, **kwargs):
                wait()
                return model_inputs(*args, **kwargs)

            checks.enter_context(patch.object(job, "model_inputs", hold_copy))
        return checks

    def test_permission_loss_before_copy_review_or_save_keeps_only_existing_minutes(self):
        for pause in ("copy", "review", "save"):
            with self.subTest(pause=pause):
                common, restricted, target = self.setup_meetings()
                target.audio_path.write_bytes(b"SYNTH_EXISTING_RECORDING")
                attachment = target.save_attachment_stream("demo.txt", io.BytesIO(b"SYNTH_EXISTING_ATTACHMENT"))
                original = {p: p.read_bytes() for session in (common, restricted, target)
                            for p in (session.session_dir / "minutes").rglob("*") if p.is_file()}
                refs = list(target.referenced_meetings)
                runner = CapturingRunner()
                entered, release = threading.Event(), threading.Event()
                with self.watch_run(runner, pause, entered, release):
                    job_id = self.submit(target)
                    try:
                        self.assertTrue(entered.wait(5), self.backend.job_store.load(job_id))
                        inputs = {p: p.read_bytes() for p in (
                            target.audio_path, attachment, target.memo_raw_path, target.bundle_path,
                        )}
                        self.assertEqual(200, self.grant_reader(target, "viewer", confirm_viewers=True)[0])
                        self.assertEqual(404, self.get_minutes(restricted)[0])
                        self.assertEqual(404, self.get_minutes(target, "2")[0])
                        self.assertEqual(404, self.get_minutes(target, "3")[0])
                        self.assertIn(EXISTING, self.get_minutes(target)[1])
                    finally:
                        release.set()
                    record = self.wait_job(target, job_id)
                    self.assertEqual("failed", record["stage"], record)
                    self.assertIn(prior_minutes.AUDIENCE_CHANGED, record["error"])
                    self.assertFalse(record.get("result", {}).get("minutes_versions"))
                    self.assertEqual(refs, target.referenced_meetings)
                    self.assertEqual(1, target.minutes_current_version)
                    self.assertEqual(original, {p: p.read_bytes() for p in original})
                    self.assertEqual(inputs, {p: p.read_bytes() for p in inputs})
                    self.assertFalse(prior_minutes.input_file(target.session_dir).exists())
                    self.assertFalse(list(self.backend._mcp_workspace_root.glob("attempt-*")))
                    self.assertEqual(404, self.get_minutes(target, "2")[0])
                    self.assertEqual(404, self.get_minutes(target, "3")[0])
                    self.assertIn(EXISTING, self.get_minutes(target)[1])
                    self.assertEqual(200, self.get_minutes(target, "1")[0])
                    self.assertNotIn(RESTRICTED, self.get_minutes(target)[1])
                    self.assertEqual({"copy": [], "review": ["write"], "save": ["write", "review"]}[pause],
                                     [phase for phase, _ in runner.inputs])

    def test_review_only_rechecks_prior_readers_before_publication_and_retries(self):
        _, _, target = self.setup_meetings()
        target.bundle_path.write_text('{"segments":[]}')
        index = target.session_dir / "minutes" / "index.json"
        before = index.read_bytes()
        refs = list(target.referenced_meetings)
        runner = FakeReviewRunner(review_text=FakeReviewRunner()._minutes_raw().replace(
            "# 테스트 회의", "# " + target.title))
        calls = []
        review = runner.review

        def review_and_share(*args, extra_inputs, **kwargs):
            paths = [path for path in extra_inputs if path.name == prior_minutes.INPUT_NAME]
            calls.append([path.read_text() for path in paths])
            result = review(*args, extra_inputs=extra_inputs, **kwargs)
            if len(calls) == 1:
                self.assertEqual(200, self.grant_reader(target, "viewer", confirm_viewers=True)[0])
                self.assertEqual(404, self.get_minutes(target, "2")[0])
            return result

        def run(job_id):
            self.backend.job_store.create(job_id, target.session_id, "minutes", {
                "kind": "review_only", "requested_by": {"id": target.owner, "groups": []}})
            self.backend.run_review_only_job(
                job_id, target.session_id, 1, self.backend._version_file_sha(target, 1),
                allow_excerpts=True, reference_proof=reference_consent.make_proof(
                    target.owner, ["opencode", "codex"], "once"))
            return self.backend.job_store.load(job_id)

        with patch.object(runner, "review", review_and_share), patch.object(
                pipeline, "build_review_runner", return_value=runner), patch.object(
                source_writer, "runner", return_value=runner), patch.object(self.backend, "authoring_runner", runner):
            first = run("review")
            self.assertEqual("failed", first["stage"])
            self.assertTrue(first["result"]["inputs_refused"])
            self.assertIn(RESTRICTED, calls[0][0])
            self.assertEqual(before, index.read_bytes())
            self.assertEqual(refs, target.referenced_meetings)
            self.assertEqual(404, self.get_minutes(target, "2")[0])
            self.assertEqual("review_pending", run("retry")["stage"])
            self.assertNotIn(RESTRICTED, calls[1][0])
            self.assertEqual(200, self.get_minutes(target, "2")[0])
            self.assertFalse(list(self.backend._mcp_workspace_root.glob("attempt-*")))

    def test_publication_first_makes_new_readers_confirm_the_saved_versions(self):
        _, _, target = self.setup_meetings()
        target.referenced_meetings = []
        target._save_metadata()
        runner = CapturingRunner()
        entered, release, grant_started, grant_finished = (threading.Event() for _ in range(4))
        replies = []

        def add_reader():
            grant_started.set()
            replies.append(self.grant_reader(target, "viewer"))
            grant_finished.set()

        with self.watch_run(runner, "publication_first", entered, release):
            job_id = self.submit(target)
            grant = threading.Thread(target=add_reader)
            try:
                self.assertTrue(entered.wait(5), self.backend.job_store.load(job_id))
                grant.start()
                self.assertTrue(grant_started.wait(2))
                self.assertFalse(grant_finished.wait(0.1))
                self.assertFalse((target.session_dir / "minutes" / "v2").exists())
            finally:
                release.set()
                if grant.ident is not None:
                    grant.join(5)
            self.assertTrue(grant_finished.is_set())
            self.assertEqual((409, "new_viewers"), (replies[0][0], json.loads(replies[0][1]).get("block")))
            self.assertEqual("review_pending", self.wait_job(target, job_id)["stage"])
            self.assertEqual(404, self.get_minutes(target)[0])
            self.assertEqual(2, len(target.referenced_meetings))
            self.assertEqual(200, self.grant_reader(target, "viewer", confirm_viewers=True)[0])
            self.assertIn(RESTRICTED, self.get_minutes(target)[1])

    def test_without_references_does_not_copy_a_previous_reference_file(self):
        _, _, target = self.setup_meetings()
        stale = prior_minutes.input_file(target.session_dir)
        stale.parent.mkdir(exist_ok=True)
        stale.write_text(RESTRICTED)
        runner = CapturingRunner()
        with self.watch_run(runner, None, threading.Event(), threading.Event()):
            job_id = self.submit(target, consent="without")
            self.assertEqual("review_pending", self.wait_job(target, job_id)["stage"])
        self.assertEqual([("write", ()), ("review", ())], runner.inputs)
        self.assertFalse(stale.exists())

    def test_transitive_source_permission_is_checked_at_publication(self):
        ancestor, direct, target = self.setup_meetings()
        ancestor.meeting_date = "2026-01-04"
        ancestor._save_metadata()
        self.assertEqual(200, self.grant_reader(direct, "viewer", confirm_viewers=True)[0])
        direct.referenced_meetings = [prior_minutes._reference_id(ancestor.session_id)]
        direct._save_metadata()
        runner = CapturingRunner()
        entered, release = threading.Event(), threading.Event()
        with self.watch_run(runner, "save", entered, release):
            job_id = self.submit(target)
            try:
                self.assertTrue(entered.wait(5), self.backend.job_store.load(job_id))
                self.assertEqual(200, self.grant_reader(ancestor, None)[0])
                self.assertEqual(200, self.grant_reader(target, "viewer", confirm_viewers=True)[0])
                self.assertEqual(404, self.get_minutes(ancestor)[0])
                self.assertEqual(200, self.get_minutes(direct)[0])
            finally:
                release.set()
            self.assertEqual("failed", self.wait_job(target, job_id)["stage"])
        self.assertEqual([("write", (RESTRICTED,)), ("review", (RESTRICTED,))], runner.inputs)
        self.assertEqual(404, self.get_minutes(target, "2")[0])
        self.assertIn(EXISTING, self.get_minutes(target)[1])

    def test_an_added_reader_who_can_read_all_sources_does_not_discard_the_run(self):
        _, restricted, target = self.setup_meetings()
        self.assertEqual(200, self.grant_reader(restricted, "viewer")[0])
        runner = CapturingRunner()
        entered, release = threading.Event(), threading.Event()
        with self.watch_run(runner, "review", entered, release):
            job_id = self.submit(target)
            try:
                self.assertTrue(entered.wait(5), self.backend.job_store.load(job_id))
                status, body = self.grant_reader(target, "viewer")
                self.assertEqual((409, "new_viewers"), (status, json.loads(body).get("block")))
                self.assertEqual(404, self.get_minutes(target)[0])
                self.assertEqual(200, self.grant_reader(target, "viewer", confirm_viewers=True)[0])
            finally:
                release.set()
            self.assertEqual("review_pending", self.wait_job(target, job_id)["stage"])
        self.assertEqual([("write", MARKERS), ("review", MARKERS)], runner.inputs)
        self.assertIn(RESTRICTED, self.get_minutes(target)[1])

    def test_resume_refuses_sources_that_no_longer_cover_the_readers(self):
        _, _, target = self.setup_meetings()
        runner = CapturingRunner()
        runner._ask_first = True
        places = sorted(press.writer_places("spark"))
        with self.watch_run(runner, None, threading.Event(), threading.Event()):
            job_id = self.submit(target)
            self.assertEqual("awaiting_answer", self.wait_job(target, job_id)["stage"])
            self.assertEqual(200, self.grant_reader(target, "viewer", confirm_viewers=True)[0])
            status, body = self.request("seojin", "POST", "/api/meetings/answer", {
                "job_id": job_id, "answers": [{"id": "q1", "answer": "Synthetic answer"}],
                "author_choice": {"choice": "spark", "sends_to": places},
                "reference_consent": {"decision": "once", "places": places},
            })
            self.assertEqual(409, status, body)
            self.assertIn(prior_minutes.AUDIENCE_CHANGED, json.loads(body)["error"])
            self.assertEqual("cancelled", self.backend.job_store.load(job_id)["stage"])
        self.assertEqual([("write", MARKERS)], runner.inputs)
        self.assertFalse(list(self.backend._mcp_workspace_root.glob("attempt-*")))
        self.assertNotIn(RESTRICTED, self.get_minutes(target)[1])

    def assert_editor_can_resume(self, with_sources):
        common, restricted, target = self.setup_meetings()
        owner_only = self.seed_minutes("04", "SYNTH_OTHER_MEETING")
        editor = rollout.ids("minho")[0]
        for session, role in ((target, "editor"), (owner_only, None)):
            status, body = self.request("admin", "POST", "/api/meetings/access", {
                "session_id": session.session_id, "user": editor, "role": role, "confirm_viewers": True,
            })
            self.assertEqual(200, status, body)
        if not with_sources:
            for session in (common, restricted):
                session.meeting_date = "2026-02-01"
                session._save_metadata()
        places = sorted(press.writer_places("spark"))
        runner = CapturingRunner()
        runner._ask_first = True
        resumed = []

        def resume(bundle, profile, meta, answers, conversation, *, extra_inputs, **kwargs):
            scope = search_scope.of(bundle.parent)
            with job.model_inputs(bundle.parent, bundle) as work:
                path = prior_minutes.input_file(work)
                text = path.read_text() if path.exists() else ""
                self.assertEqual(path.exists(), any(p.name == prior_minutes.INPUT_NAME for p in extra_inputs))
            resumed.append((conversation, answers[0]["answer"], tuple(m for m in MARKERS if m in text),
                            scope.shows_word([], "learned", [owner_only.session_id])))
            return {"ok": True, "output_files": runner._write_minutes_file(bundle), "questions": []}

        with self.watch_run(runner, None, threading.Event(), threading.Event()), \
                patch.object(runner, "resume", resume):
            job_id = self.submit(target)
            waiting = self.wait_job(target, job_id)
            self.assertEqual("awaiting_answer", waiting["stage"])
            self.assertEqual("fake-sess-1", waiting["result"]["pending_resume"]["opencode_session"])
            target_attempt = self.backend._mcp_attempts[job_id]
            self.assertTrue(search_scope.of(target_attempt.root).shows_word([], "learned", [owner_only.session_id]))
            status, body = self.request("minho", "POST", "/api/meetings/answer", {
                "job_id": job_id, "answers": [{"id": "q1", "answer": "Synthetic answer"}],
                "author_choice": {"choice": "spark", "sends_to": places},
                "reference_consent": {"decision": "once", "places": places},
            })
            self.assertEqual(202, status, body)
            deadline = time.monotonic() + 10
            while job_id in self.backend._mcp_attempts and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertNotIn(job_id, self.backend._mcp_attempts)
            final = self.backend.job_store.load(job_id)
        markers = MARKERS if with_sources else ()
        self.assertEqual([(None, "회의 일시를 알려주세요 → Synthetic answer", markers, False)], resumed)
        self.assertEqual([("write", markers), ("review", markers)], runner.inputs)
        self.assertEqual("review_pending", final["stage"], final.get("error"))
        self.assertEqual([2, 3], final["result"]["minutes_versions"])
        self.assertEqual(3, target.minutes_current_version)

    def test_another_editor_resumes_an_attempt_with_no_prior_minutes(self):
        self.assert_editor_can_resume(with_sources=False)

    def test_another_editor_resumes_with_prior_minutes_all_readers_can_view(self):
        self.assert_editor_can_resume(with_sources=True)
