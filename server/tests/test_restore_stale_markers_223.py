#!/usr/bin/env python3
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import realminute.recording as rec
from realminute.recording.manager import SessionManager


def _make_stopped_session(mgr: SessionManager):
    s = mgr.create_session(title="restore probe")
    s.append_chunk_checked(b"A" * 64, seq=0)
    s.stop(duration_seconds=10.0)
    return s


class TestRestoreStaleMarkers223(unittest.TestCase):
    def test_interrupted_restore_hides_markers_and_repairs_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            s = _make_stopped_session(mgr)
            sid = s.session_id
            res = mgr.delete_session(sid)
            self.assertTrue(res.get("ok"), res)

            real_atomic = rec.atomic_write_json

            def fail_the_strip_rewrite(path, data):
                if (Path(path).name == "metadata.json"
                        and "deleted_at" not in data and "purge_after" not in data
                        and Path(path).parent == base / sid):
                    raise OSError("simulated power loss during restore rewrite")
                return real_atomic(path, data)

            with mock.patch.object(rec, "atomic_write_json",
                                   side_effect=fail_the_strip_rewrite):
                out = mgr.restore_session(sid)
            self.assertTrue(out.get("ok"), out)

            live_view = mgr.get_session(sid).to_dict()
            self.assertNotIn("deleted_at", live_view)
            self.assertNotIn("purge_after", live_view)

            mgr2 = SessionManager(base_dir=base)
            live_meta = json.loads((base / sid / "metadata.json").read_text(encoding="utf-8"))
            self.assertNotIn("deleted_at", live_meta)
            self.assertNotIn("purge_after", live_meta)
            fresh_view = mgr2.get_session(sid).to_dict()
            self.assertNotIn("deleted_at", fresh_view)
            self.assertNotIn("purge_after", fresh_view)

    def test_stale_markers_on_live_session_repaired_on_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            s = _make_stopped_session(mgr)
            sid = s.session_id

            meta_path = base / sid / "metadata.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["deleted_at"] = "2026-10-13T07:40:15"
            meta["purge_after"] = "2026-11-12T07:40:15"
            meta_path.write_text(json.dumps(meta), encoding="utf-8")

            mgr2 = SessionManager(base_dir=base)
            view = mgr2.get_session(sid).to_dict()
            self.assertNotIn("deleted_at", view)
            self.assertNotIn("purge_after", view)
            repaired = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertNotIn("deleted_at", repaired)
            self.assertNotIn("purge_after", repaired)

    def test_trash_entries_keep_their_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            s = _make_stopped_session(mgr)
            sid = s.session_id
            res = mgr.delete_session(sid)
            self.assertTrue(res.get("ok"), res)
            items = [d for d in mgr.list_trash() if d.get("session_id") == sid]
            self.assertTrue(items, "deleted session must stay listed in trash")
            self.assertIn("deleted_at", items[0])
            self.assertIn("purge_after", items[0])


if __name__ == "__main__":
    unittest.main()
