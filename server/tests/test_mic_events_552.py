"""#552: the recorder reports device mic events while recording, not only at stop.

Device-side gap records (`mic_events`: suspended / restarted / ended, with
`gap_sec`) used to reach the server only in the stop body or the cloud seal.
When the seal never arrives (the recorder page dies after stop), every
device-side gap record is lost. The recorder now posts the full list while
recording (best effort) on the pause path — no new host route, so no gateway
allow-list change is needed — and the server keeps the longest valid list.
Cloud recordings go through the Worker pause mark and relay-seen instead.
"""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

from realminute import web
from realminute.recording import RecordingServer

_HDR = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
OWNER = {"id": "owner@example.com", "name": "Owner"}
OTHER = {"id": "other@example.com", "name": "Other"}


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write_json(self, status, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        if not self._route_meetings_post(urlparse(self.path)):
            self._write_json(404, {"ok": False})


class MicEventsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "rec", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def _post(self, path, payload, headers=_HDR, who=OWNER):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        with mock.patch.object(web, "_IDENTITY", (lambda h: who) if who else None):
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def _events(self, sess, events, **kw):
        return self._post("/api/meetings/pause",
                          {"session_id": sess.session_id, "mic_events": events}, **kw)

    def _mic(self, payload):
        return payload.get("mic_kept"), payload.get("mic_count")

    def _session(self, title, **kw):
        return self.backend.session_manager.create_session(
            title=title, owner=OWNER["id"], recording_source="portal_recording", **kw)

    def _stored(self, sess):
        return self.backend.session_manager.get_session(sess.session_id).mic_events

    # -- periodic reporting ---------------------------------------------

    def test_periodic_report_survives_a_missing_stop_body(self):
        sess = self._session("direct")
        events = [{"sec": 12.0, "kind": "suspended", "gap_sec": 6.0},
                  {"sec": 40.0, "kind": "restarted"}]
        status, payload = self._events(sess, events)
        self.assertEqual(status, 200, payload)
        self.assertEqual(self._mic(payload), (True, 2))
        self.assertFalse(payload["paused"])
        # The stop/seal never carries mic_events (page died after stop):
        # the gap records are still on the server.
        loaded = self.backend.session_manager._load_session_dir(sess.session_dir)
        self.assertEqual(loaded.mic_events, events)

    def test_server_keeps_the_longest_valid_list(self):
        sess = self._session("longest")
        long = [{"sec": float(i), "kind": "suspended", "gap_sec": 6.0} for i in range(3)]
        status, payload = self._events(sess, long)
        self.assertEqual((status, self._mic(payload)), (200, (True, 3)))
        # A shorter retry (e.g. a reloaded tab with a reset list) must not erase it.
        status, payload = self._events(sess, [{"sec": 99.0, "kind": "restarted"}])
        self.assertEqual((status, self._mic(payload)), (200, (False, 3)))
        self.assertEqual(self._stored(sess), long)
        # A longer list replaces it.
        longer = long + [{"sec": 50.0, "kind": "ended"}]
        status, payload = self._events(sess, longer)
        self.assertEqual((status, payload["mic_kept"]), (200, True))
        self.assertEqual(self._stored(sess), longer)

    def test_malformed_items_are_dropped_and_empty_keeps_nothing(self):
        sess = self._session("clean")
        status, payload = self._events(sess, [{"sec": 1.0, "kind": "suspended", "gap_sec": 6.0},
                                              {"sec": 2.0, "kind": "bogus"},
                                              {"sec": -1, "kind": "restarted"},
                                              "nope"])
        self.assertEqual(status, 200, payload)
        self.assertEqual(self._stored(sess),
                         [{"sec": 1.0, "kind": "suspended", "gap_sec": 6.0}])
        # An empty report is a harmless no-op, not an eraser (best effort).
        status, payload = self._events(sess, [])
        self.assertEqual((status, self._mic(payload)), (200, (False, 1)))
        self.assertEqual(len(self._stored(sess)), 1)

    # -- stop keeps the longer periodic list -----------------------------

    def test_stop_with_a_shorter_list_keeps_the_periodic_records(self):
        sess = self._session("stop-short")
        long = [{"sec": 5.0, "kind": "suspended", "gap_sec": 6.0},
                {"sec": 9.0, "kind": "suspended", "gap_sec": 7.0},
                {"sec": 20.0, "kind": "restarted"}]
        status, _ = self._events(sess, long)
        self.assertEqual(status, 200)
        status, _ = self._post(
            f"/api/meetings/chunk?session_id={sess.session_id}&seq=0",
            b"RIFF" + b"\x00" * 20,
            headers={"X-Requested-With": "XMLHttpRequest",
                     "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200)
        status, payload = self._post("/api/meetings/stop", {
            "session_id": sess.session_id, "chunk_total": 1, "chunk_produced": 1,
            "duration_seconds": 25.0, "mic_events": [{"sec": 25.0, "kind": "end"}]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(self._stored(sess), long)

    def test_stop_with_a_longer_list_replaces(self):
        sess = self._session("stop-long")
        status, _ = self._events(sess, [{"sec": 5.0, "kind": "suspended", "gap_sec": 6.0}])
        self.assertEqual(status, 200)
        status, _ = self._post(
            f"/api/meetings/chunk?session_id={sess.session_id}&seq=0",
            b"RIFF" + b"\x00" * 20,
            headers={"X-Requested-With": "XMLHttpRequest",
                     "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200)
        full = [{"sec": 5.0, "kind": "suspended", "gap_sec": 6.0},
                {"sec": 25.0, "kind": "end"}]
        status, payload = self._post("/api/meetings/stop", {
            "session_id": sess.session_id, "chunk_total": 1, "chunk_produced": 1,
            "duration_seconds": 25.0, "mic_events": full})
        self.assertEqual(status, 200, payload)
        self.assertEqual(self._stored(sess), full)

    # -- access and state -------------------------------------------------

    def test_endpoint_refuses_other_people_missing_csrf_and_bad_input(self):
        sess = self._session("auth")
        status, payload = self._events(sess, [{"sec": 1.0, "kind": "restarted"}], who=OTHER)
        self.assertEqual((status, payload.get("block")), (403, "not-recorder"))
        self.assertEqual(self._stored(sess), [])
        status, _ = self._events(sess, [{"sec": 1.0, "kind": "restarted"}],
                                 headers={"Content-Type": "application/json"})
        self.assertIn(status, (400, 403))
        self.assertEqual(self._stored(sess), [])
        status, _ = self._events(sess, "not a list")
        self.assertEqual(status, 200)  # cleaned to nothing; best effort, no retry storm
        self.assertEqual(self._stored(sess), [])
        status, _ = self._post("/api/meetings/pause", ["not", "a", "dict"])
        self.assertEqual(status, 400)
        status, _ = self._post("/api/meetings/pause",
                               {"session_id": "../x", "mic_events": []})
        self.assertEqual(status, 400)
        status, _ = self._post("/api/meetings/pause",
                               {"session_id": "nope-nope", "mic_events": []})
        self.assertEqual(status, 404)

    def test_endpoint_refuses_finished_cloud_and_upload_sessions(self):
        done = self._session("done")
        done.stop()
        status, payload = self._events(done, [{"sec": 1.0, "kind": "restarted"}])
        self.assertEqual((status, payload.get("block")), (409, "not-recording"))
        cloud = self._session("cloud")
        cloud.recording_relay = "cloud"
        status, payload = self._events(cloud, [{"sec": 1.0, "kind": "restarted"}])
        self.assertEqual((status, payload.get("block")), (409, "relayed"))
        upload = self.backend.session_manager.create_session(title="up", recording_source="upload")
        status, payload = self._events(upload, [{"sec": 1.0, "kind": "restarted"}], who=None)
        self.assertEqual((status, payload.get("block")), (409, "not-recording"))


if __name__ == "__main__":
    unittest.main()
