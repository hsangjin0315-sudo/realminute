"""Owner-selected recovery with synthetic sessions and an isolated HTTP host."""
import http.client
import io
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from realminute import live, web, recording
from realminute.recording import RecordingServer, missing_attachment_conflict
from reference_consent_fixture import reference_consent_given
import test_web as webtests


class UserRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.backend = RecordingServer("127.0.0.1", 0, Path(self.tmp.name), bind=False)
        self.saved_backend = web._MEET_BACKEND
        web._MEET_BACKEND = self.backend
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), webtests._Host)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()
        self.backend.job_runner.close()
        web._MEET_BACKEND = self.saved_backend
        self.tmp.cleanup()

    def post(self, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
        conn.request("POST", path, json.dumps(body), {
            "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
        response = conn.getresponse()
        status, data = response.status, json.loads(response.read())
        conn.close()
        return status, data

    def test_different_answer_rejected_same_answer_retry_idempotent(self):
        session = self.backend.session_manager.create_session(title="Synthetic answer recovery")
        first = [{"id": "q1", "answer": "First synthetic answer"}]
        self.backend.job_store.create("synthetic-answer", session.session_id, "minutes", {})
        self.backend.job_store.update("synthetic-answer", stage="authoring", accepted_answers=first)
        status, data = self.post("/api/meetings/answer", {"job_id": "synthetic-answer", "answers": first})
        self.assertEqual(status, 202, data)
        self.assertTrue(data["already"])
        status, data = self.post("/api/meetings/answer", {
            "job_id": "synthetic-answer", "answers": [{"id": "q1", "answer": "Second synthetic answer"}]})
        self.assertEqual(status, 409, data)
        self.assertEqual(data["block"], "answer-already-submitted")
        self.assertEqual(self.backend.job_store.load("synthetic-answer")["accepted_answers"], first)

    def test_missing_attachments_need_exact_acknowledgement(self):
        session = self.backend.session_manager.create_session(title="Synthetic attachment recovery")
        session.status = "completed"
        session.audio_path.write_bytes(b"synthetic audio")
        session._save_metadata()
        body = {"session_id": session.session_id, "dry_run": False, "force_short": True,
                "attachment_ids": ["inputs/attachments/missing-reference.txt"]}
        with patch.object(webtests._Host, "_meet_transcribe_blocked", return_value=None), \
                patch.object(self.backend.job_runner, "submit", return_value=(
                    {"job_id": "synthetic-minutes", "stage": "queued"}, True)) as submit:
            status, data = self.post("/api/meetings/transcribe", body)
            self.assertEqual(status, 409, data)
            self.assertEqual(data["missing_attachments"][0]["name"], "missing-reference.txt")
            submit.assert_not_called()
            body["acknowledged_missing_attachment_ids"] = body["attachment_ids"]
            status, data = self.post("/api/meetings/transcribe", body)
            self.assertEqual(status, 202, data)
            request = submit.call_args.args[2]
            self.assertEqual(request["stored_inputs"]["omitted_attachment_ids"], body["attachment_ids"])
        extra = "inputs/attachments/another-reference.txt"
        conflict = missing_attachment_conflict(session, body["attachment_ids"] + [extra], body["attachment_ids"])
        self.assertEqual([f["id"] for f in conflict["missing_attachments"]], [extra])
        self.assertEqual(missing_attachment_conflict(session, [], [extra])["status"], 400)

    def test_deletion_during_input_save_requires_new_consent(self):
        session = self.backend.session_manager.create_session(title="Synthetic deletion race")
        session.status = "completed"
        session.audio_path.write_bytes(b"synthetic audio")
        session.attachments_dir.mkdir(parents=True, exist_ok=True)
        reference = session.attachments_dir / "reference.txt"
        reference.write_text("Synthetic reference", encoding="utf-8")
        session._save_metadata()
        save = recording.store_optional_inputs

        def delete_after_save(*args, **kwargs):
            result = save(*args, **kwargs)
            reference.unlink()
            return result

        with patch.object(webtests._Host, "_meet_transcribe_blocked", return_value=None), \
                patch.object(recording, "store_optional_inputs", side_effect=delete_after_save), \
                patch.object(self.backend.job_runner, "submit") as submit:
            status, data = self.post("/api/meetings/transcribe", {
                "session_id": session.session_id, "dry_run": False, "force_short": True,
                "attachment_ids": ["inputs/attachments/old-missing.txt", "inputs/attachments/reference.txt"],
                "acknowledged_missing_attachment_ids": ["inputs/attachments/old-missing.txt"],
            })
            self.assertEqual(status, 409, data)
            self.assertEqual(data["missing_attachments"], [{
                "id": "inputs/attachments/reference.txt", "name": "reference.txt"}])
            submit.assert_not_called()

    def test_same_user_has_distinct_screen_identity(self):
        hub = live.Hub()
        a = live.Conn(io.BytesIO(), {"id": "demo@example.com", "name": "Demo"})
        b = live.Conn(io.BytesIO(), {"id": "demo@example.com", "name": "Demo"})
        hub.conns = [a, b]
        self.assertEqual(a.who, b.who)
        self.assertNotEqual(a.screen, b.screen)
        people = hub.presence()["people"]
        self.assertEqual({p["screen"] for p in people}, {a.screen, b.screen})
        self.assertNotIn("@", json.dumps(people))
        session = self.backend.session_manager.create_session(title="Synthetic shared presence")
        sid = session.session_id
        hub.resolve = lambda key: (session.session_dir, 1, {}) if key == sid else None
        received = []
        a.send = lambda message: received.append(message) or True
        hub.join(a, sid)
        hub.join(b, sid)
        editors = hub.presence()["editing_screens"][sid]
        self.assertEqual({p["screen"] for p in editors}, {a.screen, b.screen})
        hub.saved(sid, 2, "Demo", b.screen)
        self.assertEqual(received[-1]["t"], "edit.saved")
        self.assertEqual(received[-1]["by_screen"], b.screen)
