from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http import HTTPStatus
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, quote, urlparse

from realminute import authoring_choices
from realminute import job as mmj
from realminute import share_brief, web
from realminute.recording.server import RecordingServer


SYNTHETIC_MINUTES_V1 = """# 주간 운영 협의
-새벼리 운영

2026-10-12. 새벼리컨설팅 작성;

## 회의 개요
- 목적: 10월 배포 일정 및 담당 확인

## 주요 결정사항 및 합의사항
- 배포 일정은 금요일로 확정함 (담당: 김민아, 기한: 10월 16일)
- 보조 도구 도입은 다음 주로 보류함

## 향후 계획(안)
- 배포 안내문 발송 (김민아, 10월 15일)
"""

SYNTHETIC_MINUTES_V2 = """# 주간 운영 협의
-새벼리 운영

2026-10-12. 새벼리컨설팅 작성;

## 회의 개요
- 목적: 10월 배포 일정 및 담당 확인

## 주요 결정사항 및 합의사항
- 배포 일정은 월요일로 변경함 (담당: 박준호, 기한: 10월 19일)

## 향후 계획(안)
- 변경 안내문 발송 (박준호, 10월 18일)
"""

SYNTHETIC_BRIEF_V1 = (
    "[확정]\n"
    "- 배포 일정 금요일 확정 (담당: 김민아, 기한: 10월 16일)\n"
    "[보류]\n"
    "- 보조 도구 도입 다음 주 논의"
)

SYNTHETIC_BRIEF_V2 = (
    "[확정]\n"
    "- 배포 일정 월요일로 변경 (담당: 박준호, 기한: 10월 19일)"
)


