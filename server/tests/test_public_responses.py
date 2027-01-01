from __future__ import annotations

import ast
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

import test_live
import test_publish
import test_web
from realminute import authoring_choices
from realminute import job, live, publish, web
from realminute.failure_cause import (
    classify_failure, external_failure_sentence, public_error, safe_to_show, stored_error_for_reply)
from realminute.job import append_chat_message
from reference_consent_fixture import reference_consent_given

SERVER_ONLY = (
    "log_path", "bundle_path", "output_tail", "transcribe_cli", "transcribe_cli_dry_run",
    "audio_file", "effective_audio_file", "notes_file", "bundle_file", "cleaned_file",
)

STDERR = """exec
/bin/zsh -lc 'cat /etc/demo/rules.md' in /srv/demo/work succeeded
$ /opt/demo/bin/author-cli --sandbox workspace-write -m demo-model --add-dir /srv/demo team/work
cannot open "/data"
ffmpeg: /app: Permission denied
Error: ENOENT: /srv/demo team/recordings/s1/audio.webm"""
STDERR_PIECES = ("zsh", "/etc", "/srv", "/opt", "author-cli", "--sandbox", "demo-model", "/data", "ffmpeg", "/app",
                 "Permission denied", "ENOENT", "team/", "audio.webm")

SOURCE = Path(web.__file__).parent
RAW_ERRORS_NOT_SHOWN_IN_REPLIES = {"caption_budget.py": 1, "caption_google.py": 1, "failure_cause.py": 2,
                                   "intake.py": 3, "job.py": 2, "transcribe.py": 3}
LOG_CALLS = {"debug", "info", "warning", "error", "exception", "write", "print"}


def unsafe_text_lines(source: str) -> list[int]:
    found = []
    tree = ast.parse(source)
    shown_classes = {"safe_to_show"} | {
        node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
        and any(isinstance(item, ast.Assign) and item.targets[0].id == "safe_to_show" for item in node.body
                if isinstance(item, ast.Assign) and isinstance(item.targets[0], ast.Name))}

    def walk(node, caught):
        if isinstance(node, ast.Raise) and getattr(getattr(node.exc, "func", None), "id", "") not in shown_classes:
            return
        if isinstance(node, ast.ExceptHandler) and node.name:
            caught = caught | {node.name}
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            caught = caught | {arg.arg for arg in node.args.args
                               if arg.annotation and ast.unparse(arg.annotation).endswith(("Error", "Exception"))}
        shown = node.value if isinstance(node, ast.FormattedValue) else None
        if shown and "external_failure_sentence" not in ast.unparse(shown) and any(
                getattr(part, "attr", "") in ("stdout", "stderr") for part in ast.walk(shown)):
            found.append(node.lineno)
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in LOG_CALLS or name in ("public_error", "external_failure_sentence"):
                return
            if name in ("str", "repr") and node.args:
                shown = node.args[0]
        if isinstance(shown, ast.Name) and shown.id in caught:
            found.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, caught)

    walk(tree, frozenset())
    return found


class PublicResponseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_web.WebSmokeTest.setUpClass()
        cls.web = test_web.WebSmokeTest()

    @classmethod
    def tearDownClass(cls):
        test_web.WebSmokeTest.tearDownClass()

    def test_session_and_job_replies_hide_server_details(self):
        backend = self.web.backend
        session = self.web.prepare(title="Synthetic path exposure")
        session.stop(duration_seconds=180)
        session.last_transcript_receipt = {"mode": "live", "audio_file": str(session.audio_path),
                                           "bundle_path": str(session.bundle_path),
                                           "audio_cleanup": {"cleaned_file": "/opt/demo/cleaned.wav", "used_cleaned": True}}
        session.trim_info = {"trimmed_file": str(session.session_dir / "audio.trimmed.webm")}
        session.last_report_text = f"Saved to {session.session_dir}/minutes/v1/minutes.md"
        session._save_metadata()
        session.bundle_path.write_text(f"# 회의 원시 전사록 및 통합 컨텍스트\n\n- **오디오 파일**: `{session.audio_path.resolve()}`\n"
                                       f"- **소리 정리**: 원본은 그대로 두고 정리본(`{session.session_dir}/c.wav`)으로 전사함\n", encoding="utf-8")
        saved = session.meta_path.read_bytes()
        trace = session.session_dir / "minutes" / "v1" / "trace" / "author.md"
        trace.parent.mkdir(parents=True)
        (trace.parent.parent / "minutes.md").write_text("# Synthetic", encoding="utf-8")
        trace.write_text(f"read {session.bundle_path}", encoding="utf-8")
        backend.job_store.create("example-failed-job", session.session_id, "minutes", {})
        backend.job_store.update("example-failed-job", stage="failed", error="Synthetic failure", result={
            "log_path": str(session.session_dir / "logs" / "transcribe.log"),
            "output_tail": f"Traceback in {session.session_dir}",
            "bundle_path": str(session.bundle_path),
            "failure_kind": "other",
        })

        replies = {}
        for path in ("/api/meetings/sessions", "/api/meetings/sessions?limit=5",
                     f"/api/meetings/session?id={session.session_id}",
                     "/api/meetings/job?job_id=example-failed-job",
                     f"/api/meetings/transcript?session_id={session.session_id}",
                     f"/api/meetings/compare?session_id={session.session_id}",
                     f"/api/meetings/minutes/trace?session_id={session.session_id}&version=1&kind=author"):
            status, raw = self.web.request("GET", path)
            self.assertEqual(status, 200, raw)
            replies[path] = raw.decode("utf-8")
        status, raw = self.web.request(
            "POST", "/api/meetings/stop", json.dumps({"session_id": session.session_id}).encode(),
            {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        replies["stop"] = raw.decode("utf-8")

        for name, text in replies.items():
            with self.subTest(name):
                for root in (backend.recordings_dir, backend.recordings_dir.resolve(), Path.home()):
                    self.assertNotIn(str(root), text)
                self.assertEqual([key for key in SERVER_ONLY if f'"{key}"' in text], [])
        detail = json.loads(replies[f"/api/meetings/session?id={session.session_id}"])["session"]
        self.assertEqual(detail["last_transcript_receipt"], {"mode": "live", "audio_cleanup": {"used_cleaned": True}})
        self.assertEqual(detail["trim_info"], {"trimmed_file": f"…/{session.session_id}/audio.trimmed.webm"})
        job = json.loads(replies["/api/meetings/job?job_id=example-failed-job"])["job"]
        self.assertEqual(job["result"], {"failure_kind": "other"})
        self.assertEqual(session.meta_path.read_bytes(), saved)

    def _get(self, path):
        status, raw = self.web.request("GET", path)
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def _old_job(self, job_id, session, error, **result):
        store = self.web.backend.job_store
        store.create(job_id, session.session_id, "minutes", {})
        store.update(job_id, stage="failed", error=error, result=result)

    def test_old_transcription_jobs_keep_only_the_cause_the_app_wrote(self):
        from realminute.recording.transcribing import classify_transcribe_failure

        no_memo = ". 메모·참석자·참고 파일이 하나도 없어 메모만으로도 쓸 내용이 없습니다"
        cases = [(cause, cause, kind) for kind, cause in map(classify_transcribe_failure, (
            "녹음 파일에 소리가 없습니다", "청크 1 전사 미완료 종료", "단일 호출 전사 미완료 종료", "HTTP 429",
            "전사 응답 JSON이 잘려", "API 호출 실패 (503)", "API 호출 실패 (401)", "네트워크 오류",
            "오디오 분할 실패", "unrecognized"))]
        cases += [(cases[0][0] + no_memo, cases[0][0] + no_memo, "silent"),
                  ("음성 인식 서비스가 요청을 거부했습니다(HTTP 403 — 서비스 응답: key (a) at /etc/demo)",
                   "음성 인식 서비스가 요청을 거부했습니다(HTTP 403)", "rejected"),
                  (cases[1][0] + " /etc/demo", "음성을 글로 옮기지 못했습니다", "loop"),
                  ("/etc/demo " + cases[6][0], "음성을 글로 옮기지 못했습니다", "rejected")]
        for number, (stored, shown, kind) in enumerate(cases):
            with self.subTest(stored):
                session = self.web.prepare(title=f"Synthetic transcription {number}")
                session.stop(duration_seconds=60)
                job_id = f"example-transcription-{number}"
                self._old_job(job_id, session, f"전사 실패: {stored}", failure_kind=kind, output_tail=STDERR)
                job = self._get(f"/api/meetings/job?job_id={job_id}")["job"]
                recovery = self._get(f"/api/meetings/recovery/status?session_id={session.session_id}")
                self.assertEqual((job["error"], job["fail_detail"]), (f"전사 실패: {shown}",) * 2)
                self.assertIn(f"자동 전사에 실패했습니다 — {shown}.", recovery["action_detail"])
                self._assert_hidden(json.dumps([job, recovery], ensure_ascii=False), "/etc/demo", *STDERR_PIECES)

    def test_old_job_errors_become_the_cause_of_their_kind(self):
        session = self.web.prepare(title="Synthetic command failure")
        for job_id, error, kind, code, shown in (
                ("example-timeout-job", f"작성 연계 실패: Command ['a', '-m'] timed out after 5 seconds {STDERR}", "",
                 "timeout", "작성이 시간 안에 끝나지 않았습니다"),
                ("example-quota-job", "작성 실행 실패 (returncode=1): HTTP 429 at /data", "",
                 "quota", "사용 한도에 걸렸습니다"),
                ("example-silent-job", "전사 실패: cannot read /data", "silent",
                 "silent", "전사 실패: 녹음에 말소리가 없었습니다"),
                ("example-unknown-job", "작성 실행 실패 (returncode=1): cannot open \"/data\"", "",
                 "unknown", "작업이 끝나지 못했습니다")):
            self._old_job(job_id, session, error, failure_kind=kind,
                          review={"error": error, "report_text": "Synthetic report"},
                          author_error=error, glossary={"errors": [error]})
            with self.subTest(job_id):
                job = self._get(f"/api/meetings/job?job_id={job_id}")["job"]
                self._assert_hidden(json.dumps(job, ensure_ascii=False), *STDERR_PIECES)
                self.assertEqual(job["result"]["review"]["report_text"], "Synthetic report")
                self.assertEqual((job["fail_code"], job["error"], job["fail_detail"]), (code, shown, shown))

    def test_one_level_server_folders_are_hidden(self):
        session = self.web.prepare(title="Synthetic shallow folders")
        session.stop(duration_seconds=180)
        session.trim_info = {"trimmed_file": "/data/demo/a.webm"}
        session.last_report_text = "/root/x /app/y /apps/z /srv/app/w /root.bak"
        session._save_metadata()
        with mock.patch.object(Path, "home", return_value=Path("/root")), \
                mock.patch("realminute.job.resolve_agent_workdir", return_value="/app"), \
                mock.patch.object(web, "_MEET_BACKEND", mock.Mock(
                    wraps=self.web.backend, recordings_dir=Path("/data"),
                    session_manager=self.web.backend.session_manager)):
            detail = self._get(f"/api/meetings/session?id={session.session_id}")["session"]
        self.assertEqual(detail["trim_info"], {"trimmed_file": "…/demo/a.webm"})
        self.assertEqual(detail["last_report_text"], "…/x …/y /apps/z /srv/app/w /root.bak")

    def test_stored_input_paths_are_hidden(self):
        path = "/data/demo/inputs/memo.md"
        self.assertEqual(
            web._redact_server_written_values(
                {"stored": {"memo_raw": path}, "trace": {"inputs": {"memo_raw": path}}},
                ["/data/demo"]),
            {"stored": {"memo_raw": "…/inputs/memo.md"}, "trace": {"inputs": {"memo_raw": "…/inputs/memo.md"}}})

    def test_saving_displayed_minutes_keeps_the_text_the_user_wrote(self):
        from realminute.job import save_user_edit_version
        from test_recording import VALID_MINUTES_A

        session = self.web.backend.session_manager.create_session(title="Synthetic edit round trip")
        session.stop(duration_seconds=60.0)
        written = f"{Path.home()}/notes/a.txt"
        save_user_edit_version(session.session_dir, VALID_MINUTES_A.replace("A 결정", written, 1),
                               {"version": 0})
        shown = self._get(f"/api/meetings/minutes?session_id={session.session_id}")["minutes"]
        self.assertIn(written, shown)
        status, raw = self.web.request(
            "POST", "/api/meetings/minutes/edit",
            json.dumps({"session_id": session.session_id, "base_version": 1,
                        "minutes": shown + "\n추가\n"}).encode(),
            {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        saved = (session.session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8")
        self.assertIn(written, saved)

    def _assert_hidden(self, text, *secrets):
        for secret in (str(self.web.backend.recordings_dir), str(self.web.backend.recordings_dir.resolve()),
                       str(Path.home()), "author-cli", "/opt/demo", *secrets):
            self.assertNotIn(secret, text)

    def _screen(self):
        screen = test_live.Client(live.HUB, "Demo")
        screen.recv("hello")
        return screen

    def _finished_job(self, session, until=("failed",)):
        backend = self.web.backend
        submitted, _ = backend.job_runner.submit(
            session.session_id, "minutes", {"memo_only": True},
            lambda new_id: lambda: backend.run_minutes_job(
                new_id, session.session_id, False, None, None, memo_only=True))
        deadline = time.time() + 20
        while time.time() < deadline:
            record = backend.job_store.load(submitted["job_id"]) or {}
            if record.get("stage") in until:
                return record
            time.sleep(0.02)
        self.fail(f"the job never finished: {record}")

    def _run_failing_job(self, session, failure):
        with mock.patch("realminute.recording.server.trigger_meeting_pipeline_integration", side_effect=failure):
            return self._finished_job(session)

    def _memo_session(self, title):
        session = self.web.prepare(title=title)
        session.stop(duration_seconds=60)
        session.memo_raw_path.parent.mkdir(parents=True, exist_ok=True)
        session.memo_raw_path.write_text("synthetic memo", encoding="utf-8")
        return session

    def _review_failing_with(self, stderr):
        from test_job import FAKE_CODEX_CATALOG

        codex = Path(self.web.tmp.name) / "codex"
        codex.write_text(f"#!/bin/sh\n{FAKE_CODEX_CATALOG}cat >&2 <<'E'\n{stderr}\nE\nexit 1\n", encoding="utf-8")
        codex.chmod(0o755)
        from test_recording import VALID_MINUTES_A

        session = self._memo_session("Synthetic review failure")

        def write_minutes(*_args, **_kwargs):
            minutes = session.session_dir / "minutes" / "v1" / "minutes.md"
            minutes.parent.mkdir(parents=True)
            minutes.write_text(VALID_MINUTES_A.replace("테스트 회의 A", session.title)
                               .replace("A 결정", "A 결정 /data/demo", 1), encoding="utf-8")
            return {"ok": True, "report_text": "Synthetic report"}

        with mock.patch("realminute.job.CODEX_BIN", str(codex)), \
                mock.patch("realminute.job.MINUTES_REVIEW_RUNNER", "codex"), \
                mock.patch("realminute.job.required_inputs_error", return_value=None), \
                mock.patch.object(self.web.backend, "authoring_runner",
                                  mock.Mock(spec=["run", "review"], run=write_minutes)):
            record = self._finished_job(session, ("failed", "review_pending", "validation_failed"))
        replies = "".join(json.dumps(self._get(path), ensure_ascii=False) for path in (
            f"/api/meetings/chat?session_id={session.session_id}",
            f"/api/meetings/job?job_id={record['job_id']}",
            f"/api/meetings/recovery/status?session_id={session.session_id}",
            f"/api/meetings/session?id={session.session_id}"))
        return session, record, replies

    def test_a_failed_review_program_never_reaches_a_reply(self):
        with self.assertLogs("realminute.failure_cause", "WARNING") as logged:
            session, record, replies = self._review_failing_with(STDERR)
            self._assert_hidden(replies, *STDERR_PIECES)
        self.assertIn("검토 실패, 작성본 유지: 검토 실행 실패 (종료코드 1): 외부 프로그램 오류", replies)
        self._assert_hidden(json.dumps(record["result"]["review"]["error"], ensure_ascii=False), *STDERR_PIECES)
        self._assert_hidden("\n".join(logged.output), *STDERR_PIECES)
        minutes = next((session.session_dir / "minutes").glob("v*/minutes.md")).read_text(encoding="utf-8")
        self.assertIn("/data/demo", minutes)

    def test_logs_leave_out_keys_speech_and_model_answers(self):
        from types import SimpleNamespace

        from realminute.recording import pipeline

        key, speech = "synthetic-credential", "가상 발언 인수가는 사십억"
        raw = f"request failed (401) Authorization: Bearer {key}\nprompt: {speech}"
        folder = Path(self.web.tmp.name) / "synthetic-log"
        folder.mkdir()
        session = SimpleNamespace(session_dir=folder, bundle_path=folder / "bundle.md", session_id="example")
        with self.assertLogs("realminute", "WARNING") as logged:
            external_failure_sentence(raw)
            try:
                raise RuntimeError(raw)
            except RuntimeError as exc:
                public_error(exc)
            for result in ({"report_text": f"요약: {speech}"}, {"report_text": "", "stderr_tail": raw}):
                pipeline._collect_authoring_result(
                    session, {"ok": True, **result}, {}, None, [], "v", False, False, choice=authoring_choices.CATALOG["spark"])
        text = "\n".join(logged.output)
        self.assertEqual(len(logged.records), 4, text)
        for secret in (key, speech, "prompt", "요약"):
            self.assertNotIn(secret, text)
        self.assertIn("RuntimeError at test_public_responses.py:", text)

    def test_old_outside_write_notices_lose_their_paths(self):
        session = self.web.prepare(title="Synthetic old notices")
        notices = ["세션 폴더 밖 쓰기 감지: /etc/demo/hosts, /opt/demo/out.md 외 2건",
                   "정본 경로 해석 실패(표시만, 모의 계속): [Errno 2] No such file: '/etc/demo/wiki'",
                   "세션 폴더 밖 쓰기 감지: 3건", "style 미확인 — 배포처 확인 필요"]
        shown = ["세션 폴더 밖 쓰기 감지", "정본 경로 해석 실패(표시만, 모의 계속)", *notices[2:]]
        store = self.web.backend.job_store
        store.create("example-old-notices", session.session_id, "minutes", {})
        store.update("example-old-notices", stage="review_pending", result={"needs_confirmation": notices})
        job = self._get("/api/meetings/job?job_id=example-old-notices")["job"]
        self.assertEqual(job["result"]["needs_confirmation"], shown)
        folder = session.session_dir / "minutes"
        folder.mkdir()
        (folder / "index.json").write_text(json.dumps(
            {"current_version": 1, "versions": [{"version": 1, "needs_confirmation": notices}]}), encoding="utf-8")
        reply = self._get(f"/api/meetings/minutes/versions?session_id={session.session_id}")
        self.assertEqual(reply["index"]["versions"][0]["needs_confirmation"], shown)

    def test_transcript_replies_keep_what_people_wrote_and_said(self):
        session = self.web.prepare(title="Synthetic transcript body")
        session.stop(duration_seconds=60)
        body = (f"## [사용자 자유 메모 원문]\n\n자료는 {Path.home()}/notes/a.txt 참고\n"
                f"- **오디오 파일**: `{Path.home()}/typed.wav`\n\n"
                f"## [상세 전사 세그먼트]\n\n{session.session_dir}/b.txt 열어 보세요\n")
        session.bundle_path.write_text(
            f"# 회의 원시 전사록 및 통합 컨텍스트\n\n- **오디오 파일**: `{session.audio_path}`\n\n{body}", encoding="utf-8")
        (session.session_dir / "transcript_head.md").write_text(body, encoding="utf-8")
        (session.session_dir / "golden.md").write_text(body, encoding="utf-8")
        head = f"# 회의 원시 전사록 및 통합 컨텍스트\n\n- **오디오 파일**: `…/{session.session_id}/{session.audio_path.name}`\n\n"
        self.assertEqual(self._get(f"/api/meetings/transcript?session_id={session.session_id}")["transcript"], head + body)
        compare = self._get(f"/api/meetings/compare?session_id={session.session_id}")
        self.assertEqual((compare["transcript"], compare["transcript_head"], compare["golden"]), (head + body, body, body))

    def test_sign_in_and_quota_guidance_survives_in_new_and_old_records(self):
        sign_in, quota = "로그인 인증이 필요합니다", "사용 한도"
        for raw, shown in (
                ("Your access token could not be refreshed because your refresh token was revoked. "
                 "Please log out and sign in again.", sign_in),
                ("Your access token could not be refreshed. Please log out and sign in again.", sign_in),
                ("OAuth token has expired", sign_in),
                ("Not logged in. Please run /login", sign_in),
                ("Invalid API key", sign_in),
                ("You've hit your usage limit.", quota)):
            with self.subTest(raw):
                self.assertIn(shown, external_failure_sentence(raw))
                self.assertIn(shown, stored_error_for_reply({"error": f"작성 실행 실패 (returncode=1): {raw}"}))
        session = self.web.prepare(title="Synthetic old sign-in")
        session.stop(duration_seconds=60)
        self._old_job("example-old-sign-in", session, "작성 실행 실패 (returncode=1): Not logged in at /data")
        for path in ("job?job_id=example-old-sign-in", f"chat?session_id={session.session_id}",
                     f"recovery/status?session_id={session.session_id}"):
            with self.subTest(path):
                reply = json.dumps(self._get(f"/api/meetings/{path}"), ensure_ascii=False)
                self.assertIn(sign_in, reply)
                self.assertNotIn("/data", reply)

    def test_program_failures_keep_only_the_kind_users_act_on(self):
        for raw, shown in (
                ("You've hit your usage limit in /data", "사용 한도(quota)에 걸렸습니다"),
                ("HTTP 429 at /app", "사용 한도(quota)에 걸렸습니다 (HTTP 429)"),
                ("Not logged in. Run /login in /data", "로그인 인증이 필요합니다"),
                ("/opt/demo/bin/x timed out", "제한 시간을 넘겼습니다"),
                (STDERR, "외부 프로그램 오류")):
            with self.subTest(shown):
                self.assertEqual(external_failure_sentence(raw), shown)
        self.assertTrue(job.codex_quota_exhausted({"error": external_failure_sentence("You've hit your usage limit")}))
        self.assertTrue(web.MeetingsHandlerMixin._meet_ops_hint(external_failure_sentence("Not logged in")))
        self.assertEqual(classify_failure(external_failure_sentence("timed out"))["code"], "timeout")
        self.assertEqual(classify_failure(external_failure_sentence("usage limit"))["code"], "quota")

    def test_a_failed_job_never_records_or_sends_its_command(self):
        for name, failure in (
                ("timeout", lambda path: subprocess.TimeoutExpired(["/opt/demo/bin/author-cli", path], 5)),
                ("exit", lambda path: subprocess.CalledProcessError(3, ["/opt/demo/bin/author-cli", path])),
                ("missing file", lambda path: FileNotFoundError(2, "No such file or directory", path)),
                ("wrapped", lambda path: RuntimeError(f"cannot read '{path}'"))):
            with self.subTest(name):
                session = self._memo_session("Synthetic failed authoring")
                screen = self._screen()
                record = self._run_failing_job(session, failure(str(session.bundle_path)))
                self.assertIn("작성 연계 실패: ", record["error"])
                self._assert_hidden(record["error"], "cannot read", "No such file", "Command")
                self._assert_hidden((session.session_dir / "chat" / "messages.jsonl").read_text(encoding="utf-8"))
                chat = self._get(f"/api/meetings/chat?session_id={session.session_id}")
                self.assertTrue([m for m in chat["messages"] if m["kind"] == "error"
                                 and m["text"].startswith("회의록 작성에 실패했습니다: ")])
                self._assert_hidden(json.dumps(chat, ensure_ascii=False))
                self._assert_hidden(json.dumps(
                    self._get(f"/api/meetings/recovery/status?session_id={session.session_id}"), ensure_ascii=False))
                pushed = screen.recv("session")
                while pushed["session"]["review_stage"] != "failed":
                    self._assert_hidden(json.dumps(pushed, ensure_ascii=False))
                    pushed = screen.recv("session")
                self._assert_hidden(json.dumps(pushed, ensure_ascii=False))
                screen.close()

    def test_records_saved_before_the_fix_are_hidden_when_read(self):
        session = self.web.prepare(title="Synthetic old records")
        session.stop(duration_seconds=60)
        self._old_job("example-old-job", session, f"작성 실행 실패 (returncode=1): {STDERR}")
        for path in ("chat", "recovery/status"):
            with self.subTest(path):
                reply = json.dumps(self._get(f"/api/meetings/{path}?session_id={session.session_id}"), ensure_ascii=False)
                self.assertIn("녹음 파일을 읽지 못했습니다", reply)
                self._assert_hidden(reply, *STDERR_PIECES)
        for role, kind, text in (
                ("system", "error", f"회의록 작성에 실패했습니다: {STDERR}"),
                ("agent", "report", f"Saved to {session.session_dir}/minutes.md"),
                ("agent", "review", f"검토 실패, 작성본 유지: codex exec 종료코드 1: {STDERR}"),
                ("agent", "review", "검토를 거쳐 v2로 정리했습니다.")):
            append_chat_message(session.session_dir, role=role, kind=kind, text=text)
        messages = self._get(f"/api/meetings/chat?session_id={session.session_id}")["messages"]
        self._assert_hidden(json.dumps(messages, ensure_ascii=False), *STDERR_PIECES)
        self.assertEqual([m["text"] for m in messages if m["kind"] == "review"],
                         ["검토 실패, 작성본 유지: 녹음 파일을 읽지 못했습니다", "검토를 거쳐 v2로 정리했습니다."])

    def test_chat_keeps_what_the_user_wrote(self):
        session = self.web.prepare(title="Synthetic user request")
        written = f"{Path.home()}/notes/a.txt 를 참고. Command 'demo -m x' timed out after 5 seconds"
        append_chat_message(session.session_dir, role="user", kind="revise_request", text=written)
        messages = self._get(f"/api/meetings/chat?session_id={session.session_id}")["messages"]
        self.assertEqual([m["text"] for m in messages], [written])

    def test_version_replies_leave_out_the_run_log(self):
        session = self.web.prepare(title="Synthetic run log")
        folder = session.session_dir / "minutes"
        folder.mkdir()
        (folder / "index.json").write_text(json.dumps({"current_version": 1, "versions": [{
            "version": 1, "trace": {"review": {"of_version": 1}, "author": {
                "model": "demo", "commands": ["author-cli --bundle x"], "reads": ["/opt/demo/in.md"],
                "writes": ["/opt/demo/out.md"], "outside_writes": ["/opt/demo/x"], "md_path": "/opt/demo/a.md",
                "raw_path": "/opt/demo/a.json", "trace_export_error": "cannot open /opt/demo/a"}}}]}), encoding="utf-8")
        reply = self._get(f"/api/meetings/minutes/versions?session_id={session.session_id}")
        self._assert_hidden(json.dumps(reply, ensure_ascii=False))
        self.assertEqual(reply["index"]["versions"][0]["trace"],
                         {"review": {"of_version": 1}, "author": {"model": "demo"}})

    def test_wiki_failures_hide_server_details(self):
        def crash(request, _checkpoint):
            raise subprocess.TimeoutExpired(["/opt/demo/bin/author-cli", request["staged_path"]], 5)

        def refuse(request, _checkpoint):
            return {"state": "failed", "block": "runner_error", "error": f"refused {request['staged_path']} {STDERR}"}

        for outcome in (crash, refuse):
            with self.subTest(outcome.__name__):
                session = self.web.prepare(title="Synthetic wiki failure")
                session.stop(duration_seconds=60)
                source = test_publish.make_session(Path(self.web.tmp.name) / outcome.__name__)
                (source / "minutes").rename(session.session_dir / "minutes")
                session.minutes_current_version = 2
                session._save_metadata()
                built = publish.build_snapshot(session.session_dir, session.session_id, 2, "record", "일반 회의",
                                               requested_at="2026-10-13T01:00:00Z", meeting_date="2026-10-12")
                request_id = publish.submit_request(session.session_dir, built["snapshot"])["record"]["request_id"]
                publisher = test_publish.FakePublisher([outcome])
                publish.run_once(session.session_dir, request_id, publisher)
                saved = publish.load_record(session.session_dir, request_id)
                self._assert_hidden(json.dumps([saved["error"], saved["history"]], ensure_ascii=False), *STDERR_PIECES)
                with mock.patch.object(web, "_PUBLISHER", publisher):
                    for path in ("wiki/status", "recovery/status"):
                        reply = self._get(f"/api/meetings/{path}?session_id={session.session_id}")
                        self._assert_hidden(json.dumps(reply, ensure_ascii=False))
                        self._assert_hidden(json.dumps(reply, ensure_ascii=False), *STDERR_PIECES)
                        self.assertIn("ingest_failed" if path == "recovery/status" else '"failed"',
                                      json.dumps(reply))

    def test_old_wiki_records_keep_their_decision_without_their_text(self):
        old = {"request_id": "example-old", "version": 2, "state": "failed", "block": None,
               "error": f"접수기 미연결 {STDERR}"}
        self._assert_hidden(json.dumps(publish.present(old, 1), ensure_ascii=False), *STDERR_PIECES)
        folder = Path(self.web.tmp.name) / "old refusal"
        publish.record_refusal(folder, 2, f"refused {STDERR}", "runner_missing")
        path = publish.ingest_dir(folder) / "refusals.json"
        entries = json.loads(path.read_text(encoding="utf-8"))
        del entries["2"]["safe_error"]
        path.write_text(json.dumps(entries), encoding="utf-8")
        self._assert_hidden(json.dumps(publish.read_refusal(folder, 2), ensure_ascii=False), *STDERR_PIECES)

    def test_caught_errors_become_text_through_public_error(self):
        self.assertEqual(unsafe_text_lines(
            "class Shown(ValueError):\n safe_to_show = True\ntry: f()\nexcept OSError as e:\n"
            " raise Shown(f'{e}')\ndef reply(exc: OSError):\n return f'{exc}'\n"), [5, 7])
        self.assertEqual(unsafe_text_lines("a = f'{proc.stderr[-9:]}'\nb = f'{external_failure_sentence(proc.stderr)}'\n"), [1])
        self.assertEqual(unsafe_text_lines(
            "try: f()\nexcept OSError as e:\n a = str(e)\n b = f'{e}'\n log.warning(f'{e}')\n c = public_error(e)\n"), [3, 4])
        self.assertEqual({str(path.relative_to(SOURCE)): len(lines) for path in sorted(SOURCE.rglob("*.py"))
                          if (lines := unsafe_text_lines(path.read_text(encoding="utf-8")))},
                         RAW_ERRORS_NOT_SHOWN_IN_REPLIES)

    def test_setup_and_backup_refusals_keep_their_sentence(self):
        from realminute import data_backup, desktop_ai, desktop_database, onboarding, solo_accounts

        for refuse in (
                lambda: onboarding.apply_onboarding_patch(onboarding.default_onboarding(), []),
                lambda: desktop_database.parse_connection([]),
                lambda: desktop_ai.ApiKeys(None).save(""),
                lambda: solo_accounts.public_host("http://example.com"),
                lambda: data_backup._apart(SOURCE, SOURCE)):
            with self.assertRaises((ValueError, RuntimeError)) as refused:
                refuse()
            self.assertEqual(public_error(refused.exception), str(refused.exception))

    def test_missing_rule_files_are_named_without_their_folder(self):
        from realminute.job import required_inputs_error

        error = required_inputs_error(["/opt/demo/rules/SKILL.md"])
        self.assertIn("SKILL.md", error["error"])
        self._assert_hidden(json.dumps(error, ensure_ascii=False))

    def test_error_text_is_ours_or_a_fixed_sentence(self):
        for exc, shown in (
                (subprocess.TimeoutExpired(["/opt/demo/bin/author-cli", "-m"], 5), "제한 시간(5초)을 넘겼습니다"),
                (subprocess.CalledProcessError(3, ["/opt/demo/bin/author-cli"]), "외부 프로그램 오류 (종료 코드 3)"),
                (PermissionError(13, "Permission denied", "/data"), "파일을 읽거나 쓸 권한이 없습니다 (오류 번호 13)"),
                (OSError(5, STDERR), "파일이나 연결을 처리하지 못했습니다 (오류 번호 5)"),
                (RuntimeError("cannot open '/Users/demo/My Files/a.txt'"), "서버 내부 오류"),
                (safe_to_show(ValueError("판본을 읽지 못했습니다")), "판본을 읽지 못했습니다"),
                (live.SharedRestoreConflict("회의가 바뀌었습니다."), "회의가 바뀌었습니다.")):
            with self.subTest(shown):
                self.assertEqual(public_error(exc), shown)


if __name__ == "__main__":
    unittest.main()
