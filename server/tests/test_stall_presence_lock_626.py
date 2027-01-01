"""Session summaries must not invert hub and recording locks (#626)."""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from realminute import live, web
from realminute.recording import SessionManager


class FakeConn(live.Conn):
    def __init__(self):
        super().__init__(io.BytesIO(), {"id": "demo@example.com", "name": "Demo"})
        self.sent = []

    def send(self, message):
        self.sent.append(message)
        return True


class StallPresenceLockTest(unittest.TestCase):
    def _overlap_save(self, read_kind, action):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(base_dir=Path(tmp))
            hub = live.Hub()
            screen = FakeConn()
            hub.conns.append(screen)
            with mock.patch.object(live, "HUB", hub):
                session = manager.create_session(
                    title="Synthetic concurrent recording", recording_source="portal_recording")
                # Use the production resolver, including its computed live summary.
                web._wire_live(SimpleNamespace(session_manager=manager))
                room = live.Room(session.session_id, session.session_dir)
                room.members.append(screen)
                hub.rooms[session.session_id] = room
                screen.sent.clear()
                hub.last_summary.clear()

                save_entered = threading.Event()
                reader_needs_session = threading.Event()
                hub_was_free = []
                session_was_locked = []
                results, errors = {}, []
                save_metadata = session._save_metadata
                live_fields = session._live_fields

                def save_with_reader(*args, **kwargs):
                    if threading.current_thread() is writer:
                        # Each real lifecycle method already holds session._lock.
                        save_entered.set()
                        if not reader_needs_session.wait(timeout=5):
                            raise AssertionError("reader never reached the session summary")
                    return save_metadata(*args, **kwargs)

                def read_live_fields():
                    if threading.current_thread() is reader:
                        session_was_locked.append(session._lock.locked())
                        acquired = hub.lock.acquire(blocking=False)
                        hub_was_free.append(acquired)
                        if acquired:
                            hub.lock.release()
                        reader_needs_session.set()
                        if not acquired:
                            # Record the old inversion without leaving deadlocked threads.
                            # The assertion below fails independently of the summary fallback.
                            return {}
                    return live_fields()

                actions = {
                    "pause": lambda: session.set_paused(True),
                    "note": lambda: session.add_note(1.0, "Synthetic recording note"),
                    "stop": session.stop,
                    "stalled-stop": session.stop_stalled,
                    "automatic-stop": session._stop_without_client,
                }

                def capture(name, operation):
                    try:
                        results[name] = operation()
                    except Exception as exc:
                        errors.append(exc)

                writer = threading.Thread(target=capture, args=("write", actions[action]), daemon=True)
                reader = threading.Thread(
                    target=capture, args=("read", getattr(hub, read_kind)), daemon=True)
                with mock.patch.object(session, "_save_metadata", side_effect=save_with_reader), \
                        mock.patch.object(session, "_live_fields", side_effect=read_live_fields), \
                        mock.patch.object(session, "audio_silence_sec", return_value=200.0), \
                        mock.patch.object(live.time, "monotonic", return_value=1000.0):
                    writer.start()
                    try:
                        self.assertTrue(save_entered.wait(timeout=5), "lifecycle save never started")
                        reader.start()
                        reader.join(timeout=5)
                        writer.join(timeout=5)
                    finally:
                        reader_needs_session.set()
                        writer.join(timeout=5)
                        if reader.ident is not None:
                            reader.join(timeout=5)
                    self.assertFalse(reader.is_alive(), "presence reader is blocked")
                    self.assertFalse(writer.is_alive(), "lifecycle save is blocked")
                    self.assertEqual(errors, [])
                    self.assertEqual(session_was_locked, [True])
                    self.assertEqual(hub_was_free, [True], "resolver held the hub lock")

                if read_kind == "presence":
                    self.assertEqual(results["read"]["editing"], {session.session_id: ["Demo"]})
                    self.assertEqual(
                        results["read"]["editing_screens"][session.session_id][0]["screen"],
                        screen.screen)
                else:
                    self.assertEqual(results["read"], {"screens": 1, "editing": 1})
                summaries = [m["session"] for m in screen.sent if m.get("t") == "session"]
                self.assertTrue(summaries, "lifecycle save did not publish to the live hub")
                expected_status = "recording" if action in ("pause", "note") else "completed"
                self.assertEqual(summaries[-1]["status"], expected_status)
                self.assertEqual(summaries[-1]["paused"], action == "pause")
                self.assertEqual(summaries[-1]["recording_stalled"], action == "note")
                saved = json.loads(session.meta_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["status"], expected_status)
                if action == "pause":
                    self.assertEqual(saved["paused_since"], session.paused_since)
                    self.assertIsNotNone(saved["paused_since"])
                elif action == "note":
                    self.assertEqual(saved["timestamped_notes_count"], 1)
                    self.assertTrue(session.notes_path.read_text(encoding="utf-8").endswith(
                        "[00:01] Synthetic recording note\n"))

    def test_presence_and_counts_finish_during_lifecycle_saves(self):
        for read_kind in ("presence", "counts"):
            for action in ("pause", "note", "stop", "stalled-stop", "automatic-stop"):
                with self.subTest(read_kind=read_kind, action=action):
                    self._overlap_save(read_kind, action)

    def test_snapshots_still_hide_trashed_meetings_and_ignore_idle_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = live.Hub()
            screen, closed = FakeConn(), FakeConn()
            closed.closed = True
            hub.conns.extend([screen, closed])
            for sid in ("present", "gone"):
                room = live.Room(sid, Path(tmp) / sid)
                room.members.extend([screen, closed])
                hub.rooms[sid] = room
            hub.clock = lambda: 0.0
            hub.note_edited("idle")
            hub.clock = lambda: 1000.0
            for sid in ("present", "gone"):
                hub.note_edited(sid)
            hub.resolve = lambda sid: None if sid == "gone" else (Path(tmp) / sid, 0, {})
            presence = hub.presence()
            self.assertEqual(hub.counts(), {"screens": 1, "editing": 2})
            self.assertEqual(presence["editing"], {"present": ["Demo"]})
            self.assertEqual(set(presence["editing_screens"]), {"present"})
            self.assertEqual(hub.presence()["online"], ["Demo"])

    def test_missing_or_failed_resolver_keeps_rooms_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub = live.Hub()
            screen = FakeConn()
            hub.conns.append(screen)
            room = live.Room("present", Path(tmp))
            room.members.append(screen)
            hub.rooms[room.sid] = room
            for resolve in (None, mock.Mock(side_effect=OSError("synthetic lookup failure"))):
                with self.subTest(resolve=resolve):
                    hub.resolve = resolve
                    self.assertEqual(hub.presence()["editing"], {"present": ["Demo"]})
                    self.assertEqual(hub.counts(), {"screens": 1, "editing": 1})


if __name__ == "__main__":
    unittest.main()
