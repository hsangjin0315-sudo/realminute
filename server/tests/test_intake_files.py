from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from realminute import web
from realminute.intake import Puller

from test_intake import INTAKE, FakeIntake, _Server, _frame
from test_photos_live_598 import FakePhotos


class FileIntakeTest(_Server):

    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = FakeIntake()
        self.puller = Puller(INTAKE, "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None, owner_header="X-Meetings-User")
        self.photos = FakePhotos()
        patcher = patch.object(web, "meeting_photos", self.photos)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.state.cleanup()

    def meeting(self):
        return self.backend.session_manager.create_session(title="Demo files", owner="user@example.com")

    def file(self, item_id, kind, data=b"synthetic file body", **target):
        meta = {"kind": kind, "filename": "demo-agenda.pdf" if kind == "attachment" else "site.jpg",
                "mime_type": "application/octet-stream", **target}
        self.fake.seal(item_id, data, meta)

    def state_of(self, item_id):
        return json.loads((Path(self.state.name) / f"{item_id}.json").read_text())

    def test_photo_for_a_known_meeting_lands_there_and_is_handed_over(self):
        session = self.meeting()
        self.file("photo-0001", "photo", session_id=session.session_id)
        result = self.puller.pull_once()
        self.assertEqual(result, [{"id": "photo-0001", "outcome": "done", "session_id": session.session_id}])
        self.assertEqual(self.photos.list_photos(session.session_dir), ["001.jpg"])
        self.assertNotIn("photo-0001", self.fake.items)
        self.assertEqual(self.puller.pull_once(), [])

    def test_device_chosen_meeting_and_steps_reach_only_the_file_endpoint(self):
        session = self.meeting()
        self.fake.seal("photo-0002", b"synthetic photo", {
            "kind": "photo", "filename": "site.jpg", "session_id": session.session_id,
            "steps": [{"path": "/api/meetings/transcribe", "body": {"dry_run": False}}],
            "upload_query": "extra_paths=/etc"})
        self.puller.pull_once()
        sent = [(url, body) for url, body in self.fake.backend_sent if "relay-seen" not in url]
        self.assertEqual(len(sent), 1)
        self.assertIn("/api/meetings/photo?session_id=", sent[0][0])
        self.assertNotIn("extra_paths", sent[0][0])
        self.assertEqual(self.state_of("photo-0002")["steps"], [])

    def test_file_for_a_cloud_recording_waits_for_its_meeting_then_follows_it(self):
        self.file("file-0003", "attachment", item="rec-0003")
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "waiting")
        self.assertNotIn("/api/meetings/attachment", self.fake.backend_calls)
        self.fake.record("rec-0003", {"title": "Relay demo", "speech_language": "ko", "mime_type": "audio/webm"})
        self.fake.piece("rec-0003", 0, b"RIFF" + b"\x00" * 20)
        self.puller.pull_once()
        sid = self.fake.items["rec-0003"]["session"]
        done = [r for r in self.puller.pull_once() if r["id"] == "file-0003"]
        self.assertEqual(done, [{"id": "file-0003", "outcome": "done", "session_id": sid}])
        session = self.backend.session_manager.get_session(sid)
        self.assertEqual(session.list_attachments(), ["inputs/attachments/demo-agenda.pdf"])

    def test_file_is_never_attached_to_someone_elses_recording(self):
        self.file("file-0004", "attachment", item="rec-0004")
        (Path(self.state.name) / "rec-0004.json").write_text(json.dumps(
            {"session_id": self.meeting().session_id, "owner": "other@example.com"}))
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "failed")
        self.assertNotIn("/api/meetings/attachment", self.fake.backend_calls)

    def test_file_follows_an_anonymous_recording_sent_with_the_same_key(self):
        session = self.meeting()
        self.file("file-0008", "attachment", item="rec-0008")
        (Path(self.state.name) / "rec-0008.json").write_text(json.dumps(
            {"session_id": session.session_id, "owner": "익명", "key_owner": "user@example.com"}))
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "done")
        self.assertEqual(len(session.list_attachments()), 1)

    def test_failed_recording_fails_its_files_instead_of_waiting_forever(self):
        self.file("file-0005", "photo", item="rec-0005")
        (Path(self.state.name) / "rec-0005.json").write_text(json.dumps({"failed": True, "error": "x"}))
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "failed")

    def test_server_refusal_is_recorded_as_a_failure(self):
        self.file("file-0006", "attachment", session_id="20991231_000000_missing")
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("/api/meetings/attachment", self.fake.backend_calls)
        self.assertTrue(result["error"] and "HTTP" not in result["error"], result)
        self.assertTrue(self.state_of("file-0006")["failed"])
        self.assertIn("file-0006", self.fake.items)

    def test_unreachable_server_is_retried(self):
        session = self.meeting()
        self.file("file-0007", "attachment", session_id=session.session_id)
        self.fake.fail_backend_once.add("/api/meetings/attachment")
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "retry")
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "done")
        self.assertEqual(len(session.list_attachments()), 1)


def test_restore_picks_the_audio_among_the_meetings_items(tmp_path):
    seals = {"photo-0001": {"parts": 1, "bytes": 2, "sha256": None, "meta": {"kind": "photo"}},
             "rec-0001": {"parts": 1, "bytes": 2, "sha256": None, "meta": {"kind": "recording"}}}

    def http(method, url, body=None, headers=None):
        if "/by-session/" in url:
            return 200, json.dumps({"ok": True, "items": sorted(seals)}).encode()
        if "/parts-data" in url:
            return 200, _frame([(0, b"au")])
        return 200, json.dumps({"ok": True, "seal": seals[url.rsplit("/", 1)[1]]}).encode()

    out = tmp_path / "audio.webm"
    got = Puller("https://i.example", "tok", "", tmp_path, http=http).restore("s-demo", out)
    assert got["item"] == "rec-0001" and out.read_bytes() == b"au"
