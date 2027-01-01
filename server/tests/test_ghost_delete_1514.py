"""Late writes to a deleted session are refused and never block its restore."""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from realminute.recording import SessionManager, SessionRetiredError


class DeletedSessionLateWriteTest(unittest.TestCase):
    def test_attachment_write_after_delete_is_refused_and_restore_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            session = mgr.create_session(title="Synthetic late attachment")
            session.append_chunk_checked(b"A" * 64, seq=0)
            sid = session.session_id
            self.assertTrue(mgr.delete_session(sid)["ok"])
            with self.assertRaises(SessionRetiredError):
                session.save_attachment_stream("data.pdf", io.BytesIO(b"x" * 100))
            self.assertFalse((base / sid).exists())
            fresh = SessionManager(base_dir=base)
            self.assertIsNone(fresh.get_session(sid))
            restored = fresh.restore_session(sid)
            self.assertTrue(restored["ok"], restored)
            self.assertEqual(fresh.get_session(sid).bytes_written, 64)

    def test_chunk_write_after_delete_is_refused_and_restore_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            session = mgr.create_session(title="Synthetic late chunk")
            sid = session.session_id
            self.assertTrue(mgr.delete_session(sid)["ok"])
            res = session.append_chunk_checked(b"B" * 64, seq=0)
            self.assertTrue(res.get("retired"), res)
            self.assertTrue(res.get("rejected"), res)
            self.assertEqual(res.get("bytes_written"), 0)
            self.assertFalse((base / sid).exists())
            restored = mgr.restore_session(sid)
            self.assertTrue(restored["ok"], restored)

    def test_memo_write_after_delete_is_refused_and_restore_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            session = mgr.create_session(title="Synthetic late memo")
            sid = session.session_id
            self.assertTrue(mgr.delete_session(sid)["ok"])
            with self.assertRaises(SessionRetiredError):
                session.save_memo_raw("late memo")
            self.assertFalse((base / sid).exists())
            restored = mgr.restore_session(sid)
            self.assertTrue(restored["ok"], restored)


if __name__ == "__main__":
    unittest.main()
