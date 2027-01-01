"""Restore must notify other open screens, like delete does (#597)."""
from __future__ import annotations

import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from realminute import live
from realminute.recording import SessionManager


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


class RestoreBroadcastTest(unittest.TestCase):
    def test_restore_broadcasts_a_session_notice_for_other_screens(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(base_dir=Path(tmp))
            session = manager.create_session(title="Example restored broadcast")
            sid = session.session_id
            hub, stream = live.Hub(), io.BytesIO()
            hub.conns.append(live.Conn(stream, {"id": "notice@example.com", "name": "Example notice viewer"}))
            with mock.patch.object(live, "HUB", hub):
                self.assertTrue(manager.delete_session(sid)["ok"])
                sent_before = len(messages(stream))
                restored = manager.restore_session(sid)
                self.assertTrue(restored["ok"], restored)
                notices = [
                    m for m in messages(stream)[sent_before:]
                    if m.get("t") == "session" and (m.get("session") or {}).get("session_id") == sid
                ]
                self.assertTrue(notices, "restore must broadcast a session notice like delete does")
                self.assertNotEqual(notices[-1]["session"].get("status"), "deleted")


if __name__ == "__main__":
    unittest.main()
