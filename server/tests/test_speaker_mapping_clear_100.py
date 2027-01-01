"""#100 review: clearing the last speaker mapping must also clear its writer-bundle section.

Saving a mapping appends the raw hint and the resolved ``화자 이름 대응`` clause
to the session inputs bundle. Clearing it through ``/api/meetings/memo`` deletes
the stored file; a later ``refresh_session_inputs_bundle`` (transcript reuse on
regeneration) must then remove the derived section too — even when the mapping
was the session's only optional input. Otherwise the writer keeps attributing
statements to names the user deleted, while the transcript view correctly shows
anonymous speakers.
"""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from realminute import web
from realminute.recording import RecordingServer
from realminute.recording.inputs import INPUTS_SECTION_MARKER, refresh_session_inputs_bundle
from realminute.speaker_names import load_speaker_mapping


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output quiet
        pass

    def _write_json(self, status, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


class SpeakerMappingClearTest(unittest.TestCase):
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

    def post(self, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"),
                     headers={"X-Requested-With": "XMLHttpRequest",
                              "Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def _write_bundle_base(self, session):
        session.bundle_path.write_text("# 번들\n", encoding="utf-8")
        (session.session_dir / "transcription_bundle.json").write_text(
            json.dumps({"segments": [{"speaker": "spk_1", "text": "합의합니다"}]}),
            encoding="utf-8")

    def test_clear_final_mapping_strips_bundle_section(self):
        """Save (only optional input) → bundle → clear via endpoint → refresh removes it."""
        session = self.backend.session_manager.create_session(title="대응 지우기", project="테스트")
        sid = session.session_id

        status, data = self.post("/api/meetings/memo",
                                {"session_id": sid, "speaker_mapping": "spk_1=김철수"})
        self.assertEqual(status, 200, data)
        self.assertEqual(session.speaker_mapping_path.read_text(encoding="utf-8").strip(),
                         "spk_1=김철수")

        self._write_bundle_base(session)
        self.assertTrue(refresh_session_inputs_bundle(session))
        bundle = session.bundle_path.read_text(encoding="utf-8")
        self.assertIn("### 화자 이름 대응 (`spk_N` → 실명)", bundle)
        self.assertIn("spk_1 → 김철수", bundle)

        # Clearing the mapping deletes the stored file (the endpoint's empty-string rule).
        status, data = self.post("/api/meetings/memo",
                                {"session_id": sid, "speaker_mapping": ""})
        self.assertEqual(status, 200, data)
        self.assertFalse(session.speaker_mapping_path.exists())
        self.assertEqual(load_speaker_mapping(session), {})

        # Regeneration with transcript reuse calls refresh: the derived section must go,
        # even though no optional inputs remain.
        self.assertTrue(refresh_session_inputs_bundle(session))
        bundle = session.bundle_path.read_text(encoding="utf-8")
        self.assertNotIn(INPUTS_SECTION_MARKER, bundle)
        self.assertNotIn("화자 이름 대응", bundle)
        self.assertNotIn("화자 매핑 힌트", bundle)
        self.assertNotIn("김철수", bundle)

        # Nothing left to strip: refresh leaves the bundle alone.
        self.assertFalse(refresh_session_inputs_bundle(session))
        self.assertEqual(session.bundle_path.read_text(encoding="utf-8"), bundle)

    def test_clear_mapping_with_remaining_inputs_rebuilds_without_it(self):
        """Clearing the mapping while a memo remains keeps the memo, drops the mapping."""
        session = self.backend.session_manager.create_session(title="메모 남기기", project="테스트")
        sid = session.session_id

        status, data = self.post("/api/meetings/memo",
                                {"session_id": sid, "memo_text": "자유 메모 원문",
                                 "speaker_mapping": "spk_1=김철수"})
        self.assertEqual(status, 200, data)
        self._write_bundle_base(session)
        self.assertTrue(refresh_session_inputs_bundle(session))
        self.assertIn("화자 이름 대응", session.bundle_path.read_text(encoding="utf-8"))

        status, data = self.post("/api/meetings/memo",
                                {"session_id": sid, "speaker_mapping": ""})
        self.assertEqual(status, 200, data)
        self.assertFalse(session.speaker_mapping_path.exists())

        self.assertTrue(refresh_session_inputs_bundle(session))
        bundle = session.bundle_path.read_text(encoding="utf-8")
        self.assertIn("자유 메모 원문", bundle)
        self.assertNotIn("화자 이름 대응", bundle)
        self.assertNotIn("화자 매핑 힌트", bundle)


if __name__ == "__main__":
    unittest.main()
