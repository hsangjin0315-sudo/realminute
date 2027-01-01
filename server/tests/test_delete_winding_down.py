"""Synthetic cancellation/deletion ownership and deferred receipt regressions."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from realminute.job import JobStore, SingleJobRunner
from realminute.recording import RecordingServer, SessionManager
import realminute.recording as recording


class TestDeletionOwnership(unittest.TestCase):
    def test_cancelled_callback_must_finish_before_delete_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(Path(tmp))
            session = manager.create_session(title="Synthetic cancellation")
            store = JobStore(Path(tmp) / "_jobs")
            runner = SingleJobRunner(store)
            manager._session_running = runner.session_running
            entered, release = threading.Event(), threading.Event()
            def factory(job_id):
                def run():
                    entered.set()
                    release.wait(5)
                    session.review_stage = "cancelled"
                    session._save_metadata()
                return run
            try:
                job, _ = runner.submit(session.session_id, "minutes", {}, factory)
                self.assertTrue(entered.wait(5))
                store.update(job["job_id"], stage="cancelled")
                result = manager.delete_session(session.session_id)
                self.assertEqual(result.get("block"), "job-winding-down")
                self.assertTrue(session.session_dir.is_dir())
            finally:
                release.set()
                runner.close()
            self.assertFalse(runner.session_running(session.session_id))
            self.assertTrue(manager.delete_session(session.session_id)["ok"])
            self.assertFalse(session.session_dir.exists())
            self.assertTrue(manager.restore_session(session.session_id)["ok"])
            self.assertIsNot(manager.get_session(session.session_id), session)

    def test_old_handles_cannot_recreate_deleted_directory_or_overwrite_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(Path(tmp))
            old = manager.create_session(title="Synthetic preserved title")
            server = RecordingServer.__new__(RecordingServer)
            self.assertTrue(manager.delete_session(old.session_id)["ok"])
            old.title = "Synthetic stale callback"
            old._save_metadata()
            server._drop_late_minutes_versions(old, set(), None)
            self.assertFalse(old.session_dir.exists())
            self.assertTrue(manager.restore_session(old.session_id)["ok"])
            restored = manager.get_session(old.session_id)
            before = restored.meta_path.read_bytes()
            old._save_metadata()
            server._drop_late_minutes_versions(old, set(), None)
            self.assertEqual(restored.meta_path.read_bytes(), before)
            self.assertEqual(restored.title, "Synthetic preserved title")

    def test_delete_waits_for_inflight_metadata_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(Path(tmp))
            session = manager.create_session(title="Synthetic save race")
            entered, release, deleted = threading.Event(), threading.Event(), threading.Event()
            original = recording.atomic_write_json
            def delayed(path, data):
                if path == session.meta_path:
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("publication was not released")
                return original(path, data)
            result = []
            with mock.patch.object(recording, "atomic_write_json", delayed):
                writer = threading.Thread(target=session._save_metadata)
                writer.start()
                self.assertTrue(entered.wait(5))
                def remove():
                    result.append(manager.delete_session(session.session_id))
                    deleted.set()
                deleter = threading.Thread(target=remove)
                deleter.start()
                self.assertFalse(deleted.wait(.05))
                release.set()
                writer.join(5)
                deleter.join(5)
                self.assertFalse(writer.is_alive())
                self.assertFalse(deleter.is_alive())
            self.assertTrue(result[0]["ok"])
            self.assertFalse(session.session_dir.exists())
            self.assertTrue(manager.restore_session(session.session_id)["ok"])


class TestLiveReceiptCounters(unittest.TestCase):
    def test_deferred_checkpoint_does_not_freeze_detail_counters(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = SessionManager(Path(tmp)).create_session(title="Synthetic receipt counters")
            session.chunks_received = 199
            session.chunk_index = {str(i): {} for i in range(199)}
            session.bytes_written = 1990
            session.assembled_seq = 199
            session._save_metadata()
            before = session.meta_path.read_bytes()
            session.chunk_index.update({str(i): {} for i in range(199, 300)})
            session.chunks_received = 300
            session.bytes_written = 3000
            session.assembled_seq = 300
            session._save_metadata(_defer_receipts=True)
            detail = session.to_dict()
            self.assertEqual(detail["received_chunks"], 300)
            self.assertEqual(detail["chunks_received"], 300)
            self.assertEqual(detail["bytes_written"], 3000)
            self.assertEqual(detail["assembled_seq"], 300)
            self.assertTrue(detail["chunk_index_partial"])
            self.assertEqual(session.meta_path.read_bytes(), before)
            self.assertEqual(len(json.loads(before)["chunk_index"]), 199)
