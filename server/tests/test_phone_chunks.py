import hashlib
import io
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPMessage
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlparse

import test_personal_devices_segments as segments
import test_phone_web as phone
from realminute import live, web
from realminute.personal_devices import WEB_COOKIE
from realminute.recording import SessionManager
from realminute.solo import PhoneHandler
from realminute.solo_phone import web_dispatch


class PhoneChunkTests(unittest.TestCase):
    _open = phone.WebSessionLifetimeTests._open

    def setUp(self):
        phone.WebSessionLifetimeTests.setUp(self)
        self.cookie = self._open()[1]
        manager = SessionManager(self.devices.data / "recordings")
        self.backend = SimpleNamespace(session_manager=manager)
        self.session = manager.create_session(title="Synthetic", mime_type="audio/wav")
        self.parts = segments.slice_chunks(b"".join(segments.make_pcm_seconds(1, seed) for seed in (44, 45, 46)))
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.worker.shutdown)
        self.assertEqual(self.submit(0)[0], 200)

    def submit(self, seq, *, after_read=None, before_reply=None, data=None):
        data = self.parts[seq] if data is None else data
        handler = object.__new__(PhoneHandler)
        handler.app = SimpleNamespace(devices=self.devices, backend=self.backend, sign_in_pending=False)
        handler.command = "POST"
        handler.path = f"/api/meetings/chunk?session_id={self.session.session_id}&seq={seq}"
        handler.headers = HTTPMessage()
        handler.headers["Cookie"] = f"{WEB_COOKIE}={self.cookie}"
        handler.headers["Content-Length"] = str(len(data))
        handler.rfile = io.BytesIO(data)
        handler._meet_backend_or_503 = lambda: self.backend
        handler._meet_write_allowed = lambda: True
        handler.read_targets, handler.audio_target = {}, None
        read, send = handler._meet_read_body, handler._meet_write_bytes

        def receive(limit):
            body = read(limit)
            if after_read:
                self.worker.submit(after_read).result(timeout=5)
            return body

        def reply(status, *args, **kwargs):
            if before_reply and status == 200:
                self.worker.submit(before_reply).result(timeout=5)
            send(status, *args, **kwargs)

        handler._meet_read_body, handler._meet_write_bytes = receive, reply
        with mock.patch.object(web, "_ACCESS", False), mock.patch.object(
                web.MeetingsHandlerMixin, "_meet_write_bytes") as output:
            web_dispatch(handler, urlparse(handler.path))
        output.assert_called_once()
        status, _, body, *_ = output.call_args.args
        return status, json.loads(body)

    def snapshot(self):
        s = self.session
        files = [s.audio_path, s.meta_path, *s.chunk_parts_dir.iterdir()]
        return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in files}, dict(s.chunk_index)

    def revoke(self):
        self.assertTrue(self.devices.revoke_device(self.device_id))

    def disable(self):
        self.devices.set_listener_enabled(False)

    def check_order(self, change, saved):
        before = self.snapshot()
        status, result = self.submit(1, before_reply=change) if saved else self.submit(1, after_read=change)
        if saved:
            self.assertEqual((status, result["ok"], result.get("dedup")), (200, True, False))
            self.assertEqual((result["bytes_written"], result["chunks_received"]), (64044, 2))
            self.assertEqual(self.session.audio_path.read_bytes(), b"".join(self.parts[:2]))
        else:
            self.assertEqual(status, 401)
            self.assertEqual(self.snapshot(), before, "refused chunk changed storage")
        after = self.snapshot()
        self.assertEqual(self.submit(2)[0], 401)
        self.assertEqual(self.snapshot(), after)
        if change == self.disable:
            self.devices.set_listener_enabled(True)
            self.cookie = self._open()[1]
            self.assertEqual(self.submit(1)[1]["dedup"], saved)
            self.assertEqual(self.submit(1, data=self.parts[2])[0], 409)
            self.assertEqual(self.submit(2)[0], 200)
            self.assertEqual(self.session.audio_path.read_bytes(), b"".join(self.parts))
            self.assertEqual(json.loads(self.session.assembly_journal_path.read_bytes()), {"seq": 3, "bytes": 96044})

    def test_revoke_before_save(self):
        self.check_order(self.revoke, False)

    def test_disable_before_save(self):
        self.check_order(self.disable, False)

    def test_revoke_after_save(self):
        self.check_order(self.revoke, True)

    def test_disable_after_save(self):
        self.check_order(self.disable, True)

    def test_failed_part_write_retries_once_and_survives_restart(self):
        before = self.snapshot()
        with mock.patch("realminute.recording.session.write_session_bytes", side_effect=OSError):
            self.assertEqual(self.submit(1)[0], 500)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.submit(1, before_reply=self.disable)[1]["dedup"], False)
        self.backend.session_manager = SessionManager(self.devices.data / "recordings")
        self.session = self.backend.session_manager.get_session_for_write(self.session.session_id)
        self.devices.close()
        self.devices = phone.PersonalDevices(self.devices.data, self.backend, clock=lambda: self.now)
        self.addCleanup(self.devices.close)
        self.assertFalse(self.devices.listener_enabled)
        self.assertEqual(self.submit(1)[0], 401)
        self.devices.set_listener_enabled(True)
        self.cookie = self._open()[1]
        status, reply = self.submit(1)
        self.assertEqual((status, reply["dedup"], reply["chunks_received"]), (200, True, 2))
        self.assertEqual(self.session.audio_path.read_bytes(), b"".join(self.parts[:2]))

    def test_replaced_generation_cannot_save(self):
        before = self.snapshot()
        self.assertEqual(self.submit(1, after_read=self._open)[0], 401)
        self.assertEqual(self.snapshot(), before)

    def test_kept_on_pc_during_upload(self):
        before = self.snapshot()
        self.assertEqual(self.submit(1, after_read=lambda: self.devices.private.add(self.session.session_id))[0], 404)
        self.assertEqual(self.snapshot(), before)

    def test_revoked_phone_cannot_restore_a_missing_part_after_auto_stop(self):
        self.assertEqual(self.submit(2)[0], 200)
        self.assertTrue(self.session._stop_without_client())
        self.session._chunk_part_path(2).rename(self.devices.data / "held")
        before = self.snapshot()
        self.assertEqual(self.submit(2, after_read=self.revoke)[0], 401)
        self.assertEqual(self.snapshot(), before)

    def test_auto_stopped_duplicate_acknowledged_before_disable(self):
        self.assertTrue(self.session._stop_without_client())
        status, result = self.submit(0, before_reply=self.disable)
        self.assertEqual((status, result.get("dedup"), result.get("chunks_received")), (200, True, 1))

    def test_management_waits_for_storage_but_not_live_delivery(self):
        def held():
            free = self.devices.lock.acquire(blocking=False)
            if free:
                self.devices.lock.release()
            return not free, self.session._lock.locked()

        store = self.session._store_chunk_part
        during_store, during_live = [], []

        def save(*args):
            during_store.append(self.worker.submit(held).result(timeout=5))
            store(*args)

        def notify(summary):
            during_live.append(self.worker.submit(held).result(timeout=5))

        with mock.patch.object(self.session, "_store_chunk_part", save), mock.patch.object(
                live.HUB, "session_changed", notify):
            self.assertEqual(self.submit(1)[0], 200)
        self.assertEqual(during_store, [(True, True)])
        self.assertEqual(during_live, [(False, False)])
