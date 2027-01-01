from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import test_access
from test_web import _Host
from realminute import web
from realminute.failure_cause import user_facing_error, user_facing_progress
from realminute.job import append_chat_message, atomic_write_json, save_minutes_version
from realminute.recording import RecordingServer

MINUTES = "# 가상 회의\n\n## 결정\n- 가상 결정\n"
PROFILE = {"usage": "기록형", "style": "민간", "output": "렌더형"}
INTERNAL_MARKERS = (
    "stdout", "returncode", "종료코드", "종료 코드", "step_finish", "quota",
    "HTTP 429", "HTTP 503", "스킬 산출 파일", "작업 식별자", "자세히에서 기술",
    "</content>", "<content", "/home/demo", "/srv/demo", "/Users/", "RuntimeError",
    "Permission denied", "opencode", "python ", "provider.timeout",
)


class IphoneUxCopyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved_backend = web._MEET_BACKEND
        cls._saved_publisher = web._PUBLISHER
        web._MEET_BACKEND = cls.backend
        web._PUBLISHER = None
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved_backend
        web._PUBLISHER = cls._saved_publisher
        cls.tmp.cleanup()

    def _get(self, path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def test_representative_internal_failures_are_rewritten_in_plain_korean(self):
        samples = (
            "스킬 산출 파일 없음 — stdout 텍스트만으로 판본을 저장하지 않음",
            "스킬 산출 파일 등록 실패 (판본 구조 확인 필요)",
            "작성 실행 실패 (returncode=1): Traceback in /home/demo/run.py",
            "작성 도구가 비정상 종료했습니다 (returncode=2): stderr output",
            "최종 종료(step_finish) 이벤트 없음 — 출력 잘림 가능",
            "작성 도구 오류(provider.timeout): request failed",
            "세션 생성 실패 (status=401): Not logged in",
            "RuntimeError: opencode run /Users/demo/x.py failed",
            "검토 실행 실패 (종료코드 3): /opt/demo/review.log",
            "검토본 파일 없음 (minutes/v2/minutes.md 미작성) — 작성본 v1 유지",
            "사용 한도(quota)에 걸렸습니다 (HTTP 429)",
            "서비스가 응답하지 않습니다 (HTTP 503)",
            "외부 프로그램 오류 (종료 코드 3)",
            "작업이 끝나지 못했습니다. /</content> 자세히에서 기술 내용을 확인하세요.",
            "작업 식별자 minutes_ab12와 함께 운영자에게 전달하세요",
            "수정 실패: Permission denied at /srv/demo/folder/audio.webm",
        )
        for raw in samples:
            with self.subTest(raw):
                shown = user_facing_error(raw)
                self.assertTrue(shown, raw)
                for marker in INTERNAL_MARKERS:
                    self.assertNotIn(marker, shown, raw)
                self.assertRegex(shown, r"[가-힣]")

    def test_progress_lines_become_one_korean_step_summary(self):
        samples = (
            "</content>",
            "<content>회의록을 쓰고 있습니다</content>",
            "read running",
            "bash completed",
            "opencode run --agent build /Users/demo/x.py",
            "Wrote /home/demo/minutes/v1/minutes.md successfully\n</content>",
            "정리 중 </content",
            "회의록 내용 확인 중: Permission denied at /srv/demo/notes.txt",
            "가" * 90,
        )
        for raw in samples:
            with self.subTest(raw):
                shown = user_facing_progress(raw)
                self.assertTrue(shown, raw)
                self.assertNotIn("\n", shown)
                self.assertLessEqual(len(shown), 80)
                for marker in INTERNAL_MARKERS:
                    self.assertNotIn(marker, shown, raw)
                self.assertRegex(shown, r"[가-힣]")

    def test_chat_error_line_is_cleaned_at_write_boundary(self):
        session = self.backend.session_manager.create_session(title="Synthetic chat copy")
        self.backend._chat(session, "system", "error",
                           "스킬 산출 파일 없음 — stdout 텍스트만으로 판본을 저장하지 않음")
        raw = (Path(session.session_dir) / "chat" / "messages.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("stdout", raw)
        self.assertNotIn("스킬 산출 파일", raw)
        self.assertRegex(raw, r"[가-힣]")
        status, body = self._get(f"/api/meetings/chat?session_id={session.session_id}")
        self.assertEqual(status, 200)
        self.assertNotIn("stdout", json.dumps(body, ensure_ascii=False))

    def test_job_payload_cleans_safe_error_and_progress_text(self):
        session = self.backend.session_manager.create_session(title="Synthetic job copy")
        job_id = "example-copy-job"
        self.backend.job_store.create(job_id, session.session_id, "minutes", {"kind": "revise", "base_version": 1})
        self.backend.job_store.update(
            job_id, stage="failed", safe_error=True,
            error="작성 실행 실패 (returncode=1): HTTP 429 quota at /home/demo",
            result={"progress_text": "</content>\nbash completed", "failure_kind": None},
        )
        status, body = self._get(f"/api/meetings/job?job_id={job_id}")
        self.assertEqual(status, 200)
        rendered = json.dumps({k: body["job"].get(k) for k in (
            "error", "fail_cause", "fail_hint", "fail_detail")} | {"result": body["job"]["result"]},
            ensure_ascii=False)
        for marker in INTERNAL_MARKERS:
            self.assertNotIn(marker, rendered)
        self.assertEqual(body["job"]["fail_code"], "quota")

    def test_existing_version_revise_failure_surfaces_minutes_failed_and_keeps_prior_version(self):
        session = self.backend.session_manager.create_session(title="Synthetic existing version failure")
        session.audio_path.write_bytes(b"synthetic audio")
        saved = save_minutes_version(session.session_dir, MINUTES, PROFILE, "2026-10-20", [], "review_pending")
        version = saved["version"]
        job_id = "example-revise-failed"
        self.backend.job_store.create(job_id, session.session_id, "minutes",
                                      {"kind": "revise", "base_version": version})
        self.backend.job_store.update(
            job_id, stage="failed", safe_error=True,
            error="작성 실행 실패 (returncode=1): 스킬 산출 파일 없음 — stdout",
        )
        status, body = self._get(
            f"/api/meetings/recovery/status?session_id={session.session_id}&version=current")
        self.assertEqual(status, 200)
        self.assertEqual(body["phase"], "minutes_failed", body)
        self.assertEqual(body["reason_code"], "author_failed", body)
        self.assertEqual(body["fail_code"], "unknown", body)
        rendered = json.dumps(body, ensure_ascii=False)
        for marker in INTERNAL_MARKERS:
            self.assertNotIn(marker, rendered)
        self.assertIn("보존", body["action_detail"])
        self.assertIn("다시", body["action_detail"])
        self.assertEqual(
            (Path(session.session_dir) / "minutes" / f"v{version}" / "minutes.md").read_text(encoding="utf-8"),
            MINUTES,
        )

    def test_legacy_chat_error_without_safe_error_hides_diagnostics_and_keeps_user_text(self):
        session = self.backend.session_manager.create_session(title="Synthetic legacy diagnostic")
        self.backend._chat(session, "system", "error",
                           "수정 실패: Permission denied at /srv/demo/folder/audio.webm")
        self.backend._chat(session, "user", "revise_request", "요청 원문 <content>Example</content>")
        status, body = self._get(f"/api/meetings/chat?session_id={session.session_id}")
        self.assertEqual(status, 200)
        self.assertIn("요청 원문 <content>Example</content>", json.dumps(body, ensure_ascii=False))
        for message in body["messages"]:
            if message.get("role") == "user":
                self.assertEqual(message["text"], "요청 원문 <content>Example</content>")
                continue
            for marker in INTERNAL_MARKERS:
                self.assertNotIn(marker, message["text"])

    def test_only_unmarked_legacy_errors_are_reclassified(self):
        session = self.backend.session_manager.create_session(title="Synthetic old timeout")
        text = "수정 실패: 제한 시간 초과"
        for extra in ({}, {"safe_error": True}, {"source": "derived"}):
            append_chat_message(session.session_dir, role="system", kind="error", text=text, **extra)
        status, body = self._get(f"/api/meetings/chat?session_id={session.session_id}")
        self.assertEqual(status, 200)
        self.assertEqual([m["text"] for m in body["messages"]],
                         ["작성이 시간 안에 끝나지 않았습니다", text, text])

    def test_newest_failed_job_wins_between_revise_and_transcript_only(self):
        for first in ("revise", "transcribe"):
            with self.subTest(first):
                session = self.backend.session_manager.create_session(title="Synthetic failure order")
                session.audio_path.write_bytes(b"synthetic audio")
                saved = save_minutes_version(session.session_dir, MINUTES, PROFILE, "2026-10-20", [], "review_pending")
                version = saved["version"]
                store = self.backend.job_store
                orders = ("revise", "transcribe") if first == "revise" else ("transcribe", "revise")
                ids = {}
                for index, kind in enumerate(orders):
                    jid = f"example-order-{first}-{kind}"
                    request = ({"kind": "revise", "base_version": version} if kind == "revise"
                               else {"operation": "transcript_only"})
                    store.create(jid, session.session_id, "minutes", request)
                    path = store._path(jid)
                    record = json.loads(path.read_text(encoding="utf-8"))
                    record.update(stage="failed", safe_error=True,
                                  error="전사 실패: 자동 전사 프로그램이 오류로 멈췄습니다"
                                  if kind == "transcribe" else "작업 실행 실패 (returncode=1)",
                                  updated_at=f"2026-12-30T00:00:0{index + 1}.000000")
                    atomic_write_json(path, record)
                    ids[kind] = jid
                    status, body = self._get(
                        f"/api/meetings/recovery/status?session_id={session.session_id}&version=current")
                    self.assertEqual(status, 200)
                    self.assertEqual(body.get("job_id"), ids[kind], body)
                    self.assertEqual(
                        (Path(session.session_dir) / "minutes" / f"v{version}" / "minutes.md").read_text(encoding="utf-8"),
                        MINUTES,
                    )


class ViewerDiagnosticsTest(unittest.TestCase):
    setUp = test_access.AccessTest.setUp
    prepare = test_access.AccessTest.prepare
    request = test_access.AccessTest.request
    grant = test_access.AccessTest.grant

    def test_viewer_gets_causes_without_paths_in_chat_and_job(self):
        self.addCleanup(self.backend.shutdown)
        self.grant({"user": test_access.ACCOUNTS["admin"]["id"], "role": "viewer"})
        status, access = self.request("admin", "GET", f"/api/meetings/session?id={self.sid}&part=access")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(access)["session"]["can_edit"])
        session = self.backend.session_manager.get_session(self.sid)
        folder = Path(session.session_dir)
        samples = (
            "수정 실패: EACCES /tmp/합성 회의/녹음.webm",
            "수정 실패: /Users/가상/자료/안건.wav",
            "수정 실패: Permission denied at /srv/demo/folder/audio.webm",
            "수정 실패: /合成 檔案/회의.wav",
            "수정 실패: /tmp/합성/파일.wav",
            r"수정 실패: \\합성 회의\자료\녹음.webm",
            "정리 중 「/합성 회의/녹음.webm」",
            "정리 중: ../합성 회의/녹음.webm",
        )
        for text in samples:
            append_chat_message(folder, role="system", kind="error", text=text)
            append_chat_message(folder, role="system", kind="error", text=text, safe_error=True)
            self.backend._chat(session, "system", "error", text)
        request = "요청 원문 /tmp/공개 예시/예문.wav <content>Example</content>"
        self.backend._chat(session, "user", "revise_request", request)
        path = folder / "chat/messages.jsonl"
        before = path.read_bytes()
        rows = [json.loads(line) for line in before.splitlines()]
        legacy, marked, written = rows[:-1:3], rows[1::3], rows[2::3]
        self.assertEqual([row["text"] for row in legacy], list(samples))
        self.assertTrue(all("safe_error" not in row for row in legacy))
        self.assertTrue(all(row["safe_error"] for row in marked + written))
        status, raw = self.request("admin", "GET", f"/api/meetings/chat?session_id={self.sid}")
        self.assertEqual(status, 200)
        messages = json.loads(raw)["messages"]
        self.assertEqual(messages[-1]["text"], request)
        self.assertFalse(any("safe_error" in row for row in messages))
        self.assertEqual(path.read_bytes(), before)
        self.backend.job_store.update("example-access-job", stage="failed", safe_error=True,
                                      error=samples[1], result={"progress_text": samples[0]})
        status, job = self.request("admin", "GET", "/api/meetings/job?job_id=example-access-job")
        self.assertEqual(status, 200)
        for output in (written, messages[:-1], json.loads(job), [user_facing_progress(text) for text in samples]):
            with self.subTest(output=output):
                self.assertNotRegex(json.dumps(output, ensure_ascii=False),
                                    r"/tmp/|/Users/|/srv/|合成|합성|가상|합성 회의|\.wav|\.webm|EACCES|Permission denied")


if __name__ == "__main__":
    unittest.main()
