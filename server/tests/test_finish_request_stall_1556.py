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
from synthetic_gap_audio import synthetic_webm_chunks
from test_live import client_frame, read_server_frame
from test_web import _Host


RECORDER = "recorder@example.com"
BACKUP = "backup@example.com"
EDITOR = "editor@example.com"


def _hours_ago(hours: float) -> str:
    return (datetime.datetime.now() - datetime.timedelta(hours=hours)).isoformat()


class FinishRequestStallTest(unittest.TestCase):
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

    def remote_finish_all(self, admission, *, sid=None, who=RECORDER, sources=None):
        return self.request("stop-stalled", {
            "session_id": sid or self.sid, "intent": "finish_all", "admission": admission,
            "expected_sources": [sid or self.sid] if sources is None else sources,
        }, who=who)

    def chunk(self, sid, seq, data, *, who=RECORDER, **kwargs):
        return self.request("chunk?" + urlencode({"session_id": sid, "seq": seq, **kwargs}), data, who=who)

    def _session(self, sid=None):
        return self.backend.session_manager.get_session_for_write(sid or self.sid)

    def _silence_device_for(self, sid, hours):
        session = self._session(sid)
        old = _hours_ago(hours)
        session.recording_finish_requested = {
            "at": old, "by": session.recording_finish_requested.get("by", ""),
        }
        session.last_audio_at = old
        session.last_chunk_at = old
        session._save_metadata()

    def _backup_last_heard(self, sid, at):
        backup = self.backend.backup_manager.get_session_for_write(sid)
        backup.last_audio_at = at
        backup.last_chunk_at = at
        backup._save_metadata()
        return backup

    def _finish_all_with_backup(self):
        backup = self.start("Ignored title", who=BACKUP, backup_of=self.sid)
        audio = synthetic_webm_chunks(2)
        self.assertEqual(self.chunk(self.sid, 0, audio[0])[0], 200)
        self.assertEqual(self.chunk(self.sid, 1, audio[1])[0], 200)
        self.assertEqual(self.chunk(backup, 0, audio[0], who=BACKUP)[0], 200)
        editor, editor_read = self.connect()
        self.receive(editor_read, "hello")
        token = self.admission(editor, editor_read)
        status, data = self.remote_finish_all(token, sources=[backup, self.sid])
        self.assertEqual(status, 200, data)
        marker = data["session"]["recording_finish_requested"]
        status, data = self.request("stop", {
            "session_id": self.sid, "chunk_total": 2, "recording_finish_at": marker["at"],
        }, who=RECORDER)
        self.assertEqual(status, 200, data)
        return backup

    def _transcribe(self):
        with mock.patch.object(self.backend, "run_minutes_job"):
            return self.request("transcribe", {
                "session_id": self.sid, "dry_run": True, "force_short": True})

    def test_silent_device_unblocks_an_exit_after_stall(self):
        audio = synthetic_webm_chunks(3)
        self.assertEqual(self.chunk(self.sid, 0, audio[0])[0], 200)
        self.assertEqual(self.chunk(self.sid, 1, audio[1])[0], 200)
        editor, editor_read = self.connect()
        self.receive(editor_read, "hello")
        token = self.admission(editor, editor_read)
        status, data = self.remote_finish_all(token)
        self.assertEqual(status, 200, data)
        self.assertIn("recording_finish_requested", data["session"])
        session = self._session()
        self.assertTrue(session.recording_finish_request_active())
        self.assertTrue(session.recording_finish_pending())
        self.assertEqual(self.request("stop-stalled", {"session_id": self.sid})[1]["block"], "finish-cutoff")
        self.assertFalse(session.recording_stalled())
        self.assertEqual(self.backend.sweep_stalled(), [])

        self._silence_device_for(self.sid, 3)
        session = self._session()
        self.assertFalse(session.recording_finish_request_active())
        self.assertFalse(session.recording_finish_pending())
        self.assertTrue(session.recording_stalled())
        self.assertIn(self.sid, self.backend.sweep_stalled())

        restored = SessionManager(self.root).get_session_for_write(self.sid)
        self.assertFalse(restored.recording_finish_request_active())
        self.assertFalse(restored.recording_finish_pending())
        self.assertTrue(restored.recording_stalled())

        status, data = self.request("stop-stalled", {"session_id": self.sid})
        self.assertEqual(status, 200, data)

        status, data = self.request("transcribe", {"session_id": self.sid})
        self.assertEqual((status, data["block"]), (409, "auto-stop-unconfirmed"))

        status, data = self.request("finalize-received", {"session_id": self.sid})
        self.assertEqual(status, 200, data)
        with mock.patch.object(self.backend, "run_minutes_job"):
            status, data = self.request("transcribe", {
                "session_id": self.sid, "dry_run": True, "force_short": True})
        self.assertEqual(status, 202, data)

    def test_completed_meeting_with_stale_marker_clears_pending(self):
        backup = self._finish_all_with_backup()
        session = self._session()
        self.assertTrue(session.recording_upload_complete())
        self.assertTrue(session.recording_finish_pending())

        self._silence_device_for(self.sid, 48)
        self._backup_last_heard(backup, _hours_ago(48))
        session = self._session()
        self.assertTrue(session.recording_upload_complete())
        self.assertFalse(session.recording_finish_request_active())
        self.assertFalse(session.recording_finish_pending())
        restored = SessionManager(self.root).get_session_for_write(self.sid)
        self.assertFalse(restored.recording_finish_pending())

        _, payload = self.request(
            "recovery/status?" + urlencode({"session_id": self.sid}))
        self.assertNotEqual(payload.get("reason_code"), "finish-pending")
        status, data = self._transcribe()
        self.assertEqual(status, 202, data)

    def test_backup_still_sending_keeps_stale_marker_pending(self):
        backup = self._finish_all_with_backup()
        self._silence_device_for(self.sid, 2)
        self._backup_last_heard(backup, datetime.datetime.now().isoformat())

        session = self._session()
        self.assertTrue(session.recording_finish_pending())
        status, data = self.request("session?" + urlencode({"id": self.sid}))
        self.assertEqual(status, 200, data)
        self.assertTrue(data["session"]["recording_finish_pending"])
        status, data = self._transcribe()
        self.assertEqual((status, data.get("block")), (409, "finish-pending"))


if __name__ == "__main__":
    unittest.main()