class _ShareBriefHost(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, format, *args):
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
        self._write(
            status,
            "application/json; charset=utf-8",
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        )

    def _meet_write_allowed(self) -> bool:
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query or "", keep_blank_values=True)
        if self._route_meetings_get(parsed.path, params, parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_POST(self):
        parsed = urlparse(self.path)
        if self._route_meetings_post(parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class ShareBriefPromptTest(unittest.TestCase):
    def test_prompts_request_separate_brief_with_guardrails(self):
        session_dir = Path("/tmp/synthetic-share-session")
        resolved_prefix = f"{session_dir.resolve()}/"
        profile = {"usage": "기록형", "style": "표준", "output": "markdown"}
        meta = {"title": "주간 운영 협의", "meeting_date": "2026-10-12"}
        author_prompt = mmj.build_prompt_text(profile, meta, 1, session_dir)
        review_prompt = mmj.build_review_prompt_text(profile, meta, 1, 2, session_dir=session_dir)
        revise_prompt = mmj.build_revise_message(
            "일정 표기를 다듬어 주세요", 1, 2, session_dir=session_dir,
        )
        resume_versioned = mmj.build_resume_message(
            [{"id": "q1", "answer": "금요일"}], current_version=1, next_version=2, session_dir=session_dir,
        )
        resume_unversioned = mmj.build_resume_message(
            [{"id": "q1", "answer": "금요일"}], next_version=1, session_dir=session_dir,
        )
        unwritten_prompt = mmj.build_unwritten_continue_message(session_dir, 1)

        for prompt, ver in (
            (author_prompt, 1),
            (review_prompt, 2),
            (revise_prompt, 2),
            (resume_versioned, 2),
            (resume_unversioned, 1),
            (unwritten_prompt, 1),
        ):
            self.assertIn(f"{resolved_prefix}minutes/v{ver}/{share_brief.SHARE_BRIEF_RAW_FILE}", prompt)
            self.assertIn("확정", prompt)
            self.assertIn("보류", prompt)
            self.assertIn("명시된 것만", prompt)
            self.assertIn("섞지 마라", prompt)

        revise_rel = mmj.build_revise_message("일정 표기를 다듬어 주세요", 1, 2)
        self.assertIn(f"minutes/v2/{share_brief.SHARE_BRIEF_RAW_FILE}", revise_rel)
        self.assertNotIn(f"./minutes/v2/{share_brief.SHARE_BRIEF_RAW_FILE}", revise_rel)

    def test_authoring_argv_names_brief_file_and_publication_copies_it(self):
        from realminute.recording import pipeline as rec_pipeline
        from realminute.recording.mcp_attempt import McpAuthoringAttempt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sess"
            (root / "minutes").mkdir(parents=True)
            bundle = root / "bundle.md"
            bundle.write_text("# bundle\n", encoding="utf-8")
            profile = {"usage": "기록형", "style": "표준", "output": "markdown"}
            meta = {"title": "Synthetic Ops", "meeting_date": "2026-10-12"}
            expected_path = f"{root.resolve()}/minutes/v1/{share_brief.SHARE_BRIEF_RAW_FILE}"

            opencode_argv = mmj.build_authoring_argv(bundle, profile, meta, root)
            self.assertIn(expected_path, opencode_argv[2])
            claude_argv = mmj.build_claude_authoring_argv(bundle, profile, meta, root)
            self.assertIn(f"minutes/v1/{share_brief.SHARE_BRIEF_RAW_FILE}", claude_argv[2])
            server_parsed = mmj.parse_authoring_argv(opencode_argv)
            self.assertIn(expected_path, server_parsed["prompt"])

            vdir = root / "minutes" / "v1"
            vdir.mkdir(parents=True)
            (vdir / "minutes.md").write_text(SYNTHETIC_MINUTES_V1, encoding="utf-8")
            (vdir / share_brief.SHARE_BRIEF_RAW_FILE).write_text(SYNTHETIC_BRIEF_V1, encoding="utf-8")
            run_res = {
                "ok": True,
                "report_text": "done",
                "questions": [],
                "output_files": mmj.collect_minutes_outputs(root),
            }

            class _Session:
                session_id = "synthetic-single"
                session_dir = root
                bundle_path = bundle
                memo_raw_path = root / "memo_raw.md"
                extra_paths_path = root / "extra_paths.json"
                minutes_current_version = 0

                def list_attachments(self):
                    return []

            with mock.patch.object(rec_pipeline, "_run_review_pass", return_value={
                "review": rec_pipeline._empty_review_result(), "records": [],
            }), mock.patch.object(rec_pipeline, "_export_authoring_traces"):
                out = rec_pipeline._collect_authoring_result(
                    _Session(), run_res, profile, "2026-10-12", [], "v1",
                    False, False, runner=mock.Mock(), meeting_meta=meta,
                    choice=authoring_choices.CATALOG["spark"])
            self.assertFalse(out.get("author_error"), out)
            state = share_brief.read_share_brief_state(
                root / "minutes" / "v1", 1, mmj.sha256_text(SYNTHETIC_MINUTES_V1),
            )
            self.assertEqual(state["status"], "ready")
            self.assertEqual(state["source"], "ai")
            self.assertEqual(state["brief"], SYNTHETIC_BRIEF_V1)

            dest_root = Path(tmp) / "dest"
            (dest_root / "minutes").mkdir(parents=True)
            (dest_root / "minutes" / "index.json").write_text(
                json.dumps({"current_version": 0, "versions": []}), encoding="utf-8",
            )
            dest_session = mock.Mock(session_dir=dest_root)
            workspace = McpAuthoringAttempt.__new__(McpAuthoringAttempt)
            workspace.root = root
            workspace.session = dest_session
            workspace.binding = (dest_root, 0, 1)
            from realminute.minutes_artifacts import MinutesArtifacts
            with MinutesArtifacts(dest_root) as target:
                workspace._prepare_publication(
                    target, {"minutes_versions": [1], "minutes_version": 1}, [],
                )
                target.commit()
            dest_state = share_brief.read_share_brief_state(
                dest_root / "minutes" / "v1", 1, mmj.sha256_text(SYNTHETIC_MINUTES_V1),
            )
            self.assertEqual(dest_state["status"], "ready")
            self.assertEqual(dest_state["brief"], SYNTHETIC_BRIEF_V1)
            self.assertTrue((dest_root / "minutes" / "v1" / share_brief.SHARE_BRIEF_RAW_FILE).is_file())


class ShareBriefWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session_dir = Path(self.tmp.name) / "sess-1"
        self.session_dir.mkdir(parents=True)
        self.profile = {"usage": "기록형", "style": "표준", "output": "markdown"}

    def tearDown(self):
        self.tmp.cleanup()

    def _write_version(self, version: int, minutes_text: str, brief_text: str | None = None, external_text: str | None = None):
        vdir = self.session_dir / "minutes" / f"v{version}"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "minutes.md").write_text(minutes_text, encoding="utf-8")
        if external_text is not None:
            (vdir / f"v{version}-e.md").write_text(external_text, encoding="utf-8")
        if brief_text is not None:
            (vdir / share_brief.SHARE_BRIEF_RAW_FILE).write_text(brief_text, encoding="utf-8")
        return vdir

    def test_registration_harvests_brief_without_mixing_body(self):
        self._write_version(
            1,
            SYNTHETIC_MINUTES_V1,
            brief_text=SYNTHETIC_BRIEF_V1,
            external_text="# 외부 제출본\n\n요약 내용\n",
        )
        collected = mmj.collect_minutes_outputs(self.session_dir)
        self.assertEqual({item["name"] for item in collected}, {"minutes.md", "v1-e.md"})

        records = mmj.register_skill_outputs(
            self.session_dir, collected, self.profile, "2026-10-12", expected_title="주간 운영 협의",
        )
        self.assertEqual(len(records), 1)
        self.assertEqual({f["name"] for f in records[0]["files"]}, {"minutes.md", "v1-e.md"})

        v1_dir = self.session_dir / "minutes" / "v1"
        body = (v1_dir / "minutes.md").read_text(encoding="utf-8")
        ext = (v1_dir / "v1-e.md").read_text(encoding="utf-8")
        self.assertNotIn("[확정]", body)
        self.assertNotIn("[확정]", ext)
        self.assertEqual(body, SYNTHETIC_MINUTES_V1)

        state = share_brief.read_share_brief_state(v1_dir, 1, mmj.sha256_text(body))
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["source"], "ai")
        self.assertFalse(state["stale"])
        self.assertEqual(state["brief"], SYNTHETIC_BRIEF_V1)

        ok, errs = mmj.validate_minutes_text(body, "주간 운영 협의")
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(errs, list)

    def test_missing_or_empty_brief_has_no_script_fallback(self):
        self._write_version(1, SYNTHETIC_MINUTES_V1, brief_text=None)
        self._write_version(2, SYNTHETIC_MINUTES_V2, brief_text="   \n  ")
        collected = mmj.collect_minutes_outputs(self.session_dir)
        records = mmj.register_skill_outputs(self.session_dir, collected, self.profile, "2026-10-12")
        self.assertEqual([r["version"] for r in records], [1, 2])

        for ver, text in ((1, SYNTHETIC_MINUTES_V1), (2, SYNTHETIC_MINUTES_V2)):
            vdir = self.session_dir / "minutes" / f"v{ver}"
            self.assertEqual((vdir / "minutes.md").read_text(encoding="utf-8"), text)
            state = share_brief.read_share_brief_state(vdir, ver, mmj.sha256_text(text))
            self.assertEqual(state["status"], "missing")
            self.assertEqual(state["source"], "none")
            self.assertFalse(state["stale"])
            self.assertEqual(state["brief"], "")
            self.assertFalse((vdir / share_brief.SHARE_BRIEF_FILE).exists())

    def test_redraft_isolates_versions_and_blocks_stale_hash(self):
        self._write_version(1, SYNTHETIC_MINUTES_V1, brief_text=SYNTHETIC_BRIEF_V1)
        mmj.register_skill_outputs(
            self.session_dir, mmj.collect_minutes_outputs(self.session_dir), self.profile, "2026-10-12",
        )
        self._write_version(2, SYNTHETIC_MINUTES_V2, brief_text=SYNTHETIC_BRIEF_V2)
        mmj.register_skill_outputs(
            self.session_dir,
            [item for item in mmj.collect_minutes_outputs(self.session_dir) if item["version"] == 2],
            self.profile,
            "2026-10-12",
        )

        v1_dir = self.session_dir / "minutes" / "v1"
        v2_dir = self.session_dir / "minutes" / "v2"
        s1 = share_brief.read_share_brief_state(v1_dir, 1, mmj.sha256_text(SYNTHETIC_MINUTES_V1))
        s2 = share_brief.read_share_brief_state(v2_dir, 2, mmj.sha256_text(SYNTHETIC_MINUTES_V2))
        self.assertEqual(s1["brief"], SYNTHETIC_BRIEF_V1)
        self.assertEqual(s2["brief"], SYNTHETIC_BRIEF_V2)

        stale = share_brief.read_share_brief_state(v1_dir, 1, mmj.sha256_text(SYNTHETIC_MINUTES_V2))
        self.assertEqual(stale["status"], "stale")
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["brief"], "")

        wrong_ver = share_brief.read_share_brief_state(v1_dir, 2, mmj.sha256_text(SYNTHETIC_MINUTES_V1))
        self.assertEqual(wrong_ver["status"], "stale")
        self.assertTrue(wrong_ver["stale"])
        self.assertEqual(wrong_ver["brief"], "")

    def test_manual_brief_does_not_overwrite_on_idempotent_reregister(self):
        v1_dir = self._write_version(1, SYNTHETIC_MINUTES_V1, brief_text=SYNTHETIC_BRIEF_V1)
        collected = mmj.collect_minutes_outputs(self.session_dir)
        mmj.register_skill_outputs(self.session_dir, collected, self.profile, "2026-10-12")

        digest = mmj.sha256_text(SYNTHETIC_MINUTES_V1)
        saved = share_brief.save_manual_share_brief(self.session_dir, 1, digest, "[확정]\n- 직접 수정한 공유문")
        self.assertEqual(saved["source"], "manual")

        mmj.register_skill_outputs(self.session_dir, collected, self.profile, "2026-10-12")
        after = share_brief.read_share_brief_state(v1_dir, 1, digest)
        self.assertEqual(after["source"], "manual")
        self.assertEqual(after["brief"], "[확정]\n- 직접 수정한 공유문")

    def _register(self):
        records = mmj.register_skill_outputs(
            self.session_dir, mmj.collect_minutes_outputs(self.session_dir), self.profile, "2026-10-12",
        )
        self.assertEqual(len(records), 1)

    def test_reregister_after_added_file_keeps_manual_brief(self):
        v1_dir = self._write_version(1, SYNTHETIC_MINUTES_V1, brief_text=SYNTHETIC_BRIEF_V1)
        self._register()
        digest = mmj.sha256_text(SYNTHETIC_MINUTES_V1)
        share_brief.save_manual_share_brief(self.session_dir, 1, digest, SYNTHETIC_BRIEF_V2)

        (v1_dir / "v1-e.md").write_text("# 외부 제출본\n", encoding="utf-8")
        self._register()

        state = share_brief.read_share_brief_state(v1_dir, 1, digest)
        self.assertEqual((state["source"], state["brief"]), ("manual", SYNTHETIC_BRIEF_V2))

    def test_reregister_after_changed_minutes_leaves_old_brief_stale(self):
        v1_dir = self._write_version(1, SYNTHETIC_MINUTES_V1, brief_text=SYNTHETIC_BRIEF_V1)
        self._register()

        (v1_dir / "minutes.md").write_text(SYNTHETIC_MINUTES_V2, encoding="utf-8")
        self._register()

        state = share_brief.read_share_brief_state(v1_dir, 1, mmj.sha256_text(SYNTHETIC_MINUTES_V2))
        self.assertEqual((state["status"], state["brief"]), ("stale", ""))

    def test_first_registration_keeps_manual_brief_saved_before_it(self):
        v1_dir = self._write_version(1, SYNTHETIC_MINUTES_V1, brief_text=SYNTHETIC_BRIEF_V1)
        digest = mmj.sha256_text(SYNTHETIC_MINUTES_V1)
        for manual in (SYNTHETIC_BRIEF_V2, ""):
            with self.subTest(manual=manual):
                (v1_dir / "meta.json").unlink(missing_ok=True)
                (self.session_dir / "minutes" / "index.json").unlink(missing_ok=True)
                share_brief.save_manual_share_brief(self.session_dir, 1, digest, manual)
                self._register()
                state = share_brief.read_share_brief_state(v1_dir, 1, digest)
                self.assertEqual(state["brief"], manual)


class ShareBriefRouteIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _ShareBriefHost)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def _request(self, method: str, path: str, body: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Origin"] = f"http://127.0.0.1:{self.server.server_address[1]}"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        conn.close()
        return status, json.loads(raw.decode("utf-8"))

    def _create_session_with_v1(self, brief_text: str | None = None):
        session = self.backend.session_manager.create_session(title="Weekly Ops Sync")
        vdir = Path(session.session_dir) / "minutes" / "v1"
        vdir.mkdir(parents=True)
        (vdir / "minutes.md").write_text(SYNTHETIC_MINUTES_V1, encoding="utf-8")
        if brief_text is not None:
            (vdir / share_brief.SHARE_BRIEF_RAW_FILE).write_text(brief_text, encoding="utf-8")
        collected = mmj.collect_minutes_outputs(session.session_dir)
        mmj.register_skill_outputs(
            session.session_dir, collected, {"usage": "기록형", "style": "표준", "output": "markdown"}, "2026-10-12",
        )
        session.minutes_current_version = 1
        session._save_metadata()
        return session

    def test_get_never_falls_back_to_script_extraction_and_legacy_brief_matches(self):
        self.assertFalse(hasattr(web, "build_share_brief"))
        session = self._create_session_with_v1(brief_text=None)
        for endpoint in ("/api/meetings/minutes/share-brief", "/api/meetings/minutes/brief"):
            status, data = self._request("GET", f"{endpoint}?session_id={session.session_id}")
            self.assertEqual(status, 200)
            self.assertEqual(data["status"], "missing")
            self.assertEqual(data["source"], "none")
            self.assertFalse(data["stale"])
            self.assertEqual(data["brief"], "")

    def test_edit_creates_new_version_without_inheriting_stale_brief(self):
        session = self._create_session_with_v1(brief_text=SYNTHETIC_BRIEF_V1)
        status, v1 = self._request("GET", f"/api/meetings/minutes/share-brief?session_id={session.session_id}&version=1")
        self.assertEqual(status, 200)
        self.assertEqual(v1["status"], "ready")
        self.assertEqual(v1["brief"], SYNTHETIC_BRIEF_V1)

        edit_res = self.backend.backfill_user_edit(session.session_id, 1, SYNTHETIC_MINUTES_V2)
        self.assertTrue(edit_res.get("ok"), edit_res)
        self.assertEqual(edit_res["version"], 2)

        status2, v2 = self._request("GET", f"/api/meetings/minutes/share-brief?session_id={session.session_id}&version=2")
        self.assertEqual(status2, 200)
        self.assertEqual(v2["status"], "missing")
        self.assertEqual(v2["brief"], "")

        legacy_status2, legacy_v2 = self._request("GET", f"/api/meetings/minutes/brief?session_id={session.session_id}&version=2")
        self.assertEqual(legacy_status2, 200)
        self.assertEqual(legacy_v2["status"], "missing")
        self.assertEqual(legacy_v2["brief"], "")

        status1_after, v1_after = self._request(
            "GET", f"/api/meetings/minutes/share-brief?session_id={session.session_id}&version=1"
        )
        self.assertEqual(status1_after, 200)
        self.assertEqual(v1_after["brief"], SYNTHETIC_BRIEF_V1)

    def test_manual_save_binds_hash_and_rejects_missing_empty_or_stale_source_sha(self):
        session = self._create_session_with_v1(brief_text=None)
        status, initial = self._request("GET", f"/api/meetings/minutes/share-brief?session_id={session.session_id}&version=1")
        self.assertEqual(status, 200)
        index_path = Path(session.session_dir) / "minutes" / "index.json"
        index_before = index_path.read_text(encoding="utf-8")
        minutes_path = Path(session.session_dir) / "minutes" / "v1" / "minutes.md"
        minutes_before = minutes_path.read_text(encoding="utf-8")

        for bad_payload in (
            {"session_id": session.session_id, "version": 1, "brief": "[확정]\n- 누락 해시"},
            {"session_id": session.session_id, "version": 1, "brief": "[확정]\n- 빈 해시", "source_sha256": ""},
            {"session_id": session.session_id, "version": 1, "brief": "[확정]\n- 공백 해시", "source_sha256": "   "},
            {"session_id": session.session_id, "version": 1, "brief": "[확정]\n- 잘못된 타입", "source_sha256": 123},
        ):
            b_status, bad = self._request("POST", "/api/meetings/minutes/share-brief", bad_payload)
            self.assertEqual(b_status, 400, bad)
            self.assertFalse(bad["ok"])

        c_status, conflict = self._request("POST", "/api/meetings/minutes/share-brief", {
            "session_id": session.session_id,
            "version": 1,
            "brief": "[확정]\n- 잘못된 해시 저장 시도",
            "source_sha256": "0" * 64,
        })
        self.assertEqual(c_status, 409)
        self.assertFalse(conflict["ok"])

        s_status, saved = self._request("POST", "/api/meetings/minutes/share-brief", {
            "session_id": session.session_id,
            "version": 1,
            "brief": "[확정]\n- 직접 입력한 공유문",
            "source_sha256": initial["source_sha256"],
        })
        self.assertEqual(s_status, 200)
        self.assertEqual(saved["status"], "ready")
        self.assertEqual(saved["source"], "manual")
        self.assertEqual(saved["brief"], "[확정]\n- 직접 입력한 공유문")

        self.assertEqual(index_path.read_text(encoding="utf-8"), index_before)
        self.assertEqual(minutes_path.read_text(encoding="utf-8"), minutes_before)

    def test_unknown_session_and_bad_version_are_refused(self):
        status, _ = self._request("GET", "/api/meetings/minutes/share-brief?session_id=does-not-exist")
        self.assertEqual(status, 404)
        session = self._create_session_with_v1(brief_text=SYNTHETIC_BRIEF_V1)
        bad_status, _ = self._request(
            "GET", f"/api/meetings/minutes/share-brief?session_id={session.session_id}&version=bad"
        )
        self.assertEqual(bad_status, 400)


class _CheckedOriginHost(_ShareBriefHost):
    _meet_write_allowed = web.MeetingsHandlerMixin._meet_write_allowed


class ShareBriefForeignRequestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "recordings", bind=False)
        backend_patch = mock.patch.object(web, "_MEET_BACKEND", self.backend)
        backend_patch.start()
        self.addCleanup(backend_patch.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _CheckedOriginHost)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def test_foreign_post_is_rejected_and_nothing_is_saved(self):
        session = self.backend.session_manager.create_session(title="Weekly Ops Sync")
        vdir = Path(session.session_dir) / "minutes" / "v1"
        vdir.mkdir(parents=True)
        (vdir / "minutes.md").write_text(SYNTHETIC_MINUTES_V1, encoding="utf-8")
        body = json.dumps({
            "session_id": session.session_id,
            "version": 1,
            "brief": SYNTHETIC_BRIEF_V1,
            "source_sha256": mmj.sha256_text(SYNTHETIC_MINUTES_V1),
        }).encode("utf-8")
        host = f"127.0.0.1:{self.server.server_address[1]}"
        same_origin = {"X-Requested-With": "XMLHttpRequest", "Origin": f"http://{host}"}
        for headers in (
            {},
            {"Origin": f"http://{host}"},
            {**same_origin, "Origin": "https://other.example"},
            {**same_origin, "Sec-Fetch-Site": "cross-site"},
        ):
            with self.subTest(headers=headers):
                conn = http.client.HTTPConnection(host, timeout=10)
                conn.request("POST", "/api/meetings/minutes/share-brief", body=body,
                             headers={"Content-Type": "application/json", **headers})
                response = conn.getresponse()
                reply = response.read().decode("utf-8")
                conn.close()
                self.assertEqual(response.status, 403, reply)
                self.assertNotIn("brief", json.loads(reply))
                self.assertFalse((vdir / share_brief.SHARE_BRIEF_FILE).exists())


if __name__ == "__main__":
    unittest.main()
