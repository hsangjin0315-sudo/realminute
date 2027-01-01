"""#552 follow-up: no new host route; cloud reports via Worker/puller; stop is atomic.

The review sent back a host-only `/api/meetings/mic-events` route: it left cloud
recordings unwatched, needed a gateway allow-list change nobody can verify here,
and let a concurrent stop overwrite a longer periodic report. So direct
recordings reuse the pause path (mic_events without paused touches nothing
else), cloud recordings go device -> Worker pause mark -> puller -> relay-seen,
and the stop side compares, replaces and saves under the session lock.
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from realminute import web
from test_intake import INTAKE, FakeIntake, _Server

_HDR = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
OWNER = {"id": "owner@example.com", "name": "Owner"}
OTHER = {"id": "other@example.com", "name": "Other"}


class _MicFake(FakeIntake):
    """An intake Worker that already stores the device's periodic mic events."""

    def __call__(self, method, url, body=None, headers=None):
        status, raw = super().__call__(method, url, body, headers)
        if method == "GET" and url.startswith(INTAKE) and "/parts?" in url:
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                return status, raw
            item_id = url[len(INTAKE):].split("/")[4]
            mic = self.items.get(item_id, {}).get("mic_events")
            if isinstance(mic, list):
                data["mic_events"] = mic
                return status, json.dumps(data).encode("utf-8")
        return status, raw


