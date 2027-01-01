"""Delete-then-type must not resurrect a ghost live dir (#578)."""
from __future__ import annotations

import base64
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from realminute import live
from realminute.recording import SessionManager


class FakeConn(live.Conn):
    def __init__(self):
        super().__init__(io.BytesIO(), {"id": "t@example.com", "name": "T"})
        self.sent: list[dict] = []

    def send(self, m):
        self.sent.append(m)
        return True


class DeleteEvictTest(unittest.TestCase):
    def test_deleted_minutes_edits_refused_no_ghost_restore_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            hub = live.Hub()

            def resolve(sid):
                s = mgr.get_session(sid)
                if s is None:
                    return None
                return (s.session_dir, 1, {"note_revision": s.note_revision})

            hub.resolve = resolve
            conn = FakeConn()
            with mock.patch.object(live, "HUB", hub):
                session = mgr.create_session(title="Synthetic delete-resurrect")
                sid = session.session_id
                hub.join(conn, sid)
                self.assertIn(live.room_key(sid, "minutes"), conn.rooms)
                self.assertTrue(mgr.delete_session(sid)["ok"])
                # Presence must drop immediately after delete.
                self.assertNotIn(sid, hub.presence()["editing"])
                self.assertEqual(hub.counts()["editing"], 0)
                # Typing via the live channel after delete is refused, not stored.
                update = base64.b64encode(b"hello").decode()
                hub.handle(conn, {"t": "edit.update", "sid": sid, "u": update})
                last = conn.sent[-1]
                self.assertEqual(last.get("t"), "error")
                # Direct update path (stale callback) also writes nothing.
                hub.update(conn, sid, update)
                ghost = base / sid
                self.assertFalse(ghost.exists(), "no ghost live dir may reappear")
                self.assertFalse((ghost / "collab" / "edit.jsonl").exists())
                restored = mgr.restore_session(sid)
                self.assertTrue(restored["ok"], restored)


if __name__ == "__main__":
    unittest.main()
