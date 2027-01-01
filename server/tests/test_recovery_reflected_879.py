import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from test_web import _Host
from realminute import publish, web
from realminute.job import save_minutes_version
from realminute.recording import RecordingServer

MINUTES = "# 주간 회의\n\n## 회의 개요\n- 목적: 일정 점검\n\n## 결정사항\n- 다음 주 현장 점검을 진행함\n"
PROFILE = {"usage": "기록형", "style": "민간", "output": "렌더형"}


class _FakePublisher:
    def publish(self, request, checkpoint):
        return {"state": "done",
                "result": {"wiki_path": f"wiki/meetings/{request['document_id']}.md"}}

    def document_url(self, result):
        return "/w/" + result["wiki_path"][len("wiki/"):-3] if result.get("wiki_path") else None


class TestRecoveryReflectedVersion879(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings",
                                      bind=False)
        cls._saved_backend = web._MEET_BACKEND
        cls._saved_publisher = web._PUBLISHER
        web._MEET_BACKEND = cls.backend
        web._PUBLISHER = _FakePublisher()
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

    def test_v1_published_v2_not_yet(self):
        session = self.backend.session_manager.create_session(title="Synthetic reflected")
        session.audio_path.write_bytes(b"synthetic audio")
        save_minutes_version(session.session_dir, MINUTES + "\n판본 1\n",
                             PROFILE, "2026-10-12", [], "review_pending")
        save_minutes_version(session.session_dir, MINUTES + "\n판본 2\n",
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
        built = publish.build_snapshot(
            Path(session.session_dir), session.session_id, 1, "record", "일반 회의",
            requested_at="2026-10-13T01:00:00Z", meeting_date="2026-10-12")
        self.assertTrue(built["ok"], built)
        out = publish.submit_request(Path(session.session_dir), built["snapshot"])
        done = publish.run_once(Path(session.session_dir), out["record"]["request_id"],
                                _FakePublisher())
        self.assertEqual(done["record"]["state"], "done")

        status, body = self._get(
            f"/api/meetings/recovery/status?session_id={session.session_id}&version=2")
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body.get("phase"), "ingest_none", body)
        self.assertIn("v1은 반영됐고 v2은 아직입니다", body.get("action_detail", ""), body)


if __name__ == "__main__":
    unittest.main()
