from __future__ import annotations

import itertools
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from test_authoring_choices import settings
import test_access
import test_teamserver_local
from test_live import read_server_frame
from realminute import access, info_cas, live, teamserver, web
from realminute.accounts import AccountError, AccountStore
from reference_consent_fixture import reference_consent_given

GUEST = {"id": "guest@example.com", "name": "Guest", "groups": ["guest"]}
TITLE = "Synthetic guest call"
MEMO = "Synthetic guest memo"
AUDIO = b"synthetic audio " * 64
NO_SHORT_FLOOR = 0


class GuestRecordingTest(unittest.TestCase):
    request = test_access.AccessTest.request
    upload_bytes = test_access.AccessTest.upload_bytes
    record = test_access.AccessTest.record
    prepare = test_access.AccessTest.prepare
    root = test_access.AccessTest.root
    listed = test_access.AccessTest.listed
    join = test_access.AccessTest.join
    leave = test_access.AccessTest.leave

    def setUp(self):
        test_access.AccessTest.setUp(self)
        patch = mock.patch.dict(test_access.ACCOUNTS, {"guest": GUEST})
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(web, "MIN_AUDIO_SEC", NO_SHORT_FLOOR)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(self.backend, "run_minutes_job")
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.finish_background_writes)

    def finish_background_writes(self):
        self.backend.shutdown()
        for thread in threading.enumerate():
            if thread.name.startswith("playback-"):
                thread.join(timeout=10)

    def post(self, user, route, body, status=200):
        got, raw = self.request(user, "POST", "/api/meetings/" + route, body)
        self.assertEqual(got, status, (route, raw))
        self.assertNotIn(TITLE, raw, route)
        self.assertNotIn(MEMO, raw, route)
        return json.loads(raw)

    def chunk(self, user, sid, seq, status=200, data=AUDIO):
        got, raw = self.upload_bytes(user, f"/api/meetings/chunk?session_id={sid}&seq={seq}", data)
        self.assertEqual(got, status, raw)
        self.assertNotIn(TITLE, raw)
        return json.loads(raw)

    def session(self, sid):
        return self.backend.session_manager.get_session(sid)

    def start(self, **extra):
        return self.post("guest", "start", {"title": TITLE, "time_zone": "Asia/Seoul", **extra})["session_id"]

    def stop(self, sid, **extra):
        return self.post("guest", "stop", {"session_id": sid, "duration_seconds": 60, "chunk_total": 2,
                                           "chunk_produced": 2, **extra})

    def finished(self, **extra):
        sid = self.start(**extra)
        self.chunk("guest", sid, 0)
        self.chunk("guest", sid, 1)
        return sid, self.stop(sid)

    def jobs(self, sid):
        return self.backend.job_store.latest(sid, "minutes")

    def test_a_guest_cancels_its_own_recording_and_may_ask_twice(self):
        sid = self.start()
        self.chunk("guest", sid, 0)
        self.post("minho", "discard", {"session_id": sid}, status=404)
        self.assertTrue(self.post("guest", "discard", {"session_id": sid})["ok"])
        self.assertIsNone(self.session(sid))
        self.assertTrue(self.post("guest", "discard", {"session_id": sid})["already"])
        self.post("guest", "discard", {"session_id": self.sid}, status=404)

    def test_a_guest_cannot_cancel_a_finished_recording(self):
        sid, _ = self.finished()
        self.post("guest", "discard", {"session_id": sid}, status=409)
        self.assertEqual(self.session(sid).status, "completed")

    def test_a_guest_takes_over_the_meeting_it_prepared_and_no_other(self):
        sid = self.start(prepare=True)
        self.assertEqual(self.start(prepared_session_id=sid), sid)
        self.assertEqual(self.session(sid).status, "recording")
        self.assertNotEqual(self.start(prepared_session_id=self.sid), self.sid)
        native = self.start(prepare=True)
        self.assertEqual(self.start(prepared_session_id=native, adopt_only=True), native)

    def test_a_guest_is_not_told_the_stored_value_that_beat_its_write(self):
        sid = self.start()
        self.join("minho", sid=sid)
        line = {"op": "put", "id": "L1", "base": None, "write": "e1",
                "value": {"text": "Stored by editor", "clock_ts": None, "audio_sec": None, "source": "none"}}
        info = {"venue": {"value": "Stored room", "base": info_cas.token(""), "write": "e2"}}
        for body in ({"memo_lines": [line]}, {"info_cas": info}):
            got, raw = self.request("minho", "POST", "/api/meetings/memo", {"session_id": sid, **body})
            self.assertEqual(got, 200, raw)
        self.leave(sid)
        line = {**line, "write": "g1", "value": {**line["value"], "text": "Guest line"}}
        info = {"venue": {"value": "Guest room", "base": info_cas.token(""), "write": "g2"}}
        for body in ({"memo_lines": [line]}, {"info_cas": info}):
            got, raw = self.request("guest", "POST", "/api/meetings/memo", {"session_id": sid, **body})
            self.assertEqual(got, 200, raw)
            self.assertIn("conflict", raw)
            self.assertNotIn("Stored", raw)

    def become_guest(self, user):
        patch = mock.patch.dict(test_access.ACCOUNTS, {user: {**test_access.ACCOUNTS[user], "groups": ["guest"]}})
        patch.start()
        self.addCleanup(patch.stop)

    def recording_of_seojins_meeting(self, chunks):
        sid = self.prepare("seojin")
        self.join("minho", sid=sid)
        got, raw = self.request("minho", "POST", "/api/meetings/start",
                                {"prepared_session_id": sid, "time_zone": "Asia/Seoul"})
        self.assertEqual((got, json.loads(raw)["session_id"]), (200, sid), raw)
        self.leave(sid)
        for seq in range(chunks):
            self.assertEqual(self.upload_bytes(
                "minho", f"/api/meetings/chunk?session_id={sid}&seq={seq}", AUDIO)[0], 200)
        return sid

    def memo(self, sid):
        return [block["text"] for block in web.memo_lines.read_blocks(self.session(sid))]

    def test_a_recorder_who_became_a_guest_cannot_cancel_a_meeting_someone_else_prepared(self):
        sid = self.recording_of_seojins_meeting(chunks=1)
        self.become_guest("minho")
        refused = self.post("minho", "discard", {"session_id": sid}, status=404)
        self.assertEqual(refused["block"], "discard-forbidden")
        self.assertEqual(self.session(sid).status, "recording")
        self.chunk("minho", sid, 1)
        stopped = self.post("minho", "stop", {"session_id": sid, "duration_seconds": 60, "chunk_total": 2,
                                              "chunk_produced": 2})
        self.assertEqual(stopped["minutes"], "requested")

    def test_a_guest_cancels_the_meeting_it_prepared_and_recorded(self):
        sid = self.start(prepare=True)
        self.start(prepared_session_id=sid)
        self.chunk("guest", sid, 0)
        self.assertTrue(self.post("guest", "discard", {"session_id": sid})["ok"])
        self.assertIsNone(self.session(sid))

    def test_a_stop_puts_a_corrected_line_in_the_place_of_the_one_it_replaces(self):
        blocks = [{"id": "a1", "text": "before"}, {"id": "a2", "text": "second"}]
        fixed = [{"id": "a1-e", "text": "corrected", "replaces": {"id": "a1", "was": ["before"]}}, blocks[1]]
        for user in ("guest", "seojin"):
            for changed, expected in ((None, ["corrected", "second"]),
                                      ("by an editor", ["by an editor", "corrected", "second"])):
                with self.subTest(user=user, changed=changed):
                    got, raw = self.request(user, "POST", "/api/meetings/start",
                                            {"title": TITLE, "time_zone": "Asia/Seoul", "memo_blocks": blocks})
                    self.assertEqual(got, 200, raw)
                    sid = json.loads(raw)["session_id"]
                    self.upload_bytes(user, f"/api/meetings/chunk?session_id={sid}&seq=0", AUDIO)
                    if changed:
                        self.join("minho", sid=sid)
                        line = web.memo_lines.read_lines(self.session(sid))["memo_lines"][0]
                        got, raw = self.request("minho", "POST", "/api/meetings/memo", {
                            "session_id": sid, "memo_lines": [{"op": "put", "id": "a1", "base": line["token"],
                                                               "write": "e1", "value": {**line["value"], "text": changed}}]})
                        self.assertEqual(json.loads(raw)["results"][0]["status"], "ok", raw)
                        self.leave(sid)
                    for _ in range(2):
                        got, raw = self.request(user, "POST", "/api/meetings/stop", {
                            "session_id": sid, "duration_seconds": 60, "chunk_total": 1, "chunk_produced": 1,
                            "memo_blocks": fixed})
                        self.assertEqual(got, 200, raw)
                        self.assertNotIn("warnings", json.loads(raw))
                        self.assertEqual(self.memo(sid), expected)

    def test_a_held_note_is_taken_from_a_guest_and_left_to_the_note_screen_for_anyone_else(self):
        held = {"memo_blocks": [{"id": "h1", "text": "held line"}], "venue": "Held room",
                "guest_only_fields": ["memo_blocks", "venue"]}
        for user, memo, venue in (("guest", ["held line"], "Held room"), ("seojin", [], "")):
            got, raw = self.request(user, "POST", "/api/meetings/start", {"time_zone": "Asia/Seoul"})
            sid = json.loads(raw)["session_id"]
            self.upload_bytes(user, f"/api/meetings/chunk?session_id={sid}&seq=0", AUDIO)
            got, raw = self.request(user, "POST", "/api/meetings/stop", {
                "session_id": sid, "duration_seconds": 60, "chunk_total": 1, "chunk_produced": 1, **held})
            self.assertEqual(got, 200, raw)
            self.assertEqual((self.memo(sid), self.session(sid).venue or ""), (memo, venue), user)

    def test_a_guest_is_told_when_its_memo_came_after_someone_else_ended_the_recording(self):
        sid = self.recording_of_seojins_meeting(chunks=2)
        ending = {"session_id": sid, "duration_seconds": 60, "chunk_total": 2, "chunk_produced": 2}
        self.assertEqual(self.request("seojin", "POST", "/api/meetings/stop", ending)[0], 200)
        self.become_guest("minho")
        for text in ("late line", "too long " * 1000):
            late = self.post("minho", "stop", {**ending, "memo_blocks": [{"id": "m1", "text": text}]})
            self.assertEqual(late["warning_fields"], ["memo_blocks"])
        self.assertEqual(self.memo(sid), [])

    def end_automatically(self, sid):
        session = self.session(sid)
        with session._lock:
            session.status, session.stop_reason = "completed", "auto"
            session._save_metadata()

    def note_file(self, sid, name):
        path = Path(self.session(sid).session_dir) / "inputs" / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_a_refused_cancel_is_never_sent_to_authoring(self):
        for ended in (False, True):
            with self.subTest(ended_automatically=ended), mock.patch.dict(test_access.ACCOUNTS):
                sid = self.recording_of_seojins_meeting(chunks=2)
                if ended:
                    self.end_automatically(sid)
                self.become_guest("minho")
                self.assertEqual(self.post("minho", "discard", {"session_id": sid}, 404)["block"], "discard-forbidden")
                for _ in range(2):
                    stopped = self.post("minho", "stop", {
                        "session_id": sid, "duration_seconds": 60, "chunk_total": 2, "chunk_produced": 2,
                        "interrupted": True, "memo_blocks": [{"id": "m1", "text": "written before the cancel"}]})
                    self.assertEqual(stopped["minutes"], "skipped")
                    self.assertNotIn("warnings", stopped)
                self.assertIsNone(self.jobs(sid))
                self.assertEqual(self.session(sid).status, "completed")
                self.assertEqual(self.session(sid).audio_path.read_bytes(), AUDIO * 2)
                self.assertEqual(self.memo(sid), ["written before the cancel"])

    def test_a_guests_stop_after_an_automatic_one_overwrites_nothing_and_says_so(self):
        for chunks in (0, 2):
            with self.subTest(chunks=chunks), mock.patch.dict(test_access.ACCOUNTS):
                sid = self.recording_of_seojins_meeting(chunks)
                self.end_automatically(sid)
                for body in ({"title": "Member title"}, {"memo_text": "member memo"}, {"participants_text": "Seojin"},
                             {"speaker_mapping": "S1=Seojin"}):
                    got, raw = self.request("seojin", "POST", "/api/meetings/memo", {"session_id": sid, **body})
                    self.assertEqual(got, 200, raw)
                self.become_guest("minho")
                late = {"session_id": sid, "duration_seconds": 60, "chunk_total": chunks, "chunk_produced": chunks,
                        "title": "Guest title", "memo_text": "guest memo", "participants_text": "Guest",
                        "speaker_mapping": "S1=Guest", "venue": "Guest room",
                        "memo_blocks": [{"id": "m1", "text": "guest line"}]}
                for _ in range(2):
                    stopped = self.post("minho", "stop", late)
                    session = self.session(sid)
                    self.assertEqual(
                        (session.title, session.venue, self.note_file(sid, "memo_raw.txt"),
                         self.note_file(sid, "participants_raw.txt"), self.note_file(sid, "speaker_mapping_raw.txt")),
                        ("Member title", "Guest room", "member memo", "Seojin", "S1=Seojin"))
                    self.assertEqual(self.memo(sid), ["guest line"])
                    for label in ("제목", "자유 메모", "참석자"):
                        self.assertIn(label, stopped.get("notice", ""))
                    self.assertNotIn("장소", stopped["notice"])
                    self.assertNotIn("Member", json.dumps(stopped))

    def test_a_guests_own_note_is_kept_when_its_first_stop_comes_after_an_automatic_one(self):
        got, raw = self.request("guest", "POST", "/api/meetings/start", {"time_zone": "Asia/Seoul"})
        sid = json.loads(raw)["session_id"]
        self.chunk("guest", sid, 0)
        self.end_automatically(sid)
        self.chunk("guest", sid, 1)
        stopped = self.stop(sid, title="Typed offline", venue="Room", agenda="Plan", participants_text="Dana",
                            participants_status="planned", meeting_purpose="progress", memo_text="offline memo")
        self.assertNotIn("notice", stopped)
        session = self.session(sid)
        self.assertEqual((session.title, session.venue, session.agenda), ("Typed offline", "Room", "Plan"))
        self.assertEqual((session.participants_status, session.meeting_purpose), ("planned", "progress"))
        self.assertEqual((self.note_file(sid, "participants_raw.txt"), self.note_file(sid, "memo_raw.txt")),
                         ("Dana", "offline memo"))

    LATE_SETTINGS = {"project": "Example project", "speech_language": "en", "meeting_date": "2020-01-02",
                     "meeting_time": "10:00~11:00", "speaker_mapping": "S1=Dana"}

    def settings(self, sid):
        session = self.session(sid)
        return {**{key: getattr(session, key) for key in self.LATE_SETTINGS if key != "speaker_mapping"},
                "speaker_mapping": self.note_file(sid, "speaker_mapping_raw.txt")}

    def test_settings_nobody_chose_are_taken_from_a_guests_late_stop(self):
        sid = self.start()
        self.chunk("guest", sid, 0)
        self.end_automatically(sid)
        self.chunk("guest", sid, 1)
        for _ in range(2):
            self.assertNotIn("notice", self.stop(sid, **self.LATE_SETTINGS))
            self.assertEqual(self.settings(sid), self.LATE_SETTINGS)

    def test_settings_a_member_chose_stay_and_the_guest_is_told(self):
        sid = self.recording_of_seojins_meeting(chunks=1)
        self.end_automatically(sid)
        chosen = {"project": "Member project", "speech_language": "ja", "meeting_date": "2020-03-04",
                  "meeting_time": "13:00~14:00", "speaker_mapping": "S1=Seojin"}
        got, raw = self.request("seojin", "POST", "/api/meetings/memo", {"session_id": sid, **chosen})
        self.assertEqual(got, 200, raw)
        chosen = self.settings(sid)
        self.become_guest("minho")
        ending = {"session_id": sid, "duration_seconds": 60, "chunk_total": 1, "chunk_produced": 1}
        stopped = self.post("minho", "stop", {**ending, **self.LATE_SETTINGS})
        self.assertEqual(self.settings(sid), chosen)
        for label in ("프로젝트", "음성 언어", "날짜", "시간", "화자"):
            self.assertIn(label, stopped["notice"])

    def test_a_guests_late_stop_is_not_told_of_values_it_did_not_change(self):
        sid = self.recording_of_seojins_meeting(chunks=1)
        self.end_automatically(sid)
        same = {"title": "Member title", "participants_text": "Seojin\nMinho", "memo_text": "member memo"}
        for key, value in same.items():
            self.assertEqual(self.request("seojin", "POST", "/api/meetings/memo", {"session_id": sid, key: value})[0], 200)
        self.become_guest("minho")
        stopped = self.post("minho", "stop", {
            "session_id": sid, "duration_seconds": 60, "chunk_total": 1, "chunk_produced": 1, **same,
            "participants_text": " Seojin \n\nMinho\n", "meeting_purpose": "auto", "venue": ""})
        self.assertNotIn("notice", stopped)

    def test_a_guests_late_stop_leaves_a_memo_that_cannot_be_read(self):
        sid = self.recording_of_seojins_meeting(chunks=1)
        self.end_automatically(sid)
        path = Path(self.session(sid).session_dir) / "inputs" / "memo_raw.txt"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"\xff\xfe broken")
        self.become_guest("minho")
        stopped = self.post("minho", "stop", {"session_id": sid, "duration_seconds": 60, "chunk_total": 1,
                                              "chunk_produced": 1, "memo_text": "guest memo"})
        self.assertIn("자유 메모", stopped["notice"])
        self.assertEqual(path.read_bytes(), b"\xff\xfe broken")

    def test_a_guests_backup_recording_is_kept_without_authoring(self):
        main = self.start()
        backup = self.start(backup_of=main)
        self.chunk("guest", backup, 0)
        self.chunk("guest", backup, 1)
        self.assertNotIn("minutes", self.stop(backup))
        self.assertIsNone(self.jobs(backup))

    def test_a_stop_that_could_not_save_the_memo_takes_it_again(self):
        sid = self.start()
        self.chunk("guest", sid, 0)
        self.chunk("guest", sid, 1)
        blocks = [{"id": "b1", "text": MEMO, "clock_ts": "", "audio_sec": None, "source": "none"}]
        with mock.patch.object(web.memo_lines, "merge_outside", side_effect=OSError("disk full")):
            first = self.stop(sid, memo_blocks=blocks)
        self.assertEqual(first["warning_fields"], ["memo_blocks"])
        self.assertEqual(first["minutes"], "skipped")
        again = self.stop(sid, memo_blocks=blocks, title="Changed after the end")
        self.assertNotIn("warnings", again)
        self.assertEqual(again["minutes"], "requested")
        self.assertEqual(self.session(sid).title, TITLE)
        stored = b"".join(path.read_bytes() for path in Path(self.session(sid).session_dir).glob("inputs/*"))
        self.assertIn(MEMO.encode(), stored)

    def test_a_repeat_stop_says_when_authoring_failed(self):
        sid, _ = self.finished()
        for stage in ("failed", "cancelled"):
            self.backend.job_store.update(self.jobs(sid)["job_id"], stage=stage)
            self.assertEqual(self.stop(sid)["minutes"], "failed", stage)

    def test_a_guest_learns_no_other_name_or_project(self):
        sid, _ = self.finished()
        mark = "Synthetic-other-name"
        access.change_projects(self.root(), lambda data: access.add_member(
            access.project_entry(data, "p"), test_access.ACCOUNTS["seojin"]["id"]))
        with mock.patch.object(web.attendee_directory, "read_directory", return_value={"people": [mark]}), \
                mock.patch.object(web, "_host_list_projects", return_value=lambda: [{"id": "p", "label": mark}]):
            self.assertIn(mark, self.request("seojin", "GET", "/api/meetings/projects")[1])
            for route in sorted(web._ACCESS_GET - {"/api/meetings/ws", "/api/meetings/offline-worker.js"}):
                _, raw = self.request("guest", "GET", f"{route}?id={sid}&session_id={sid}")
                self.assertNotIn(mark, raw, route)

    def test_a_guests_live_channel_names_nobody_else(self):
        def named(name):
            return lambda m: m.get("t") == "presence" and any(p["name"] == name for p in m["presence"]["people"])

        _, staff = test_access.AccessTest.socket_of(self, "seojin")
        staff(named("Seojin"))
        send, guest = test_access.AccessTest.socket_of(self, "guest")
        seen = guest(named("Guest"))
        _, other = test_access.AccessTest.socket_of(self, "minho")
        other(named("Minho"))
        seen += test_access.AccessTest.barrier(self, send, guest)
        raw = json.dumps(seen)
        self.assertNotIn("Seojin", raw)
        self.assertNotIn("Minho", raw)

    def test_a_guests_recording_is_saved_and_sent_to_authoring(self):
        sid = self.start()
        self.chunk("guest", sid, 0)
        self.post("guest", "pause", {"session_id": sid, "paused": True})
        self.post("guest", "pause", {"session_id": sid, "paused": False})
        self.chunk("guest", sid, 1)
        saved = self.post("guest", "memo", {"session_id": sid, "info_cas": {"venue": {
            "value": "Synthetic room", "base": info_cas.token(""), "write": "w1"}}})
        self.assertEqual(saved["info_results"]["venue"]["status"], "ok")
        self.assertEqual(self.session(sid).venue, "Synthetic room")
        line = {"op": "put", "id": "L1", "base": None, "write": "w2",
                "value": {"text": "Synthetic typed line", "clock_ts": None, "audio_sec": None, "source": "none"}}
        got, raw = self.request("guest", "POST", "/api/meetings/memo", {"session_id": sid, "memo_lines": [line]})
        self.assertEqual((got, json.loads(raw)["results"][0]["status"]), (200, "ok"), raw)
        reply = self.stop(sid, memo_text=MEMO)
        stored = b"".join(path.read_bytes() for path in Path(self.session(sid).session_dir).glob("inputs/*"))
        self.assertIn(MEMO.encode(), stored)
        self.assertIn(b"Synthetic typed line", stored)
        self.assertEqual(self.session(sid).audio_path.read_bytes(), AUDIO * 2)
        self.assertEqual(self.session(sid).status, "completed")
        self.assertEqual(reply["minutes"], "requested")
        self.assertTrue(reply["device_receipts"]["complete"])
        self.assertEqual(sorted(reply["device_receipts"]["receipts"]), ["0", "1"])
        self.assertLessEqual(set(reply["session"]), web._GUEST_SESSION_KEYS)
        self.assertIsNotNone(self.jobs(sid))

    def test_a_guest_reads_nothing_of_the_meeting_it_recorded(self):
        sid, _ = self.finished()
        job = self.jobs(sid)["job_id"]
        shared = {"device-profile", "intake-key", "attendee-directory", "sessions", "facets", "projects",
                  "profile-options", "live", "developer", "access/audit", "authoring-choices", "shared"}
        for route in sorted(web._ACCESS_GET - {"/api/meetings/ws", "/api/meetings/offline-worker.js"}):
            name = route.removeprefix("/api/meetings/")
            for query in (f"id={sid}&session_id={sid}&job_id={job}", f"session_id={sid}&verify=1",
                          f"id={sid}&device_receipts=1&verify=1"):
                got, raw = self.request("guest", "GET", f"{route}?{query}")
                self.assertNotIn(TITLE, raw, (name, got))
                self.assertNotIn(test_access.SECRET, raw, (name, got))
                if name not in shared:
                    self.assertGreaterEqual(got, 400, (name, query, raw))
        for path in ("session?id=", "transcript?session_id=", "audio?session_id=", "minutes?session_id=",
                     "session?device_receipts=1&id="):
            self.assertEqual(self.request("guest", "GET", f"/api/meetings/{path}{sid}")[0], 404, path)
        self.assertEqual(self.request("guest", "GET", f"/api/meetings/job?job_id={job}")[0], 404)
        self.assertEqual(json.loads(self.request("guest", "GET", "/api/meetings/shared")[1])["shares"], [])
        self.assertEqual(self.listed("guest", "?limit=10"), ([], 0))

    def test_a_guest_writes_nothing_into_another_accounts_meeting(self):
        other = self.record()
        for route in sorted(web._ACCESS_WRITE - {"/api/meetings/" + name for name in (
                "start", "upload", "relay-seen", "captions/snapshot", "captions/translation",
                "caption-input/open", "caption-input/frame", "caption-input/close")}):
            got, raw = self.request("guest", "POST", route, {"session_id": other})
            self.assertIn(got, (400, 403, 404), (route, raw))
        self.chunk("guest", other, 0, 404)
        got, raw = self.upload_bytes("guest", f"/api/meetings/upload?title=x&session_id={other}", AUDIO)
        self.assertEqual(got, 404, raw)
        self.post("guest", "start", {"backup_of": other, "time_zone": "Asia/Seoul"}, 404)
        self.assertEqual(self.session(other).status, "recording")
        self.assertEqual(self.session(other).chunks_received, 0)

    def test_routes_outside_the_exception_stay_closed_on_the_guests_own_recording(self):
        sid = self.start()
        for name in ("transcribe", "delete", "trim", "revise", "stop-stalled", "finalize-received"):
            got, raw = self.request("guest", "POST", "/api/meetings/" + name, {"session_id": sid})
            self.assertEqual(got, 404, (name, raw))

    def test_after_the_stop_a_guest_changes_nothing_but_can_repeat_it(self):
        sid, _ = self.finished()
        job = self.jobs(sid)["job_id"]
        self.backend.job_store.update(job, stage="completed")
        self.post("guest", "memo", {"session_id": sid, "memo_text": "late"}, 409)
        self.chunk("guest", sid, 2, 409)
        again = self.stop(sid, memo_text="late", venue="late", participants_text="late")
        self.assertEqual(again["minutes"], "requested")
        self.assertEqual(sorted(again["device_receipts"]["receipts"]), ["0", "1"])
        self.assertEqual(self.jobs(sid)["job_id"], job)
        self.assertEqual(self.session(sid).venue or "", "")
        for path in Path(self.session(sid).session_dir).glob("inputs/*"):
            self.assertNotIn(b"late", path.read_bytes(), path.name)

    def test_a_failed_submission_is_retried_by_repeating_the_stop(self):
        with mock.patch.object(self.backend.job_runner, "submit", side_effect=RuntimeError("synthetic")):
            sid, reply = self.finished()
        self.assertEqual(reply["minutes"], "failed")
        self.assertEqual(self.session(sid).status, "completed")
        self.assertEqual(self.stop(sid)["minutes"], "requested")

    def test_a_short_or_interrupted_recording_is_kept_without_authoring(self):
        for floor, extra in ((15, {}), (NO_SHORT_FLOOR, {"interrupted": True})):
            web.MIN_AUDIO_SEC = floor
            sid = self.start()
            self.chunk("guest", sid, 0)
            self.chunk("guest", sid, 1)
            self.assertEqual(self.stop(sid, **extra)["minutes"], "skipped", extra)
            self.assertIsNone(self.jobs(sid), extra)

    def test_a_guests_finish_reaches_authoring_only_with_the_press_its_button_showed(self):
        # Without company sources no owner consent is due, so the press alone decides.
        settings(Path(self.backend.session_manager.base_dir), "spark", spark={"excerpts": False})
        got, raw = self.request("guest", "GET", "/api/meetings/authoring-choices")
        self.assertEqual(got, 200, raw)
        listing = json.loads(raw)
        places = sorted({*listing["choices"][0]["sends_to"], *listing["voice"]})
        shown = {"choice": listing["default"], "sends_to": places}
        with mock.patch.object(self.backend, "require_press", True):
            for press in (None, {**shown, "choice": "opus"}, {**shown, "sends_to": []}):
                sid = self.start()
                self.chunk("guest", sid, 0)
                self.chunk("guest", sid, 1)
                self.assertEqual(self.stop(sid, **({"author_choice": press} if press else {}))["minutes"], "skipped")
                self.assertIsNone(self.jobs(sid), press)
                self.assertEqual(self.session(sid).audio_path.read_bytes(), AUDIO * 2)
            for _ in range(2):
                self.assertEqual(self.stop(sid, author_choice=shown)["minutes"], "requested")
            self.assertEqual(self.jobs(sid)["request"]["press"], shown)

    def test_late_audio_after_an_automatic_stop_is_taken(self):
        sid = self.start()
        self.chunk("guest", sid, 0)
        with self.session(sid)._lock:
            self.session(sid).status = "completed"
            self.session(sid).stop_reason = "auto"
            self.session(sid)._save_metadata()
        self.chunk("guest", sid, 1)
        self.stop(sid)
        self.assertEqual(self.session(sid).audio_path.read_bytes(), AUDIO * 2)

    def test_a_guest_uploads_a_file_and_recovers_the_reply(self):
        path = "/api/meetings/upload?title=Upload&upload_key=example-guest-upload-01&author_model=sonnet"
        for _ in range(2):
            got, raw = self.upload_bytes("guest", path, AUDIO)
            self.assertEqual(got, 200, raw)
            self.assertNotIn("Upload", json.dumps(json.loads(raw).get("session", {})))
        sid = json.loads(raw)["session_id"]
        self.assertEqual(self.session(sid).audio_path.read_bytes(), AUDIO)
        self.assertEqual(self.session(sid).to_dict()["author_model"], "spark")
        self.assertEqual(self.post("guest", "stop", {"session_id": sid})["minutes"], "requested")

    def test_a_guest_does_not_choose_how_the_minutes_are_written(self):
        chosen = "opus"
        sid = self.start(author_model=chosen)
        self.assertEqual(self.session(sid).to_dict()["author_model"], "spark")
        self.chunk("guest", sid, 0)
        self.chunk("guest", sid, 1)
        self.post("guest", "memo", {"session_id": sid, "info_cas": {"author_model": {
            "value": chosen, "base": info_cas.token("spark"), "write": "w1"}}})
        self.assertEqual(self.session(sid).to_dict()["author_model"], "spark")
        self.stop(sid, author_model=chosen)
        self.assertEqual(self.session(sid).to_dict()["author_model"], "spark")

    def test_an_invite_makes_a_guest_that_holds_no_other_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(Path(tmp))
            self.addCleanup(store.close)
            record, _ = store.create_invite("admin", groups=["guest"])
            self.assertEqual(record["groups"], ["guest"])
            with self.assertRaises(AccountError):
                store.create_invite("admin", groups=["guest", "admin"])

    def test_a_guest_in_an_admin_group_administers_nothing(self):
        both = {**GUEST, "groups": ["guest", "admins"]}
        with mock.patch.dict(test_access.ACCOUNTS, {"guest": both}):
            self.assertEqual(self.request("guest", "GET", "/api/meetings/access/audit")[0], 403)

    def test_a_guest_gets_no_cloud_intake_key(self):
        cfg = {"url": "https://intake.example", "key_secret": "synthetic"}
        with mock.patch("realminute.intake.intake_config", return_value=cfg), \
                mock.patch("realminute.intake.mint_intake_key", return_value=("k", 1)):
            for user, enabled in (("guest", False), ("seojin", True)):
                got, raw = self.request(user, "GET", "/api/meetings/intake-key")
                self.assertEqual(json.loads(raw)["enabled"], enabled, raw)


