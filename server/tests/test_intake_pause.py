"""Cloud recordings: the device's pause mark on the Worker reaches the server through the puller."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from realminute.intake import Puller

from test_intake import INTAKE, FakeIntake, _Server


class RelayPauseTest(_Server):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = FakeIntake()
        self.puller = Puller(INTAKE, "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None, owner_header="X-Meetings-User")
        self.start = {"title": "Pause demo", "speech_language": "ko", "mime_type": "audio/webm"}

    def tearDown(self):
        self.state.cleanup()

    def session(self, sid):
        return self.backend.session_manager.get_session(sid)

    def age(self, item_id, seconds):
        path = Path(self.state.name) / f"{item_id}.json"
        state = json.loads(path.read_text())
        state["last_new_at"] -= seconds
        path.write_text(json.dumps(state))

    def reports(self):
        sent = [json.loads(body) for url, body in self.fake.backend_sent if url.endswith("/api/meetings/relay-seen")]
        return [body for body in sent if not body.get("cloud_erase")]

    def test_paused_cloud_recording_is_not_judged_stalled_and_resume_restarts_the_clock(self):
        self.fake.record("rec-1001", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-1001"]["session"]
        self.fake.piece("rec-1001", 0, b"RIFF" + b"\x00" * 20)
        self.puller.pull_once()
        # The device paused: it left the mark on the Worker and sent nothing for ten minutes.
        self.fake.items["rec-1001"]["paused"] = True
        self.age("rec-1001", 600)
        self.puller.pull_once()
        self.assertTrue(self.reports()[-1]["paused"])
        session = self.session(sid)
        self.assertTrue(session.paused_now())
        self.assertFalse(session.recording_stalled())
        # Resumed: the cloud's newest part is still ten minutes old, yet it is not stalled.
        self.fake.items["rec-1001"]["paused"] = False
        self.puller.pull_once()
        self.assertFalse(self.reports()[-1]["paused"])
        self.assertFalse(session.paused_now())
        self.assertFalse(session.recording_stalled())
        # The device died right after resuming: once two minutes pass from the resume it is stalled.
        self.age("rec-1001", 600)
        import datetime
        session.pause_ended_at = (datetime.datetime.now() - datetime.timedelta(minutes=3)).isoformat()
        self.puller.pull_once()
        self.assertTrue(session.recording_stalled())

    def test_puller_forwards_only_the_resume_id_from_the_current_listing(self):
        item_id = "rec-1003"
        self.fake.record(item_id, self.start)
        item = self.fake.items[item_id]
        item.update(paused=False, relay_resume_id="c" * 32)
        self.puller.pull_once()
        self.assertEqual(self.reports()[-1]["relay_resume_id"], "c" * 32)
        item["paused"] = True
        self.puller.pull_once()
        self.assertTrue(self.reports()[-1]["paused"])
        self.assertNotIn("relay_resume_id", self.reports()[-1])
        item.pop("relay_resume_id")
        item["paused"] = False
        self.puller.pull_once()
        self.assertFalse(self.reports()[-1]["paused"])
        self.assertNotIn("relay_resume_id", self.reports()[-1])

    def test_old_worker_without_the_field_sends_no_paused_flag(self):
        self.fake.record("rec-1002", self.start)
        self.puller.pull_once()
        self.fake.piece("rec-1002", 0, b"RIFF" + b"\x00" * 20)
        self.puller.pull_once()
        self.assertTrue(self.reports())
        self.assertTrue(all("paused" not in r for r in self.reports()))
