from __future__ import annotations

import datetime
import http.client
import json
import socket
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from realminute import live, web
from realminute.recording import RecordingServer, SessionManager
from reference_consent_fixture import reference_consent_given
from synthetic_gap_audio import synthetic_webm_chunks
from test_live import client_frame, read_server_frame
from test_web import _Host


RECORDER = "recorder@example.com"
BACKUP = "backup@example.com"
EDITOR = "editor@example.com"
VIEWER = "viewer@example.com"


class FinishRecordingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "recordings"
        self.backend = RecordingServer("127.0.0.1", 0, self.root, bind=False)
        self.addCleanup(self.backend.server_close)
        self.hub = live.Hub()
        for owner, name, value in (
            (live, "HUB", self.hub),
            (web, "_MEET_BACKEND", self.backend),
            (web, "_IDENTITY", lambda request: {"id": request.headers.get("X-Test-User", "")}),
            (web, "_NOTE_EDIT_ALLOWED", None),
        ):
            patcher = mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.sid = self.start("Example meeting")

    def request(self, path, body=None, *, who=EDITOR):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        headers = {"X-Requested-With": "XMLHttpRequest", "X-Test-User": who}
        method = "GET"
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if body is not None:
            method = "POST"
        try:
            conn.request(method, "/api/meetings/" + path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def start(self, title, *, who=RECORDER, **kwargs):
        status, data = self.request("start", {"title": title, "mime_type": "audio/webm", **kwargs}, who=who)
        self.assertEqual(status, 200, data)
        return data["session_id"]

    def connect(self, who=RECORDER):
        sock = socket.create_connection(self.server.server_address, timeout=5)
        reader = sock.makefile("rb")
        self.addCleanup(sock.close)
        self.addCleanup(reader.close)
        sock.sendall((
            "GET /api/meetings/ws HTTP/1.1\r\nHost: example.invalid\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            f"X-Test-User: {who}\r\n\r\n"
        ).encode())
        self.assertEqual(reader.readline().split()[1], b"101")
        while reader.readline() != b"\r\n":
            pass
        return sock, reader

    @staticmethod
    def receive(reader, wanted):
        while True:
            op, payload = read_server_frame(reader)
            if op == 1:
                message = json.loads(payload)
                if message["t"] == wanted:
                    return message

    @staticmethod
    def send(sock, **message):
        sock.sendall(client_frame(1, json.dumps(message).encode()))

    def admission(self, sock, reader, sid=None, *, request="test-screen"):
        self.send(sock, t="note.edit.join", sid=sid or self.sid, revision="", request=request)
        reply = self.receive(reader, "note.edit.admitted")
        self.assertEqual(reply["request"], request)
        self.assertEqual(reply["sid"], sid or self.sid)
        return reply["admission"]

    def remote(self, admission, *, sid=None, who=RECORDER, sources=None):
        return self.request("stop-stalled", {
            "session_id": sid or self.sid, "intent": "finish_all", "admission": admission,
            "expected_sources": [sid or self.sid] if sources is None else sources,
            "owner": EDITOR, "identity": {"id": EDITOR},
        }, who=who)

    def chunk(self, sid, seq, data, *, who=RECORDER, **kwargs):
        return self.request("chunk?" + urlencode({"session_id": sid, "seq": seq, **kwargs}), data, who=who)

    def test_transcription_rechecks_finish_before_job_creation(self):
        from test_retry_accept_race_571 import _completed_session, _post_meet_transcribe

        session = _completed_session(self.backend, "Example finished source")
        session.recording_source = "portal_recording"
        session.backup_sources = [{"session_id": "example-backup", "status": "recording"}]
        submit = self.backend.job_runner.submit

        submitted = []

        def finish_before_submit(*args, **kwargs):
            submitted.append(args)
            session.request_recording_finish(EDITOR, {"example-backup"})
            self.assertTrue(session.recording_finish_requested)
            return submit(*args, **kwargs)

        with mock.patch.object(self.backend.job_runner, "submit", side_effect=finish_before_submit):
            status, data = _post_meet_transcribe(self.backend, session.session_id)
        self.assertTrue(submitted)
        self.assertEqual((status, data["block"]), (409, "finish-pending"))
        self.assertIsNone(self.backend.job_store.find_active(session.session_id, "minutes"))

    def test_finish_requires_owner_edit_permission_and_current_admission(self):
        other_sid = self.start("Another meeting")
        permitted = {(RECORDER, self.sid), (EDITOR, self.sid), (VIEWER, other_sid)}
        with mock.patch.object(web, "_NOTE_EDIT_ALLOWED", lambda who, sid: (who, sid) in permitted):
            viewer, viewer_read = self.connect(VIEWER)
            self.receive(viewer_read, "hello")
            self.send(viewer, t="note.edit.join", sid=self.sid, revision="", request="denied")
            unrelated = self.admission(viewer, viewer_read, other_sid)
            editor, editor_read = self.connect()
            self.receive(editor_read, "hello")
            token = self.admission(editor, editor_read)
            participant, participant_read = self.connect(EDITOR)
            self.receive(participant_read, "hello")
            participant_token = self.admission(participant, participant_read)
            status, payload = self.remote(participant_token, who=EDITOR)
            self.assertEqual((status, payload["block"]), (403, "not-meeting-owner"))
            self.assertEqual(self.remote(token, who="")[0], 403)
            self.assertEqual(self.remote(token, who=VIEWER)[0], 403)
            self.assertEqual(self.remote(token, sid=other_sid)[0], 403)
            self.assertEqual(self.remote(unrelated, who=VIEWER)[0], 403)
            permitted.remove((RECORDER, self.sid))
            self.assertEqual(self.remote(token)[0], 403)
            permitted.add((RECORDER, self.sid))
            session = self.backend.session_manager.get_session_for_write(self.sid)
            session.note_revision = "restored"
            self.assertEqual(self.remote(token)[0], 403)
            session.note_revision = ""
            self.send(editor, t="note.edit.leave", sid=self.sid, request="test-screen", admission=token)
            renewed = self.admission(editor, editor_read, request="reopened")
            self.assertEqual(self.remote(token)[0], 403)
            self.assertEqual(self.remote(renewed)[0], 200)

    def test_cutoff_applies_to_all_sources_and_retry_survives_lost_response(self):
        backup = self.start("Ignored title", who=BACKUP, backup_of=self.sid)
        audio = synthetic_webm_chunks(3)
        self.assertEqual(self.chunk(self.sid, 0, audio[0])[0], 200)
        self.assertEqual(self.chunk(backup, 0, audio[0], who=BACKUP)[0], 200)
        editor, editor_read = self.connect()
        hello = self.receive(editor_read, "hello")
        self.assertIsNotNone(datetime.datetime.fromisoformat(hello["server_now"]).tzinfo)
        token = self.admission(editor, editor_read)
        status, data = self.remote(token, sources=[backup, self.sid])
        self.assertEqual(status, 200, data)
        marker = data["session"]["recording_finish_requested"]
        self.assertEqual(marker["by"], RECORDER)
        self.assertTrue(data["session"]["recording_finish_pending"])
        self.assertTrue(data["session"]["backup_sources"][0]["finish_pending"])
        event = self.receive(editor_read, "session")
        self.assertEqual(event["session"]["recording_finish_requested"], marker)
        retry = self.remote(token)
        self.assertEqual(retry[1]["session"]["recording_finish_requested"], marker)
        restored = SessionManager(self.root).get_session_for_write(self.sid)
        self.assertEqual(restored.recording_finish_requested, marker)
        _, detail = self.request("session?" + urlencode({"id": self.sid}))
        self.assertEqual(detail["session"]["recording_finish_requested"], marker)
        _, probe = self.request("session?" + urlencode({"id": self.sid, "finish_check": 1}))
        self.assertEqual(probe["session"]["recording_finish_requested"], marker)
        observed = datetime.datetime.fromisoformat(probe["server_now"])
        self.assertGreaterEqual(observed, datetime.datetime.fromisoformat(marker["at"]))
        reconnect, reconnect_read = self.connect(RECORDER)
        hello = self.receive(reconnect_read, "hello")
        self.assertEqual(hello["sessions"][0]["recording_finish_requested"], marker)

        status, data = self.request("start", {"title": "Too late", "backup_of": self.sid})
        self.assertEqual((status, data["block"]), (409, "sealed"))
        for sid, who in ((self.sid, RECORDER), (backup, BACKUP)):
            status, data = self.chunk(sid, 1, audio[1], who=who)
            self.assertEqual((status, data["block"]), (409, "finish-cutoff"))
            self.assertEqual(data["recording_finish_requested"], marker)
            status, data = self.chunk(sid, 0, audio[0], who=who)
            self.assertEqual(status, 200)
            self.assertTrue(data["dedup"])
            status, data = self.request("discard", {"session_id": sid}, who=who)
            self.assertEqual((status, data["block"]), (409, "finish-cutoff"))
            status, data = self.request("stop", {"session_id": sid, "chunk_total": 1}, who=who)
            self.assertEqual((status, data["block"]), (409, "finish-cutoff"))
        cutoff = datetime.datetime.fromisoformat(marker["at"])
        proof = (cutoff - datetime.timedelta(seconds=1)).isoformat()
        post_cutoff = (cutoff + datetime.timedelta(seconds=1)).isoformat()
        status, data = self.chunk(self.sid, 1, audio[1], recording_finish_at=marker["at"], captured_before=post_cutoff)
        self.assertEqual((status, data["block"]), (409, "finish-cutoff"))
        status, data = self.chunk(self.sid, 1, audio[1], who=VIEWER,
                                  recording_finish_at=marker["at"], captured_before=proof)
        self.assertEqual((status, data["block"]), (409, "finish-cutoff"))
        status, data = self.chunk(self.sid, 1, audio[1], recording_finish_at=marker["at"], captured_before=proof)
        self.assertEqual(status, 200, data)
        status, data = self.request("stop", {
            "session_id": self.sid, "chunk_total": 2, "recording_finish_at": marker["at"],
        }, who=RECORDER)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["session"]["recording_upload_complete"])
        self.assertTrue(data["session"]["recording_finish_acknowledged"])
        self.assertTrue(data["session"]["recording_finish_pending"])
        status, data = self.request("delete", {
            "session_id": self.sid, "confirm_title": "Example meeting",
        })
        self.assertEqual((status, data["block"]), (409, "finish-pending"))
        status, data = self.request("transcribe", {"session_id": self.sid, "recording_finish_at": marker["at"]})
        self.assertEqual((status, data["block"]), (409, "finish-pending"))
        status, data = self.request("stop", {
            "session_id": backup, "chunk_total": 1, "recording_finish_at": marker["at"],
            "recording_finish_unverified": True,
        }, who=BACKUP)
        self.assertEqual(status, 200, data)
        _, detail = self.request("session?" + urlencode({"id": self.sid}))
        self.assertFalse(detail["session"]["recording_finish_pending"])
        self.assertTrue(detail["session"]["recording_finish_unverified"],
                        (data["session"]["recording_finish_unverified"], detail["session"]["backup_sources"]))
        self.assertFalse(detail["session"]["recording_finish_main_unverified"])
        self.assertTrue(detail["session"]["backup_sources"][0]["recording_finish_unverified"])
        self.assertTrue(detail["session"]["backup_sources"][0]["recording_finish_acknowledged"])
        self.assertTrue(detail["session"]["backup_sources"][0]["upload_complete"])
        self.assertEqual(list(self.backend.job_store.jobs_dir.glob("*.json")), [])
        self.assertEqual(self.request("transcribe", {"session_id": self.sid})[0], 409)
        main = self.backend.session_manager.get_session_for_write(self.sid)
        self.assertEqual(main.audio_path.read_bytes(), b"".join(audio[:2]))
        with mock.patch.object(self.backend, "run_minutes_job"):
            status, data = self.request("transcribe", {
                "session_id": self.sid, "recording_finish_at": marker["at"],
                "dry_run": True, "force_short": True,
            })
        self.assertEqual(status, 202, data)
        self.assertTrue(data["job_id"])

    def test_confirmation_rejects_sources_that_started_or_stopped_in_the_meantime(self):
        editor, reader = self.connect()
        self.receive(reader, "hello")
        token = self.admission(editor, reader)
        backup = self.start("Another recorder", who=BACKUP, backup_of=self.sid)
        status, payload = self.remote(token)
        self.assertEqual((status, payload["block"]), (409, "finish-sources-changed"))
        self.assertIsNone(payload["session"]["recording_finish_requested"])
        self.assertEqual(self.request("stop", {"session_id": backup}, who=BACKUP)[0], 200)
        status, payload = self.remote(token, sources=[backup, self.sid])
        self.assertEqual((status, payload["block"]), (409, "finish-sources-changed"))
        self.assertIsNone(payload["session"]["recording_finish_requested"])
        self.assertEqual(self.remote(token)[0], 200)

    def test_out_of_order_received_suffix_is_held_and_acknowledged_without_completion(self):
        audio = synthetic_webm_chunks(3)
        self.assertEqual(self.chunk(self.sid, 0, audio[0])[0], 200)
        self.assertEqual(self.chunk(self.sid, 2, audio[2])[0], 200)
        editor, reader = self.connect()
        self.receive(reader, "hello")
        token = self.admission(editor, reader)
        marker = self.remote(token)[1]["session"]["recording_finish_requested"]
        status, data = self.request("stop", {
            "session_id": self.sid, "chunk_total": 1, "recording_finish_at": marker["at"],
            "recording_finish_unverified": True,
        }, who=RECORDER)
        self.assertEqual(status, 200, data)
        current = data["session"]
        self.assertTrue(current["recording_finish_acknowledged"])
        self.assertTrue(current["recording_finish_pending"])
        self.assertFalse(current["recording_upload_complete"])
        restored = SessionManager(self.root).get_session_for_write(self.sid)
        self.assertTrue(restored.recording_finish_acknowledged)
        self.assertEqual(set(restored.chunk_index), {"0", "2"})
        self.assertEqual(restored.audio_path.read_bytes(), audio[0])
        self.assertEqual(restored._chunk_part_path(2).read_bytes(), audio[2])
        self.assertEqual(self.request("transcribe", {
            "session_id": self.sid, "recording_finish_at": marker["at"],
        })[0], 409)

    def test_recovery_advice_waits_while_capture_and_remote_finish_are_active(self):
        self.assertEqual(self.chunk(self.sid, 0, synthetic_webm_chunks(3)[0])[0], 200)
        path = "recovery/status?" + urlencode({"session_id": self.sid})
        _, payload = self.request(path)
        self.assertEqual(payload["reason_code"], "recording-open")
        editor, reader = self.connect()
        self.receive(reader, "hello")
        token = self.admission(editor, reader)
        self.assertEqual(self.remote(token)[0], 200)
        _, payload = self.request(path)
        self.assertEqual(payload["reason_code"], "finish-pending")
        self.assertEqual(payload["action"], "wait")

    def test_failed_marker_save_preserves_capture_and_can_be_retried(self):
        editor, reader = self.connect()
        self.receive(reader, "hello")
        token = self.admission(editor, reader)
        session = self.backend.session_manager.get_session_for_write(self.sid)
        with mock.patch.object(session, "_save_metadata", side_effect=OSError("example write failure")):
            self.assertEqual(self.remote(token)[0], 500)
        self.assertFalse(session.recording_finish_requested)
        self.assertEqual(self.chunk(self.sid, 0, synthetic_webm_chunks(3)[0])[0], 200)
        self.assertEqual(self.remote(token)[0], 200)

    def test_marker_wins_against_legacy_stop_already_waiting_to_commit(self):
        self.assertEqual(self.chunk(self.sid, 0, synthetic_webm_chunks(3)[0])[0], 200)
        editor, reader = self.connect()
        self.receive(reader, "hello")
        token = self.admission(editor, reader)
        session = self.backend.session_manager.get_session_for_write(self.sid)
        actual_stop = session.stop
        reached, release = threading.Event(), threading.Event()

        def blocked_stop(*args, **kwargs):
            reached.set()
            if not release.wait(5):
                raise AssertionError("stop did not reach release")
            return actual_stop(*args, **kwargs)

        results = []
        old_tab = threading.Thread(target=lambda: results.append(
            self.request("stop", {"session_id": self.sid, "chunk_total": 1}, who=RECORDER)))
        with mock.patch.object(session, "stop", side_effect=blocked_stop):
            old_tab.start()
            try:
                self.assertTrue(reached.wait(5))
                self.assertEqual(self.remote(token)[0], 200)
            finally:
                release.set()
                old_tab.join(5)
        status, data = results[0]
        self.assertEqual((status, data["block"]), (409, "finish-cutoff"))
        self.assertEqual(session.status, "recording")
        self.assertFalse(session.client_finalized)

    def test_explicit_prefix_can_replace_a_refused_pre_cutoff_count(self):
        self.assertEqual(self.chunk(self.sid, 0, synthetic_webm_chunks(3)[0])[0], 200)
        self.assertEqual(self.request(
            "stop", {"session_id": self.sid, "chunk_total": 2}, who=RECORDER)[0], 409)
        editor, reader = self.connect()
        self.receive(reader, "hello")
        token = self.admission(editor, reader)
        marker = self.remote(token)[1]["session"]["recording_finish_requested"]
        status, data = self.request("stop", {
            "session_id": self.sid, "chunk_total": 1, "recording_finish_at": marker["at"],
            "recording_finish_unverified": True,
        }, who=RECORDER)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["session"]["recording_upload_complete"])
        self.assertTrue(data["session"]["recording_finish_main_unverified"])
        self.assertEqual(data["session"]["expected_chunks"], 1)

    def test_empty_verified_prefix_does_not_claim_saved_audio(self):
        editor, reader = self.connect()
        self.receive(reader, "hello")
        token = self.admission(editor, reader)
        marker = self.remote(token)[1]["session"]["recording_finish_requested"]
        status, data = self.request("stop", {
            "session_id": self.sid, "chunk_total": 0, "recording_finish_at": marker["at"],
            "recording_finish_unverified": True,
        }, who=RECORDER)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["session"]["recording_finish_pending"])
        self.assertFalse(data["session"]["recording_upload_complete"])
        self.assertTrue(data["session"]["recording_finish_acknowledged"])
        self.assertEqual(self.request("transcribe", {
            "session_id": self.sid, "recording_finish_at": marker["at"],
        })[0], 409)