class GuestInviteTest(unittest.TestCase):
    setUp = test_teamserver_local.TeamServerLocalTest.setUp
    _req = test_teamserver_local.TeamServerLocalTest._req
    _json_post = test_teamserver_local.TeamServerLocalTest._json_post
    _login = test_teamserver_local.TeamServerLocalTest._login
    _open_ws = test_teamserver_local.TeamServerLocalTest._open_ws

    def test_a_guests_live_channel_shows_no_one_else_and_no_meeting_row(self):
        patch = mock.patch.object(live, "HUB", live.Hub())
        patch.start()
        self.addCleanup(patch.stop)
        server = teamserver.build_server(teamserver.settings_from({
            "REALMINUTE_AUTH_MODE": "local", "MINUTES_RECORDINGS_DIR": str(self.rec_dir),
            "REALMINUTE_WEB_DIR": str(self.dist)}), "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.account_store.close)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port, password = server.server_port, "SyntheticStrongPassword1!"
        server.account_store.bootstrap_admin("admin@example.com", "Admin", password)
        cookie, csrf, _, _ = self._login(port, "admin@example.com", password)
        status, raw, _ = self._json_post(port, "/auth/invites", {"groups": ["guest"]}, cookie=cookie, csrf=csrf)
        status, raw, _ = self._json_post(port, "/auth/signup", {
            "token": json.loads(raw)["link"].split("=", 1)[1], "email": "guest@example.com", "name": "Guest",
            "password": password})
        self.assertIn(status, (200, 201), raw)
        guest, guest_csrf, _, _ = self._login(port, "guest@example.com", password)

        sock = self._open_ws(port, guest)
        self.addCleanup(sock.close)
        reader = sock.makefile("rb")
        self.addCleanup(reader.close)
        received = []

        def read_until_presence():
            while True:
                op, data = read_server_frame(reader)
                if op == 0x1:
                    received.append(json.loads(data))
                    if received[-1]["t"] == "presence":
                        return

        read_until_presence()
        status, raw, _ = self._json_post(port, "/api/meetings/start", {"title": TITLE, "time_zone": "Asia/Seoul"},
                                         cookie=guest, csrf=guest_csrf,
                                         headers=[("X-Requested-With", "XMLHttpRequest")])
        self.assertEqual(status, 200, raw)
        other = self._open_ws(port, cookie)
        self.addCleanup(other.close)
        read_until_presence()

        self.assertEqual([m for m in received if m["t"] == "session"], [])
        self.assertEqual({name for m in received for name in m.get("presence", {}).get("online", [])}, {"Guest"})

    def test_an_invited_guest_signs_up_as_a_guest(self):
        server = teamserver.build_server(teamserver.settings_from({
            "REALMINUTE_AUTH_MODE": "local", "MINUTES_RECORDINGS_DIR": str(self.rec_dir),
            "REALMINUTE_WEB_DIR": str(self.dist), "REALMINUTE_ADMIN_GROUPS": "ops"}), "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.account_store.close)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port, password = server.server_port, "SyntheticStrongPassword1!"
        server.account_store.bootstrap_admin("admin@example.com", "Admin", password)
        cookie, csrf, _, _ = self._login(port, "admin@example.com", password)
        status, raw, _ = self._json_post(port, "/auth/invites", {"groups": ["guest", "admin"]},
                                         cookie=cookie, csrf=csrf)
        self.assertEqual(status, 400, raw)
        status, raw, _ = self._json_post(port, "/auth/invites", {"groups": ["guest"]}, cookie=cookie, csrf=csrf)
        made = json.loads(raw)
        self.assertEqual(made["invite"]["groups"], ["guest"])
        status, raw, _ = self._json_post(port, "/auth/signup", {
            "token": made["link"].split("#token=", 1)[1], "email": "guest@example.com",
            "name": "Guest", "password": password})
        self.assertEqual(status, 201, raw)
        held = {user["email"]: user["groups"] for user in server.account_store.list_users()}
        self.assertEqual(held["guest@example.com"], ["guest"])


class GuestWriteTableTest(unittest.TestCase):
    ROUTES = sorted(name.removeprefix("/api/meetings/") for name in web._ACCESS_WRITE)

    def test_every_combination(self):
        groups = ((), ("guest",), ("admins",), ("guest", "admins"), ("team-a",))
        for held, uid, owner, method, route, open_ in itertools.product(
                groups, ("g@example.com", None), ("g@example.com", "o@example.com", "", None),
                ("POST", "GET", "HEAD", "DELETE"), self.ROUTES, (True, False)):
            who = {"id": uid, "groups": list(held)}
            expected = bool(method == "POST" and "guest" in held and uid and uid == owner and (
                route in ("start", "chunk", "stop", "pause") or (route in ("upload", "memo", "discard") and open_)))
            self.assertEqual(access.guest_may_write(who, owner, method, route, open_), expected,
                             (held, uid, owner, method, route, open_))
            if "guest" in held:
                self.assertEqual(access.level(who, owner, {"id": uid}, [{"user": uid, "role": "editor"}]),
                                 access.NONE)


if __name__ == "__main__":
    unittest.main()
