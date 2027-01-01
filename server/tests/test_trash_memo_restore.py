"""Synthetic trash/restore checks using the real session manager and live handlers."""
from __future__ import annotations

import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import live, memo_lines
from realminute.recording import SessionManager, session_meeting_meta, store_optional_inputs


def messages(stream: io.BytesIO) -> list[dict]:
    data = io.BytesIO(stream.getvalue())
    result = []
    while head := data.read(2):
        size = head[1] & 0x7f
        if size == 126:
            size = struct.unpack("!H", data.read(2))[0]
        elif size == 127:
            size = struct.unpack("!Q", data.read(8))[0]
        result.append(json.loads(data.read(size)))
    return result


class TrashMemoRestoreTest(unittest.TestCase):
    def test_delete_captures_revision_from_the_removed_copy_and_keeps_legacy_callers(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(base_dir=Path(tmp))
            session = manager.create_session(title="Example deletion identity")
            sid = session.session_id
            hub, stream = live.Hub(), io.BytesIO()
            hub.conns.append(live.Conn(stream, {"id": "notice@example.com", "name": "Example notice viewer"}))
            with mock.patch.object(live, "HUB", hub):
                hub.last_summary[sid] = ("synthetic stale summary",)
                self.assertTrue(manager.delete_session(sid)["ok"])
                self.assertEqual(messages(stream)[-1]["session"], {
                    "session_id": sid, "status": "deleted", "note_revision": ""})
                restored = manager.restore_session(sid)
                revision = restored["session"]["note_revision"]
                self.assertTrue(revision)
                self.assertTrue(manager.delete_session(sid)["ok"])
                self.assertEqual(messages(stream)[-1]["session"]["note_revision"], revision)
                hub.session_removed(sid)
                self.assertEqual(messages(stream)[-1]["session"], {"session_id": sid, "status": "deleted"})

    def test_restore_revision_is_durable_rotates_again_and_write_failure_rolls_back(self):
        from realminute import recording

        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(base_dir=Path(tmp))
            session = manager.create_session(title="Example revision rollback")
            sid = session.session_id
            with mock.patch.object(live, "HUB", live.Hub()):
                self.assertTrue(manager.delete_session(sid)["ok"])
                trash = next((Path(tmp) / "_trash").glob(f"{sid}__*"))
                original = (trash / "metadata.json").read_bytes()
                write = recording.atomic_write_json

                def reject_revision(path, data):
                    if path.name == "metadata.json" and data.get("note_revision"):
                        raise OSError("synthetic revision write failure")
                    return write(path, data)

                with mock.patch.object(recording, "atomic_write_json", side_effect=reject_revision):
                    self.assertFalse(manager.restore_session(sid)["ok"])
                self.assertEqual((trash / "metadata.json").read_bytes(), original)
                self.assertFalse((Path(tmp) / sid).exists())
                self.assertIsNone(manager.get_session(sid))
                first = manager.restore_session(sid)
                self.assertTrue(first["ok"], first)
                revision = first["session"]["note_revision"]
                self.assertTrue(revision)
                manager = SessionManager(base_dir=Path(tmp))
                self.assertEqual(manager.get_session(sid).note_revision, revision)
                self.assertTrue(manager.delete_session(sid)["ok"])
                second = manager.restore_session(sid)
                self.assertTrue(second["ok"], second)
                self.assertNotEqual(second["session"]["note_revision"], revision)

    def test_restore_keeps_the_memo_files_and_leaves_an_old_room_log_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(base_dir=Path(tmp))
            session = manager.create_session(
                title="Example restored meeting", project="Example project",
                agenda="Review example progress\nAgree next steps", meeting_purpose="progress",
            )
            sid, directory = session.session_id, session.session_dir
            hub, stream = live.Hub(), io.BytesIO()
            hub.conns.append(live.Conn(stream, {"id": "viewer@example.com", "name": "Example viewer"}))
            with mock.patch.object(live, "HUB", hub):
                memo_lines.merge_outside(session, [{"id": "b1", "text": "Saved memo", "clock_ts": "",
                                                    "audio_sec": None, "source": "manual", "updated_ts": ""}])
                store_optional_inputs(session, participants_text="Example participant")
                old_log = directory / "collab" / "memo.jsonl"
                old_log.parent.mkdir(exist_ok=True)
                old_log.write_text('{"base": 0}\n{"u": "AAE="}\n', encoding="utf-8")
                files = {name: (directory / "inputs" / name).read_bytes()
                         for name in ("memo_lines.json", "memo_blocks.json")}
                self.assertTrue(manager.delete_session(sid)["ok"])
                result = manager.restore_session(sid)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["session"]["agenda"], "Review example progress\nAgree next steps")
                reloaded = SessionManager(base_dir=Path(tmp)).get_session(sid)
                self.assertEqual(session_meeting_meta(reloaded)["meeting_purpose"], "progress")
                for name, data in files.items():
                    self.assertEqual((directory / "inputs" / name).read_bytes(), data, name)
                self.assertEqual(memo_lines.read_lines(reloaded)["memo_rev"], 1)
                self.assertEqual(old_log.read_text(encoding="utf-8"), '{"base": 0}\n{"u": "AAE="}\n')
                self.assertEqual(list((directory / "collab").glob("memo-*.jsonl")), [])
                self.assertFalse(any(m["t"] == "edit.reset" for m in messages(stream)))
