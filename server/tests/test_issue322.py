"""Synthetic HTTP/Hub regressions for plain-save reset and retired admissions (#322)."""
from __future__ import annotations

import base64
import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from realminute import live, web
from realminute.job import JobStore, save_user_edit_version
from realminute.recording import RecordingServer, SessionManager
from test_recording import VALID_MINUTES_A
from test_web import _Host


class Screen:
    name, closed = "Demo editor", False

    def __init__(self):
        self.rooms, self.messages = set(), []
        self.on_send = lambda message: None

    def send(self, message):
        self.on_send(message)
        self.messages.append(message)
        return True

    def state(self):
        return next(m for m in reversed(self.messages) if m["t"] == "edit.state")


def encoded(text):
    return base64.b64encode(text.encode()).decode()


def update(sid, state, text="Demo peer text"):
    return {"t": "edit.update", "sid": sid, "u": encoded(text),
            "join": state["join"], "room": state["room"]}


class PlainSaveResetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Real persistence without audio checks, providers or background recording workers.
        self.backend = object.__new__(RecordingServer)
        self.backend.recordings_dir = Path(self.tmp.name) / "recordings"
        self.backend.session_manager = SessionManager(self.backend.recordings_dir)
        self.backend.job_store = JobStore(Path(self.tmp.name) / "jobs")
        self.hub = live.Hub()
        for target, attr, value in ((live, "HUB", self.hub), (web, "_MEET_BACKEND", self.backend)):
            patch = mock.patch.object(target, attr, value)
            patch.start()
            self.addCleanup(patch.stop)
        web._wire_live(self.backend)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def sample(self):
        session = self.backend.session_manager.create_session(
            title="Demo reset room", title_source="explicit", status="completed",
            agenda="Review synthetic output", meeting_purpose="cooperation")
        record = save_user_edit_version(session.session_dir, VALID_MINUTES_A, {
            "version": 0, "meeting_purpose": "cooperation", "meeting_purpose_mode": "manual"})
        session.minutes_current_version = record["version"]
        session._save_metadata()
        return session

    def post(self, sid, base, text, **extra):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request("POST", "/api/meetings/minutes/edit", json.dumps({
                "session_id": sid, "base_version": base, "minutes": text, **extra}),
                {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_real_http_resets_active_and_empty_rooms_for_false_and_omitted_marker(self):
        for active in (False, True):
            for marker in ({}, {"shared_edit": False}):
                with self.subTest(active=active, marker=marker):
                    session = self.sample()
                    sid = session.session_id
                    a, b = Screen(), Screen()
                    self.hub.join(a, sid, token="a-old")
                    self.hub.join(b, sid, token="b-old")
                    old_state = a.state()
                    self.hub.handle(a, update(sid, old_state))
                    room = self.hub.rooms[sid]
                    original_log = room.path.read_bytes()
                    if not active:
                        self.hub.leave(a, sid)
                        self.hub.leave(b, sid)
                    saved = VALID_MINUTES_A.replace("A 결정", "A 결정 (Demo plain save)", 1)
                    with mock.patch.object(web.MeetingsHandlerMixin, "_meet_hwpx_render") as render:
                        status, result = self.post(sid, 1, saved, **marker)
                    self.assertEqual(status, 200, result)
                    self.assertEqual(result["version"], 2)
                    self.assertEqual(result["hwpx"], [])
                    render.assert_not_called()
                    self.assertEqual((room.base, room.updates, room.members), (2, [], []))
                    self.assertNotIn(sid, a.rooms)
                    self.assertNotIn(sid, b.rooms)
                    self.assertEqual((room.dir / "edit-1.jsonl").read_bytes(), original_log)
                    self.assertNotEqual(room.generation, old_state["room"])
                    if active:
                        for screen in (a, b):
                            reset = next(m for m in screen.messages if m["t"] == "edit.reset")
                            self.assertEqual(reset["room"], old_state["room"])
                        self.assertFalse(any(m["t"] == "edit.saved" for m in b.messages))
                    # A pre-reset publisher that already passed _handle's preliminary gate is rejected.
                    self.hub.update(a, sid, encoded("Demo retired direct update"),
                                    token=old_state["join"], generation=old_state["room"])
                    self.assertEqual(room.updates, [])
                    self.hub.join(a, sid, token="a-new")
                    current = a.state()
                    self.assertEqual((current["base"], current["updates"], current["seed"]), (2, [], True))
                    self.assertEqual(current["recoveries"], [{"id": "edit-1", "base": 1,
                                                             "updates": [encoded("Demo peer text")]}])
                    # Rejoining cannot turn an old update or snapshot into a current publisher.
                    for kind in ("edit.update", "edit.snapshot"):
                        self.hub.handle(a, {**update(sid, old_state), "t": kind, "n": 1})
                    self.assertEqual(room.updates, [])
                    # A stale leave cannot revoke the fresh admission either.
                    self.hub.handle(a, {"t": "edit.leave", "sid": sid, "join": old_state["join"]})
                    self.assertIn(a, room.members)
                    self.hub.handle(a, update(sid, current, "Demo current text"))
                    shared = saved.replace("Demo plain save", "Demo shared follow-up")
                    status, result = self.post(sid, 2, shared, shared_edit=True)
                    self.assertEqual(status, 200, result)
                    self.assertEqual(room.base, 3)
                    self.assertIn(a, room.members)
                    self.assertEqual(room.updates, [encoded("Demo current text")])
                    self.assertEqual(a.messages[-1]["t"], "edit.saved")
                    self.assertEqual(a.messages[-1]["join"], "a-new")
                    self.assertEqual((room.dir / "edit-1.jsonl").read_bytes(), original_log)
                    restored = SessionManager(self.backend.recordings_dir).get_session(sid)
                    self.assertEqual((restored.agenda, restored.meeting_purpose),
                                     ("Review synthetic output", "cooperation"))
                    minutes = Path(session.session_dir) / "minutes"
                    self.assertEqual((minutes / "v2/minutes.md").read_text(), saved)
                    record = json.loads((minutes / "v3/meta.json").read_text())
                    self.assertEqual((record["meeting_purpose"], record["meeting_purpose_mode"]),
                                     ("cooperation", "manual"))

    def test_plain_http_before_any_socket_resets_a_previous_process_log(self):
        session = self.sample()
        sid = session.session_id
        disk = live.Room(sid, session.session_dir)
        disk.restart_at(1)
        disk.append(encoded("Demo previous process shared draft"))
        before = disk.path.read_bytes()
        self.assertNotIn(sid, self.hub.rooms)
        self.hub.resolve = None  # No WebSocket has wired the new process's Hub yet.
        saved = VALID_MINUTES_A.replace("A 결정", "A 결정 (Demo plain HTTP)", 1)
        status, result = self.post(sid, 1, saved)
        self.assertEqual(status, 200, result)
        self.assertEqual((disk.dir / "edit-1.jsonl").read_bytes(), before)
        self.assertEqual((self.hub.rooms[sid].base, self.hub.rooms[sid].updates), (2, []))
        self.assertEqual(self.hub.rooms[sid].recoveries()[0]["updates"],
                         [encoded("Demo previous process shared draft")])

    def test_info_and_body_save_once_and_keep_plain_reset_distinct_from_shared_save(self):
        for active in (False, True):
            for marker in ({}, {"shared_edit": False}, {"shared_edit": True}):
                with self.subTest(active=active, marker=marker):
                    session = self.sample()
                    sid = session.session_id
                    peer = Screen()
                    self.hub.join(peer, sid, token="demo-info-old")
                    self.hub.handle(peer, update(sid, peer.state()))
                    room = self.hub.rooms[sid]
                    original_log = room.path.read_bytes()
                    generation = room.generation
                    if not active:
                        self.hub.leave(peer, sid)
                    info = {"title": "Demo canonical title", "meeting_date": "2026-10-18",
                            "meeting_time": "14:00~15:00", "venue": "Demo canonical venue",
                            "participants_text": "Demo group: Editor", "agenda": "Demo canonical agenda",
                            "project": "Demo canonical project"}
                    text = VALID_MINUTES_A.replace("A 결정", "A 결정 (Demo combined save)", 1)
                    status, result = self.post(sid, 1, text, info=info, **marker)
                    self.assertEqual(status, 200, result)
                    self.assertEqual((result["version"], result["base_version"], result["info_changed"]), (2, 1, True))
                    minutes_dir = Path(session.session_dir) / "minutes"
                    index = json.loads((minutes_dir / "index.json").read_text())
                    self.assertEqual([v["version"] for v in index["versions"]], [1, 2])
                    current = (minutes_dir / "v2/minutes.md").read_text()
                    self.assertTrue(current.startswith("# Demo canonical title\n-Demo canonical project\n"))
                    self.assertIn("- 장소: Demo canonical venue\n", current)
                    self.assertIn("- 일시: 2026-10-18 14:00~15:00\n", current)
                    self.assertIn("A 결정 (Demo combined save)", current)
                    self.assertEqual(room.base, 2)
                    if marker.get("shared_edit") is True:
                        self.assertEqual(room.generation, generation)
                        self.assertEqual(room.updates, [encoded("Demo peer text")])
                        self.assertEqual(room.members, [peer] if active else [])
                        self.assertFalse((room.dir / "edit-1.jsonl").exists())
                    else:
                        self.assertNotEqual(room.generation, generation)
                        self.assertEqual((room.updates, room.members), ([], []))
                        self.assertEqual((room.dir / "edit-1.jsonl").read_bytes(), original_log)
                        self.assertNotIn(sid, peer.rooms)
                    connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
                    try:
                        connection.request("GET", f"/api/meetings/minutes?session_id={sid}&version=current")
                        response = connection.getresponse()
                        saved = json.loads(response.read())
                        self.assertEqual(response.status, 200, saved)
                        self.assertEqual((saved["version"], saved["minutes"], saved["info"]), (2, current, info))
                    finally:
                        connection.close()
                    status, conflict = self.post(sid, 1, text, info={"venue": "Demo stale venue"})
                    self.assertEqual(status, 409, conflict)
                    self.assertEqual(conflict["current_info"], info)
                    self.assertEqual(conflict["current_minutes"], current)
                    self.assertEqual(room.base, 2)

    def test_info_only_plain_save_resets_but_invalid_info_leaves_room_untouched(self):
        session = self.sample()
        sid = session.session_id
        peer = Screen()
        self.hub.join(peer, sid, token="demo-info")
        self.hub.handle(peer, update(sid, peer.state()))
        room = self.hub.rooms[sid]
        before = room.path.read_bytes()
        generation = room.generation
        status, error = self.post(sid, 1, VALID_MINUTES_A, info={"meeting_time": "99:00~"})
        self.assertEqual(status, 400, error)
        self.assertEqual(room.path.read_bytes(), before)
        self.assertEqual(room.generation, generation)
        self.assertIn(peer, room.members)
        status, result = self.post(sid, 1, VALID_MINUTES_A, info={"venue": "Demo info-only venue"})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["version"], 2)
        self.assertTrue(result["info_changed"])
        self.assertEqual((room.base, room.updates, room.members), (2, [], []))
        self.assertEqual((room.dir / "edit-1.jsonl").read_bytes(), before)

    def test_update_paused_after_preliminary_gate_cannot_append_after_reset_and_rejoin(self):
        session = self.sample()
        sid = session.session_id
        a = Screen()
        self.hub.join(a, sid, token="old")
        state = a.state()
        reached, resume = threading.Event(), threading.Event()
        original = self.hub.update
        errors = []

        def paused(*args, **kwargs):
            reached.set()
            if not resume.wait(5):
                errors.append("publisher resume timed out")
                return
            original(*args, **kwargs)

        with mock.patch.object(self.hub, "update", paused):
            thread = threading.Thread(target=self.hub.handle, args=(a, update(sid, state)), daemon=True)
            thread.start()
            try:
                self.assertTrue(reached.wait(5))
                saved = VALID_MINUTES_A.replace("A 결정", "A 결정 (Demo reset)", 1)
                self.assertEqual(self.post(sid, 1, saved)[0], 200)
                self.hub.join(a, sid, token="fresh")
            finally:
                resume.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.hub.rooms[sid].updates, [])

    def test_delayed_relay_ack_and_compact_keep_the_captured_recipient_admission(self):
        session = self.sample()
        sid = session.session_id
        a, b = Screen(), Screen()
        self.hub.join(a, sid, token="a-old")
        self.hub.join(b, sid, token="b-old")
        old = a.state()
        blocked, resume = threading.Event(), threading.Event()
        errors = []

        def pause(message):
            if message["t"] == "edit.update":
                blocked.set()
                if not resume.wait(5):
                    errors.append("relay resume timed out")

        b.on_send = pause
        with mock.patch.object(live, "MAX_LOG_LINES", 0):
            thread = threading.Thread(target=self.hub.handle, args=(a, update(sid, old)), daemon=True)
            thread.start()
            try:
                self.assertTrue(blocked.wait(5))
                self.hub.minutes_replaced(sid, 2)
                # Resolve returns the fixture's v1: use a real version write before joining.
                session.minutes_current_version = 2
                session._save_metadata()
                self.hub.join(a, sid, token="a-fresh")
                self.hub.join(b, sid, token="b-fresh")
            finally:
                resume.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        relay = next(m for m in b.messages if m["t"] == "edit.update")
        self.assertEqual((relay["join"], relay["room"]), ("b-old", old["room"]))
        for kind in ("edit.ack", "edit.compact"):
            message = next(m for m in a.messages if m["t"] == kind)
            self.assertEqual((message["join"], message["room"]), ("a-old", old["room"]))
        self.assertNotEqual(a.state()["room"], old["room"])
        self.assertEqual(self.hub.rooms[sid].updates, [])

    def test_saved_and_state_publishers_keep_old_admission_when_delivery_reenters_a_fresh_join(self):
        for publication in ("edit.saved", "edit.state"):
            with self.subTest(publication=publication):
                session = self.sample()
                sid = session.session_id
                a = Screen()
                self.hub.join(a, sid, token="old")
                old = a.state()

                def reenter(message):
                    if message["t"] != publication:
                        return
                    a.on_send = lambda message: None
                    self.hub.minutes_replaced(sid, 3)
                    session.minutes_current_version = 3
                    session._save_metadata()
                    self.hub.join(a, sid, token="fresh")

                a.on_send = reenter
                if publication == "edit.saved":
                    self.hub.saved(sid, 2)
                else:
                    self.hub.join(a, sid, token="old-pending-state")
                delayed = a.messages[-1]
                self.assertEqual(delayed["t"], publication)
                self.assertEqual(delayed["room"], old["room"])
                self.assertEqual(delayed["join"], "old" if publication == "edit.saved" else "old-pending-state")
                self.assertEqual(self.hub.rooms[sid].bindings[id(a)], "fresh")
                self.assertNotEqual(self.hub.rooms[sid].generation, old["room"])

    def test_recovery_never_follows_archive_directory_file_or_hard_links(self):
        session = self.sample()
        room = live.Room(session.session_id, session.session_dir)
        room.restart_at(1)
        room.append(encoded("Demo legitimate archive"))
        room.restart_at(2)
        outside = Path(self.tmp.name) / "synthetic-outside"
        outside.mkdir()
        target = outside / "edit-99.jsonl"
        target.write_text(json.dumps({"base": 99}) + "\n" + json.dumps({"u": encoded("Demo outside text")}) + "\n")
        before = target.read_bytes()
        (room.dir / "edit-98.jsonl").symlink_to(target)
        os.link(target, room.dir / "edit-99.jsonl")
        self.assertEqual([r["updates"] for r in room.recoveries()], [[encoded("Demo legitimate archive")]])
        detached = room.dir.with_name("collab-held")
        room.dir.rename(detached)
        room.dir.symlink_to(outside, target_is_directory=True)
        self.assertEqual(room.recoveries(), [])
        self.assertEqual(target.read_bytes(), before)

    def test_recovery_checks_archive_binding_again_before_offering_bytes(self):
        from realminute.minutes_artifacts import MinutesArtifacts
        session = self.sample()
        room = live.Room(session.session_id, session.session_dir)
        room.restart_at(1)
        room.append(encoded("Demo legitimate archive"))
        room.restart_at(2)
        archive = room.dir / "edit-1.jsonl"
        original_read = MinutesArtifacts.read

        def replace_after_read(artifacts, parts, name, **kwargs):
            data = original_read(artifacts, parts, name, **kwargs)
            if name == "edit-1.jsonl":
                archive.rename(room.dir / "retained-original")
                archive.write_text(json.dumps({"u": encoded("Demo replacement text")}) + "\n")
            return data

        with mock.patch.object(MinutesArtifacts, "read", replace_after_read):
            self.assertEqual(room.recoveries(), [])
        self.assertIn(encoded("Demo legitimate archive"), (room.dir / "retained-original").read_text())

    def test_archive_collision_preserves_both_exact_logs_and_reload_offers_each(self):
        session = self.sample()
        sid = session.session_id
        room = live.Room(sid, session.session_dir)
        room.restart_at(1)
        room.append(encoded("Demo first draft"))
        first = room.path.read_bytes()
        room.restart_at(1)
        room.append(encoded("Demo second draft"))
        second = room.path.read_bytes()
        room.restart_at(2)
        archives = [p.read_bytes() for p in room.dir.glob("edit-*.jsonl")]
        self.assertCountEqual(archives, [first, second])
        restored = live.Room(sid, session.session_dir)
        self.assertEqual((restored.base, restored.updates), (2, []))
        self.assertCountEqual([r["updates"] for r in restored.recoveries()],
                              [[encoded("Demo first draft")], [encoded("Demo second draft")]])

    def test_recovered_body_with_winning_project_and_date_saves_only_the_changed_info_field(self):
        session = self.sample()
        sid = session.session_id
        winning_info = {"title": "Demo winning title", "project": "Demo winning project",
                        "meeting_date": "2026-10-18", "meeting_time": "14:00~15:00",
                        "venue": "Demo winning venue"}
        status, result = self.post(sid, 1, VALID_MINUTES_A, info=winning_info)
        self.assertEqual((status, result["version"]), (200, 2))
        minutes = Path(session.session_dir) / "minutes"
        winning = (minutes / "v2/minutes.md").read_text()
        self.assertTrue(winning.startswith("# Demo winning title\n-Demo winning project\n\n"))
        self.assertIn("2026-10-18. ", winning)
        self.assertIn("- 일시: 2026-10-18 14:00~15:00\n", winning)
        # This is the full Markdown that the source-store regression must submit:
        # current hidden header plus recovered body, with only agenda in the info payload.
        submitted = winning.replace("A 결정을 합의함", "A 결정 (Demo retained body)을 합의함")
        status, result = self.post(sid, 2, submitted, info={"agenda": "Demo chosen agenda"})
        self.assertEqual((status, result["version"], result["info_changed"]), (200, 3, True))
        self.assertEqual((minutes / "v3/minutes.md").read_text(), submitted)
        index = json.loads((minutes / "index.json").read_text())
        self.assertEqual([item["version"] for item in index["versions"]], [1, 2, 3])
        restored = SessionManager(self.backend.recordings_dir).get_session(sid)
        self.assertEqual((restored.project, restored.meeting_date, restored.title, restored.venue),
                         ("Demo winning project", "2026-10-18", "Demo winning title", "Demo winning venue"))
        self.assertEqual((restored.agenda, restored.meeting_purpose), ("Demo chosen agenda", "cooperation"))