class MicEventsFollowupTest(_Server):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        from realminute.intake import Puller
        self.fake = _MicFake()
        self.puller = Puller(INTAKE, "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None,
                             owner_header="X-Meetings-User")
        self.start = {"title": "Relay demo", "speech_language": "ko", "mime_type": "audio/webm",
                      "owner": "someone-else", "extra_paths": ["/etc"]}

    def tearDown(self):
        self.state.cleanup()

    def _post(self, path, payload, headers=_HDR, who=None):
        body = json.dumps(payload).encode()
        with mock.patch.object(web, "_IDENTITY", (lambda h: who) if who else None):
            return self.request("POST", path, body, headers)

    def _session(self, title, **kw):
        return self.backend.session_manager.create_session(title=title, **kw)

    # -- direct: the pause path carries the reports, touching nothing else --

    def test_mic_only_pause_report_leaves_pause_state_alone(self):
        sess = self._session("mic-only", recording_source="portal_recording")
        events = [{"sec": 12.0, "kind": "suspended", "gap_sec": 6.0}]
        status, raw = self._post("/api/meetings/pause",
                                 {"session_id": sess.session_id, "mic_events": events})
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertEqual((payload["mic_kept"], payload["mic_count"]), (True, 1))
        self.assertFalse(payload["paused"])
        self.assertIsNone(sess.paused_since)
        self.assertEqual(sess.mic_events, events)
        # An already paused session stays paused.
        sess.set_paused(True)
        status, raw = self._post("/api/meetings/pause",
                                 {"session_id": sess.session_id, "mic_events": events})
        payload = json.loads(raw)
        self.assertEqual(status, 200, raw)
        self.assertTrue(payload["paused"])
        self.assertIsNotNone(sess.paused_since)

    def test_pause_and_mic_events_apply_together(self):
        sess = self._session("both", recording_source="portal_recording")
        events = [{"sec": 5.0, "kind": "restarted"}]
        status, raw = self._post("/api/meetings/pause",
                                 {"session_id": sess.session_id, "paused": True,
                                  "mic_events": events})
        payload = json.loads(raw)
        self.assertEqual((status, payload["paused"]), (200, True))
        self.assertEqual(sess.mic_events, events)

    def test_pause_path_keeps_its_old_refusals(self):
        sess = self._session("refusals", recording_source="portal_recording",
                             owner=OWNER["id"])
        events = [{"sec": 1.0, "kind": "restarted"}]
        # Someone else's recording is still refused, without storing anything.
        status, raw = self._post("/api/meetings/pause",
                                 {"session_id": sess.session_id, "mic_events": events},
                                 who=OTHER)
        self.assertEqual(status, 403, raw)
        self.assertEqual(sess.mic_events, [])
        # A cloud session still goes through the Worker, even for mic-only reports.
        sess.recording_relay = "cloud"
        status, raw = self._post("/api/meetings/pause",
                                 {"session_id": sess.session_id, "mic_events": events})
        self.assertEqual(status, 409, raw)
        self.assertEqual(sess.mic_events, [])
        # Neither paused nor mic_events is still a bad request.
        sess.recording_relay = ""
        status, _ = self._post("/api/meetings/pause", {"session_id": sess.session_id})
        self.assertEqual(status, 400)
        status, _ = self._post("/api/meetings/pause",
                               {"session_id": sess.session_id, "paused": "yes",
                                "mic_events": events})
        self.assertEqual(status, 400)

    # -- cloud: Worker pause mark -> puller -> relay-seen, seal never needed --

    def _cloud_session(self, item_id):
        self.fake.record(item_id, self.start)
        self.fake.piece(item_id, 0, b"RIFF" + b"\x00" * 20)
        self.puller.pull_once()
        return self.fake.items[item_id]["session"]

    def test_cloud_periodic_report_survives_a_missing_seal(self):
        sid = self._cloud_session("rec-mic-1")
        sess = self.backend.session_manager.get_session(sid)
        self.assertEqual(sess.mic_events, [])  # an old Worker sends no field: nothing breaks
        events = [{"sec": 12.0, "kind": "suspended", "gap_sec": 6.0},
                  {"sec": 40.0, "kind": "restarted"}]
        self.fake.items["rec-mic-1"]["mic_events"] = events
        self.puller.pull_once()
        self.assertEqual(sess.mic_events, events)
        # The seal never arrives (the recorder page died after stop):
        # the gap records are still on the server, on disk too.
        loaded = self.backend.session_manager._load_session_dir(sess.session_dir)
        self.assertEqual(loaded.mic_events, events)
        # A shorter retry must not erase them; a longer one replaces them.
        self.fake.items["rec-mic-1"]["mic_events"] = [{"sec": 99.0, "kind": "restarted"}]
        self.puller.pull_once()
        self.assertEqual(sess.mic_events, events)
        longer = events + [{"sec": 50.0, "kind": "ended"}]
        self.fake.items["rec-mic-1"]["mic_events"] = longer
        self.puller.pull_once()
        self.assertEqual(sess.mic_events, longer)

    def test_relay_seen_ignores_garbage_mic_events(self):
        sid = self._cloud_session("rec-mic-2")
        sess = self.backend.session_manager.get_session(sid)
        status, raw = self._post("/api/meetings/relay-seen",
                                 {"session_id": sid, "quiet_sec": 5, "mic_events": "nope"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(sess.mic_events, [])

    # -- stop vs periodic report: one lock, no lost longer list --

    def test_concurrent_stop_and_periodic_keep_the_longest(self):
        for _ in range(30):
            sess = self._session("race", recording_source="portal_recording")
            sess.note_mic_events([{"sec": 1.0, "kind": "restarted"}])
            two = [{"sec": 5.0, "kind": "suspended", "gap_sec": 6.0},
                   {"sec": 25.0, "kind": "end"}]
            three = [{"sec": 5.0, "kind": "suspended", "gap_sec": 6.0},
                     {"sec": 9.0, "kind": "suspended", "gap_sec": 7.0},
                     {"sec": 20.0, "kind": "restarted"}]
            barrier = threading.Barrier(2)

            def stop_side():
                barrier.wait(10)
                sess.keep_longer_mic_events(two)

            def periodic():
                barrier.wait(10)
                sess.note_mic_events(three)

            threads = [threading.Thread(target=stop_side), threading.Thread(target=periodic)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            # Whichever ran first, the longer report wins in both orders.
            self.assertEqual(sess.mic_events, three)

    def test_stop_save_holds_the_session_lock(self):
        sess = self._session("locked", recording_source="portal_recording")
        sess.note_mic_events([{"sec": 1.0, "kind": "restarted"}])
        two = [{"sec": 5.0, "kind": "suspended", "gap_sec": 6.0},
               {"sec": 25.0, "kind": "end"}]
        three = [{"sec": 5.0, "kind": "suspended", "gap_sec": 6.0},
                 {"sec": 9.0, "kind": "suspended", "gap_sec": 7.0},
                 {"sec": 20.0, "kind": "restarted"}]
        entered = threading.Event()
        proceed = threading.Event()
        orig_save = sess._save_metadata

        def hooked_save():
            entered.set()
            self.assertTrue(proceed.wait(10))
            return orig_save()

        sess._save_metadata = hooked_save
        try:
            stopper = threading.Thread(target=sess.keep_longer_mic_events, args=(two,))
            stopper.start()
            self.assertTrue(entered.wait(10))
            # The stop-side op still holds the session lock while saving, so a
            # concurrent periodic report cannot slip its compare/assign in between.
            self.assertTrue(sess._lock.locked())
            late: list = []
            reporter = threading.Thread(
                target=lambda: late.append(sess.note_mic_events(three)))
            reporter.start()
            reporter.join(2)
            self.assertTrue(reporter.is_alive())  # blocked on the session lock
            proceed.set()
            stopper.join(10)
            reporter.join(10)
        finally:
            sess._save_metadata = orig_save
        self.assertFalse(stopper.is_alive())
        self.assertFalse(reporter.is_alive())
        self.assertEqual(late, [{"ok": True, "kept": True, "count": 3}])
        self.assertEqual(sess.mic_events, three)


if __name__ == "__main__":
    unittest.main()
