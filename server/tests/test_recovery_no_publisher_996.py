import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_web import _Host
from realminute import web
from realminute.job import save_minutes_version
from realminute.recording import RecordingServer

MINUTES = "# 주간 회의\n\n## 회의 개요\n- 목적: 일정 점검\n\n## 결정사항\n- 다음 주 현장 점검을 진행함\n"
PROFILE = {"usage": "기록형", "style": "민간", "output": "렌더형"}


class TestRecoveryWithoutPublisher996(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings",
                                      bind=False)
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
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1],
                                          timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def _post(self, path: str, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1],
                                          timeout=10)
        conn.request("POST", path, body=body,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(body)),
                              "X-Requested-With": "XMLHttpRequest"})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def _seed_reviewed(self, title: str):
        session = self.backend.session_manager.create_session(title=title)
        session.audio_path.write_bytes(b"synthetic audio")
        save_minutes_version(session.session_dir, MINUTES + "\n판본 1\n",
                             PROFILE, "2026-10-12", [], "review_pending")
        index_path = Path(session.session_dir) / "minutes" / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        for entry in index["versions"]:
            entry["trace"] = {"review": {"of_version": entry["version"]}}
            meta_path = Path(session.session_dir) / "minutes" / f"v{entry['version']}" / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["trace"] = {"review": {"of_version": entry["version"]}}
            meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        return session

    def test_reviewed_minutes_without_publisher_stay_with_the_user(self):
        session = self._seed_reviewed("Synthetic weekly sync")
        status, body = self._get(
            f"/api/meetings/recovery/status?session_id={session.session_id}&version=1")
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body.get("recoverability"), "user", body)
        self.assertNotEqual(body.get("action"), "ops", body)
        detail = body.get("action_detail") or ""
        self.assertNotIn(session.session_id, detail, body)
        self.assertNotIn("작업 식별자", detail, body)
        self.assertNotIn("운영자", detail, body)
        self.assertIn("내려받기", detail, body)

    def test_status_separates_reference_read_from_publish_write(self):
        session = self._seed_reviewed("Synthetic two-way status")
        status, body = self._get(
            f"/api/meetings/recovery/status?session_id={session.session_id}&version=1")
        self.assertEqual(status, 200, body)
        directions = body.get("wiki_directions") or {}
        self.assertEqual(directions.get("reference", {}).get("connected"), True, body)
        self.assertEqual(directions.get("publish", {}).get("connected"), False, body)
        self.assertEqual(directions.get("publish", {}).get("state"), "off", body)

        status, wiki = self._get(
            f"/api/meetings/wiki/status?session_id={session.session_id}&version=1")
        self.assertEqual(status, 503, wiki)
        self.assertEqual(wiki.get("block"), "wiki-unconnected", wiki)
        self.assertEqual((wiki.get("wiki_directions") or {}).get("publish", {}).get("state"), "off", wiki)

    def test_publish_attempt_explains_both_directions_without_creating_a_recovery_warning(self):
        session = self._seed_reviewed("Synthetic publish attempt")
        status, body = self._post("/api/meetings/wiki/request", {
            "session_id": session.session_id, "version": 1, "kind": "record"})
        self.assertEqual(status, 503, body)
        self.assertEqual(body.get("block"), "wiki-publish-off", body)
        error = body.get("error") or ""
        self.assertIn("참고(읽기)", error, body)
        self.assertIn("올리기(쓰기)", error, body)
        self.assertIn("꺼짐", error, body)
        self.assertEqual(body.get("wiki_directions", {}).get("reference", {}).get("connected"), True, body)

        status, recovery = self._get(
            f"/api/meetings/recovery/status?session_id={session.session_id}&version=1")
        self.assertEqual(status, 200, recovery)
        self.assertNotIn("ingest_failed", recovery.get("reason_code") or "", recovery)
        self.assertEqual(recovery.get("action"), "none", recovery)

    def test_unconnected_publish_folder_reports_unconnected_state(self):
        class MissingFolder:
            def unavailable_reason(self):
                return "위키 폴더를 찾을 수 없습니다."

        saved = web._PUBLISHER
        web._PUBLISHER = MissingFolder()
        try:
            session = self._seed_reviewed("Synthetic unconnected folder")
            status, body = self._get(
                f"/api/meetings/recovery/status?session_id={session.session_id}&version=1")
            self.assertEqual(status, 200, body)
            directions = body.get("wiki_directions") or {}
            self.assertEqual(directions.get("reference", {}).get("connected"), True, body)
            self.assertEqual(directions.get("publish", {}).get("state"), "unconnected", body)
            self.assertEqual(body.get("action"), "none", body)

            status, attempt = self._post("/api/meetings/wiki/request", {
                "session_id": session.session_id, "version": 1, "kind": "record"})
            self.assertEqual(status, 503, attempt)
            self.assertEqual(attempt.get("block"), "wiki-publish-unconnected", attempt)
            self.assertIn("연결 안 됨", attempt.get("error") or "", attempt)
        finally:
            web._PUBLISHER = saved

    def test_unreachable_source_folder_is_not_reported_as_connected_to_read(self):
        class MissingFolder:
            def unavailable_reason(self):
                return "위키 폴더를 찾을 수 없습니다."

        class UnreachableIndex:
            @staticmethod
            def status():
                return {"state": "unreachable", "folder": "/synthetic/docs"}

        saved = web._PUBLISHER
        web._PUBLISHER = MissingFolder()
        host = SimpleNamespace(app=SimpleNamespace(search_index=UnreachableIndex()))
        try:
            directions = web.MeetingsHandlerMixin._meet_wiki_directions(host)
            self.assertEqual(directions["reference"]["connected"], False, directions)
            self.assertEqual(directions["publish"]["state"], "unconnected", directions)
        finally:
            web._PUBLISHER = saved

    def test_private_meeting_refusal_precedes_missing_publish_folder(self):
        class MissingFolder:
            def unavailable_reason(self):
                return "위키 폴더를 찾을 수 없습니다."

        saved = web._PUBLISHER
        web._PUBLISHER = MissingFolder()
        try:
            session = self._seed_reviewed("Synthetic private with missing folder")
            with mock.patch.object(web.access, "private_meeting", return_value=True):
                status, body = self._post("/api/meetings/wiki/request", {
                    "session_id": session.session_id, "version": 1, "kind": "record"})
            self.assertEqual(status, 409, body)
            self.assertEqual(body.get("block"), "private", body)
        finally:
            web._PUBLISHER = saved

    def test_non_admin_guidance_does_not_offer_settings_folder(self):
        class MissingFolder:
            def unavailable_reason(self):
                return "위키 폴더를 찾을 수 없습니다."

        saved = web._PUBLISHER
        web._PUBLISHER = MissingFolder()
        try:
            session = self._seed_reviewed("Synthetic non-admin publish attempt")
            with mock.patch.object(web.MeetingsHandlerMixin, "_meet_may_edit_wiki_folder", return_value=False):
                status, body = self._post("/api/meetings/wiki/request", {
                    "session_id": session.session_id, "version": 1, "kind": "record"})
            self.assertEqual(status, 503, body)
            error = body.get("error") or ""
            self.assertNotIn("자료·연결 설정에서 위키 폴더를 고른 뒤", error, body)
            self.assertIn("관리자", error, body)
            self.assertIn("내려받기", error, body)
        finally:
            web._PUBLISHER = saved


if __name__ == "__main__":
    unittest.main()
