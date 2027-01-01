"""Smoke tests for realminute.web: a minimal host mixes in MeetingsHandlerMixin and serves the meeting API.

The host here is deliberately small: JSON/HTML writers, no authentication, a recording backend in a
temporary folder. It shows what a host must provide and catches import or routing breakage.
"""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
import uuid
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from realminute import web
from realminute.recording import RecordingServer
from read_fault import unreadable
from reference_consent_fixture import reference_consent_given
from synthetic_gap_audio import synthetic_webm_chunks


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output quiet
        pass

    def _write(self, status, body: bytes, content_type: str, **_kw) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")

    def _write_html(self, status, html: str, **_kw) -> None:
        self._write(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query or "", keep_blank_values=True)
        if self._route_meetings_get(parsed.path, params, parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_POST(self):  # noqa: N802
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_DELETE(self):  # noqa: N802
        if self._route_meetings_delete(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class WebSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_short_recording_returns_a_plain_confirmation_contract(self):
        session = self.prepare(title="Synthetic short recording")
        session.status = "completed"
        session.duration_seconds = 1
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/transcribe",
                                   json.dumps({"session_id": session.session_id}).encode(), headers)
        self.assertEqual(status, 422, raw)
        data = json.loads(raw)
        self.assertEqual(data["block"], "recording-too-short")
        self.assertNotIn("force_short", data["error"])
        self.assertIn("만들까요", data["error"])
        self.assertIsNone(self.backend.job_store.find_active(session.session_id, "minutes"))

    def test_completed_questions_revise_only_the_current_version_and_questions(self):
        from unittest import mock

        session = self.prepare(title="Synthetic question revision")
        session.stop(duration_seconds=180)
        session.minutes_current_version = 2
        session.review_stage = "review_pending"
        question = "Which review date did the team confirm?"
        session.pending_questions = [{"id": "q1", "question": question, "suggested_answer": "Example proposed date"}]
        session._save_metadata()
        prior_job = "example-completed-question-source"
        self.backend.job_store.create(prior_job, session.session_id, "minutes", {})
        self.backend.job_store.update(prior_job, stage="review_pending", result={
            "minutes_version": 2, "questions": session.pending_questions,
        })
        status, raw = self.request("GET", f"/api/meetings/session?id={session.session_id}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["session"]["pending_questions_version"], 2)
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        answers = [{"id": "q1", "question": question, "answer": "Example confirmed date"}]
        def submit(version, items):
            return self.request("POST", "/api/meetings/revise", json.dumps({
                "session_id": session.session_id, "base_version": version, "question_answers": items,
            }), headers)

        reached_runner = threading.Event()
        with mock.patch.object(self.backend, "run_revise_job", side_effect=lambda *_a, **_kw: reached_runner.set()) as run:
            self.assertEqual(submit(1, answers)[0], 409)
            session.minutes_current_version = 3
            self.assertEqual(submit(3, answers)[0], 409)
            session.minutes_current_version = 2
            self.assertEqual(submit(2, [{**answers[0], "question": "Earlier question text"}])[0], 409)
            self.assertEqual(submit(2, [answers[0], answers[0]])[0], 400)
            run.assert_not_called()
            status, raw = submit(2, answers)
            self.assertEqual(status, 202, raw)
            job_id = json.loads(raw)["job_id"]
            self.assertTrue(reached_runner.wait(5))
            text = f"질문: {question}\n답변: Example confirmed date"
            run.assert_called_once_with(job_id, session.session_id, text, 2,
                                        question_answers={"q1": (question, "Example confirmed date")},
                                        allow_excerpts=True, reference_proof=mock.ANY)
            self.assertEqual(submit(2, answers)[0], 409)

        status, raw = self.request("GET", f"/api/meetings/chat?session_id={session.session_id}")
        self.assertEqual(status, 200)
        self.assertEqual([m["text"] for m in json.loads(raw)["messages"] if m["role"] == "user"], [])

    def test_dismissing_completed_questions_keeps_version_and_adds_chat_reply(self):
        from unittest import mock

        session = self.prepare(title="Synthetic completed question dismissal")
        session.stop(duration_seconds=180)
        session.minutes_current_version = 2
        session.review_stage = "review_pending"
        session.pending_questions_version = 2
        session.pending_questions = [{"id": "q1", "question": "Which example date was confirmed?"}]
        session._save_metadata()
        prior_job = "example-question-dismissal-source"
        self.backend.job_store.create(prior_job, session.session_id, "minutes", {})
        self.backend.job_store.update(prior_job, stage="review_pending", result={"minutes_version": 2})

        def dismiss(version):
            return self.request("POST", "/api/meetings/questions/dismiss", json.dumps({
                "session_id": session.session_id, "base_version": version,
            }), {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})

        self.assertEqual(dismiss(True)[0], 400)
        self.assertEqual(dismiss(1)[0], 409)
        with mock.patch("realminute.recording.server.append_chat_message", return_value=None):
            self.assertEqual(dismiss(2)[0], 500)
        self.assertEqual(len(json.loads(session.meta_path.read_text())["pending_questions"]), 1)
        self.assertEqual(dismiss(2)[0], 200)
        self.assertEqual(dismiss(2)[0], 409)
        status, raw = self.request("GET", f"/api/meetings/session?id={session.session_id}")
        self.assertEqual(status, 200)
        stored = json.loads(raw)["session"]
        self.assertEqual(stored["minutes_current_version"], 2)
        self.assertEqual(stored["pending_questions"], [])
        self.assertIsNone(self.backend.job_store.find_active(session.session_id, "minutes"))

        status, raw = self.request("GET", f"/api/meetings/chat?session_id={session.session_id}")
        self.assertEqual(status, 200)
        messages = json.loads(raw)["messages"]
        self.assertTrue(any(m.get("source") == "derived" for m in messages[:-1]))
        self.assertEqual(messages[-1]["role"], "agent")
        self.assertIn("회의록에 반영할 내용", messages[-1]["text"])

    def test_stale_question_revision_leaves_no_user_request_history(self):
        session = self.prepare(title="Synthetic stale question revision")
        session.stop(duration_seconds=180)
        session.minutes_current_version = 3
        minutes = session.session_dir / "minutes"
        minutes.mkdir(exist_ok=True)
        (minutes / "index.json").write_text(json.dumps({"current_version": 3}), encoding="utf-8")
        (minutes / "v3").mkdir()
        (minutes / "v3" / "minutes.md").write_text("# Example new minutes\n", encoding="utf-8")
        for version, message in [(2, "기준 판본"), (3, "확인 질문이 바뀌었습니다")]:
            job_id = f"example-stale-question-revision-{version}"
            self.backend.job_store.create(job_id, session.session_id, "minutes", {})
            self.backend.run_revise_job(job_id, session.session_id, "Example stale answer", version,
                                        question_answers={"q1": ("Example question?", "Example stale answer")})
            job = self.backend.job_store.load(job_id)
            self.assertEqual(job["stage"], "failed")
            self.assertIn(message, job["error"])
        status, raw = self.request("GET", f"/api/meetings/chat?session_id={session.session_id}")
        self.assertEqual(status, 200)
        self.assertFalse(any(m["kind"] == "revise_request" for m in json.loads(raw)["messages"]))

    def test_delete_returns_conflict_while_cancelled_callback_unwinds(self):
        from unittest import mock
        session = self.prepare(title="Synthetic deletion wait")
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        with mock.patch.object(self.backend.session_manager, "_session_running", return_value=True):
            status, raw = self.request("POST", "/api/meetings/delete", json.dumps({
                "session_id": session.session_id, "confirm_title": session.display_title(),
            }).encode(), headers)
        self.assertEqual(status, 409, raw)
        self.assertTrue(session.session_dir.exists())

    def test_context_status_cannot_follow_a_link_outside_the_recordings_root(self):
        session = self.prepare(title="Synthetic context boundary")
        with tempfile.TemporaryDirectory() as outside:
            private = Path(outside) / "synthetic-only.json"
            private.write_text(json.dumps({"sources": {}, "secret": "synthetic-only"}))
            (session.session_dir / "context-status.json").symlink_to(private)
            status, raw = self.request("GET", f"/api/meetings/session?id={session.session_id}")
            self.assertEqual(status, 200)
            self.assertNotIn("context_status", json.loads(raw)["session"])
            self.assertNotIn(b"synthetic-only", raw)

    def test_binary_downloads_work_with_the_documented_body_first_host(self):
        session = self.prepare(title="Synthetic download")
        (session.session_dir / "transcription_bundle.json").write_text(json.dumps({
            "segments": [{"start": 0, "end": 1, "text": "Synthetic transcript."}]}), encoding="utf-8")
        for fmt in ("txt", "srt"):
            status, raw = self.request("GET", f"/api/meetings/transcript/download?session_id={session.session_id}&format={fmt}")
            self.assertEqual(status, 200)
            self.assertIn(b"Synthetic transcript.", raw)
        session.audio_path.write_bytes(b"synthetic-audio")
        status, raw = self.request("GET", f"/api/meetings/audio?session_id={session.session_id}")
        self.assertEqual((status, raw), (200, b"synthetic-audio"))

    def test_paged_list_rows_omit_internal_fields_but_detail_keeps_them(self):
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/start",
                                   json.dumps({"title": "Demo list slimming"}).encode(), headers)
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session"]["session_id"]
        sess = self.backend.session_manager.get_session(sid)
        sess.chunk_index = {str(i): {"len": 10, "sha": "0" * 64} for i in range(50)}
        sess._save_metadata()
        status, raw = self.request("GET", "/api/meetings/sessions?limit=30&offset=0")
        self.assertEqual(status, 200, raw)
        rows = [r for r in json.loads(raw)["sessions"] if r["session_id"] == sid]
        self.assertEqual(len(rows), 1)
        for key in web.LIST_ROW_OMIT:
            self.assertNotIn(key, rows[0])
        for key in ("session_id", "status", "chunks_received", "assembled_seq", "chunk_mode", "index"):
            self.assertIn(key, rows[0])
        status, raw = self.request("GET", f"/api/meetings/session?id={sid}")
        self.assertEqual(status, 200, raw)
        detail = json.loads(raw)["session"]
        commands = ("transcribe_cli", "transcribe_cli_dry_run")
        for key in web.LIST_ROW_OMIT:
            (self.assertNotIn if key in commands else self.assertIn)(key, detail)
        self.assertEqual(len(detail["chunk_index"]), 50)
        # The unparameterised full list is slimmed the same way (#576).
        status, raw = self.request("GET", "/api/meetings/sessions")
        full = [r for r in json.loads(raw)["sessions"] if r["session_id"] == sid][0]
        for key in web.LIST_ROW_OMIT:
            self.assertNotIn(key, full)

    def test_authoring_failure_points_to_rewrite_not_retranscribe(self):
        """#220: with a verified transcript, a failed or restart-cut authoring job says
        "다시 작성" (reuse the transcript) instead of the generic two-way text or "운영자"."""
        from unittest import mock
        from realminute.recording import AUTHORING_RETRY_HINT
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        cases = {
            "no_output": ("스킬 산출 파일 없음 — stdout 텍스트만으로 판본을 저장하지 않음" + AUTHORING_RETRY_HINT, "failed"),
            "restart": ("서버 재시작 전 실행 중이던 작업 — 전사·작성 완료 여부 불명확. "
                        "유료 호출 자동 재실행을 하지 않음. 내용·과금 확인 후 재시도 판단 필요.", "unclear_retry_needed"),
        }
        for name, (error, stage) in cases.items():
            with self.subTest(name=name):
                status, raw = self.request("POST", "/api/meetings/start",
                                           json.dumps({"title": f"Demo {name}"}).encode(), headers)
                sid = json.loads(raw)["session"]["session_id"]
                job = f"job_220_{name}"
                self.backend.job_store.create(job, sid, "minutes", {"kind": "test"})
                self.backend.job_store.update(job, stage=stage, error=error)
                with mock.patch.object(RecordingServer, "_verified_transcript_available", return_value=True), \
                        mock.patch.object(_Host, "_meet_transcribe_blocked", return_value=None):
                    status, raw = self.request(
                        "GET", f"/api/meetings/recovery/status?session_id={sid}&version=current")
                self.assertEqual(status, 200, raw)
                data = json.loads(raw)
                self.assertEqual(data["phase"], "minutes_failed")
                self.assertEqual((data["recoverability"], data["action"]), ("user", "retry_rewrite"))
                detail = data["action_detail"]
                self.assertEqual(detail.count("「다시 작성」"), 1)
                self.assertNotIn("운영자", detail)
                self.assertNotIn("전사 단계(길이 판독", detail)
                # Without a verified transcript the old guidance stays.
                with mock.patch.object(RecordingServer, "_verified_transcript_available", return_value=False), \
                        mock.patch.object(_Host, "_meet_transcribe_blocked", return_value=None):
                    status, raw = self.request(
                        "GET", f"/api/meetings/recovery/status?session_id={sid}&version=current")
                data = json.loads(raw)
                if name == "restart":
                    self.assertEqual(data["action"], "ops")

    def test_failed_job_exposes_cause_fields_without_leaking_stderr(self):
        from unittest import mock
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/start",
                                   json.dumps({"title": "Demo cause"}).encode(), headers)
        sid = json.loads(raw)["session"]["session_id"]
        job = "job_cause_timeout"
        self.backend.job_store.create(job, sid, "minutes", {"kind": "test"})
        self.backend.job_store.update(
            job, stage="failed",
            error="작성 실행 시간 초과 (600s) /home/demo/secret/run.log api_key=abc123456789")
        with mock.patch.object(RecordingServer, "_verified_transcript_available", return_value=True), \
                mock.patch.object(_Host, "_meet_transcribe_blocked", return_value=None):
            status, raw = self.request(
                "GET", f"/api/meetings/recovery/status?session_id={sid}&version=current")
        data = json.loads(raw)
        self.assertEqual(data["fail_code"], "timeout")
        self.assertEqual(data["fail_cause"], "작성이 시간 안에 끝나지 않았습니다.")
        self.assertEqual(data["fail_hint"], "다시 작성을 누르세요.")
        self.assertNotIn("/home/demo", data["fail_detail"])
        self.assertNotIn("abc123456789", data["fail_detail"])
        self.assertIn("action_detail", data)  # old field stays
        status, raw = self.request("GET", f"/api/meetings/job?job_id={job}")
        self.assertEqual(json.loads(raw)["job"]["fail_code"], "timeout")

    def test_slim_list_rows_does_not_mutate_input(self):
        row = {"session_id": "x", "chunk_index": {"0": {}}}
        out = web.slim_list_rows([row, "odd"])
        self.assertEqual(out, [{"session_id": "x"}, "odd"])
        self.assertIn("chunk_index", row)

    def test_spoken_languages_survive_start_upload_and_retry(self):
        from unittest.mock import patch
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/start", json.dumps({
            "title": "Demo meeting", "speech_language": "ru-uz-ko",
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session"]["session_id"]
        sess = self.backend.session_manager.get_session(sid)
        self.assertEqual(sess.speech_language, "ko-uz-ru")
        loaded = self.backend.session_manager._load_session_dir(sess.session_dir)
        self.assertEqual(loaded.speech_language, "ko-uz-ru")
        sess.status = "completed"
        sess.audio_path.write_bytes(b"synthetic audio")
        sess._save_metadata()
        with patch.object(sess, "verify_effective_audio", return_value={"ok": True}), \
                patch.object(self.backend.job_runner, "submit", return_value=(
                    {"job_id": "demo-job", "stage": "queued"}, True)) as submit:
            status, raw = self.request("POST", "/api/meetings/transcribe", json.dumps({
                "session_id": sid, "speech_language": "uz", "reuse_transcript": False,
                "force_short": True, "dry_run": False,
            }).encode(), headers)
        self.assertEqual(status, 202, raw)
        self.assertEqual(sess.speech_language, "uz")
        self.assertEqual(submit.call_args.args[2]["speech_language"], "uz")
        self.assertFalse(submit.call_args.args[2]["reuse_transcript"])
        status, raw = self.request("POST", "/api/meetings/upload?title=Demo&speech_language=ko-uz",
                                   b"synthetic audio", {**headers, "Content-Type": "audio/webm"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["session"]["speech_language"], "ko-uz")
        for path in ("/api/meetings/start", "/api/meetings/transcribe"):
            status, raw = self.request("POST", path, json.dumps({
                "session_id": sid, "title": "Demo", "speech_language": "ko-xx", "force_short": True,
            }).encode(), headers)
            self.assertEqual(status, 400, raw)
        self.assertEqual(sess.speech_language, "uz")

    def test_cut_off_body_is_not_stored(self):
        import socket
        status, raw = self.request("POST", "/api/meetings/start", json.dumps({"title": "Cut"}).encode(),
                                   {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        sess = self.backend.session_manager.get_session(json.loads(raw)["session"]["session_id"])
        before = len(self.backend.session_manager.list_sessions())
        for path in ("/api/meetings/upload?title=Cut", f"/api/meetings/chunk?session_id={sess.session_id}&seq=0"):
            with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as sock:
                sock.sendall((f"POST {path} HTTP/1.1\r\nHost: x\r\n"
                              "X-Requested-With: XMLHttpRequest\r\n"
                              "Content-Type: application/octet-stream\r\n"
                              "Content-Length: 1000\r\n\r\n").encode() + b"a" * 100)
                sock.shutdown(socket.SHUT_WR)
                reply = sock.makefile("rb").read().decode("utf-8", "replace")
            self.assertIn(" 408 ", reply.splitlines()[0], reply)
            self.assertIn("body-incomplete", reply)
        self.assertEqual(len(self.backend.session_manager.list_sessions()), before)
        self.assertEqual(sess.bytes_written, 0)

    def test_uploaded_staging_shaped_attachment_survives_restart(self):
        import io
        import os
        import time
        from unittest.mock import patch
        from realminute.recording import SessionManager

        session = self.backend.session_manager.create_session(
            title="Staging-shaped attachment", project="demo")
        filename = ".report.pdf.deadbeef1234567890abcdef12345678.part"
        content = b"synthetic completed attachment"
        status, raw = self.request(
            "POST", f"/api/meetings/attachment?session_id={session.session_id}&filename={filename}",
            body=content,
            headers={"Content-Type": "application/octet-stream",
                     "X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["bytes_written"], len(content))
        self.assertEqual(payload["attachment_id"], f"inputs/attachments/{filename}")
        completed = session.session_dir / payload["attachment_id"]
        self.assertEqual(completed.read_bytes(), content)

        sweep_base = Path(self.tmp.name) / "orphan-sweep"
        sweep_manager = SessionManager(base_dir=sweep_base)
        sweep_session = sweep_manager.create_session(title="Orphan sweep", project="demo")
        path_replace = Path.replace

        def interrupt_stage(source, target):
            if source.parent == sweep_session.attachment_staging_dir:
                raise SystemExit("interrupted upload")
            return path_replace(source, target)

        with patch.object(Path, "replace", new=interrupt_stage):
            with self.assertRaises(SystemExit):
                sweep_session.save_attachment_stream("orphan.pdf", io.BytesIO(b"synthetic orphan"))
        stages = list(sweep_session.attachment_staging_dir.iterdir())
        self.assertEqual(len(stages), 1)
        orphan = stages[0]
        legacy = session.attachments_dir / ".legacy.pdf.deadbeef1234567890abcdef12345678.part"
        legacy.write_bytes(b"synthetic existing attachment")
        old = time.time() - 25 * 3600
        with patch("realminute.recording.server.sweep_orphan_upload_temps", return_value=0):
            for path in (completed, legacy, orphan):
                os.utime(path, (old, old))
            restarted = SessionManager(base_dir=self.backend.session_manager.base_dir)
        restored = restarted.get_session(session.session_id)
        self.assertIsNotNone(restored)
        self.assertEqual((restored.attachments_dir / filename).read_bytes(), content)
        self.assertEqual(legacy.read_bytes(), b"synthetic existing attachment")
        restarted_sweep = SessionManager(base_dir=sweep_base)
        self.assertFalse(orphan.exists())
        self.assertEqual(restarted_sweep.orphan_temps_swept, 1)

    def test_concurrent_attachment_uploads_hold_the_file_cap(self):
        """#380: two uploads racing the 10-file count check must not both stick.

        The count check runs before the (slow) body stream, so without a
        post-save recheck both racers pass and the session ends up over the
        cap. The barrier gates both racers inside save_attachment_stream, so
        both have passed the pre-check before either commits.
        """
        import threading
        from unittest import mock
        from realminute.recording import ATTACHMENT_IDS_MAX, RecordingSession

        session = self.backend.session_manager.create_session(
            title="Attachment race cap", project="demo")

        def upload(name):
            return self.request(
                "POST",
                f"/api/meetings/attachment?session_id={session.session_id}&filename={name}",
                body=b"x" * 1024,
                headers={"Content-Type": "application/octet-stream",
                         "X-Requested-With": "XMLHttpRequest"})

        for i in range(ATTACHMENT_IDS_MAX - 1):
            status, raw = upload(f"file{i}.txt")
            self.assertEqual(status, 200, raw)

        real_save = RecordingSession.save_attachment_stream
        barrier = threading.Barrier(2)

        def gated(self, filename, reader, *args, **kwargs):
            barrier.wait(timeout=10)
            return real_save(self, filename, reader, *args, **kwargs)

        results = {}
        with mock.patch.object(RecordingSession, "save_attachment_stream", gated):
            def worker(name):
                results[name] = upload(name)

            threads = [threading.Thread(target=worker, args=(f"race{i}.bin",))
                       for i in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        for thread in threads:
            self.assertFalse(thread.is_alive())
        statuses = sorted(status for status, _raw in results.values())
        count, _total = session.attachments_usage()
        # Exactly one racer fits; the other is refused before its file is ever committed.
        self.assertEqual(statuses, [200, 400])
        self.assertEqual(count, ATTACHMENT_IDS_MAX)
        self.assertEqual(len(session.list_attachments()), ATTACHMENT_IDS_MAX)

    def test_save_attachment_stream_never_commits_past_max_files(self):
        """#380: the cap is decided under the session lock, so an over-cap file is not even briefly
        visible in the attachments folder (authoring reads every file there)."""
        from realminute.recording import AttachmentLimitError

        session = self.backend.session_manager.create_session(title="Cap at commit", project="demo")
        for i in range(3):
            session.save_attachment_stream(f"f{i}.txt", io.BytesIO(b"x").read, max_files=3)
        before = sorted(session.list_attachments())
        with self.assertRaises(AttachmentLimitError):
            session.save_attachment_stream("extra.txt", io.BytesIO(b"x").read, max_files=3)
        self.assertEqual(sorted(session.list_attachments()), before)
        self.assertEqual(list(session.attachment_staging_dir.glob("*.part")), [])

    def test_session_list_starts_empty(self):
        status, body = self.request("GET", "/api/meetings/sessions")
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["ok"])

    def test_profile_options_come_from_the_job_module(self):
        from realminute.job import profile_options
        status, body = self.request("GET", "/api/meetings/profile-options")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), json.loads(json.dumps(profile_options())))

    def test_project_list_uses_the_host_hook(self):
        saved = web._LIST_PROJECTS
        try:
            web.configure(list_projects=lambda: [{"id": "demo", "label": "Demo project"}])
            status, body = self.request("GET", "/api/meetings/projects")
        finally:
            web._LIST_PROJECTS = saved
        self.assertEqual(json.loads(body)["projects"], [{"id": "demo", "label": "Demo project"}])

    def test_minutes_edit_without_hwpx_repo_root_still_saves(self):
        """#324: a minimal host omits web.configure(repo_root=...). A changed
        POST to /api/meetings/minutes/edit must commit the new version and
        answer ok instead of failing with 500 after the save."""
        from test_recording import (
            FakeAuthoringRunner, MockTranscription, VALID_MINUTES_A,
            trigger_meeting_pipeline_integration,
        )
        saved_root = web.REPO_ROOT
        web.REPO_ROOT = None
        try:
            session = self.backend.session_manager.create_session(title="edit without hwpx")
            session.add_note(seconds=10.0, text="budget")
            session.stop(duration_seconds=60.0)
            with MockTranscription():
                trigger_meeting_pipeline_integration(
                    session=session, transcription_output="x", dry_run=False,
                    authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A),
                )
            v1 = (Path(session.session_dir) / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            changed = v1.replace("A 결정", "A 결정(edited)", 1)
            self.assertNotEqual(changed, v1)
            headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
            status, raw = self.request(
                "POST", "/api/meetings/minutes/edit",
                json.dumps({"session_id": session.session_id, "base_version": 1,
                            "minutes": changed,
                            "hwpx_template": "meeting_public_kr_v3"}).encode("utf-8"),
                headers)
            self.assertEqual(status, 200, raw)
            payload = json.loads(raw)
            self.assertTrue(payload.get("ok"), payload)
            self.assertEqual(payload.get("version"), 2, payload)
            self.assertEqual(payload.get("hwpx"), [], payload)
            v2 = (Path(session.session_dir) / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8")
            self.assertIn("A 결정(edited)", v2)
            # A follow-up save against the new base recovers instead of conflicting.
            again = v2.replace("A 결정(edited)", "A 결정(edited twice)", 1)
            status, raw = self.request(
                "POST", "/api/meetings/minutes/edit",
                json.dumps({"session_id": session.session_id, "base_version": 2,
                            "minutes": again}).encode("utf-8"),
                headers)
            self.assertEqual(status, 200, raw)
            self.assertTrue(json.loads(raw).get("ok"), raw)
            self.assertEqual(json.loads(raw).get("version"), 3, raw)
        finally:
            web.REPO_ROOT = saved_root

    def test_minutes_edit_commits_before_separate_hwpx_failure(self):
        from unittest import mock
        from realminute.job import save_user_edit_version
        from realminute.recording import SessionManager
        from test_recording import VALID_MINUTES_A

        session = self.backend.session_manager.create_session(title="Demo async edit")
        session.stop(duration_seconds=60.0)
        base = save_user_edit_version(session.session_dir, VALID_MINUTES_A, {"version": 0})
        session.minutes_current_version = base["version"]
        session._save_metadata()
        changed = VALID_MINUTES_A.replace("A 결정", "A 결정(edited asynchronously)", 1)
        self.assertNotEqual(changed, VALID_MINUTES_A)
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        request = {"session_id": session.session_id, "base_version": base["version"],
                   "minutes": changed, "hwpx_template": "meeting_public_kr_v3"}
        # A configured host used to render the selected template inside this save request.
        with mock.patch.object(web, "REPO_ROOT", Path(self.tmp.name)), mock.patch.object(
                web.MeetingsHandlerMixin, "_meet_hwpx_render",
                side_effect=AssertionError("save must not wait for the renderer")) as render:
            status, raw = self.request("POST", "/api/meetings/minutes/edit",
                                       json.dumps(request).encode("utf-8"), headers)
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["version"], 2, payload)
        self.assertEqual(payload["hwpx"], [], payload)
        render.assert_not_called()
        # The HTTP conflict carries the actual saved bytes, not just a new base number.
        status, raw = self.request("POST", "/api/meetings/minutes/edit",
                                   json.dumps(request).encode("utf-8"), headers)
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)["current_version"], 2)
        self.assertEqual(json.loads(raw)["current_minutes"], changed)
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_hwpx_render", return_value=(
                HTTPStatus.OK, {"ok": False, "error": "Synthetic renderer failure",
                                "log": "Synthetic renderer log"})) as render:
            status, raw = self.request("POST", "/api/meetings/hwpx/render", json.dumps({
                "session_id": session.session_id, "version": 2,
                "template": "meeting_public_kr_v3"}).encode("utf-8"), headers)
        self.assertEqual(status, 200, raw)
        self.assertFalse(json.loads(raw)["ok"], raw)
        render.assert_called_once()
        restored = SessionManager(base_dir=self.backend.session_manager.base_dir).get_session(session.session_id)
        self.assertIsNotNone(restored)
        self.assertEqual(restored.minutes_current_version, 2)
        minutes_dir = Path(restored.session_dir) / "minutes"
        self.assertEqual((minutes_dir / "v2" / "minutes.md").read_text(encoding="utf-8"), changed)
        self.assertEqual(json.loads((minutes_dir / "index.json").read_text(encoding="utf-8"))["current_version"], 2)

    def test_recovered_private_save_preserves_peers_and_reseeds_the_next_empty_room(self):
        import base64
        from unittest import mock
        from realminute import live
        from realminute.job import save_user_edit_version
        from realminute.recording import SessionManager
        from test_recording import VALID_MINUTES_A

        class Screen:
            name = "Demo editor"
            closed = False

            def __init__(self):
                self.rooms = set()
                self.messages = []

            def send(self, message):
                self.messages.append(message)
                return True

        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        for active_peer, private_flag in ((False, {"shared_edit": False}), (True, {})):
            with self.subTest(active_peer=active_peer):
                session = self.backend.session_manager.create_session(
                    title="Demo recovery room", agenda="Review synthetic output", meeting_purpose="cooperation")
                session.stop(duration_seconds=60.0)
                base = save_user_edit_version(session.session_dir, VALID_MINUTES_A, {
                    "version": 0, "meeting_purpose": "cooperation", "meeting_purpose_mode": "manual"})
                session.minutes_current_version = base["version"]
                session._save_metadata()
                sid = session.session_id
                minutes_dir = Path(session.session_dir) / "minutes"
                hub = live.Hub()
                hub.resolve = lambda key: (session.session_dir, json.loads(
                    (minutes_dir / "index.json").read_text(encoding="utf-8"))["current_version"], {}) if key == sid else None
                editor, peer = Screen(), Screen()
                hub.join(editor, sid)
                # The server stores opaque updates; use its actual append, reload and join paths.
                wire = base64.b64encode(b"synthetic opaque shared draft").decode("ascii")
                hub.handle(editor, {"t": "edit.update", "sid": sid, "u": wire})
                if active_peer:
                    hub.join(peer, sid)
                newest = VALID_MINUTES_A.replace("A 결정", "A 결정(new base)", 1)
                moved = self.backend.backfill_user_edit(sid, 1, newest)
                self.assertTrue(moved["ok"], moved)
                corrected = VALID_MINUTES_A.replace("A 결정", "A 결정(corrected recovery)", 1)
                with mock.patch.object(live, "HUB", hub):
                    status, raw = self.request("POST", "/api/meetings/minutes/edit", json.dumps({
                        "session_id": sid, "base_version": 1, "minutes": corrected, "shared_edit": True,
                    }).encode(), headers)
                    self.assertEqual(status, 409, raw)
                    self.assertEqual(json.loads(raw)["current_minutes"], newest)
                    hub.leave(editor, sid)
                    # A reopened browser draft is private, including clients omitting the optional flag.
                    status, raw = self.request("POST", "/api/meetings/minutes/edit", json.dumps({
                        "session_id": sid, "base_version": 2, "minutes": corrected, **private_flag,
                    }).encode(), headers)
                    self.assertEqual(status, 200, raw)
                    self.assertEqual(json.loads(raw)["version"], 3)
                    self.assertEqual((minutes_dir / "v3" / "minutes.md").read_text(encoding="utf-8"), corrected)
                    # Main's agenda and purpose metadata survive the conflict/recovery save unchanged.
                    restored = SessionManager(self.backend.session_manager.base_dir).get_session(sid)
                    self.assertEqual((restored.agenda, restored.meeting_purpose), ("Review synthetic output", "cooperation"))
                    meta = json.loads((minutes_dir / "v3" / "meta.json").read_text(encoding="utf-8"))
                    index = json.loads((minutes_dir / "index.json").read_text(encoding="utf-8"))
                    record = next(v for v in index["versions"] if v["version"] == 3)
                    for saved in (meta, record):
                        self.assertEqual((saved["meeting_purpose"], saved["meeting_purpose_mode"]), ("cooperation", "manual"))
                    with mock.patch.object(web.MeetingsHandlerMixin, "_meet_hwpx_render", return_value=(
                            HTTPStatus.OK, {"ok": True})) as render:
                        status, raw = self.request("POST", "/api/meetings/hwpx/render", json.dumps({
                            "session_id": sid, "version": 3, "template": "meeting_agenda_kr_v1",
                        }).encode(), headers)
                    self.assertEqual(status, 200, raw)
                    render.assert_called_once()
                    self.assertEqual(render.call_args.args[2], 3)
                    self.assertEqual(render.call_args.args[3].read_text(encoding="utf-8"), corrected)
                    self.assertEqual(render.call_args.args[4], "meeting_agenda_kr_v1")
                    room = hub.rooms[sid]
                    self.assertEqual((room.base, room.updates, room.members), (3, [], []))
                    reloaded = live.Room(sid, session.session_dir)
                    self.assertEqual((reloaded.base, reloaded.updates), (3, []))
                    if active_peer:
                        self.assertNotIn(peer, room.members)
                        self.assertNotIn(sid, peer.rooms)
                        self.assertTrue(any(m["t"] == "edit.reset" for m in peer.messages))
                        self.assertFalse(any(m["t"] == "edit.saved" for m in peer.messages))
                        status, raw = self.request("POST", "/api/meetings/minutes/edit", json.dumps({
                            "session_id": sid, "base_version": 1, "minutes": newest, "shared_edit": True,
                        }).encode(), headers)
                        self.assertEqual(status, 409, raw)
                        self.assertEqual(json.loads(raw)["current_minutes"], corrected)
                        self.assertEqual(room.updates, [])
                        hub.handle(peer, {"t": "edit.update", "sid": sid, "u": wire})
                        self.assertEqual(room.updates, [])
                        hub.leave(peer, sid)
                    # Reload the actual persisted bytes before another editor joins the now-empty room.
                    hub.rooms[sid] = reloaded
                    next_editor = Screen()
                    hub.join(next_editor, sid)
                    state = next(m for m in next_editor.messages if m["t"] == "edit.state")
                    self.assertEqual((state["base"], state["updates"], state["seed"]), (3, [], True))
                    self.assertEqual(state["recoveries"], [{"id": "edit-1", "base": 1, "updates": [wire]}])
                    archive = Path(session.session_dir) / "collab" / "edit-1.jsonl"
                    archived = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual([line["u"] for line in archived if "u" in line], [wire])
                    # Shared saves still advance the room and notify its members.
                    hub.handle(next_editor, {"t": "edit.update", "sid": sid, "u": wire})
                    shared_text = corrected.replace("corrected recovery", "shared follow-up", 1)
                    status, raw = self.request("POST", "/api/meetings/minutes/edit", json.dumps({
                        "session_id": sid, "base_version": 3, "minutes": shared_text, "shared_edit": True,
                    }).encode(), headers)
                    self.assertEqual(status, 200, raw)
                    self.assertEqual(hub.rooms[sid].base, 4)
                    self.assertEqual(next_editor.messages[-1]["t"], "edit.saved")
                    self.assertEqual(next_editor.messages[-1]["version"], 4)

    def test_unknown_paths_fall_through_to_the_host(self):
        status, _ = self.request("GET", "/not-meetings")
        self.assertEqual(status, 404)

    def test_write_without_csrf_header_is_rejected(self):
        status, _ = self.request("POST", "/api/meetings/start", body=b"{}",
                                 headers={"Content-Type": "application/json"})
        self.assertIn(status, (400, 403))

    def _meet_chunk(self, sid, seq, data):
        status, body = self.request(
            "POST", f"/api/meetings/chunk?session_id={sid}&seq={seq}",
            body=data,
            headers={"Content-Type": "application/octet-stream",
                     "X-Requested-With": "XMLHttpRequest"})
        return status, json.loads(body)

    def test_meet_chunk_after_auto_stop_recovers_and_finalizes(self):
        """2026-10-11 (#50 재검토): 자동 종료 중 미결 조각은 복구 수신돼
        마침이 확정돼야 한다. 실제 공유 세션 구현으로 재현한다."""
        import datetime
        from unittest import mock
        backend = self.backend
        session = backend.session_manager.create_session(title="auto-recover")
        sid = session.session_id
        first = b"RIFF" + b"\x00" * 20
        status, payload = self._meet_chunk(sid, 0, first)
        self.assertEqual(status, 200, payload)
        # seq 1 업로드 중에 서버 자동 종료가 끼어든다.
        past = datetime.datetime.now() - datetime.timedelta(seconds=30)
        session.created_at = past
        session.recording_started_at = past.isoformat()
        with mock.patch("realminute.recording.RECORDING_AUTO_STOP_SEC", 5):
            self.assertTrue(session.auto_stop_if_overdue())
        self.assertEqual(session.stop_reason, "auto")
        # 미수신 번호는 복구 수신된다: 200이지 chunk-conflict가 아니다.
        late = b"LATE" + b"\x02" * 20
        status, payload = self._meet_chunk(sid, 1, late)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(session.audio_path.read_bytes(), first + late)
        # 진짜 해시 충돌은 여전히 chunk-conflict로 구분된다.
        status, payload = self._meet_chunk(sid, 1, b"OTHER" + b"\x03" * 19)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload.get("block"), "chunk-conflict", payload)
        # 사용자 마침이 게이트를 닫는다: 전부 수신됐으므로 확정된다.
        status, body = self.request(
            "POST", "/api/meetings/stop",
            body=json.dumps({"session_id": sid, "chunk_total": 2,
                             "chunk_produced": 2,
                             "duration_seconds": 10.0}).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "X-Requested-With": "XMLHttpRequest"})
        payload = json.loads(body)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)

    def test_meet_chunk_auto_stops_an_overdue_recording(self):
        """#183 item 4: the meetings chunk path must enforce the 4h auto stop,
        like the legacy recording path does. An overdue session ends on chunk
        receipt instead of recording silently on."""
        import datetime
        from realminute.recording import RECORDING_AUTO_STOP_SEC
        session = self.backend.session_manager.create_session(title="overdue-demo")
        sid = session.session_id
        past = datetime.datetime.now() - datetime.timedelta(
            seconds=RECORDING_AUTO_STOP_SEC + 60)
        session.created_at = past
        session.recording_started_at = past.isoformat()
        session._save_metadata()
        status, payload = self._meet_chunk(sid, 0, b"RIFF" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("auto_stopped"), payload)
        self.assertEqual(session.status, "completed")
        self.assertEqual(session.stop_reason, "auto")

    def test_stop_names_the_fields_it_did_not_save(self):
        """마침 경고는 저장하지 못한 칸 이름을 함께 준다. 화면은 그 칸만 다시 저장한다."""
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        session = self.backend.session_manager.create_session(title="warned fields")
        sid = session.session_id
        status, payload = self._meet_chunk(sid, 0, b"RIFF" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        status, raw = self.request("POST", "/api/meetings/stop", json.dumps({
            "session_id": sid, "chunk_total": 1, "chunk_produced": 1, "duration_seconds": 5.0,
            "memo_blocks": "not a list", "participants_text": "Demo Co: Jiho",
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertEqual(payload.get("warning_fields"), ["memo_blocks"], payload)
        self.assertEqual(len(payload.get("warnings") or []), 1, payload)

    def test_start_and_stop_keep_microphone_clues(self):
        """녹음 기기의 마이크 정보(시작)와 녹음 중 경고 기록(마침)을 회의에 남긴다."""
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/start", json.dumps({
            "title": "Mic demo",
            "mic_info": {"label": "Demo USB Mic", "device_count": 2, "muted": False,
                         "ready_state": "live", "settings": {"sample_rate": 48000}, "extra": "dropped"},
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session"]["session_id"]
        status, payload = self._meet_chunk(sid, 0, b"RIFF" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        status, raw = self.request("POST", "/api/meetings/stop", json.dumps({
            "session_id": sid, "chunk_total": 1, "chunk_produced": 1, "duration_seconds": 5.0,
            "mic_events": [{"sec": 5, "kind": "zero"}, {"sec": 9, "kind": "bogus"}],
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        sess = self.backend.session_manager.get_session(sid)
        loaded = self.backend.session_manager._load_session_dir(sess.session_dir)
        self.assertEqual(loaded.mic_info["label"], "Demo USB Mic")
        self.assertNotIn("extra", loaded.mic_info)
        self.assertEqual(loaded.mic_events, [{"sec": 5.0, "kind": "zero"}])
        from realminute.recording import describe_mic_cause
        cause = describe_mic_cause(loaded.mic_info, loaded.mic_events)
        self.assertIn("Demo USB Mic", cause)
        self.assertIn("소리가 0으로", cause)
        self.assertIn("다른 마이크가 1개", cause)

    def test_stop_saves_meeting_info_the_recording_could_not(self):
        """PC가 꺼진 채 녹음하면 녹음 중에 고친 회의 정보는 마침에 함께 온다."""
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        from urllib.parse import quote
        session = self.backend.session_manager.create_session(title="", recording_source="portal_recording")
        sid = session.session_id
        status, payload = self._meet_chunk(quote(sid), 0, b"RIFF" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        status, raw = self.request("POST", "/api/meetings/stop", json.dumps({
            "session_id": sid, "chunk_total": 1, "chunk_produced": 1, "duration_seconds": 5.0,
            "title": "Demo offline review", "venue": "Room 5", "author_model": "x" * 500,
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertEqual((session.title, session.venue, session.title_source), ("Demo offline review", "Room 5", "explicit"))
        self.assertNotIn("warnings", payload)  # 회의록 만들기를 멈추지 않는다
        self.assertTrue(any("author_model" in w for w in payload.get("info_warnings") or []), payload)
        meta = json.loads(session.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["title"], "Demo offline review")

    def test_start_stop_and_upload_take_a_chosen_writer(self):
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/start", json.dumps(
            {"title": "Demo writer", "author_model": "opus"}).encode(), headers)
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session_id"]
        status, payload = self._meet_chunk(sid, 0, b"RIFF" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        status, raw = self.request("POST", "/api/meetings/stop", json.dumps(
            {"session_id": sid, "chunk_total": 1, "chunk_produced": 1, "duration_seconds": 5.0,
             "author_model": "opus"}).encode(), headers)
        self.assertEqual(status, 200, raw)
        status, raw = self.request("POST", "/api/meetings/upload?title=Demo&author_model=opus&mime_type=audio/webm",
                                   b"\x1aE\xdf\xa3" + b"\x00" * 20,
                                   {"X-Requested-With": "XMLHttpRequest", "Content-Type": "audio/webm"})
        self.assertEqual(status, 200, raw)

    def test_recorder_identity_comes_from_the_host(self):
        """녹음·올린 사람은 호스트가 알려 준 값으로 기록되고, 화면이 보낸 owner는 덮인다."""
        from unittest import mock
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        who = {"id": "seojin@example.com", "name": "Seojin"}
        with mock.patch.object(web, "_IDENTITY", lambda handler: who):
            status, raw = self.request("POST", "/api/meetings/start", json.dumps({
                "title": "Identity demo", "owner": "someone-else",
            }).encode(), headers)
            self.assertEqual(status, 200, raw)
            started = json.loads(raw)["session"]
            status, raw = self.request("POST", "/api/meetings/upload?title=Identity",
                                       b"synthetic audio", {**headers, "Content-Type": "audio/webm"})
            self.assertEqual(status, 200, raw)
            uploaded = json.loads(raw)["session"]
        for s in (started, uploaded):
            self.assertEqual((s["owner"], s["owner_name"]), ("seojin@example.com", "Seojin"))
        sess = self.backend.session_manager.get_session(started["session_id"])
        loaded = self.backend.session_manager._load_session_dir(sess.session_dir)
        self.assertEqual((loaded.owner, loaded.owner_name), ("seojin@example.com", "Seojin"))
        # 호스트가 알려 주지 않으면 이름은 비고, 예전처럼 화면 값만 남는다.
        status, raw = self.request("POST", "/api/meetings/start", json.dumps({
            "title": "No host identity",
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        self.assertIsNone(json.loads(raw)["session"]["owner_name"])

    def test_stalled_recording_is_shown_and_can_be_ended_by_someone_else(self):
        """조각이 끊긴 녹음은 끊김으로 보이고, 다른 사람이 끝내도 늦은 조각을 이어 받는다."""
        import datetime
        from unittest import mock
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        session = self.backend.session_manager.create_session(
            title="stalled", owner="seojin@example.com", recording_source="portal_recording")
        sid = session.session_id
        first = b"RIFF" + b"\x00" * 20
        status, payload = self._meet_chunk(sid, 0, first)
        self.assertEqual(status, 200, payload)
        status, raw = self.request("GET", f"/api/meetings/session?id={sid}")
        live = json.loads(raw)["session"]
        self.assertFalse(live["recording_stalled"])
        self.assertLess(live["audio_silence_sec"], 60)
        # 조각이 오는 동안에는 다른 사람이 끝낼 수 없다.
        stop = lambda: self.request("POST", "/api/meetings/stop-stalled",
                                    json.dumps({"session_id": sid}).encode(), headers)
        status, raw = stop()
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)["block"], "not-stalled")
        self.assertEqual(session.status, "recording")
        # 마지막 조각이 3분 전이면 끊김이다. 서버를 다시 띄워도 그 시각은 남는다.
        session.last_audio_at = (datetime.datetime.now() - datetime.timedelta(minutes=3)).isoformat()
        session._save_metadata()
        loaded = self.backend.session_manager._load_session_dir(session.session_dir)
        self.assertTrue(loaded.recording_stalled())
        status, raw = self.request("GET", f"/api/meetings/session?id={sid}")
        self.assertTrue(json.loads(raw)["session"]["recording_stalled"])
        with mock.patch.object(web, "_IDENTITY", lambda handler: {"id": "jiho@example.com", "name": "Jiho"}):
            status, raw = stop()
        self.assertEqual(status, 200, raw)
        ended = json.loads(raw)["session"]
        self.assertEqual(ended["status"], "completed")
        self.assertEqual(ended["stop_reason"], "auto")
        self.assertEqual((ended["stopped_by"]["id"], ended["stopped_by"]["name"]), ("jiho@example.com", "Jiho"))
        self.assertFalse(ended["recording_stalled"])
        self.assertIsNone(ended["audio_silence_sec"])
        # 녹음 기기가 다시 연결되면 못 보낸 조각을 이어 받고, 그 기기의 마침으로 확정된다.
        late = b"LATE" + b"\x02" * 20
        status, payload = self._meet_chunk(sid, 1, late)
        self.assertEqual(status, 200, payload)
        self.assertEqual(session.audio_path.read_bytes(), first + late)
        status, raw = self.request("POST", "/api/meetings/stop", json.dumps({
            "session_id": sid, "chunk_total": 2, "chunk_produced": 2, "duration_seconds": 10.0,
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(session.expected_source, "client")
        # 이미 끝난 녹음은 다시 끝내지 않는다.
        status, raw = stop()
        self.assertEqual(status, 409, raw)

    def test_cloud_relayed_recording_is_late_not_stalled(self):
        """클라우드 녹음은 서버 도착이 늦어도 끊김이 아니다. 클라우드에도 조각이 없을 때만 끊김이다."""
        import datetime
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/start", json.dumps(
            {"title": "cloud", "relay": "cloud"}).encode(), headers)
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session_id"]
        session = self.backend.session_manager.get_session(sid)
        session.last_audio_at = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
        session._save_metadata()
        loaded = self.backend.session_manager._load_session_dir(session.session_dir)
        self.assertEqual(loaded.recording_relay, "cloud")
        self.assertFalse(loaded.recording_stalled())
        status, raw = self.request("GET", f"/api/meetings/session?id={sid}")
        live = json.loads(raw)["session"]
        self.assertEqual(live["recording_relay"], "cloud")
        self.assertFalse(live["recording_stalled"])
        self.assertGreaterEqual(live["audio_silence_sec"], 290)
        status, raw = self.request("POST", "/api/meetings/stop-stalled",
                                   json.dumps({"session_id": sid}).encode(), headers)
        self.assertEqual(status, 409, raw)
        self.assertIn("클라우드", json.loads(raw)["error"])
        self.assertEqual(session.status, "recording")
        # 가져오기가 클라우드에는 조각이 계속 온다고 알리면 서버 도착이 늦어도 녹음 중이다.
        seen = lambda quiet: self.request("POST", "/api/meetings/relay-seen", json.dumps(
            {"session_id": sid, "quiet_sec": quiet}).encode(), headers)
        status, raw = seen(3)
        self.assertEqual(status, 200, raw)
        self.assertFalse(json.loads(raw)["recording_stalled"])
        status, raw = self.request("GET", f"/api/meetings/session?id={sid}")
        self.assertLess(json.loads(raw)["session"]["audio_silence_sec"], 60)
        # 클라우드에도 3분째 조각이 없으면 기기가 끊긴 것이고, 다른 사람이 끝낼 수 있다.
        status, raw = seen(180)
        self.assertTrue(json.loads(raw)["recording_stalled"])
        status, raw = self.request("POST", "/api/meetings/stop-stalled",
                                   json.dumps({"session_id": sid}).encode(), headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["session"]["stop_reason"], "auto")
        # 소식이 오래되면 믿지 않는다.
        other = self.backend.session_manager.create_session(title="cloud2", recording_source="portal_recording")
        other.recording_relay = "cloud"
        other.relay_seen = (datetime.datetime.now() - datetime.timedelta(minutes=5), 600.0)
        self.assertIsNone(other.cloud_quiet_sec())
        self.assertFalse(other.recording_stalled())
        # 클라우드 녹음이 아니면 받지 않는다.
        plain = self.backend.session_manager.create_session(title="plain", recording_source="portal_recording")
        status, raw = self.request("POST", "/api/meetings/relay-seen", json.dumps(
            {"session_id": plain.session_id, "quiet_sec": 500}).encode(), headers)
        self.assertEqual(status, 409, raw)
        status, raw = self.request("POST", "/api/meetings/relay-seen", json.dumps(
            {"session_id": sid, "quiet_sec": "x"}).encode(), headers)
        self.assertEqual(status, 400, raw)

    def test_open_cloud_relay_auto_stops_without_another_chunk(self):
        import datetime

        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}

        def post(endpoint, **fields):
            status, raw = self.request(
                "POST", f"/api/meetings/{endpoint}", json.dumps(fields).encode(), headers)
            self.assertEqual(status, 200, raw)
            return json.loads(raw)

        start = datetime.datetime.now() - datetime.timedelta(hours=5)
        sid = post("start", title="Synthetic orphan relay", relay="cloud",
                   recording_started_at=start.astimezone().isoformat())["session_id"]
        now = datetime.datetime.now()
        quiet = (now - start).total_seconds() - 40
        first = b"RIFF" + b"\x00" * 20
        status, payload = self._meet_chunk(sid, 0, first)
        self.assertEqual(status, 200, payload)
        post("relay-seen", session_id=sid, quiet_sec=quiet)
        post("relay-seen", session_id=sid, quiet_sec=quiet, behind_parts=1, sealed=False)
        post("relay-seen", session_id=sid, quiet_sec=quiet, behind_parts=0, sealed=True)
        post("relay-seen", session_id=sid, quiet_sec=quiet, behind_parts=0, sealed=False, paused=True)

        def detail():
            status, raw = self.request("GET", f"/api/meetings/session?id={sid}")
            self.assertEqual(status, 200, raw)
            return json.loads(raw)["session"]

        self.assertEqual(detail()["status"], "recording")
        session = self.backend.session_manager.get_session(sid)
        session.paused_since = (start + datetime.timedelta(minutes=1)).isoformat()
        post("relay-seen", session_id=sid, quiet_sec=quiet, behind_parts=0, sealed=False)
        ended = detail()
        self.assertEqual(ended["status"], "completed")
        self.assertEqual(ended["stop_reason"], "auto")
        self.assertAlmostEqual(ended["duration_seconds"], 40, delta=2)
        late = b"LATE" + b"\x01" * 20
        status, payload = self._meet_chunk(sid, 1, late)
        self.assertEqual(status, 200, payload)
        self.assertEqual(session.audio_path.read_bytes(), first + late)
        post("relay-seen", session_id=sid, quiet_sec=quiet, behind_parts=0, sealed=False)
        self.assertEqual(detail()["stopped_at"], ended["stopped_at"])
        post("stop", session_id=sid, duration_seconds=41, chunk_total=2, chunk_produced=2)
        self.assertTrue(session.client_finalized)

    def test_cloud_stop_adjusts_measured_duration_after_late_audio(self):
        import datetime

        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}

        def post(endpoint, **fields):
            status, raw = self.request(
                "POST", f"/api/meetings/{endpoint}", json.dumps(fields).encode(), headers)
            self.assertEqual(status, 200, raw)
            return json.loads(raw)

        now = datetime.datetime.now().astimezone()
        sid = post("start", title="Synthetic late audio", relay="cloud",
                   recording_started_at=(now - datetime.timedelta(hours=5)).isoformat())["session_id"]
        first, late = synthetic_webm_chunks(2)
        status, payload = self._meet_chunk(sid, 0, first)
        self.assertEqual(status, 200, payload)
        post("relay-seen", session_id=sid, quiet_sec=17_999, behind_parts=0, sealed=False)
        session = self.backend.session_manager.get_session(sid)
        self.assertEqual(session.status, "completed")
        self.assertGreater(session.duration_seconds, 0)
        self.assertLess(session.duration_seconds, 2)
        status, payload = self._meet_chunk(sid, 1, late)
        self.assertEqual(status, 200, payload)
        post("stop", session_id=sid, duration_seconds=10, chunk_total=2, chunk_produced=2)
        self.assertEqual(session.audio_path.read_bytes(), first + late)
        self.assertAlmostEqual(session.duration_seconds, 2, delta=0.05)
        self.assertTrue(session.client_finalized)

    def test_cloud_stop_without_claim_measures_received_audio(self):
        import datetime

        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/start", json.dumps({
            "title": "Synthetic late cloud stop", "relay": "cloud",
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session_id"]
        status, payload = self._meet_chunk(sid, 0, b"".join(synthetic_webm_chunks(2)))
        self.assertEqual(status, 200, payload)
        session = self.backend.session_manager.get_session(sid)
        start = datetime.datetime.now() - datetime.timedelta(days=2)
        session.created_at = start
        session.recording_started_at = start.astimezone().isoformat()
        session.last_chunk_at = session.last_audio_at = (start + datetime.timedelta(seconds=40)).isoformat()
        status, raw = self.request("POST", "/api/meetings/stop", json.dumps({
            "session_id": sid, "chunk_total": 1,
        }).encode(), headers)
        self.assertEqual(status, 200, raw)
        stored = self.backend.session_manager._load_session_dir(session.session_dir)
        self.assertEqual(stored.status, "completed")
        self.assertAlmostEqual(stored.duration_seconds, 2, delta=0.05)

    def test_upload_waiting_for_its_file_is_not_stalled(self):
        """올린 파일 세션은 음성을 받기 전에도 끊김으로 보이거나 남이 끝낼 수 없다."""
        import datetime
        session = self.backend.session_manager.create_session(title="upload", recording_source="upload")
        session.created_at = datetime.datetime.now() - datetime.timedelta(minutes=10)
        self.assertFalse(session.recording_stalled())
        status, raw = self.request("POST", "/api/meetings/stop-stalled",
                                   json.dumps({"session_id": session.session_id}).encode(),
                                   {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        self.assertEqual(status, 409, raw)
        self.assertEqual(session.status, "recording")
        self.assertIsNone(session.to_dict()["audio_silence_sec"])

    def test_meet_chunk_after_manual_stop_is_session_completed(self):
        """2026-10-11 (#50 재검토): 수동 종료 뒤 도착분은 session-completed로
        알려 chunk-conflict(영구 실패)와 구분돼야 한다."""
        backend = self.backend
        session = backend.session_manager.create_session(title="manual-stop")
        sid = session.session_id
        status, payload = self._meet_chunk(sid, 0, b"RIFF" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        session.stop(duration_seconds=5.0)
        status, payload = self._meet_chunk(sid, 1, b"LATE" + b"\x02" * 20)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload.get("block"), "session-completed", payload)

    def test_meet_chunk_stopping_mid_upload_is_session_completed(self):
        """2026-10-11 (#50 재검토): 본문 수신 뒤·append 전에 수동 종료가
        끼어들면 session-completed 409다. chunk-conflict도 200도 아니다."""
        backend = self.backend
        session = backend.session_manager.create_session(title="mid-stop")
        sid = session.session_id
        status, payload = self._meet_chunk(sid, 0, b"RIFF" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        before = session.bytes_written
        original = session.append_chunk_checked

        def racy_append(data, seq=None, **kw):
            session.stop(duration_seconds=5.0)
            return original(data, seq=seq, **kw)

        session.append_chunk_checked = racy_append
        try:
            status, payload = self._meet_chunk(sid, 1, b"LATE" + b"\x02" * 20)
        finally:
            del session.append_chunk_checked
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload.get("block"), "session-completed", payload)
        self.assertEqual(session.bytes_written, before)

    def test_meet_upload_racing_stop_is_not_acknowledged(self):
        """2026-10-12 (#50 3차 검토): 파일 올리기가 stop과 경합해 거부되면
        200도 올리기 기록도 없이 session-completed 409다."""
        from unittest import mock
        from realminute.web import MeetingsHandlerMixin
        session = self.backend.session_manager.create_session(title="upload-race")
        original = session.append_chunk_checked

        def racy_append(data, seq=None, **kw):
            session.stop(duration_seconds=5.0)
            return original(data, seq=seq, **kw)

        session.append_chunk_checked = racy_append
        try:
            with mock.patch.object(MeetingsHandlerMixin, "_meet_upload_key_record_or_fail") as record:
                status, raw = self.request(
                    "POST", f"/api/meetings/upload?session_id={session.session_id}&upload_key=race-1",
                    b"synthetic audio",
                    {"Content-Type": "audio/webm", "X-Requested-With": "XMLHttpRequest"})
        finally:
            del session.append_chunk_checked
        payload = json.loads(raw)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload.get("block"), "session-completed", payload)
        record.assert_not_called()
        self.assertEqual(session.bytes_written, 0)

    def test_meet_upload_same_key_resumes_empty_reserved_session(self):
        """#413: 같은 upload_key 재전송은 비어 있는 예약 세션에 이어받기(200)다."""
        session = self.backend.session_manager.create_session(title="Resume")
        key = "resume-key-413"
        session.upload_key = key
        session._save_metadata()
        self.assertEqual(session.audio_path.stat().st_size, 0)
        ledger = Path(self.backend.recordings_dir) / "upload_keys.json"
        ledger.write_text(json.dumps({key: {"session_id": session.session_id,
                                            "audio_sha": None,
                                            "reserved": True}}),
                          encoding="utf-8")
        body = b"synthetic audio bytes for resume"
        status, raw = self.request(
            "POST", f"/api/meetings/upload?upload_key={key}&title=Resume",
            body,
            {"Content-Type": "audio/webm", "X-Requested-With": "XMLHttpRequest"})
        payload = json.loads(raw)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload.get("session_id"), session.session_id)
        self.assertEqual(session.audio_path.read_bytes(), body)

    def test_meet_upload_same_key_with_different_audio_still_mismatches(self):
        """#413 경계: 이미 음성이 있는 세션에 다른 파일이 오면 그대로 409다."""
        session = self.backend.session_manager.create_session(title="Keep")
        key = "keep-key-413"
        session.upload_key = key
        session.audio_path.write_bytes(b"synthetic original audio")
        session.bytes_written = session.audio_path.stat().st_size
        session._save_metadata()
        ledger = Path(self.backend.recordings_dir) / "upload_keys.json"
        ledger.write_text(json.dumps({key: {"session_id": session.session_id,
                                            "audio_sha": None,
                                            "reserved": True}}),
                          encoding="utf-8")
        status, raw = self.request(
            "POST", f"/api/meetings/upload?upload_key={key}&title=Keep",
            b"synthetic different audio",
            {"Content-Type": "audio/webm", "X-Requested-With": "XMLHttpRequest"})
        payload = json.loads(raw)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload.get("block"), "upload-mismatch", payload)
        self.assertEqual(session.audio_path.read_bytes(), b"synthetic original audio")

    def test_meet_chunk_malformed_seq_rejected_with_400(self):
        """Malformed meet chunk seq must be 400 and never touch stored audio."""
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(
            title="seq 검증 회의", project="테스트")
        sid = sess.session_id
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        status, body = self.request(
            "POST", f"/api/meetings/chunk?session_id={quote(sid)}&seq=0",
            body=b"\x1a\x45\xdf\xa3" + b"\x00" * 50, headers=headers)
        self.assertEqual(status, 200, body)
        bytes_before = sess.bytes_written
        chunks_before = sess.chunks_received
        audio_before = sess.audio_path.read_bytes()
        for bad in ["-1", "1.5", " 1", "abc", "²", "9" * 4301]:
            status, raw = self.request(
                "POST",
                f"/api/meetings/chunk?session_id={quote(sid)}&seq={quote(bad)}",
                body=b"EVIL-FROM-BAD-SEQ", headers=headers)
            self.assertEqual(status, 400, (bad, raw))
            self.assertFalse(json.loads(raw).get("ok"))
        status, raw = self.request(
            "POST", f"/api/meetings/chunk?session_id={quote(sid)}&seq=",
            body=b"EVIL-FROM-BAD-SEQ", headers=headers)
        self.assertEqual(status, 400, raw)
        self.assertFalse(json.loads(raw).get("ok"))
        self.assertEqual(sess.bytes_written, bytes_before)
        self.assertEqual(sess.chunks_received, chunks_before)
        self.assertEqual(sess.audio_path.read_bytes(), audio_before)

    def test_meet_write_unexpected_failure_is_json_500_with_code(self):
        """#184: an unexpected handler failure (e.g. a full disk while saving a
        chunk or creating a session) is a JSON 5xx with an error code, not a
        dropped connection: the recorder retries and its 5-minute server
        warning can fire."""
        from unittest import mock
        from urllib.parse import quote
        mgr = self.backend.session_manager
        sess = mgr.create_session(title="가득 찬 디스크", project="테스트")

        def full_disk(data, seq=None, **kw):
            raise OSError(28, "No space left on device")

        sess.append_chunk_checked = full_disk
        try:
            status, payload = self._meet_chunk(
                quote(sess.session_id), 0, b"\x1a\x45\xdf\xa3" + b"\x00" * 50)
        finally:
            del sess.append_chunk_checked
        self.assertEqual(status, 500, payload)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(payload.get("block"), "internal-error")
        self.assertTrue(payload.get("error"))
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        with mock.patch.object(mgr, "create_session",
                               side_effect=OSError(28, "No space left on device")):
            status, raw = self.request("POST", "/api/meetings/start",
                                       json.dumps({"title": "새 회의"}).encode(), jheaders)
        self.assertEqual(status, 500, raw)
        payload = json.loads(raw)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(payload.get("block"), "internal-error")
        self.assertTrue(payload.get("error"))

    def test_meet_writes_refuse_a_damaged_session_before_touching_files(self):
        """#35: a session whose metadata could not be restored rejects every meet write."""
        from urllib.parse import quote
        mgr = self.backend.session_manager
        sess = mgr.create_session(title="손상 회의", project="테스트")
        sess.save_memo_raw("원래 메모")
        meta = json.loads(sess.meta_path.read_text(encoding="utf-8"))
        meta["created_at"] = 12345  # valid JSON that fails restoration
        sess.meta_path.write_text(json.dumps(meta), encoding="utf-8")
        damaged = mgr._load_session_dir(sess.session_dir)
        self.assertTrue(damaged.metadata_damaged)
        mgr.sessions[sess.session_id] = damaged
        sid = sess.session_id
        before = {p: p.read_bytes() for p in sess.session_dir.rglob("*") if p.is_file()}
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        for path, body in (
            ("/api/meetings/transcribe", {"session_id": sid, "memo_text": "덮어쓸 메모"}),
            ("/api/meetings/memo", {"session_id": sid, "memo_text": "덮어쓸 메모"}),
            ("/api/meetings/stop", {"session_id": sid, "duration_seconds": 5.0}),
        ):
            status, raw = self.request("POST", path, body=json.dumps(body).encode("utf-8"),
                                       headers=jheaders)
            self.assertEqual(status, 409, (path, raw))
            self.assertEqual(json.loads(raw)["block"], "metadata-damaged")
        status, raw = self.request(
            "POST", f"/api/meetings/chunk?session_id={quote(sid)}&seq=0", body=b"EVIL",
            headers={"X-Requested-With": "XMLHttpRequest",
                     "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 409, raw)
        after = {p: p.read_bytes() for p in sess.session_dir.rglob("*") if p.is_file()}
        self.assertEqual(after, before)

    def test_meet_memo_edits_meeting_info_on_any_session(self):
        """#228: a note edits a meeting's info through /memo; only the fields sent change."""
        mgr = self.backend.session_manager
        sess = mgr.create_session(title="회의", project="옛 사업", venue="3층")
        sess.status = "completed"
        sess._save_metadata()
        sid = sess.session_id
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        body = {"session_id": sid, "title": " 예산 점검 ", "project": "그린시티 실증",
                "project_source": "etc", "author_model": "opus", "participants_text": "그린시티재단: 박서연"}
        status, raw = self.request("POST", "/api/meetings/memo", headers=jheaders,
                                   body=json.dumps(body).encode("utf-8"))
        self.assertEqual(status, 200, raw)
        self.assertEqual((sess.title, sess.title_source, sess.project), ("예산 점검", "explicit", "그린시티 실증"))
        self.assertEqual((sess.project_source, sess.author_model, sess.venue), ("etc", "opus", "3층"))
        self.assertEqual(sess.participants_raw_path.read_text(encoding="utf-8").strip(), "그린시티재단: 박서연")
        saved = json.loads(sess.meta_path.read_text(encoding="utf-8"))
        self.assertEqual((saved["title"], saved["project"]), ("예산 점검", "그린시티 실증"))
        status, raw = self.request("POST", "/api/meetings/memo", headers=jheaders,
                                   body=json.dumps({"session_id": sid, "title": ""}).encode("utf-8"))
        self.assertEqual(status, 200, raw)
        self.assertEqual(sess.title_source, "blank")
        status, raw = self.request("POST", "/api/meetings/memo", headers=jheaders,
                                   body=json.dumps({"session_id": sid, "participants_text": " "}).encode("utf-8"))
        self.assertEqual(status, 200, raw)
        self.assertFalse(sess.participants_raw_path.exists())
        before = sess.meta_path.read_bytes()
        for bad in ({"author_model": "gpt"}, {"project_id": "../x"}, {"venue": "가" * 201}):
            status, raw = self.request("POST", "/api/meetings/memo", headers=jheaders,
                                       body=json.dumps({"session_id": sid, **bad}).encode("utf-8"))
            self.assertEqual(status, 400, (bad, raw))
        self.assertEqual(sess.meta_path.read_bytes(), before)

    def test_meet_delete_and_discard_refuse_a_damaged_session(self):
        """#70 review: attachment DELETE and recording discard leave a damaged session's files alone."""
        mgr = self.backend.session_manager
        sess = mgr.create_session(title="손상 첨부 회의", project="테스트")
        sess.attachments_dir.mkdir(parents=True, exist_ok=True)
        (sess.attachments_dir / "agenda.txt").write_bytes("안건 초안".encode("utf-8"))
        sess.meta_path.write_text('{"session_id": "' + sess.session_id + '", "title": "손',
                                  encoding="utf-8")
        damaged = mgr._load_session_dir(sess.session_dir)
        self.assertTrue(damaged.metadata_damaged)
        mgr.sessions[sess.session_id] = damaged
        sid = sess.session_id
        before = {p: p.read_bytes() for p in sess.session_dir.rglob("*") if p.is_file()}
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request(
            "DELETE", "/api/meetings/attachment", headers=jheaders,
            body=json.dumps({"session_id": sid, "attachment_id": "agenda.txt"}).encode("utf-8"))
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)["block"], "metadata-damaged")
        status, raw = self.request("POST", "/api/meetings/discard", headers=jheaders,
                                   body=json.dumps({"session_id": sid}).encode("utf-8"))
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)["block"], "metadata-damaged")
        self.assertTrue(sess.session_dir.is_dir())
        after = {p: p.read_bytes() for p in sess.session_dir.rglob("*") if p.is_file()}
        self.assertEqual(after, before)

    def test_meet_delete_and_discard_refuse_while_ingest_job_runs(self):
        """#177: delete/discard refuse with 409 while an ingest job runs, like minutes jobs."""
        mgr = self.backend.session_manager
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        sess = mgr.create_session(title="삭제 가드 회의", project="테스트")
        self.backend.job_store.create("ingest-active-1", sess.session_id, "ingest", {})
        self.backend.job_store.update("ingest-active-1", stage="running")
        status, raw = self.request(
            "POST", "/api/meetings/delete", headers=jheaders,
            body=json.dumps({"session_id": sess.session_id,
                             "confirm_title": sess.display_title()}).encode("utf-8"))
        self.assertEqual(status, 409, raw)
        self.assertTrue(sess.session_dir.is_dir())
        self.assertIsNotNone(self.backend.job_store.load("ingest-active-1"))
        fresh = mgr.create_session(title="취소 가드 회의", project="테스트")
        self.backend.job_store.create("ingest-active-2", fresh.session_id, "ingest", {})
        self.backend.job_store.update("ingest-active-2", stage="running")
        status, raw = self.request(
            "POST", "/api/meetings/discard", headers=jheaders,
            body=json.dumps({"session_id": fresh.session_id}).encode("utf-8"))
        self.assertEqual(status, 409, raw)
        self.assertTrue(fresh.session_dir.is_dir())
        self.assertIsNotNone(self.backend.job_store.load("ingest-active-2"))

    def test_meet_delete_refuses_a_live_recording(self):
        """#473: a second screen cannot delete a session that is still capturing.

        Screen B's delete is refused (409) while device A's chunks are still
        arriving, so the recorder's next chunk/stop does not 404. The
        recorder's own cancel (/discard) and a delete after the recording
        stopped still move the session to trash.
        """
        from urllib.parse import quote
        mgr = self.backend.session_manager
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        sess = mgr.create_session(title="녹음 중 회의", project="테스트")
        sid = sess.session_id
        status, payload = self._meet_chunk(quote(sid), 0, b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        self.assertEqual(status, 200, payload)
        self.assertEqual(sess.status, "recording")
        status, raw = self.request(
            "POST", "/api/meetings/delete", headers=jheaders,
            body=json.dumps({"session_id": sid,
                             "confirm_title": sess.display_title()}).encode("utf-8"))
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)["block"], "recording-in-progress")
        self.assertIsNotNone(mgr.get_session(sid))
        self.assertTrue(sess.session_dir.is_dir())
        # Device A is unaffected: the next chunk still lands.
        status, payload = self._meet_chunk(quote(sid), 1, b"\x1a\x45\xdf\xa3" + b"\x01" * 64)
        self.assertEqual(status, 200, payload)
        # The recorder's own cancel still moves it to trash.
        status, raw = self.request(
            "POST", "/api/meetings/discard", headers=jheaders,
            body=json.dumps({"session_id": sid}).encode("utf-8"))
        self.assertEqual(status, 200, raw)
        self.assertIsNone(mgr.get_session(sid))

    def test_meet_delete_refuses_a_recording_before_first_audio(self):
        """#473: ordinary delete is refused for the whole recording, even
        before the first chunk reaches the server.

        A real recorder reports recording status before its first upload
        (flow.ts starts MediaRecorder with a 1000 ms interval, and uploads
        can lag on bad connectivity), so an already-open delete dialog for
        the preparing session must not succeed once the device started it.
        """
        from urllib.parse import quote
        mgr = self.backend.session_manager
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        sess = mgr.create_session(title="시작 직후 회의", project="테스트", status="preparing")
        sid = sess.session_id
        adopted, reason = mgr.adopt_prepared(sid, "portal_recording")
        self.assertEqual(reason, "", reason)
        self.assertEqual(adopted.status, "recording")
        self.assertEqual(int(adopted.chunks_received or 0), 0)
        status, raw = self.request(
            "POST", "/api/meetings/delete", headers=jheaders,
            body=json.dumps({"session_id": sid,
                             "confirm_title": sess.display_title()}).encode("utf-8"))
        self.assertEqual(status, 409, raw)
        self.assertEqual(json.loads(raw)["block"], "recording-in-progress")
        self.assertIsNotNone(mgr.get_session(sid))
        # The first chunk still lands after the refused delete.
        status, payload = self._meet_chunk(quote(sid), 0, b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        self.assertEqual(status, 200, payload)

    def test_meet_delete_cannot_overtake_a_recording_start(self):
        """#473: delete's final recording check and trash move are atomic
        against adoption, so a recording start cannot slip audio in between.

        The deleter passes its check while the session is still preparing
        and stalls before the trash move; a concurrent adoption must wait
        for that critical section instead of landing audio that the resumed
        move would sweep into _trash.
        """
        import threading
        from unittest import mock
        mgr = self.backend.session_manager
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        sess = mgr.create_session(title="경합 시작 회의", project="테스트", status="preparing")
        sid = sess.session_id
        entered = threading.Event()
        release = threading.Event()
        orig_delete = mgr.delete_session

        def stalled_delete(session_id, *args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(timeout=30))
            return orig_delete(session_id, *args, **kwargs)

        outcome: dict = {}
        adopted: dict = {}

        def do_delete():
            status, raw = self.request(
                "POST", "/api/meetings/delete", headers=jheaders,
                body=json.dumps({"session_id": sid,
                                 "confirm_title": sess.display_title()}).encode("utf-8"))
            outcome["status"] = status
            outcome["raw"] = raw

        def do_adopt():
            adopted["res"] = mgr.adopt_prepared(sid, "portal_recording")

        with mock.patch.object(mgr, "delete_session", side_effect=stalled_delete):
            deleter = threading.Thread(target=do_delete)
            deleter.start()
            try:
                self.assertTrue(entered.wait(timeout=30),
                                "delete did not reach the trash move")
                adopter = threading.Thread(target=do_adopt)
                adopter.start()
                try:
                    # The adoption cannot finish while the delete holds the
                    # shared critical section: no audio can land mid-move.
                    adopter.join(timeout=5.0)
                    self.assertTrue(
                        adopter.is_alive(),
                        "adoption slipped in before the trash move (#473)")
                    # A chunk sent mid-move is refused: the session is still
                    # preparing, nothing is entrusted to it yet.
                    from urllib.parse import quote
                    cstatus, _ = self.request(
                        "POST", f"/api/meetings/chunk?session_id={quote(sid)}&seq=0",
                        body=b"\x1a\x45\xdf\xa3" + b"\x00" * 64,
                        headers={"Content-Type": "application/octet-stream",
                                 "X-Requested-With": "XMLHttpRequest"})
                    self.assertEqual(cstatus, 409)
                finally:
                    release.set()
                deleter.join(timeout=30)
                adopter.join(timeout=30)
            finally:
                release.set()
            self.assertFalse(deleter.is_alive(), "delete request did not finish")
            self.assertFalse(adopter.is_alive(), "adoption did not finish")
        # The delete saw an untouched preparing session and moved it; the
        # late adoption found it gone, so no received audio was trashed.
        self.assertEqual(outcome.get("status"), 200, outcome.get("raw"))
        res = adopted.get("res")
        self.assertIsNotNone(res)
        self.assertEqual(res[1], "gone")
        self.assertIsNone(res[0])
        self.assertIsNone(mgr.get_session(sid))

    def test_meet_delete_allows_a_recording_once_it_stopped(self):
        """#473: after the recorder stops, deleting the session works again."""
        from urllib.parse import quote
        mgr = self.backend.session_manager
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        sess = mgr.create_session(title="끝난 녹음 회의", project="테스트")
        sid = sess.session_id
        status, payload = self._meet_chunk(quote(sid), 0, b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        self.assertEqual(status, 200, payload)
        status, payload = self._meet_chunk(quote(sid), 1, b"\x1a\x45\xdf\xa3" + b"\x01" * 64)
        self.assertEqual(status, 200, payload)
        status, body = self.request(
            "POST", "/api/meetings/stop",
            body=json.dumps({"session_id": sid, "chunk_total": 2,
                             "chunk_produced": 2,
                             "duration_seconds": 10.0}).encode("utf-8"),
            headers=jheaders)
        self.assertEqual(status, 200, body)
        status, raw = self.request(
            "POST", "/api/meetings/delete", headers=jheaders,
            body=json.dumps({"session_id": sid,
                             "confirm_title": sess.display_title()}).encode("utf-8"))
        self.assertEqual(status, 200, raw)
        self.assertIsNone(mgr.get_session(sid))

    def test_meet_delete_serializes_with_concurrent_job_submit(self):
        """#207: a minutes job submitted after delete's final active-check but
        before the trash move keeps its live records — delete and submission
        share one lifecycle guard, so the new record is queued fully after the
        move instead of being swept into _trash."""
        import threading
        import time
        from unittest import mock
        mgr = self.backend.session_manager
        store = self.backend.job_store
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        sess = mgr.create_session(title="경합 제출 회의", project="테스트", status="preparing")
        sid = sess.session_id
        entered = threading.Event()
        release = threading.Event()
        orig_delete = mgr.delete_session

        def stalled_delete(session_id, *args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(timeout=30))
            return orig_delete(session_id, *args, **kwargs)

        outcome: dict = {}
        submitted: dict = {}
        ran: list = []

        def do_delete():
            status, raw = self.request(
                "POST", "/api/meetings/delete", headers=jheaders,
                body=json.dumps({"session_id": sid,
                                 "confirm_title": sess.display_title()}).encode("utf-8"))
            outcome["status"] = status
            outcome["raw"] = raw

        def do_submit():
            record, is_new = self.backend.job_runner.submit(
                sid, "minutes", {"dry_run": True}, lambda jid: lambda: ran.append(jid))
            submitted["job_id"] = record["job_id"]
            submitted["is_new"] = is_new

        with mock.patch.object(mgr, "delete_session", side_effect=stalled_delete):
            deleter = threading.Thread(target=do_delete)
            deleter.start()
            try:
                self.assertTrue(entered.wait(timeout=30),
                                "delete did not reach the trash move")
                # The endpoint passed its final active-job check and is moving
                # the session: a concurrent minutes submission lands here. The
                # timer releases the stalled move either way, so without the
                # fix the submission lands first and is swept along, while with
                # the fix it waits on the shared guard until after the move.
                submitter = threading.Thread(target=do_submit)
                submitter.start()
                timer = threading.Timer(5.0, release.set)
                timer.start()
                try:
                    submitter.join(timeout=30)
                    deleter.join(timeout=30)
                finally:
                    timer.cancel()
            finally:
                release.set()
            self.assertFalse(deleter.is_alive(), "delete request did not finish")
            self.assertFalse(submitter.is_alive(), "job submission did not finish")
        self.assertEqual(outcome.get("status"), 200, outcome.get("raw"))
        self.assertTrue(submitted.get("is_new"))
        job_id = submitted["job_id"]
        try:
            deadline = time.time() + 30
            while not ran and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(ran, "queued job never ran")
            self.assertIsNotNone(
                store.load(job_id),
                "delete 200 swept a job queued during the move into _trash (#207)")
        finally:
            try:
                store._path(job_id).unlink()
            except OSError:
                pass

    def test_meet_discard_waits_for_inflight_job_submission(self):
        """#207: discard holds the shared submit guard across its final check
        and the trash move, so it cannot slip in front of a job submission
        that is being queued (the same guard SingleJobRunner.submit takes)."""
        import threading
        from realminute.job import _SubmitFileLock
        mgr = self.backend.session_manager
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        sess = mgr.create_session(title="경합 취소 회의", project="테스트")
        guard = _SubmitFileLock(self.backend.job_store.jobs_dir)
        guard.__enter__()
        outcome: dict = {}

        def do_discard():
            status, raw = self.request(
                "POST", "/api/meetings/discard", headers=jheaders,
                body=json.dumps({"session_id": sess.session_id}).encode("utf-8"))
            outcome["status"] = status

        worker = threading.Thread(target=do_discard)
        try:
            worker.start()
            worker.join(timeout=5.0)
            self.assertTrue(
                worker.is_alive(),
                "discard finished while a job submission held the shared guard (#207)")
        finally:
            guard.__exit__(None, None, None)
        worker.join(timeout=30)
        self.assertFalse(worker.is_alive(), "discard request did not finish")
        self.assertEqual(outcome.get("status"), 200)

    def test_meet_delete_waits_for_inflight_job_submission(self):
        """#207: delete holds the shared submit guard across its final check
        and the trash move, so it cannot slip in front of a job submission
        that is being queued (the same guard SingleJobRunner.submit takes)."""
        import threading
        from realminute.job import _SubmitFileLock
        mgr = self.backend.session_manager
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        sess = mgr.create_session(title="경합 삭제 회의", project="테스트", status="preparing")
        guard = _SubmitFileLock(self.backend.job_store.jobs_dir)
        guard.__enter__()
        outcome: dict = {}

        def do_delete():
            status, raw = self.request(
                "POST", "/api/meetings/delete", headers=jheaders,
                body=json.dumps({"session_id": sess.session_id,
                                 "confirm_title": sess.display_title()}).encode("utf-8"))
            outcome["status"] = status

        worker = threading.Thread(target=do_delete)
        try:
            worker.start()
            worker.join(timeout=5.0)
            self.assertTrue(
                worker.is_alive(),
                "delete finished while a job submission held the shared guard (#207)")
        finally:
            guard.__exit__(None, None, None)
        worker.join(timeout=30)
        self.assertFalse(worker.is_alive(), "delete request did not finish")
        self.assertEqual(outcome.get("status"), 200)

    def test_meet_stop_blocks_until_received_chunks_are_assembled(self):
        """#33: a received final chunk that failed to assemble blocks stop until a retransmit."""
        from unittest import mock
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(
            title="조립 실패 회의", project="테스트")
        sid = sess.session_id
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        a, b = b"\x1a\x45\xdf\xa3" + b"\x00" * 20, b"\x42\x86" + b"\x01" * 20
        chunk = f"/api/meetings/chunk?session_id={quote(sid)}&seq="
        stop = json.dumps({"session_id": sid, "duration_seconds": 5.0,
                           "chunk_total": 2}).encode("utf-8")
        status, body = self.request("POST", chunk + "0", body=a, headers=headers)
        self.assertEqual(status, 200, body)
        with mock.patch.object(sess, "_checkpoint_assembly",
                               side_effect=OSError("disk full")):
            status, body = self.request("POST", chunk + "1", body=b, headers=headers)
            self.assertEqual(status, 200, body)
            status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                        headers=jheaders)
            self.assertEqual(status, 409, body)
            res = json.loads(body)
            self.assertEqual(res["block"], "chunk-unassembled")
            self.assertEqual(res["unassembled"], [1])
        self.assertEqual(sess.audio_path.read_bytes(), a)
        status, body = self.request("POST", chunk + "1", body=b, headers=headers)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["dedup"])
        self.assertEqual(sess.audio_path.read_bytes(), a + b)
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)

    def test_meet_chunk_rejected_and_stop_passes_when_audio_lost(self):
        """#96: a lost audio file fails new uploads loudly but no longer wedges stop."""
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(
            title="오디오 분실 회의", project="테스트")
        sid = sess.session_id
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        chunk = f"/api/meetings/chunk?session_id={quote(sid)}&seq="
        for n, data in ((0, b"AAA"), (1, b"BBB")):
            status, body = self.request("POST", chunk + str(n), body=data, headers=headers)
            self.assertEqual(status, 200, body)
        sess.audio_path.unlink()  # audio file lost out from under the server
        status, body = self.request("POST", chunk + "2", body=b"CCC", headers=headers)
        self.assertEqual(status, 409, body)
        res = json.loads(body)
        self.assertEqual(res["block"], "audio-damaged")
        self.assertIn("녹음 파일 일부가 손상되었습니다", res.get("error", ""))
        stop = json.dumps({"session_id": sid, "duration_seconds": 5.0,
                           "chunk_total": 3}).encode("utf-8")
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        warnings = payload.get("warnings") or []
        self.assertTrue(any("손상" in w for w in warnings), warnings)

    def test_meet_damaged_auto_stop_completes_with_client_total(self):
        """#96 review: an auto-stopped damaged session finishes with surviving audio."""
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(
            title="자동 종료 손상 회의", project="테스트")
        sid = sess.session_id
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        chunk = f"/api/meetings/chunk?session_id={quote(sid)}&seq="
        for n, data in ((0, b"AAA"), (1, b"BBB")):
            status, body = self.request("POST", chunk + str(n), body=data, headers=headers)
            self.assertEqual(status, 200, body)
        self.assertTrue(sess._stop_without_client())
        sess.audio_path.write_bytes(b"AAA")  # shortened below the boundary
        # chunk 2 is recorded before its rejection; chunk 3 has no receipt.
        status, body = self.request("POST", chunk + "2", body=b"CCC", headers=headers)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["block"], "audio-damaged")
        status, body = self.request("POST", chunk + "3", body=b"DDD", headers=headers)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["block"], "audio-damaged")
        # the duplicate shortcut must not report success for unwritten audio.
        status, body = self.request("POST", chunk + "2", body=b"CCC", headers=headers)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["block"], "audio-damaged")
        # the missing chunk 3 can never be supplied, yet stop must pass.
        stop = json.dumps({"session_id": sid, "duration_seconds": 5.0,
                           "chunk_total": 4, "chunk_produced": 4}).encode("utf-8")
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertIn("녹음 파일 일부가 손상되었습니다", payload.get("audio_damaged", ""))
        warnings = payload.get("warnings") or []
        self.assertTrue(any("손상" in w for w in warnings), warnings)

    def test_meet_chunk_dup_after_damage_is_rejected(self):
        """#96 review: resending a never-assembled chunk after damage is 409."""
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(
            title="중복 손상 회의", project="테스트")
        sid = sess.session_id
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        chunk = f"/api/meetings/chunk?session_id={quote(sid)}&seq="
        for n, data in ((0, b"AAA"), (2, b"CCC")):
            status, body = self.request("POST", chunk + str(n), body=data, headers=headers)
            self.assertEqual(status, 200, body)
        sess.audio_path.write_bytes(b"A")  # shorter than the journal boundary
        status, body = self.request("POST", chunk + "2", body=b"CCC", headers=headers)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["block"], "audio-damaged")


    def _session_missing_chunks_10_to_15(self, title):
        """Chunks 0-9 and 16-19 received; 10-15 missing (#217)."""
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(title=title, project="demo")
        sid = quote(sess.session_id)
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        for i in list(range(10)) + list(range(16, 20)):
            status, body = self.request(
                "POST", f"/api/meetings/chunk?session_id={sid}&seq={i}",
                body=synthetic_webm_chunks(20)[i], headers=headers)
            self.assertEqual(status, 200, (i, body))
        return sess

    def test_meet_stop_accepts_missing_chunks_and_records_audio_gap(self):
        """#217: chunks 10-15 missing still becomes minutes-ready, with an
        audio_gap issue whose range matches and whose cause names the network."""
        sess = self._session_missing_chunks_10_to_15("빠진 조각 마침")
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        stop = json.dumps({
            "session_id": sess.session_id, "chunk_total": 20, "chunk_produced": 20,
            "duration_seconds": 20.0, "unrecoverable_chunks": list(range(10, 16)),
            "send_failures": [10, 11, 12, 13, 14, 15],
        }).encode("utf-8")
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertTrue(payload.get("ok"), payload)
        issues = payload["session"]["recording_issues"]
        self.assertEqual(len(issues), 1, issues)
        issue = issues[0]
        for key in ("kind", "label", "detail", "ranges", "fallback", "outcome", "at"):
            self.assertIn(key, issue)
        self.assertEqual(issue["kind"], "audio_gap")
        self.assertEqual(issue["ranges"], [["00:00:10", "00:00:16"]])
        self.assertEqual(issue["label"], "녹음 일부 빠짐")
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 중간 1곳 6초."), issue["detail"])
        self.assertIn("네트워크", issue["detail"])
        self.assertEqual(issue["outcome"], "partial")
        self.assertTrue(issue["at"])
        # Persisted in metadata and returned by detail and list endpoints.
        meta = json.loads(sess.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["recording_issues"][0]["ranges"], [["00:00:10", "00:00:16"]])
        from urllib.parse import quote
        status, raw = self.request("GET", f"/api/meetings/session?id={quote(sess.session_id)}")
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["session"]["recording_issues"][0]["kind"], "audio_gap")
        status, raw = self.request("GET", "/api/meetings/sessions")
        row = [r for r in json.loads(raw)["sessions"]
               if r["session_id"] == sess.session_id][0]
        self.assertEqual(row["recording_issues"][0]["kind"], "audio_gap")
        self.assertEqual(row["recording_issues"][0]["label"], issue["label"])
        # The accepted gap no longer blocks transcription.
        probe = object.__new__(_Host)
        self.assertIsNone(_Host._meet_transcribe_blocked(probe, sess))

    def test_meet_stop_gap_without_evidence_records_unknown_cause(self):
        """#217: explicitly unrecoverable chunks without cause evidence record unknown cause."""
        sess = self._session_missing_chunks_10_to_15("원인 미상 마침")
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        stop = json.dumps({
            "session_id": sess.session_id, "chunk_total": 20, "chunk_produced": 20,
            "duration_seconds": 20.0, "unrecoverable_chunks": list(range(10, 16)),
        }).encode("utf-8")
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)
        issue = json.loads(body)["session"]["recording_issues"][0]
        self.assertEqual(issue["kind"], "audio_gap")
        self.assertIn("원인을 알 수 없으나", issue["detail"])
        self.assertEqual(issue["ranges"], [["00:00:10", "00:00:16"]])

    def test_meet_stop_accepts_allow_gaps_flag(self):
        """#217: allow_gaps=true is no longer refused with 400."""
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(title="허용 마침")
        status, payload = self._meet_chunk(quote(sess.session_id), 0, synthetic_webm_chunks(20)[0])
        self.assertEqual(status, 200, payload)
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        stop = json.dumps({
            "session_id": sess.session_id, "chunk_total": 3, "chunk_produced": 3,
            "duration_seconds": 3.0, "allow_gaps": True, "unrecoverable_chunks": [1, 2],
        }).encode("utf-8")
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)
        issues = json.loads(body)["session"]["recording_issues"]
        self.assertEqual(issues[0]["kind"], "audio_gap")
        self.assertEqual(issues[0]["ranges"], [["00:00:01", "00:00:03"]])

    def test_late_chunk_fills_accepted_gap_before_transcription(self):
        """#217: a late chunk for an accepted gap is still assembled; other
        late chunks stay refused."""
        sess = self._session_missing_chunks_10_to_15("늦은 조각 메우기")
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        stop = json.dumps({
            "session_id": sess.session_id, "chunk_total": 20, "chunk_produced": 20,
            "duration_seconds": 20.0, "unrecoverable_chunks": list(range(10, 16)),
        }).encode("utf-8")
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)
        before = sess.audio_path.read_bytes()
        late = synthetic_webm_chunks(20)[10]
        from urllib.parse import quote
        sid = quote(sess.session_id)
        status, payload = self._meet_chunk(sid, 10, late)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(sess.audio_path.read_bytes(), before + late)
        status, payload = self._meet_chunk(sid, 99, b"XXXX" + b"\x09" * 20)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload.get("block"), "session-completed", payload)

    def test_device_stop_after_auto_stop_accepts_remaining_gaps(self):
        """#217: recordings ended by auto-stop finalize with gaps once the
        device confirms, instead of refusing the stop."""
        import datetime
        from unittest import mock
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(title="자동 뒤 기기 마침")
        status, payload = self._meet_chunk(quote(sess.session_id), 0, synthetic_webm_chunks(20)[0])
        self.assertEqual(status, 200, payload)
        past = datetime.datetime.now() - datetime.timedelta(seconds=30)
        sess.created_at = past
        sess.recording_started_at = past.isoformat()
        with mock.patch("realminute.recording.RECORDING_AUTO_STOP_SEC", 5):
            self.assertTrue(sess.auto_stop_if_overdue())
        status, payload = self._meet_chunk(quote(sess.session_id), 1, synthetic_webm_chunks(20)[1])
        self.assertEqual(status, 200, payload)
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        stop = json.dumps({
            "session_id": sess.session_id, "chunk_total": 3, "chunk_produced": 3,
            "duration_seconds": 10.0, "unrecoverable_chunks": [2],
        }).encode("utf-8")
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertEqual(sess.expected_source, "client")
        issues = payload["session"]["recording_issues"]
        self.assertEqual(issues[0]["kind"], "audio_gap")
        self.assertEqual(issues[0]["ranges"], [["00:00:02", "00:00:03"]])


    def _session_with_unassembled_final_chunk(self, title):
        """Chunk 0 assembled; chunk 1 received but left unassembled by a checkpoint failure."""
        from unittest import mock
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(title=title, project="테스트")
        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Content-Type": "application/octet-stream"}
        a, b = b"\x1a\x45\xdf\xa3" + b"\x00" * 20, b"\x42\x86" + b"\x01" * 20
        chunk = f"/api/meetings/chunk?session_id={quote(sess.session_id)}&seq="
        status, body = self.request("POST", chunk + "0", body=a, headers=headers)
        self.assertEqual(status, 200, body)
        with mock.patch.object(sess, "_checkpoint_assembly", side_effect=OSError("disk full")):
            status, body = self.request("POST", chunk + "1", body=b, headers=headers)
            self.assertEqual(status, 200, body)
        return sess, a

    @staticmethod
    def _unreadable_parts():
        return unreadable(lambda name: name.endswith(".part"))

    def test_meet_stop_fails_closed_when_assembly_retry_errors(self):
        """#33 review: a retry I/O error inside the gate must not let stop pass on partial audio."""
        sess, a = self._session_with_unassembled_final_chunk("조립 재시도 실패 마침")
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        stop = json.dumps({"session_id": sess.session_id, "duration_seconds": 5.0,
                           "chunk_total": 2}).encode("utf-8")
        with self._unreadable_parts():
            status, body = self.request("POST", "/api/meetings/stop", body=stop, headers=jheaders)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["block"], "chunk-unassembled")
        self.assertEqual(sess.audio_path.read_bytes(), a)
        self.assertNotEqual(sess.status, "completed")

    def test_meet_stop_and_transcribe_refuse_every_unreadable_chunk(self):
        @contextmanager
        def moved_away(part, aside):
            part.rename(aside)
            try:
                yield
            finally:
                aside.rename(part)

        @contextmanager
        def replaced_by_link(part, aside):
            with moved_away(part, aside):
                part.symlink_to(aside)
                try:
                    yield
                finally:
                    part.unlink()

        @contextmanager
        def shared_with_another_file(part, aside):
            os.link(part, aside)
            try:
                yield
            finally:
                aside.unlink()

        @contextmanager
        def permission_removed(part, _aside):
            part.chmod(0)
            try:
                yield
            finally:
                part.chmod(0o600)

        faults = [lambda _part, _aside: self._unreadable_parts(), moved_away]
        if os.name != "nt":
            faults += [replaced_by_link, shared_with_another_file]
            if os.geteuid() != 0:
                faults.append(permission_removed)
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        for index, fault in enumerate(faults):
            with self.subTest(getattr(fault, "__name__", index)):
                sess, a = self._session_with_unassembled_final_chunk(f"Unreadable chunk {index}")
                part = sess._chunk_part_path(1)
                b = part.read_bytes()
                stop = {"session_id": sess.session_id, "duration_seconds": 5.0, "chunk_total": 2}
                with tempfile.TemporaryDirectory(dir=sess.session_dir.parent) as outside, \
                        fault(part, Path(outside) / "aside"):
                    for path in ("stop", "transcribe"):
                        status, body = self.request("POST", f"/api/meetings/{path}",
                                                    body=json.dumps(stop).encode(), headers=headers)
                        self.assertEqual(status, 409, body)
                        self.assertEqual(json.loads(body)["block"], "chunk-unassembled")
                        self.assertEqual(sess.audio_path.read_bytes(), a)
                        self.assertEqual(sess.status, "recording")
                self.assertEqual(part.read_bytes(), b)
                status, body = self._post_stop(stop)
                self.assertEqual(status, 200, body)
                self.assertEqual(sess.audio_path.read_bytes(), a + b)

    def test_meet_stop_retries_failed_stop_save_before_reporting_success(self):
        from unittest import mock
        from realminute.recording import SessionManager, atomic_write_json

        sess = self.backend.session_manager.create_session(
            title="Stop save retry", project="Demo")
        writes = 0
        writers = []

        def fail_first_stop_save(path, data):
            nonlocal writes
            worker = threading.current_thread()
            if worker in (self.backend._audio_check_thread, self.backend._sweep_thread):
                other = self.backend.session_manager.sessions.get(data.get("session_id"))
                if other is not None and other.session_id != sess.session_id and Path(path) == other.meta_path:
                    return atomic_write_json(path, data)
            writes += 1
            writers.append(f"{worker.name} {Path(path).parent.name}/{Path(path).name}")
            self.assertEqual(Path(path), sess.meta_path)
            self.assertEqual(data["session_id"], sess.session_id)
            if writes == 1:
                raise OSError("synthetic storage failure")
            return atomic_write_json(path, data)

        with mock.patch("realminute.recording.atomic_write_json", side_effect=fail_first_stop_save):
            with self.assertRaises(OSError):
                sess.stop(duration_seconds=70.0, reason="auto")
            first_stopped = sess.stopped_at
            self.assertEqual(sess.status, "completed")
            self.assertEqual(sess.to_dict()["status"], "recording")
            headers = {"X-Requested-With": "XMLHttpRequest",
                       "Content-Type": "application/json"}
            stop = json.dumps({"session_id": sess.session_id}).encode("utf-8")
            status, body = self.request("POST", "/api/meetings/stop",
                                        body=stop, headers=headers)
            self.assertEqual(status, 200, body)
            self.assertEqual(writes, 2, writers)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["session"]["status"], "completed")
        self.assertEqual(payload["session"]["stopped_at"], first_stopped.isoformat())
        self.assertEqual(payload["session"]["duration_seconds"], 70.0)
        self.assertEqual(payload["session"]["stop_reason"], "auto")
        reloaded = SessionManager(
            base_dir=self.backend.session_manager.base_dir).get_session(sess.session_id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.status, "completed")
        self.assertEqual(reloaded.stopped_at, first_stopped)
        self.assertEqual(reloaded.duration_seconds, 70.0)
        self.assertEqual(reloaded.stop_reason, "auto")

    def test_meet_stop_confirms_auto_stopped_session(self):
        """#83 review: a client stop after auto stop confirms chunks (#83).

        Contiguous chunks + auto_stop_if_overdue() complete the session with
        expected_source='auto' (transcription blocked as auto-stop-
        unconfirmed). A valid /stop with matching chunk_total/chunk_produced
        must run the finalization checks, flip expected_source to 'client',
        keep the first stop's stopped_at/duration_seconds/stop_reason, and
        leave transcription eligible.
        """
        import datetime
        from urllib.parse import quote
        sess = self.backend.session_manager.create_session(
            title="자동 종료 확정 회의", project="테스트")
        sid = sess.session_id
        sess.append_chunk_checked(b"\x1a\x45\xdf\xa3" + b"\x00" * 50, seq=0)
        sess.append_chunk_checked(b"\x42\x86" + b"\x01" * 50, seq=1)
        past = datetime.datetime.now() - datetime.timedelta(
            seconds=4 * 3600 + 60)
        sess.created_at = past
        sess.recording_started_at = past.isoformat()
        self.assertTrue(sess.auto_stop_if_overdue())
        self.assertEqual(sess.status, "completed")
        self.assertEqual(sess.stop_reason, "auto")
        self.assertEqual(getattr(sess, "expected_source", ""), "auto")
        first_stopped = sess.stopped_at.isoformat()
        first_duration = sess.duration_seconds
        mixin = web.MeetingsHandlerMixin
        blocked_before = mixin._meet_transcribe_blocked(self.server, sess)
        self.assertIsNotNone(blocked_before)
        self.assertEqual(blocked_before.get("block"), "auto-stop-unconfirmed")
        status, raw = self.request("GET", f"/api/meetings/recovery/status?session_id={quote(sid)}")
        self.assertEqual(status, 200, raw)
        recovery = json.loads(raw)
        self.assertEqual(recovery["phase"], "auto-stop-uncertain")
        notice = recovery["action_detail"]
        self.assertEqual(notice, blocked_before["error"])
        self.assertTrue(notice.startswith("녹음이 자동으로 끝났습니다."))
        self.assertIn("녹음한 기기에서 이 회의를 다시 열어", notice)
        self.assertNotIn("조각", notice)
        self.assertNotIn("바이트", notice)
        self.assertNotIn("받은 음성으로 회의록 만들기", notice)
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        stop = json.dumps({"session_id": sid, "duration_seconds": 5.0,
                           "chunk_total": 2,
                           "chunk_produced": 2}).encode("utf-8")
        status, body = self.request("POST", "/api/meetings/stop", body=stop,
                                    headers=jheaders)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body).get("ok"))
        self.assertEqual(getattr(sess, "expected_source", ""), "client")
        self.assertEqual(sess.stopped_at.isoformat(), first_stopped)
        self.assertEqual(sess.duration_seconds, first_duration)
        self.assertEqual(sess.stop_reason, "auto")
        blocked_after = mixin._meet_transcribe_blocked(self.server, sess)
        self.assertIsNone(blocked_after)

    def _auto_stopped_chunked_session(self, title):
        import datetime
        sess = self.backend.session_manager.create_session(title=title, project="Demo")
        sess.append_chunk_checked(b"\x1a\x45\xdf\xa3" + b"\x00" * 50, seq=0)
        sess.append_chunk_checked(b"\x42\x86" + b"\x01" * 50, seq=1)
        past = datetime.datetime.now() - datetime.timedelta(seconds=4 * 3600 + 60)
        sess.created_at = past
        sess.recording_started_at = past.isoformat()
        self.assertTrue(sess.auto_stop_if_overdue())
        self.assertEqual(getattr(sess, "expected_source", ""), "auto")
        return sess

    def _confirm_stop_with_failing_writes(self, sess, failures):
        """POST a client confirmation stop while the next `failures` metadata
        writes raise; returns (status, payload)."""
        from unittest import mock
        from realminute.recording import atomic_write_json
        left = failures

        def flaky(path, data):
            nonlocal left
            # PR250 also saves the provisional declaration. Fail confirmation
            # writes specifically so this still targets the two #83 boundaries.
            if left > 0 and data.get("expected_source") == "client":
                left -= 1
                raise OSError("synthetic storage failure")
            return atomic_write_json(path, data)

        stop = json.dumps({"session_id": sess.session_id, "duration_seconds": 5.0,
                           "chunk_total": 2, "chunk_produced": 2}).encode("utf-8")
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        with mock.patch("realminute.recording.atomic_write_json", side_effect=flaky):
            status, body = self.request("POST", "/api/meetings/stop", body=stop, headers=headers)
        return status, json.loads(body)

    def _reloaded(self, sess):
        from realminute.recording import SessionManager
        return SessionManager(
            base_dir=self.backend.session_manager.base_dir).get_session(sess.session_id)

    def test_meet_stop_persists_confirmation_after_one_failed_save(self):
        """#83 review: a one-time save failure of the client confirmation after
        a persisted automatic stop must not leave the stored session 'auto'."""
        sess = self._auto_stopped_chunked_session("Confirm save retry")
        first_stopped = sess.stopped_at
        status, payload = self._confirm_stop_with_failing_writes(sess, 1)
        self.assertEqual(status, 200, payload)
        reloaded = self._reloaded(sess)
        self.assertEqual(reloaded.expected_source, "client")
        self.assertEqual(reloaded.stopped_at, first_stopped)
        self.assertEqual(reloaded.stop_reason, "auto")
        self.assertIsNone(web.MeetingsHandlerMixin._meet_transcribe_blocked(self.server, reloaded))

    def test_meet_stop_reports_unsaved_confirmation_and_retry_saves_it(self):
        """When the confirmation cannot be written at all, stop says so, and a
        repeat stop (which takes the completed shortcut) writes it."""
        sess = self._auto_stopped_chunked_session("Confirm save failure")
        status, payload = self._confirm_stop_with_failing_writes(sess, 2)
        self.assertEqual(status, 500, payload)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["block"], "stop-unsaved")
        self.assertEqual(self._reloaded(sess).expected_source, "auto")
        status, payload = self._confirm_stop_with_failing_writes(sess, 0)
        self.assertEqual(status, 200, payload)
        reloaded = self._reloaded(sess)
        self.assertEqual(reloaded.expected_source, "client")
        self.assertIsNone(web.MeetingsHandlerMixin._meet_transcribe_blocked(self.server, reloaded))

    def _overdue(self, sess):
        import datetime
        past = datetime.datetime.now() - datetime.timedelta(seconds=4 * 3600 + 60)
        sess.created_at = past
        sess.recording_started_at = past.isoformat()
        self.assertTrue(sess.auto_stop_if_overdue())
        self.assertEqual(getattr(sess, "expected_source", ""), "auto")

    def _post_stop(self, payload):
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, body = self.request("POST", "/api/meetings/stop",
                                    body=json.dumps(payload).encode("utf-8"), headers=headers)
        return status, json.loads(body)

    def test_meet_stop_retry_stores_inputs_lost_to_a_failed_confirmation(self):
        """#83 review: a confirmation that persisted expected_source=client but
        failed to save its optional inputs must not turn the identical retry
        into a no-op success; the retry stores the inputs."""
        from unittest import mock
        sess = self._auto_stopped_chunked_session("Confirm input retry")
        first = (sess.stopped_at, sess.duration_seconds, sess.stop_reason)
        stop = {"session_id": sess.session_id, "duration_seconds": 5.0,
                "chunk_total": 2, "chunk_produced": 2,
                "memo_text": "Synthetic memo for the demo meeting",
                "participants_text": "Alex Demo, Robin Sample"}
        with mock.patch.object(sess, "save_participants_text",
                               side_effect=OSError("synthetic storage failure")):
            status, payload = self._post_stop(stop)
        self.assertEqual(status, 500, payload)
        self.assertEqual(payload["block"], "input-unsaved")
        self.assertEqual(self._reloaded(sess).expected_source, "client")
        self.assertFalse(self._reloaded(sess).client_finalized)
        self.assertTrue(sess.client_stop_unconfirmed())
        self.assertFalse(sess.participants_raw_path.exists())
        status, payload = self._post_stop(stop)
        self.assertEqual(status, 200, payload)
        self.assertEqual(sess.participants_raw_path.read_text(encoding="utf-8"),
                         "Alex Demo, Robin Sample")
        self.assertEqual(sess.memo_raw_path.read_text(encoding="utf-8").rstrip(),
                         "Synthetic memo for the demo meeting")
        reloaded = self._reloaded(sess)
        self.assertTrue(reloaded.client_finalized)
        self.assertEqual((reloaded.stopped_at, reloaded.duration_seconds,
                          reloaded.stop_reason), first)

    def test_meet_stop_retry_after_auto_stop_keeps_assembly_gate(self):
        """#83 review: while the last received chunk cannot be assembled, every
        confirmation stop is refused; once storage recovers, the stop assembles
        the audio and keeps the first stop record."""
        sess, a = self._session_with_unassembled_final_chunk("Confirm assembly retry")
        self._overdue(sess)
        first = (sess.stopped_at, sess.duration_seconds, sess.stop_reason)
        stop = {"session_id": sess.session_id, "duration_seconds": 5.0,
                "chunk_total": 2, "chunk_produced": 2}
        with self._unreadable_parts():
            for _ in range(2):
                status, payload = self._post_stop(stop)
                self.assertEqual(status, 409, payload)
                self.assertEqual(payload["block"], "chunk-unassembled")
                self.assertEqual(sess.audio_path.read_bytes(), a)
                self.assertFalse(self._reloaded(sess).client_finalized)
        status, payload = self._post_stop(stop)
        self.assertEqual(status, 200, payload)
        self.assertNotEqual(sess.audio_path.read_bytes(), a)
        self.assertTrue(sess.chunk_gate()["ok"])
        self.assertEqual((sess.stopped_at, sess.duration_seconds, sess.stop_reason), first)
        reloaded = self._reloaded(sess)
        self.assertEqual(reloaded.expected_source, "client")
        self.assertTrue(reloaded.client_finalized)
        self.assertEqual((reloaded.stopped_at, reloaded.duration_seconds,
                          reloaded.stop_reason), first)

    def test_meet_repeat_stop_of_finished_session_keeps_record(self):
        """#83: a repeated full /stop of a confirmed session re-runs the checks
        and succeeds without rewriting the first stop record."""
        sess = self._auto_stopped_chunked_session("Repeat finished stop")
        first = (sess.stopped_at, sess.duration_seconds, sess.stop_reason)
        stop = {"session_id": sess.session_id, "duration_seconds": 5.0,
                "chunk_total": 2, "chunk_produced": 2}
        for _ in range(2):
            status, payload = self._post_stop(stop)
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["session"]["stop_reason"], "auto")
        reloaded = self._reloaded(sess)
        self.assertEqual(reloaded.expected_source, "client")
        self.assertEqual((reloaded.stopped_at, reloaded.duration_seconds,
                          reloaded.stop_reason), first)

    def test_meet_transcribe_fails_closed_when_assembly_retry_errors(self):
        sess, a = self._session_with_unassembled_final_chunk("조립 재시도 실패 전사")
        sess.expected_chunks = 2  # the client total was confirmed
        jheaders = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        req = json.dumps({"session_id": sess.session_id}).encode("utf-8")
        with self._unreadable_parts():
            status, body = self.request("POST", "/api/meetings/transcribe", body=req,
                                        headers=jheaders)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["block"], "chunk-unassembled")
        self.assertEqual(sess.audio_path.read_bytes(), a)

    def test_meet_transcribe_refuses_live_while_portal_recording(self):
        """#180: live transcribe is refused while a portal recording is still open."""
        from unittest.mock import patch
        sess = self.backend.session_manager.create_session(
            title="Open recording", project="demo",
            recording_source="portal_recording")
        sess.append_chunk_checked(b"\x1a\x45\xdf\xa3" + b"\x00" * 64, seq=None)
        self.assertEqual(sess.status, "recording")
        probe = object.__new__(_Host)
        jheaders = {"X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json"}
        req = json.dumps({"session_id": sess.session_id, "dry_run": False,
                          "force_short": True}).encode("utf-8")
        with patch.object(sess, "verify_effective_audio",
                           return_value={"ok": True}), \
                patch.object(self.backend.job_runner, "submit",
                             return_value=({"job_id": "demo-job",
                                            "stage": "queued"}, True)) as submit:
            self.assertEqual(
                _Host._meet_transcribe_blocked(probe, sess)["block"],
                "recording-open")
            status, body = self.request("POST", "/api/meetings/transcribe",
                                        body=req, headers=jheaders)
            self.assertEqual(status, 409, body)
            self.assertEqual(json.loads(body)["block"], "recording-open")
            submit.assert_not_called()
        # uploads never stop, so they stay allowed while still recording.
        upload = self.backend.session_manager.create_session(
            title="Open upload", project="demo", recording_source="upload")
        upload.append_chunk_checked(b"\x1a\x45\xdf\xa3" + b"\x00" * 64,
                                    seq=None)
        self.assertEqual(upload.status, "recording")
        with patch.object(upload, "verify_effective_audio",
                           return_value={"ok": True}):
            self.assertIsNone(_Host._meet_transcribe_blocked(probe, upload))
        # stopping the portal recording opens the gate again.
        sess.stop(duration_seconds=120.0)
        with patch.object(sess, "verify_effective_audio",
                           return_value={"ok": True}):
            self.assertIsNone(_Host._meet_transcribe_blocked(probe, sess))


    # 「+ 새 회의」는 녹음 전에 서버에 「준비 중」 회의를 만든다(#228 C).
    H = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}

    def post(self, path, body):
        status, raw = self.request("POST", path, json.dumps(body).encode(), self.H)
        return status, json.loads(raw)

    def prepare(self, **extra):
        status, data = self.post("/api/meetings/start", {"prepare": True, "time_zone": "Asia/Seoul", **extra})
        self.assertEqual(status, 200, data)
        return self.backend.session_manager.get_session(data["session_id"])

    def test_preparing_meeting_is_saved_and_pushed_as_preparing(self):
        from unittest import mock
        from realminute import live
        sent = []
        with mock.patch.object(live.HUB, "session_changed", side_effect=sent.append):
            sess = self.prepare(title="Demo planning")
        self.assertEqual(sess.status, "preparing")
        self.assertEqual(sent[0]["status"], "preparing")  # 첫 알림부터 준비 중이다
        meta = json.loads(sess.meta_path.read_text(encoding="utf-8"))
        self.assertEqual((meta["status"], meta["recording_source"], meta["recording_started_at"]),
                         ("preparing", "", None))
        self.assertFalse(sess.to_dict()["recording_stalled"])
        # 다시 띄워도 준비 중으로 남는다.
        from realminute.recording import SessionManager
        again = SessionManager(base_dir=Path(self.backend.recordings_dir))
        self.assertEqual(again.get_session(sess.session_id).status, "preparing")
        # 녹음 전에는 마치거나 회의록을 만들 수 없다.
        status, data = self.post("/api/meetings/stop", {"session_id": sess.session_id})
        self.assertEqual((status, data.get("block")), (409, "not-started"))
        probe = object.__new__(_Host)
        self.assertEqual(_Host._meet_transcribe_blocked(probe, sess)["block"], "not-recorded")
        from urllib.parse import quote
        status, raw = self.request("POST", f"/api/meetings/chunk?session_id={quote(sess.session_id)}&seq=0",
                                   b"RIFF" + b"\x00" * 20, {"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(status, 409, raw)

    def test_preparing_meeting_is_taken_over_by_recording_without_touching_what_was_written(self):
        from unittest import mock
        from realminute import memo_lines
        sess = self.prepare()
        sid = sess.session_id
        status, data = self.post("/api/meetings/memo", {
            "session_id": sid, "title": "Demo kickoff", "venue": "Room 2"})
        self.assertEqual(status, 200, data)
        memo_lines.merge_outside(sess, [{"id": "b1", "text": "Agenda written before the recording."}])
        room_log = sess.session_dir / "collab" / "memo.jsonl"
        room_log.parent.mkdir(exist_ok=True)
        room_log.write_text('{"base": 0}\n{"u": "AAE="}\n', encoding="utf-8")
        who = {"id": "jiho@example.com", "name": "Jiho"}
        with mock.patch.object(web, "_IDENTITY", lambda handler: who):
            status, data = self.post("/api/meetings/start", {
                "prepared_session_id": sid, "title": "Stale device title", "venue": "",
                "memo_blocks": [{"id": "old", "text": "Stale device memo."}],
                "participants_text": "Demo Co: Stale", "time_zone": "Asia/Seoul",
                "recording_started_at": "2026-10-13T10:00:00+09:00", "mime_type": "audio/ogg"})
        self.assertEqual(status, 200, data)
        self.assertEqual((data["session_id"], data["adopted"]), (sid, True))
        self.assertEqual(room_log.read_text(encoding="utf-8"), '{"base": 0}\n{"u": "AAE="}\n')
        self.assertEqual((sess.status, sess.recording_source), ("recording", "portal_recording"))
        self.assertEqual((sess.title, sess.venue), ("Demo kickoff", "Room 2"))
        blocks = json.loads(sess.memo_blocks_path.read_text(encoding="utf-8"))
        self.assertEqual([b["text"] for b in blocks], ["Agenda written before the recording."])
        self.assertFalse(sess.participants_raw_path.exists())
        self.assertEqual((sess.recording_started_at, sess.meeting_date), ("2026-10-13T10:00:00+09:00", "2026-10-13"))
        self.assertEqual((sess.owner, sess.owner_name), ("jiho@example.com", "Jiho"))
        self.assertIn("at", sess.prepared_by)
        self.assertEqual(sess.audio_path.name, "audio.ogg")
        self.assertTrue(sess.audio_path.exists())
        self.assertFalse((sess.session_dir / "audio.webm").exists())
        # 응답을 잃고 같은 사람이 다시 보냈다(음성이 오기 전): 같은 회의를 돌려준다.
        with mock.patch.object(web, "_IDENTITY", lambda handler: who):
            status, data = self.post("/api/meetings/start", {"prepared_session_id": sid})
        self.assertEqual((status, data["session_id"], data.get("adopted")), (200, sid, True))
        # 시작 시각이 화면 기준이라 오래전이어도, 조각이 오기 시작했으면 끊김이 아니다.
        from urllib.parse import quote
        status, payload = self._meet_chunk(quote(sid), 0, b"OggS" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        self.assertFalse(sess.to_dict()["recording_stalled"])
        # 두 번째 기기는 넘겨받지 못하고 새 회의를 받는다.
        status, data = self.post("/api/meetings/start", {"prepared_session_id": sid, "title": "Second device"})
        self.assertEqual(status, 200, data)
        self.assertNotEqual(data["session_id"], sid)
        self.assertEqual((data["adopted"], data["adopt_block"]), (False, "already-started"))

    def _cloud_start(self, sid, item, **extra):
        return self.post("/api/meetings/start", {
            "prepared_session_id": sid, "relay": "cloud", "relay_item": item,
            "recording_started_at": "2026-10-28T10:00:00+09:00", "time_zone": "Asia/Seoul",
            "mime_type": "audio/webm", **extra})

    def test_direct_cloud_adopt_then_the_intake_adopts_the_same_start_without_a_second_session(self):
        from unittest import mock
        from urllib.parse import quote
        sess = self.prepare(title="Demo cloud start")
        sid = sess.session_id
        before = len(self.backend.session_manager.sessions)
        item = "0b6f2c1e-3c0e-4a52-9d51-7f3f0c9a1b11"
        who = {"id": "jiho@example.com", "name": "Jiho"}
        with mock.patch.object(web, "_IDENTITY", lambda handler: who):
            status, data = self._cloud_start(sid, item, adopt_only=True)
        self.assertEqual((status, data["session_id"], data["adopted"]), (200, sid, True))
        self.assertEqual((sess.status, sess.recording_source, sess.recording_relay),
                         ("recording", "portal_recording", "cloud"))
        status, payload = self._meet_chunk(quote(sid), 0, b"OggS" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        stamp = sess.prepared_by["at"]
        sess.prepared_by["at"] = "2026-10-28T09:00:00"
        status, data = self._cloud_start(sid, item, recording_started_at="2026-10-28T10:00:05+09:00")
        self.assertEqual((status, data["session_id"], data.get("adopted")), (200, sid, True))
        self.assertEqual(len(self.backend.session_manager.sessions), before)
        self.assertEqual((sess.status, sess.recording_relay, sess.owner), ("recording", "cloud", "jiho@example.com"))
        self.assertEqual(sess.recording_started_at, "2026-10-28T10:00:00+09:00")
        self.assertNotEqual(stamp, "")

    def test_the_intake_repeating_a_start_keeps_what_the_start_button_showed(self):
        from unittest import mock
        sid = self.prepare(title="Demo cloud start").session_id
        item = "3c9a7d12-6f4b-4c8e-a1d7-5e2b8f0c3d33"
        shown = {"sends_to": ["gemini"]}
        with mock.patch.object(self.backend, "require_press", True):
            for extra, allowed in (({"adopt_only": True, "record_choice": shown}, True), ({}, True),
                                   ({"prepared_session_id": None}, True), ({"record_choice": None}, False)):
                status, data = self._cloud_start(sid, item, **extra)
                self.assertEqual((status, data["session_id"]), (200, sid), data)
                self.assertEqual(self.backend.record_may_send(sid, "gemini"), allowed, extra)

    def test_intake_adopt_before_the_direct_one_keeps_one_session(self):
        from urllib.parse import quote
        sess = self.prepare(title="Demo cloud start")
        sid = sess.session_id
        before = len(self.backend.session_manager.sessions)
        item = "7a1d5e90-52a3-4e1b-8b0e-0d3d9f6c2a22"
        status, data = self._cloud_start(sid, item)
        self.assertEqual((status, data["session_id"], data["adopted"]), (200, sid, True))
        status, payload = self._meet_chunk(quote(sid), 0, b"OggS" + b"\x00" * 20)
        self.assertEqual(status, 200, payload)
        status, data = self._cloud_start(sid, item, adopt_only=True)
        self.assertEqual((status, data["session_id"], data.get("adopted")), (200, sid, True))
        self.assertEqual(len(self.backend.session_manager.sessions), before)
        self.assertEqual((sess.status, sess.recording_relay), ("recording", "cloud"))

    def test_direct_adopt_of_a_taken_meeting_never_makes_a_new_meeting(self):
        sess = self.prepare(title="Demo cloud start")
        sid = sess.session_id
        status, data = self._cloud_start(sid, "item-one", adopt_only=True)
        self.assertEqual((status, data["adopted"]), (200, True))
        before = len(self.backend.session_manager.sessions)
        status, data = self._cloud_start(sid, "item-two", adopt_only=True)
        self.assertEqual((status, data["ok"], data["block"]), (409, False, "already-started"))
        self.assertEqual(len(self.backend.session_manager.sessions), before)
        self.assertEqual(sess.prepared_by["relay_item"], "item-one")

    def test_preparing_meeting_is_taken_over_by_an_upload(self):
        from urllib.parse import quote
        sess = self.prepare(title="Demo upload")
        sid = sess.session_id
        status, raw = self.request(
            "POST", f"/api/meetings/upload?prepared_session_id={quote(sid)}&title=Stale&mime_type=audio/mp4"
                    "&meeting_date=2026-10-01&time_zone=Asia/Seoul",
            b"synthetic audio", {"X-Requested-With": "XMLHttpRequest", "Content-Type": "audio/mp4"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["session_id"], sid)
        self.assertEqual((sess.status, sess.recording_source, sess.title), ("recording", "upload", "Demo upload"))
        self.assertEqual((sess.audio_path.name, sess.meeting_date), ("audio.m4a", "2026-10-01"))
        self.assertEqual(sess.audio_path.read_bytes(), b"synthetic audio")

    def test_audio_mime_type_is_case_insensitive(self):
        """#279: MIME types are case-insensitive, so Audio/WebM uploads like audio/webm."""
        from urllib.parse import quote
        for mime in ("Audio/WebM", "AUDIO/WEBM"):
            with self.subTest(mime=mime):
                status, data = self.post("/api/meetings/start",
                                         {"title": "Demo mime case", "mime_type": mime})
                self.assertEqual(status, 200, data)
                sess = self.backend.session_manager.get_session(data["session"]["session_id"])
                self.assertEqual(sess.mime_type, "audio/webm")
        for mime in ("Audio/WebM", "AUDIO/WEBM"):
            with self.subTest(mime=f"upload:{mime}"):
                sess = self.prepare(title="Demo mime upload")
                sid = sess.session_id
                status, raw = self.request(
                    "POST", f"/api/meetings/upload?prepared_session_id={quote(sid)}&title=Demo"
                            f"&mime_type={quote(mime, safe='')}&meeting_date=2026-10-01&time_zone=Asia/Seoul",
                    b"synthetic audio", {"X-Requested-With": "XMLHttpRequest",
                                         "Content-Type": "audio/webm"})
                self.assertEqual(status, 200, raw)

    def test_preparing_meetings_left_empty_are_moved_to_the_trash(self):
        import os
        import time
        mgr = self.backend.session_manager
        empty = self.prepare()
        titled = self.prepare(title="Demo titled")
        memo = self.prepare()
        self.post("/api/meetings/memo", {"session_id": memo.session_id, "memo_lines": [
            {"op": "put", "id": "b1", "base": None, "value": {"text": "Keep me."}, "write": "w1"}]})
        roomed = self.prepare()
        (roomed.session_dir / "collab").mkdir()
        (roomed.session_dir / "collab" / "memo.jsonl").write_text('{"base": 0}\n{"u": "AAE="}\n')
        fresh = self.prepare()
        old = time.time() - 7200
        for sess in (empty, titled, memo, roomed):
            for path in sess.session_dir.rglob("*"):
                os.utime(path, (old, old))
        moved = mgr.sweep_empty_preparing()
        self.assertEqual(moved, [empty.session_id])
        self.assertIsNone(mgr.get_session(empty.session_id))
        self.assertTrue(any(p.name.startswith(empty.session_id) for p in (Path(self.backend.recordings_dir) / "_trash").iterdir()))
        for kept in (titled, memo, roomed, fresh):
            self.assertIsNotNone(mgr.get_session(kept.session_id), kept.title)

    def test_automatic_discard_never_trashes_a_meeting_adopted_by_a_recorder(self):
        session = self.prepare()
        session.status = "recording"
        session._save_metadata()
        status, data = self.post("/api/meetings/discard", {"session_id": session.session_id, "empty_preparing_only": True})
        self.assertEqual((status, data.get("block")), (409, "not-empty"))
        self.assertIsNotNone(self.backend.session_manager.get_session(session.session_id))

    def test_discard_moves_only_an_untouched_preparing_meeting_to_the_trash(self):
        # #315: 다른 회의를 열 때 손대지 않은 「준비 중」 회의는 버리고, 적은 것이 있으면 둔다.
        mgr = self.backend.session_manager
        empty = self.prepare()
        status, data = self.post("/api/meetings/discard", {"session_id": empty.session_id})
        self.assertEqual(status, 200, data)
        self.assertIsNone(mgr.get_session(empty.session_id))
        self.assertTrue(any(p.name.startswith(empty.session_id) for p in (Path(self.backend.recordings_dir) / "_trash").iterdir()))
        for touched in (self.prepare(title="Demo titled"),
                        self.prepare(venue="Room 2"),
                        self.prepare(project="Demo project")):
            status, data = self.post("/api/meetings/discard", {"session_id": touched.session_id})
            self.assertEqual((status, data.get("block")), (409, "not-empty"))
            self.assertIsNotNone(mgr.get_session(touched.session_id), touched.title)
        memo = self.prepare()
        self.post("/api/meetings/memo", {"session_id": memo.session_id, "memo_lines": [
            {"op": "put", "id": "b1", "base": None, "value": {"text": "Keep me."}, "write": "w1"}]})
        status, data = self.post("/api/meetings/discard", {"session_id": memo.session_id})
        self.assertEqual((status, data.get("block")), (409, "not-empty"))
        self.assertIsNotNone(mgr.get_session(memo.session_id))


    def test_verified_reuse_marks_request_transcription_free(self):
        """#187: 검증된 전사를 재사용하는 보통 회의록 접수는 작성 차선으로.

        실제 접수 경로(POST /api/meetings/transcribe → request_info →
        job_lane_for)를 탄다. 검증된 전사가 없으면 전사 차선으로 둔다.
        """
        from unittest import mock
        from realminute import job as jobmod
        sess = self.prepare(title="Demo verified reuse")
        sid = sess.session_id
        sess.status = "completed"
        sess.audio_path.write_bytes(b"synthetic audio")
        sess._save_metadata()
        bodies = []

        def fake_submit(session_id, phase, request, fn_factory, on_accept=None):
            bodies.append(request)
            if on_accept is not None:
                on_accept()
            return {"job_id": "demo-job-187", "stage": "queued"}, True

        for verified, memo_only, silent, memo_text, want_free in (
            (True, False, False, "", True),
            (False, False, False, "", False),
            (False, True, True, "Agenda for the silent demo.", True),
            (False, True, False, "Agenda for the sounding demo.", False),
        ):
            with self.subTest(verified=verified, memo_only=memo_only):
                bodies.clear()
                sess.audio_check = {"silent": silent, "size": 1, "mtime": 0}
                for name in ("memo_blocks.json", "memo_lines.json"):
                    (sess.inputs_dir / name).unlink(missing_ok=True)
                if memo_text:
                    status, data = self.post("/api/meetings/memo", {"session_id": sid, "memo_lines": [
                        {"op": "put", "id": "b1", "base": None, "value": {"text": memo_text}, "write": "w1"}]})
                    self.assertEqual(status, 200, data)
                sess._save_metadata()
                with mock.patch.object(
                        RecordingServer, "_verified_transcript_available",
                        return_value=verified), \
                        mock.patch.object(
                            _Host, "_meet_transcribe_blocked", return_value=None), \
                        mock.patch.object(
                            self.backend.job_runner, "submit",
                            side_effect=fake_submit):
                    status, raw = self.request(
                        "POST", "/api/meetings/transcribe", json.dumps({
                            "session_id": sid, "dry_run": False,
                            "reuse_transcript": True, "memo_only": memo_only,
                            "force_short": True,
                        }).encode(), self.H)
                self.assertEqual(status, 202, raw)
                self.assertEqual(len(bodies), 1)
                request = bodies[0]
                self.assertIs(request.get("transcription_free"), want_free)
                self.assertEqual(
                    jobmod.job_lane_for("minutes", request),
                    "author" if want_free else "transcribe")


class TemporaryRecordingClaimTest(unittest.TestCase):
    setUpClass = WebSmokeTest.__dict__["setUpClass"]
    tearDownClass = WebSmokeTest.__dict__["tearDownClass"]
    request = WebSmokeTest.request

    def claim(self, typed, identity):
        with patch.object(web, "_IDENTITY", lambda _h: identity):
            body = {"device_principal": hashlib.sha256(identity["id"].encode()).hexdigest(),
                    "device_recording_key": uuid.uuid4().hex, "claimed_account": typed, "mime_type": "audio/webm"}
            status, raw = self.request("POST", "/api/meetings/start", json.dumps(body).encode(),
                                       {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        return status, json.loads(raw)

    def test_the_typed_account_may_claim_by_id_or_email(self):
        who = {"id": "u-1001", "name": "Demo", "email": "kim@example.com"}
        for typed in ("u-1001", " Kim@example.com "):
            status, data = self.claim(typed, who)
            self.assertEqual(status, 200, data)
            self.assertEqual(self.backend.session_manager.get_session(data["session_id"]).owner, "u-1001")

    def test_another_account_cannot_claim(self):
        before = set(self.backend.session_manager.sessions)
        status, data = self.claim("kim@example.com", {"id": "u-2002", "name": "Other", "email": "lee@example.com"})
        self.assertEqual((status, data.get("block")), (403, "device-claim"))
        self.assertEqual(set(self.backend.session_manager.sessions), before)


class _DownloadHost(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output quiet
        pass

    def _write(self, status, content_type: str, body: bytes, headers=None, **_kw) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(status, "application/json; charset=utf-8",
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _write_html(self, status, html: str, **_kw) -> None:
        self._write(status, "text/html; charset=utf-8", html.encode("utf-8"))

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query or "", keep_blank_values=True)
        if self._route_meetings_get(parsed.path, params, parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class TranscriptDownloadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _DownloadHost)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def request(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        data = resp.read()
        headers = dict(resp.getheaders())
        status = resp.status
        conn.close()
        return status, data, headers

    def _session_with_segments(self, segments):
        session = self.backend.session_manager.create_session(title="Download demo")
        (Path(session.session_dir) / "transcription_bundle.json").write_text(
            json.dumps({"metadata": {}, "segments": segments}), encoding="utf-8")
        return session

    def test_transcript_download_serves_txt_and_srt(self):
        session = self._session_with_segments([
            {"speaker": "spk_1", "start_sec": 135.0, "end_sec": 140.0, "text": "hello"},
            {"speaker": "spk_2", "start_sec": 140.0, "end_sec": 145.5, "text": "world"},
        ])
        sid = session.session_id
        status, body, headers = self.request(
            f"/api/meetings/transcript/download?session_id={sid}&format=txt")
        self.assertEqual(status, 200, body)
        self.assertIn("text/plain", headers.get("Content-Type", ""))
        self.assertIn(".txt", headers.get("Content-Disposition", ""))
        self.assertEqual(
            body.decode("utf-8"),
            "[00:02:15] spk_1: hello\n[00:02:20] spk_2: world\n",
        )
        status, body, headers = self.request(
            f"/api/meetings/transcript/download?session_id={sid}&format=srt")
        self.assertEqual(status, 200, body)
        self.assertIn("x-subrip", headers.get("Content-Type", ""))
        self.assertIn(".srt", headers.get("Content-Disposition", ""))
        text = body.decode("utf-8")
        self.assertIn("00:02:15,000 --> 00:02:20,000", text)
        self.assertIn("spk_2: world", text)

    def test_transcript_download_rejects_unknown_format(self):
        session = self._session_with_segments([
            {"speaker": "spk_1", "start_sec": 1.0, "end_sec": 2.0, "text": "hello"},
        ])
        status, body, _ = self.request(
            f"/api/meetings/transcript/download?session_id={session.session_id}&format=vtt")
        self.assertEqual(status, 400, body)
        self.assertFalse(json.loads(body)["ok"])

    def test_transcript_download_without_segments_is_not_found(self):
        session = self.backend.session_manager.create_session(title="Empty demo")
        status, body, _ = self.request(
            f"/api/meetings/transcript/download?session_id={session.session_id}&format=txt")
        self.assertEqual(status, 404, body)
        self.assertFalse(json.loads(body)["ok"])


BRIEF_MINUTES = """# Weekly ops sync
-Weekly ops sync

## 회의 개요
- 목적: share weekly status
- 일시: 미확인

## 주요 결정사항 및 합의사항
- Ship v2 on Friday
- Freeze deploys on Thursday
- Skip the beta channel this time
- Extra decision beyond the cap

## 후속조치
- [ ] Mina to send the release note by Thursday
- Jun to verify the rollback plan
"""


class ShareBriefStateTest(unittest.TestCase):
    def _sha(self, text: str) -> str:
        import hashlib
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_decisions_and_todos_without_saved_brief_are_not_extracted(self):
        self.assertFalse(hasattr(web, "build_share_brief"))
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "minutes" / "v1"
            vdir.mkdir(parents=True)
            minutes_path = vdir / "minutes.md"
            minutes_path.write_text(BRIEF_MINUTES, encoding="utf-8")
            state = web.share_brief.read_share_brief_state(vdir, 1, self._sha(BRIEF_MINUTES))
            self.assertEqual(state["status"], "missing")
            self.assertEqual(state["source"], "none")
            self.assertFalse(state["stale"])
            self.assertEqual(state["brief"], "")
            self.assertEqual(minutes_path.read_text(encoding="utf-8"), BRIEF_MINUTES)

    def test_pending_wording_is_preserved_without_reclassification(self):
        saved_text = (
            "확정:\n- 배포 일정 금요일 확정 (담당: 김민아, 기한: 10월 16일)\n"
            "보류:\n- 보조 도구 도입 검토 보류 (담당·기한 미정)"
        )
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            vdir = sdir / "minutes" / "v1"
            vdir.mkdir(parents=True)
            (vdir / "minutes.md").write_text(BRIEF_MINUTES, encoding="utf-8")
            digest = self._sha(BRIEF_MINUTES)
            saved = web.share_brief.save_manual_share_brief(sdir, 1, digest, saved_text)
            self.assertEqual(saved["status"], "ready")
            self.assertEqual(saved["brief"], saved_text)
            self.assertIn("보류:", saved["brief"])
            self.assertIn("미정", saved["brief"])
            self.assertEqual((vdir / "minutes.md").read_text(encoding="utf-8"), BRIEF_MINUTES)

    def test_rejects_oversized_and_nul_share_brief_without_truncating(self):
        oversized = "x" * (web.share_brief.SHARE_BRIEF_MAX_CHARS + 1)
        self.assertIsNone(web.share_brief.clean_share_brief(oversized))
        self.assertIsNone(web.share_brief.clean_share_brief("ok\x00bad"))
        self.assertEqual(web.share_brief.clean_share_brief("  keep  "), "keep")

    def test_blank_brief_leaves_no_record(self):
        from realminute.minutes_artifacts import MinutesArtifacts
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            vdir = sdir / "minutes" / "v1"
            vdir.mkdir(parents=True)
            (vdir / "minutes.md").write_text(BRIEF_MINUTES, encoding="utf-8")
            (vdir / web.share_brief.SHARE_BRIEF_RAW_FILE).write_text("   \n  ", encoding="utf-8")
            with MinutesArtifacts(sdir) as artifacts:
                result = web.share_brief.harvest_share_brief(
                    artifacts, ("minutes", "v1"), 1, self._sha(BRIEF_MINUTES),
                )
                artifacts.commit()
            self.assertIsNone(result)
            self.assertFalse((vdir / web.share_brief.SHARE_BRIEF_FILE).exists())

    def test_version_or_hash_mismatch_blocks_stale_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            vdir = sdir / "minutes" / "v1"
            vdir.mkdir(parents=True)
            digest_v1 = self._sha(BRIEF_MINUTES)
            digest_v2 = self._sha(BRIEF_MINUTES + "\n- 수정됨\n")
            web.share_brief.save_manual_share_brief(sdir, 1, digest_v1, "확정:\n- v1 요약")
            stale_hash = web.share_brief.read_share_brief_state(vdir, 1, digest_v2)
            self.assertEqual(stale_hash["status"], "stale")
            self.assertTrue(stale_hash["stale"])
            self.assertEqual(stale_hash["brief"], "")
            stale_ver = web.share_brief.read_share_brief_state(vdir, 2, digest_v1)
            self.assertEqual(stale_ver["status"], "stale")
            self.assertTrue(stale_ver["stale"])
            self.assertEqual(stale_ver["brief"], "")

    def test_manual_brief_stays_isolated_per_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            v1 = sdir / "minutes" / "v1"
            v2 = sdir / "minutes" / "v2"
            v1.mkdir(parents=True)
            v2.mkdir(parents=True)
            (v1 / "minutes.md").write_text(BRIEF_MINUTES, encoding="utf-8")
            (v2 / "minutes.md").write_text(BRIEF_MINUTES + "\n- 후속\n", encoding="utf-8")
            web.share_brief.save_manual_share_brief(sdir, 1, self._sha(BRIEF_MINUTES), "확정:\n- v1")
            s2 = web.share_brief.read_share_brief_state(
                v2, 2, self._sha(BRIEF_MINUTES + "\n- 후속\n"),
            )
            self.assertEqual(s2["status"], "missing")
            self.assertEqual(s2["brief"], "")


class ShareBriefRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _DownloadHost)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def request(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        conn.close()
        return status, data

    def _session_with_minutes(self):
        session = self.backend.session_manager.create_session(title="Brief demo")
        minutes_dir = Path(session.session_dir) / "minutes" / "v1"
        minutes_dir.mkdir(parents=True)
        (minutes_dir / "minutes.md").write_text(BRIEF_MINUTES, encoding="utf-8")
        (minutes_dir.parent / "index.json").write_text(
            json.dumps({"current_version": 1, "versions": [{"version": 1}]},
                       ensure_ascii=False),
            encoding="utf-8")
        return session

    def _write_saved_brief(self, session, brief: str, version: int = 1, source: str = "ai") -> str:
        import hashlib
        vdir = Path(session.session_dir) / "minutes" / f"v{version}"
        digest = hashlib.sha256((vdir / "minutes.md").read_text(encoding="utf-8").encode("utf-8")).hexdigest()
        record = web.share_brief.build_share_brief_record(version, digest, source, brief)
        (vdir / web.share_brief.SHARE_BRIEF_FILE).write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        return digest

    def test_brief_routes_serve_saved_brief(self):
        session = self._session_with_minutes()
        saved_brief = (
            "[회의 공유] Weekly ops sync\n"
            "결정:\n- Ship v2 on Friday\n"
            "할 일:\n- Mina to send the release note by Thursday"
        )
        self._write_saved_brief(session, saved_brief)
        minutes_path = Path(session.session_dir) / "minutes" / "v1" / "minutes.md"
        for route in ("/api/meetings/minutes/brief", "/api/meetings/minutes/share-brief"):
            status, body = self.request(f"{route}?session_id={session.session_id}")
            self.assertEqual(status, 200, body)
            data = json.loads(body)
            self.assertTrue(data["ok"])
            self.assertEqual(data["version"], 1)
            self.assertEqual(data["status"], "ready")
            self.assertEqual(data["source"], "ai")
            self.assertFalse(data["stale"])
            self.assertEqual(data["brief"], saved_brief)
        self.assertEqual(minutes_path.read_text(encoding="utf-8"), BRIEF_MINUTES)

    def test_brief_without_saved_sidecar_returns_missing(self):
        session = self._session_with_minutes()
        for route in ("/api/meetings/minutes/brief", "/api/meetings/minutes/share-brief"):
            status, body = self.request(f"{route}?session_id={session.session_id}")
            self.assertEqual(status, 200, body)
            data = json.loads(body)
            self.assertEqual(data["status"], "missing")
            self.assertEqual(data["source"], "none")
            self.assertFalse(data["stale"])
            self.assertEqual(data["brief"], "")

    def test_brief_blocks_stale_summary_after_version_or_hash_change(self):
        session = self._session_with_minutes()
        self._write_saved_brief(session, "결정:\n- Ship v2 on Friday", version=1)
        v2 = Path(session.session_dir) / "minutes" / "v2"
        v2.mkdir()
        (v2 / "minutes.md").write_text(
            BRIEF_MINUTES.replace("Ship v2 on Friday", "Ship v2 on Monday"), encoding="utf-8",
        )
        (v2.parent / "index.json").write_text(
            json.dumps({"current_version": 2, "versions": [{"version": 1}, {"version": 2}]}),
            encoding="utf-8",
        )
        status, body = self.request(f"/api/meetings/minutes/brief?session_id={session.session_id}&version=2")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["status"], "missing")

        stale_path = Path(session.session_dir) / "minutes" / "v1" / web.share_brief.SHARE_BRIEF_FILE
        stale_rec = json.loads(stale_path.read_text(encoding="utf-8"))
        stale_rec["source_sha256"] = "0" * 64
        stale_path.write_text(json.dumps(stale_rec), encoding="utf-8")
        status, body = self.request(f"/api/meetings/minutes/brief?session_id={session.session_id}&version=1")
        self.assertEqual(status, 200, body)
        data = json.loads(body)
        self.assertEqual(data["status"], "stale")
        self.assertTrue(data["stale"])
        self.assertEqual(data["brief"], "")

    def test_brief_routes_reject_unknown_session(self):
        for route in ("/api/meetings/minutes/brief", "/api/meetings/minutes/share-brief"):
            status, body = self.request(f"{route}?session_id=missing-session")
            self.assertEqual(status, 404, body)
            self.assertFalse(json.loads(body)["ok"])

    def test_legacy_recording_status_is_hidden_from_minutes_views(self):
        from unittest import mock

        session = self._session_with_minutes()
        version = Path(session.session_dir) / "minutes" / "v1"
        main = version / "minutes.md"
        external = version / "v1-e.md"
        diagnostic = "\n## 녹음 상태\n- Example recording diagnostic\n"
        original = BRIEF_MINUTES + diagnostic
        main.write_text(original, encoding="utf-8")
        external.write_text(original, encoding="utf-8")
        (version.parent / "index.json").write_text(json.dumps({
            "current_version": 1,
            "versions": [{"version": 1, "files": [{"name": external.name, "kind": "external"}]}],
        }), encoding="utf-8")
        query = f"?session_id={session.session_id}"
        renderer = mock.Mock()
        renderer.render.return_value = mock.Mock(html="<p>Example decision</p>", toc=[])
        security = mock.Mock()
        security.sanitize_html.side_effect = lambda html: html
        with mock.patch.object(web, "meet_markdown_render", renderer), mock.patch.object(web, "meet_security", security):
            for variant in ("main", "external"):
                status, body = self.request(f"/api/meetings/minutes/html{query}&variant={variant}")
                self.assertEqual(status, 200, body)
                self.assertTrue(json.loads(body)["ok"], body)
                renderer.render.assert_called_with(BRIEF_MINUTES + "\n")
        for route, field in (("minutes", "minutes"), ("compare", "external")):
            raw = json.loads(self.request(f"/api/meetings/{route}{query}")[1])
            viewed = json.loads(self.request(f"/api/meetings/{route}{query}&view=1")[1])
            self.assertEqual(raw[field], original)
            self.assertEqual(viewed[field], BRIEF_MINUTES + "\n")
        self.assertEqual(main.read_text(encoding="utf-8"), original)
        self.assertEqual(external.read_text(encoding="utf-8"), original)

    def test_brief_html_only_with_host_renderer(self):
        from unittest import mock
        session = self._session_with_minutes()
        self._write_saved_brief(session, "[회의 공유] Weekly ops sync\n결정:\n- Ship v2 on Friday")
        url = f"/api/meetings/minutes/brief?session_id={session.session_id}"
        self.assertNotIn("brief_html", json.loads(self.request(url)[1]))
        seen = []

        class Render:
            @staticmethod
            def render(text):
                seen.append(text)
                return type("R", (), {"html": "<p>rendered</p>"})()

        class Clean:
            @staticmethod
            def sanitize_html(html):
                return html.replace("rendered", "clean")

        with mock.patch.object(web, "meet_markdown_render", Render), mock.patch.object(web, "meet_security", Clean):
            data = json.loads(self.request(url)[1])
        self.assertEqual(data["brief_html"], "<p>clean</p>")
        self.assertIn("Ship v2 on Friday", data["brief"])
        # Each brief line keeps its own block once rendered.
        self.assertIn("**결정**\n\n- ", seen[0])

    def test_share_brief_markdown_keeps_lines_apart(self):
        md = web.share_brief_markdown("[회의 공유] Demo\n결정:\n- A\n- B\n할 일:\n- C")
        self.assertEqual(md, "**\\[회의 공유\\] Demo**\n\n**결정**\n\n- A\n- B\n\n**할 일**\n\n- C")

    def test_brief_without_minutes_is_not_found(self):
        session = self.backend.session_manager.create_session(title="No minutes yet")
        status, body = self.request(
            f"/api/meetings/minutes/brief?session_id={session.session_id}")
        self.assertEqual(status, 404, body)
        self.assertFalse(json.loads(body)["ok"])

    def test_brief_rejects_bad_version(self):
        session = self._session_with_minutes()
        status, body = self.request(
            f"/api/meetings/minutes/brief?session_id={session.session_id}&version=nope")
        self.assertEqual(status, 400, body)
        self.assertFalse(json.loads(body)["ok"])

    def _reviewed(self, changes=None):
        session = self._session_with_minutes()
        v2 = Path(session.session_dir) / "minutes" / "v2"
        v2.mkdir()
        (v2 / "minutes.md").write_text(BRIEF_MINUTES.replace("Ship v2 on Friday", "Ship v2 on Monday"),
                                        encoding="utf-8")
        review = {"of_version": 1, "report_text": "C2 · /home/someone/x · done"}
        if changes is not None:
            review["changes"] = changes
        (v2 / "meta.json").write_text(json.dumps({"version": 2, "trace": {"review": review}}), encoding="utf-8")
        return session

    def test_review_changes_from_the_reviewer(self):
        session = self._reviewed([{"type": "사실 정정", "section": "결정", "before": "금요일",
                                   "after": "월요일", "reason": "00:12:30 /home/u/rec/x.md"}])
        data = json.loads(self.request(
            f"/api/meetings/minutes/review-changes?session_id={session.session_id}&version=2")[1])
        self.assertEqual((data["source"], data["of_version"]), ("reviewer", 1))
        self.assertEqual(data["changes"][0]["after"], "월요일")
        self.assertNotIn("/home/", json.dumps(data, ensure_ascii=False))

    def test_review_changes_fall_back_to_a_paragraph_diff(self):
        session = self._reviewed()
        data = json.loads(self.request(
            f"/api/meetings/minutes/review-changes?session_id={session.session_id}&version=2")[1])
        self.assertEqual(data["source"], "diff")
        self.assertEqual(len(data["changes"]), 1)
        self.assertIn("Friday", data["changes"][0]["before"])
        self.assertIn("Monday", data["changes"][0]["after"])
        self.assertEqual(data["changes"][0]["type"], "")

    def test_review_changes_for_an_unreviewed_version_are_empty(self):
        session = self._session_with_minutes()
        data = json.loads(self.request(
            f"/api/meetings/minutes/review-changes?session_id={session.session_id}")[1])
        self.assertEqual((data["source"], data["changes"]), ("none", []))


if __name__ == "__main__":
    unittest.main()


class _PlaybackHost(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    """#57 host with the real `_write(status, content_type, body, headers)` order."""

    def log_message(self, *args):  # keep test output quiet
        pass

    def _write(self, status, content_type: str, body: bytes, headers=None) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(status, "application/json; charset=utf-8",
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query or "", keep_blank_values=True)
        if self._route_meetings_get(parsed.path, params, parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class WebPlaybackTest(unittest.TestCase):
    """#57 click-to-hear: timestamped segments feed the transcript buttons and
    the audio endpoint answers byte ranges so seeking plays that moment."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _PlaybackHost)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def request(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        head = dict(resp.getheaders())
        status = resp.status
        conn.close()
        return status, head, data

    def _session_with_media(self, audio=b"0123456789ABCDEF" * 64, segments=None):
        sess = self.backend.session_manager.create_session(title="playback demo")
        sess.audio_path.write_bytes(audio)
        bundle = {"segments": segments if segments is not None else [
            {"speaker": "spk_1", "start_sec": 1.5, "end_sec": 4.0, "text": "first line"},
            {"speaker": "spk_2", "start_sec": 5.0, "end_sec": 9.25, "text": "second line"},
        ]}
        (Path(sess.session_dir) / "transcription_bundle.json").write_text(
            json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        return sess

    def test_segments_serve_speaker_times_and_text(self):
        sess = self._session_with_media()
        status, _, raw = self.request(f"/api/meetings/transcript/segments?session_id={sess.session_id}")
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 2)
        first, second = payload["segments"]
        self.assertEqual((first["speaker"], first["start_sec"], first["end_sec"]), ("spk_1", 1.5, 4.0))
        self.assertEqual(first["text"], "first line")
        self.assertEqual((second["speaker"], second["start_sec"]), ("spk_2", 5.0))
        self.assertEqual(payload["total"], 2)
        self.assertIsNone(payload["next_offset"])

    def test_segments_continue_after_the_first_2000(self):
        segments = [
            {"speaker": "spk_1", "start_sec": i, "end_sec": i + 1,
             "text": f"Synthetic line {i}"}
            for i in range(2001)
        ]
        sess = self._session_with_media(segments=segments)
        bundle_path = Path(sess.session_dir) / "transcription_bundle.json"
        self.assertLess(bundle_path.stat().st_size, 16 * 1024 * 1024)
        url = f"/api/meetings/transcript/segments?session_id={sess.session_id}"
        status, _, raw = self.request(url)
        self.assertEqual(status, 200, raw)
        first = json.loads(raw)
        self.assertEqual(first["count"], 2000)
        self.assertEqual(len(first["segments"]), 2000)
        self.assertEqual(first["segments"][-1]["text"], "Synthetic line 1999")
        self.assertEqual(first["total"], 2001)
        self.assertEqual(first["next_offset"], 2000)

        status, _, raw = self.request(f"{url}&offset={first['next_offset']}")
        self.assertEqual(status, 200, raw)
        last = json.loads(raw)
        self.assertEqual(last["count"], 1)
        self.assertEqual(last["total"], 2001)
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["segments"], [segments[-1]])

        status, _, raw = self.request(f"{url}&offset=2001")
        self.assertEqual(status, 200, raw)
        past_end = json.loads(raw)
        self.assertEqual(past_end["segments"], [])
        self.assertEqual(past_end["count"], 0)
        self.assertEqual(past_end["total"], 2001)
        self.assertIsNone(past_end["next_offset"])

    def test_segments_continuation_counts_only_valid_entries(self):
        segments = [
            {"start_sec": i, "text": f"Synthetic line {i}"}
            for i in range(2000)
        ]
        sess = self._session_with_media(segments=[None, *segments,
            {"start_sec": "junk", "text": "bad time"},
            {"text": "   "},
            {"speaker": "spk_2", "start_sec": 2000, "end_sec": 2001,
             "text": "Synthetic final line"},
            "not a dict",
        ])
        url = f"/api/meetings/transcript/segments?session_id={sess.session_id}"
        status, _, raw = self.request(url)
        self.assertEqual(status, 200, raw)
        first = json.loads(raw)
        self.assertEqual(first["count"], 2000)
        self.assertEqual(first["total"], 2001)
        self.assertEqual(first["next_offset"], 2000)
        status, _, raw = self.request(f"{url}&offset={first['next_offset']}")
        self.assertEqual(status, 200, raw)
        last = json.loads(raw)
        self.assertEqual(last["count"], 1)
        self.assertEqual(last["segments"][0]["text"], "Synthetic final line")
        self.assertIsNone(last["next_offset"])

    def test_segments_invalid_offsets_are_400(self):
        sess = self._session_with_media()
        for offset in ("-1", "1.5", "junk", "", "9" * 5000):
            with self.subTest(offset=offset[:20]):
                status, _, raw = self.request(
                    f"/api/meetings/transcript/segments?session_id={sess.session_id}&offset={offset}")
                self.assertEqual(status, 400, raw)
                self.assertFalse(json.loads(raw)["ok"])

    def test_segments_without_a_bundle_is_404(self):
        sess = self.backend.session_manager.create_session(title="no bundle")
        status, _, raw = self.request(f"/api/meetings/transcript/segments?session_id={sess.session_id}")
        self.assertEqual(status, 404, raw)
        self.assertFalse(json.loads(raw)["ok"])

    def test_segments_skips_malformed_entries(self):
        sess = self._session_with_media(segments=[
            {"speaker": "spk_1", "start_sec": 2.0, "end_sec": 3.0, "text": "kept"},
            {"speaker": "spk_1", "start_sec": "junk", "end_sec": 3.0, "text": "bad time"},
            {"speaker": "spk_1", "start_sec": 1.0, "end_sec": 2.0, "text": "   "},
            "not a dict",
        ])
        status, _, raw = self.request(f"/api/meetings/transcript/segments?session_id={sess.session_id}")
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["segments"][0]["text"], "kept")

    def test_audio_full_response_advertises_ranges(self):
        sess = self._session_with_media()
        status, head, raw = self.request(f"/api/meetings/audio?session_id={sess.session_id}")
        self.assertEqual(status, 200, raw)
        self.assertEqual(head.get("Accept-Ranges"), "bytes")
        self.assertEqual(raw, sess.audio_path.read_bytes())

    def test_audio_range_returns_the_exact_slice(self):
        sess = self._session_with_media()
        status, head, raw = self.request(
            f"/api/meetings/audio?session_id={sess.session_id}", {"Range": "bytes=0-9"})
        self.assertEqual(status, 206, raw)
        self.assertEqual(raw, b"0123456789")
        self.assertEqual(head.get("Content-Range"), "bytes 0-9/1024")
        status, _, raw = self.request(
            f"/api/meetings/audio?session_id={sess.session_id}", {"Range": "bytes=100-"})
        self.assertEqual(status, 206, raw)
        self.assertEqual(raw, sess.audio_path.read_bytes()[100:])

    def test_audio_suffix_range_returns_the_tail(self):
        sess = self._session_with_media()
        status, head, raw = self.request(
            f"/api/meetings/audio?session_id={sess.session_id}", {"Range": "bytes=-8"})
        self.assertEqual(status, 206, raw)
        self.assertEqual(raw, sess.audio_path.read_bytes()[-8:])
        self.assertEqual(head.get("Content-Range"), "bytes 1016-1023/1024")

    def test_audio_unsatisfiable_range_is_416(self):
        sess = self._session_with_media()
        status, head, _ = self.request(
            f"/api/meetings/audio?session_id={sess.session_id}", {"Range": "bytes=9999-10000"})
        self.assertEqual(status, 416)
        self.assertEqual(head.get("Content-Range"), "bytes */1024")

    def test_audio_oversized_range_digits_get_controlled_responses(self):
        sess = self._session_with_media()
        body = sess.audio_path.read_bytes()
        huge = "9" * 5000
        status, head, _ = self.request(
            f"/api/meetings/audio?session_id={sess.session_id}", {"Range": f"bytes={huge}-"})
        self.assertEqual(status, 416)
        self.assertEqual(head.get("Content-Range"), f"bytes */{len(body)}")
        status, _, raw = self.request(
            f"/api/meetings/audio?session_id={sess.session_id}", {"Range": f"bytes=0-{huge}"})
        self.assertEqual(status, 206)
        self.assertEqual(raw, body)
        status, _, raw = self.request(
            f"/api/meetings/audio?session_id={sess.session_id}", {"Range": f"bytes=-{huge}"})
        self.assertEqual(status, 206)
        self.assertEqual(raw, body)

    def test_audio_without_a_file_is_404(self):
        sess = self.backend.session_manager.create_session(title="no audio")
        try:
            sess.audio_path.unlink()
        except OSError:
            pass
        status, _, raw = self.request(f"/api/meetings/audio?session_id={sess.session_id}")
        self.assertEqual(status, 404, raw)


class TestHwpxRenderErrorCause(unittest.TestCase):
    """#189: HWPX 실패는 진짜 원인(잘못된 서식·없는 템플릿·없는 렌더러·
    시간 초과)을 이름으로 밝히고 렌더러 로그를 응답에 남긴다."""

    TEMPLATE = "meeting_public_kr_v3"

    def setUp(self):
        import subprocess as sp
        from types import SimpleNamespace
        self._sp = sp
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backend = SimpleNamespace(recordings_dir=self.root)
        session_dir = self.root / "sess1"
        (session_dir / "minutes" / "v1").mkdir(parents=True)
        (session_dir / "minutes" / "v1" / "minutes.md").write_text(
            "# 회의\n", encoding="utf-8")
        self.session = SimpleNamespace(session_dir=session_dir, session_id="sess1")
        self.mixin = web.MeetingsHandlerMixin.__new__(web.MeetingsHandlerMixin)
        self._saved_root = web.REPO_ROOT
        self._saved_photos = web.meeting_photos
        web.REPO_ROOT = self.root
        web.meeting_photos = SimpleNamespace(photo_paths=lambda _d: [])

    def tearDown(self):
        web.REPO_ROOT = self._saved_root
        web.meeting_photos = self._saved_photos
        self.tmp.cleanup()

    def _render(self, template):
        minutes = self.session.session_dir / "minutes" / "v1" / "minutes.md"
        return self.mixin._meet_hwpx_render(
            self.backend, self.session, 1, minutes, template)

    def _install_template_files(self):
        base = (self.root / ".agents" / "skills" / "render-doc-hwpx-template" / "templates")
        base.mkdir(parents=True)
        (base / f"{self.TEMPLATE}.hwpx").write_bytes(b"PK fake template")
        (base / f"{self.TEMPLATE}.profile.json").write_text("{}", encoding="utf-8")

    def test_unknown_template_names_the_bad_id(self):
        status, payload = self._render("no_such_template")
        self.assertEqual(status, 400, payload)
        self.assertFalse(payload.get("ok"), payload)
        self.assertIn("no_such_template", payload.get("error", ""), payload)

    def test_missing_template_files_are_not_called_invalid(self):
        # 템플릿 파일이 하나도 없는 호스트: 원인은 '없음'이지 '부적합'이 아니다.
        status, payload = self._render(self.TEMPLATE)
        self.assertFalse(payload.get("ok"), payload)
        error = payload.get("error", "")
        self.assertIn(self.TEMPLATE, error, payload)
        self.assertIn("템플릿", error, payload)
        self.assertNotIn("서식이 올바르지", error, payload)

    def test_missing_renderer_names_the_renderer(self):
        self._install_template_files()
        _status, payload = self._render(self.TEMPLATE)
        self.assertFalse(payload.get("ok"), payload)
        self.assertIn("렌더러", payload.get("error", ""), payload)

    def test_renderer_timeout_names_the_timeout(self):
        from unittest import mock
        self._install_template_files()
        renderer = self.root / ".agents" / "tools" / "render_hwpx.py"
        renderer.parent.mkdir(parents=True, exist_ok=True)
        renderer.write_text("# fake renderer\n", encoding="utf-8")
        with mock.patch.object(
                web.subprocess, "run",
                side_effect=self._sp.TimeoutExpired("render_hwpx", 180)):
            _status, payload = self._render(self.TEMPLATE)
        self.assertFalse(payload.get("ok"), payload)
        self.assertIn("시간", payload.get("error", ""), payload)

    def test_bad_output_keeps_the_renderer_log(self):
        from unittest import mock
        self._install_template_files()
        renderer = self.root / ".agents" / "tools" / "render_hwpx.py"
        renderer.parent.mkdir(parents=True, exist_ok=True)
        renderer.write_text("# fake renderer\n", encoding="utf-8")

        def _bad_run(cmd, **kwargs):
            out = Path(cmd[cmd.index("--output") + 1])
            out.write_bytes(b"ZZ not a zip")
            return self._sp.CompletedProcess(cmd, 0, stdout="first-line\nboom-line", stderr="")

        with mock.patch.object(web.subprocess, "run", side_effect=_bad_run):
            _status, payload = self._render(self.TEMPLATE)
        self.assertFalse(payload.get("ok"), payload)
        self.assertIn("boom-line", payload.get("log", ""), payload)
