"""Portal checked-stop integration with real HTTP receipts and count declarations."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from realminute import web
from realminute.recording import RecordingServer
from test_web import _Host
from synthetic_gap_audio import synthetic_webm_chunks


HEADERS = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}


class PortalStopInterleavingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls.saved_backend = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        web._MEET_BACKEND = cls.saved_backend
        cls.tmp.cleanup()

    def request(self, path, body, *, binary=False):
        headers = {**HEADERS, "Content-Type": "application/octet-stream"} if binary else HEADERS
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            conn.request("POST", path, body=body if binary else json.dumps(body).encode(), headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def chunk(self, session, seq):
        return self.request(
            f"/api/meetings/chunk?session_id={quote(session.session_id)}&seq={seq}",
            f"synthetic audio chunk {seq}".encode(), binary=True)

    def media_chunk(self, session, seq):
        return self.request(
            f"/api/meetings/chunk?session_id={quote(session.session_id)}&seq={seq}",
            synthetic_webm_chunks()[seq], binary=True)

    def stop(self, session, total):
        return self.request("/api/meetings/stop", {
            "session_id": session.session_id, "chunk_total": total,
            "chunk_produced": total, "duration_seconds": 120.0,
        })

    def pause_after_initial_gate(self):
        """Pause input processing after the handler's actual initial chunk gate."""
        entered, release = threading.Event(), threading.Event()
        clean_info = _Host._meet_clean_info

        def pause(handler, body):
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("test did not release the early-checked stop")
            return clean_info(handler, body)

        return entered, release, mock.patch.object(_Host, "_meet_clean_info", pause)

    def test_final_stop_rejects_gap_created_by_real_http_upload_or_declaration(self):
        for interleaving in ("upload", "declaration"):
            with self.subTest(interleaving=interleaving):
                session = self.backend.session_manager.create_session(title="Demo checked portal stop")
                status, payload = self.chunk(session, 0)
                self.assertEqual(status, 200, payload)
                self.assertTrue(session.chunk_gate()["ok"])
                entered, release, patch = self.pause_after_initial_gate()
                with patch, ThreadPoolExecutor(max_workers=1) as executor:
                    pending = executor.submit(self.stop, session, 1)
                    try:
                        self.assertTrue(entered.wait(timeout=5), "stop never passed its initial gate")
                        if interleaving == "upload":
                            status, payload = self.chunk(session, 2)
                            self.assertEqual(status, 200, payload)
                            expected = [1]
                        else:
                            # A larger concurrent HTTP stop leaves a pending declaration.
                            status, payload = self.stop(session, 3)
                            self.assertEqual(status, 409, payload)
                            self.assertEqual(payload["block"], "chunk-gap")
                            expected = [1, 2]
                        self.assertEqual(session.status, "recording")
                    finally:
                        release.set()
                    status, payload = pending.result(timeout=5)
                self.assertEqual(status, 409, payload)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["block"], "chunk-gap")
                self.assertEqual(payload["missing"], expected)
                self.assertEqual(session.status, "recording")
                self.assertIsNone(session.stopped_at)
                reloaded = self.backend.session_manager._load_session_dir(session.session_dir)
                self.assertEqual(reloaded.status, "recording")
                # Feed exactly the server-generated missing list to the real receiver.
                for seq in payload["missing"]:
                    status, received = self.chunk(session, seq)
                    self.assertEqual(status, 200, received)
                status, payload = self.stop(session, 3)
                self.assertEqual(status, 200, payload)
                self.assertTrue(payload["ok"])
                self.assertEqual(session.status, "completed")

    def test_final_stop_reports_a_new_unassembled_receipt_and_allows_retransmit(self):
        session = self.backend.session_manager.create_session(title="Demo late assembly failure")
        status, payload = self.chunk(session, 0)
        self.assertEqual(status, 200, payload)
        entered, release, patch = self.pause_after_initial_gate()
        with patch, mock.patch.object(session, "_checkpoint_assembly", side_effect=OSError("demo full disk")), \
                ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.stop, session, 1)
            try:
                self.assertTrue(entered.wait(timeout=5))
                status, payload = self.chunk(session, 1)
                self.assertEqual(status, 200, payload)
            finally:
                release.set()
            status, payload = pending.result(timeout=5)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["block"], "chunk-unassembled")
        self.assertEqual(payload["unassembled"], [1])
        self.assertEqual(session.status, "recording")
        status, payload = self.chunk(session, 1)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["dedup"])
        status, payload = self.stop(session, 2)
        self.assertEqual(status, 200, payload)

    def test_gap_evidence_alone_does_not_accept_recoverable_audio(self):
        session = self.backend.session_manager.create_session(title="Demo recovery before loss")
        for seq in (0, 2):
            self.assertEqual(self.chunk(session, seq)[0], 200)
        body = {"session_id": session.session_id, "chunk_total": 3,
                "chunk_produced": 3, "send_failures": [1], "device_offline": True}
        status, payload = self.request("/api/meetings/stop", body)
        self.assertEqual(status, 409, payload)
        self.assertTrue(payload["gap_handoff"])
        self.assertEqual(session.audio_gap_ack, {})
        self.assertEqual(session.recording_issues, [])
        for seq in payload["missing"]:
            self.assertEqual(self.chunk(session, seq)[0], 200)
        self.assertEqual(self.request("/api/meetings/stop", body)[0], 200)
        self.assertEqual(session.recording_issues, [])

    def test_explicit_missing_audio_is_ordered_durable_and_stop_is_idempotent(self):
        session = self.backend.session_manager.create_session(title="Demo explicit missing audio")
        for seq in (0, 2, 3):
            self.assertEqual(self.media_chunk(session, seq)[0], 200)
        body = {"session_id": session.session_id, "chunk_total": 4,
                "chunk_produced": 4, "duration_seconds": 120.0,
                "unrecoverable_chunks": [1], "device_offline": True,
                "agenda": "Demo repair schedule", "meeting_purpose": "progress"}
        status, payload = self.request("/api/meetings/stop", body)
        self.assertEqual(status, 200, payload)
        expected = b"".join(synthetic_webm_chunks()[seq] for seq in (0, 2, 3))
        self.assertEqual(session.effective_audio_path().read_bytes(), expected)
        self.assertEqual(session.audio_path.read_bytes(), synthetic_webm_chunks()[0])
        self.assertTrue(session.verify_effective_audio()["ok"])
        issue = session.recording_issues[0]
        self.assertEqual(issue["ranges"], [["00:00:01", "00:00:02"]])
        self.assertIn("네트워크", issue["detail"])
        stopped_at, ack = session.stopped_at, dict(session.audio_gap_ack)
        body.pop("unrecoverable_chunks")
        body.pop("device_offline")
        status, payload = self.request("/api/meetings/stop", body)
        self.assertEqual(status, 200, payload)
        self.assertEqual(session.stopped_at, stopped_at)
        self.assertEqual(session.audio_gap_ack, ack)
        self.assertEqual(session.recording_issues, [issue])
        reloaded = self.backend.session_manager._load_session_dir(session.session_dir)
        self.assertEqual(reloaded.audio_gap_ack, ack)
        self.assertEqual(reloaded.recording_issues, [issue])
        self.assertEqual(reloaded.agenda, "Demo repair schedule")
        self.assertEqual(reloaded.meeting_purpose, "progress")
        self.assertEqual(reloaded.effective_audio_path().read_bytes(), expected)
        self.assertEqual(self.media_chunk(session, 1)[0], 200)
        self.assertEqual(session.effective_audio_path().read_bytes(), b"".join(
            synthetic_webm_chunks()[seq] for seq in range(4)))
        self.assertEqual(session.recording_issues[0]["outcome"], "fixed")

    def test_a_subset_report_and_unassembled_receipts_never_authorize_loss(self):
        session = self.backend.session_manager.create_session(title="Demo partial inventory")
        for seq in (0, 2, 4):
            self.assertEqual(self.chunk(session, seq)[0], 200)
        body = {"session_id": session.session_id, "chunk_total": 5,
                "chunk_produced": 5, "unrecoverable_chunks": [1]}
        status, payload = self.request("/api/meetings/stop", body)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["missing"], [3])
        self.assertEqual(session.audio_gap_ack, {})
        broken = self.backend.session_manager.create_session(title="Demo unassembled receipt")
        with mock.patch.object(broken, "_checkpoint_assembly", side_effect=OSError("demo disk full")):
            for seq in (0, 2):
                self.assertEqual(self.chunk(broken, seq)[0], 200)
            body.update(session_id=broken.session_id, chunk_total=3, chunk_produced=3,
                        unrecoverable_chunks=[0, 1, 2])
            status, payload = self.request("/api/meetings/stop", body)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["block"], "chunk-unassembled")
        self.assertEqual(broken.audio_gap_ack, {})
        self.assertEqual(broken.status, "recording")

    def test_acceptance_checks_missing_audio_beyond_the_recovery_response_cap(self):
        session = self.backend.session_manager.create_session(title="Demo capped recovery response")
        self.assertEqual(self.chunk(session, 0)[0], 200)
        status, payload = self.request("/api/meetings/stop", {
            "session_id": session.session_id, "chunk_total": 250, "chunk_produced": 250,
            "unrecoverable_chunks": list(range(1, 201)),
        })
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["missing"], list(range(201, 250)))
        self.assertEqual(session.audio_gap_ack, {})

    def test_a_received_part_after_a_hole_cannot_be_laundered_as_missing(self):
        session = self.backend.session_manager.create_session(title="Demo retained receipt bytes")
        for seq in (0, 2):
            self.assertEqual(self.chunk(session, seq)[0], 200)
        session._chunk_part_path(2).unlink()
        status, payload = self.request("/api/meetings/stop", {
            "session_id": session.session_id, "chunk_total": 3, "chunk_produced": 3,
            "unrecoverable_chunks": [1, 2],
        })
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["block"], "chunk-unassembled")
        self.assertEqual(payload["unassembled"], [2])
        self.assertEqual(session.audio_gap_ack, {})

    def test_missing_initialization_is_classified_and_bad_inventory_types_are_rejected(self):
        session = self.backend.session_manager.create_session(title="Demo missing first chunk")
        for seq in (1, 2):
            self.assertEqual(self.media_chunk(session, seq)[0], 200)
        body = {"session_id": session.session_id, "chunk_total": 3, "chunk_produced": 3}
        for invalid in ([True], ["0"], None, "0", [-1]):
            status, payload = self.request("/api/meetings/stop", {**body, "unrecoverable_chunks": invalid})
            self.assertEqual(status, 400, payload)
            self.assertEqual(session.audio_gap_ack, {})
        status, payload = self.request("/api/meetings/stop", {**body, "unrecoverable_chunks": [0]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(session.audio_gap_ack["missing"], [0])
        self.assertEqual(session.status, "completed")
        self.assertTrue(session.verify_effective_audio()["ok"])
        self.assertEqual(session.recording_issues[0]["outcome"], "partial")
        self.assertTrue(session.recording_issues[0]["detail"].startswith("녹음되지 않은 구간: 앞 1초."))
        self.assertEqual(self.media_chunk(session, 0)[0], 200)
        status, payload = self.request("/api/meetings/stop", body)
        self.assertEqual(status, 200, payload)
        self.assertEqual(session.recording_issues[0]["outcome"], "fixed")
        self.assertEqual(session.audio_path.read_bytes(), b"".join(synthetic_webm_chunks()[:3]))

    def test_auto_and_stalled_stops_wait_for_device_inventory(self):
        import datetime
        for policy in ("auto", "stalled"):
            with self.subTest(policy=policy):
                session = self.backend.session_manager.create_session(title="Demo device confirmation")
                session.recording_source = "portal_recording"
                for seq in (0, 2):
                    self.assertEqual(self.media_chunk(session, seq)[0], 200)
                past = datetime.datetime.now() - datetime.timedelta(seconds=120)
                session.recording_started_at = past.isoformat()
                session.last_audio_at = past.isoformat()
                if policy == "auto":
                    with mock.patch("realminute.recording.RECORDING_AUTO_STOP_SEC", 5):
                        self.assertTrue(session.auto_stop_if_overdue())
                else:
                    with mock.patch("realminute.recording.RECORDING_STALL_SEC", 5):
                        self.assertTrue(session.stop_stalled())
                self.assertEqual(session.audio_gap_ack, {})
                self.assertEqual(self.stop(session, 3)[0], 409)
                self.assertEqual(session.audio_gap_ack, {})
                status, payload = self.request("/api/meetings/stop", {
                    "session_id": session.session_id, "chunk_total": 3, "chunk_produced": 3,
                    "unrecoverable_chunks": [1],
                })
                self.assertEqual(status, 200, payload)
                self.assertEqual(session.expected_source, "client")
                self.assertEqual(session.audio_gap_ack["missing"], [1])

    def test_auto_stalled_gap_stop_retries_first_publication_failure(self):
        import datetime
        for policy in ("auto", "stalled"):
            for restart in (False, True):
                for boundary in ("copy", "issue"):
                    with self.subTest(policy=policy, restart=restart, boundary=boundary):
                        mgr = self.backend.session_manager
                        session = mgr.create_session(title="Demo interrupted portal gap publication")
                        sid = session.session_id
                        media = synthetic_webm_chunks(3)
                        for seq in (0, 2):
                            status, payload = self.request(
                                f"/api/meetings/chunk?session_id={quote(sid)}&seq={seq}",
                                media[seq], binary=True)
                            self.assertEqual(status, 200, payload)
                        session.recording_source = "portal_recording"
                        past = datetime.datetime.now() - datetime.timedelta(seconds=120)
                        session.recording_started_at = past.isoformat()
                        session.last_audio_at = past.isoformat()
                        if policy == "auto":
                            with mock.patch("realminute.recording.RECORDING_AUTO_STOP_SEC", 5):
                                self.assertTrue(session.auto_stop_if_overdue())
                        else:
                            with mock.patch("realminute.recording.RECORDING_STALL_SEC", 5):
                                self.assertTrue(session.stop_stalled())
                        self.assertEqual(session.status, "completed")
                        first_stop = (session.stopped_at, session.duration_seconds, session.stop_reason)
                        self.assertEqual(session.expected_source, "auto")
                        body = {"session_id": sid, "chunk_total": 3, "chunk_produced": 3,
                                "duration_seconds": 120.0, "unrecoverable_chunks": [1]}
                        gap_path = session.gap_audio_path
                        replace = Path.replace
                        add_issue = session._add_recording_issue_locked
                        failed = False

                        def replace_once(path, target):
                            nonlocal failed
                            if boundary == "copy" and Path(target) == gap_path and not failed:
                                failed = True
                                raise OSError("Demo gap copy publication failure")
                            return replace(path, target)

                        def issue_once(*args, **kwargs):
                            nonlocal failed
                            if boundary == "issue" and not failed:
                                failed = True
                                raise OSError("Demo interruption after gap copy snapshot")
                            return add_issue(*args, **kwargs)

                        with mock.patch.object(Path, "replace", replace_once), \
                                mock.patch.object(session, "_add_recording_issue_locked", issue_once):
                            status, payload = self.request("/api/meetings/stop", body)
                            self.assertEqual(status, 500, payload)
                            self.assertFalse(payload["ok"])
                            self.assertEqual(payload["block"], "internal-error")
                            self.assertTrue(failed)
                            self.assertEqual(session.stop_reason, "auto")
                            self.assertEqual((session.stopped_at, session.duration_seconds, session.stop_reason), first_stop)
                            self.assertEqual(session.expected_source, "client")
                            self.assertEqual(session.recording_issues, [])
                            meta = json.loads(session.meta_path.read_text())
                            self.assertEqual(meta["recording_issues"], [])
                            self.assertEqual(meta["stop_reason"], "auto")
                            self.assertEqual((meta["stopped_at"], meta["duration_seconds"], meta["stop_reason"]),
                                             (first_stop[0].isoformat(), *first_stop[1:]))
                            self.assertEqual(session.audio_path.read_bytes(), media[0])
                            self.assertEqual(session._chunk_part_path(2).read_bytes(), media[2])
                            if boundary == "copy":
                                self.assertEqual(session.audio_gap_ack, {})
                                self.assertEqual(meta["audio_gap_ack"], {})
                                self.assertFalse(gap_path.exists())
                            else:
                                self.assertEqual(meta["audio_gap_ack"]["missing"], [1])
                                self.assertEqual(gap_path.read_bytes(), media[0] + media[2])
                            if restart:
                                session = mgr._load_session_dir(session.session_dir)
                                self.assertIsNotNone(session)
                                mgr.sessions[sid] = session
                            status, payload = self.request("/api/meetings/stop", body)
                        self.assertEqual(status, 200, payload)
                        self.assertEqual((session.stopped_at, session.duration_seconds, session.stop_reason), first_stop)
                        first_ack = dict(session.audio_gap_ack)
                        self.assertIsNone(object.__new__(_Host)._meet_transcribe_blocked(session))
                        self.assertEqual(session.effective_audio_path().read_bytes(), media[0] + media[2])
                        self.assertEqual(session.recording_issues[0]["kind"], "audio_gap")
                        self.assertEqual(session.recording_issues[0]["outcome"], "partial")
                        self.assertEqual(session.recording_issues[0]["ranges"], [["00:00:01", "00:00:02"]])
                        stopped_at, issues = session.stopped_at, list(session.recording_issues)
                        session = mgr._load_session_dir(session.session_dir)
                        self.assertIsNotNone(session)
                        mgr.sessions[sid] = session
                        self.assertEqual((session.stopped_at, session.duration_seconds, session.stop_reason), first_stop)
                        self.assertEqual(session.audio_gap_ack, first_ack)
                        status, payload = self.request("/api/meetings/stop", body)
                        self.assertEqual(status, 200, payload)
                        self.assertEqual(session.stopped_at, stopped_at)
                        self.assertEqual((session.stopped_at, session.duration_seconds, session.stop_reason), first_stop)
                        self.assertEqual(session.audio_gap_ack, first_ack)
                        self.assertEqual(session.recording_issues, issues)
                        meta = json.loads(session.meta_path.read_text())
                        self.assertEqual(meta["stopped_at"], stopped_at.isoformat())
                        self.assertEqual(meta["recording_issues"], issues)
                        self.assertEqual(meta["audio_gap_ack"]["media_sha256"],
                                         meta["audio_gap_ack"]["audio_sha256"])
                        self.assertTrue(session.verify_effective_audio()["ok"])

    def test_late_gap_publication_failure_is_repaired_by_the_same_stop(self):
        for restart in (False, True):
            for boundary in ("copy", "issue"):
                with self.subTest(restart=restart, boundary=boundary):
                    mgr = self.backend.session_manager
                    session = mgr.create_session(title="Demo late portal gap stop recovery")
                    sid = session.session_id
                    media = synthetic_webm_chunks(3)
                    for seq in (0, 2):
                        status, payload = self.request(
                            f"/api/meetings/chunk?session_id={quote(sid)}&seq={seq}",
                            media[seq], binary=True)
                        self.assertEqual(status, 200, payload)
                    body = {"session_id": sid, "chunk_total": 3, "chunk_produced": 3,
                            "duration_seconds": 120.0, "unrecoverable_chunks": [1]}
                    status, payload = self.request("/api/meetings/stop", body)
                    self.assertEqual(status, 200, payload)
                    stopped_at, duration = session.stopped_at, session.duration_seconds
                    gap_path = session.gap_audio_path
                    replace = Path.replace
                    add_issue = session._add_recording_issue_locked
                    failed = False

                    def replace_once(path, target):
                        nonlocal failed
                        if boundary == "copy" and Path(target) == gap_path and not failed:
                            failed = True
                            raise OSError("Demo late portal gap publication failure")
                        return replace(path, target)

                    def issue_once(*args, **kwargs):
                        nonlocal failed
                        if boundary == "issue" and kwargs.get("outcome") == "fixed" and not failed:
                            failed = True
                            raise OSError("Demo interruption after late portal gap publication")
                        return add_issue(*args, **kwargs)

                    def unpublished_on_reload(path, target):
                        if Path(target) == gap_path:
                            raise OSError("Demo publication still unavailable during reload")
                        return replace(path, target)

                    with mock.patch.object(Path, "replace", replace_once), \
                            mock.patch.object(session, "_add_recording_issue_locked", issue_once):
                        status, payload = self.request(
                            f"/api/meetings/chunk?session_id={quote(sid)}&seq=1", media[1], binary=True)
                        self.assertEqual(status, 500, payload)
                        self.assertFalse(payload["ok"])
                        self.assertEqual(payload["block"], "internal-error")
                        self.assertTrue(failed)
                        self.assertEqual(len(session.chunk_index), 3)
                        self.assertEqual(session.audio_path.read_bytes(), b"".join(media))
                        self.assertEqual(session.recording_issues[0]["outcome"], "partial")
                        meta = json.loads(session.meta_path.read_text())
                        self.assertEqual(len(meta["chunk_index"]), 3)
                        self.assertEqual(meta["audio_gap_ack"]["receipt_count"], 2)
                        if boundary == "copy":
                            self.assertFalse(session.verify_effective_audio()["ok"])
                            self.assertEqual(gap_path.read_bytes(), media[0] + media[2])
                            # An unsuccessful duplicate repair cannot acknowledge the upload.
                            with mock.patch.object(Path, "replace", unpublished_on_reload):
                                status, payload = self.request(
                                    f"/api/meetings/chunk?session_id={quote(sid)}&seq=1", media[1], binary=True)
                            self.assertEqual(status, 409, payload)
                            self.assertFalse(payload["ok"])
                            self.assertEqual(payload["block"], "gap-unverified")
                        else:
                            self.assertTrue(session.verify_effective_audio()["ok"])
                            self.assertEqual(gap_path.read_bytes(), b"".join(media))
                        if restart:
                            with mock.patch.object(Path, "replace", unpublished_on_reload):
                                session = mgr._load_session_dir(session.session_dir)
                            self.assertIsNotNone(session)
                            mgr.sessions[sid] = session
                            self.assertFalse(session.verify_effective_audio()["ok"])
                        # No successful chunk resend: the unchanged stop repairs the copy.
                        status, payload = self.request("/api/meetings/stop", body)
                    self.assertEqual(status, 200, payload)
                    self.assertIsNone(object.__new__(_Host)._meet_transcribe_blocked(session))
                    self.assertEqual(session.effective_audio_path().read_bytes(), b"".join(media))
                    self.assertEqual(session.recording_issues[0]["outcome"], "fixed")
                    self.assertEqual(session.stopped_at, stopped_at)
                    self.assertEqual(session.duration_seconds, duration)
                    issues = list(session.recording_issues)
                    session = mgr._load_session_dir(session.session_dir)
                    self.assertIsNotNone(session)
                    mgr.sessions[sid] = session
                    status, payload = self.request("/api/meetings/stop", body)
                    self.assertEqual(status, 200, payload)
                    self.assertEqual(session.stopped_at, stopped_at)
                    self.assertEqual(session.duration_seconds, duration)
                    self.assertEqual(session.recording_issues, issues)
                    meta = json.loads(session.meta_path.read_text())
                    self.assertEqual(meta["audio_gap_ack"]["receipt_count"], 3)
                    self.assertEqual(meta["audio_gap_ack"]["audio_sha256"],
                                     meta["audio_gap_ack"]["media_sha256"])
                    self.assertEqual(meta["stopped_at"], stopped_at.isoformat())
                    self.assertEqual(meta["recording_issues"], issues)

                    session.audio_gap_ack["frozen"] = True
                    gap_path.unlink()
                    status, payload = self.request("/api/meetings/stop", body)
                    self.assertEqual(status, 409, payload)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["block"], "gap-unverified")
                    self.assertFalse(gap_path.exists())
                    self.assertEqual(session.stopped_at, stopped_at)
                    self.assertEqual(session.duration_seconds, duration)

    def test_late_fill_closes_when_transcription_starts_and_missing_copy_blocks(self):
        session = self.backend.session_manager.create_session(title="Demo late fill window")
        for seq in (0, 2, 4):
            self.assertEqual(self.media_chunk(session, seq)[0], 200)
        status, payload = self.request("/api/meetings/stop", {
            "session_id": session.session_id, "chunk_total": 5, "chunk_produced": 5,
            "unrecoverable_chunks": [1, 3],
        })
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.media_chunk(session, 1)[0], 200)
        before = session.effective_audio_path().read_bytes()
        session.transcribe_status = "transcribing"
        self.assertEqual(self.media_chunk(session, 3)[0], 409)
        self.assertEqual(session.effective_audio_path().read_bytes(), before)
        session.transcribe_status = "idle"
        session.audio_gap_ack["frozen"] = True
        self.assertEqual(self.media_chunk(session, 3)[0], 409)
        session.gap_audio_path.unlink()
        self.assertFalse(session.verify_effective_audio()["ok"])
        probe = object.__new__(_Host)
        self.assertEqual(probe._meet_transcribe_blocked(session)["block"], "gap-unverified")

    def test_late_fill_retries_publication_after_its_receipt_was_already_saved(self):
        session = self.backend.session_manager.create_session(title="Demo late publication retry")
        for seq in (0, 2):
            self.assertEqual(self.media_chunk(session, seq)[0], 200)
        status, payload = self.request("/api/meetings/stop", {
            "session_id": session.session_id, "chunk_total": 3, "chunk_produced": 3,
            "unrecoverable_chunks": [1],
        })
        self.assertEqual(status, 200, payload)
        # Model interruption after receipt persistence but before copy publication.
        with mock.patch.object(session, "_refresh_gap_audio"):
            self.assertEqual(self.media_chunk(session, 1)[0], 200)
        self.assertFalse(session.verify_effective_audio()["ok"])
        status, payload = self.media_chunk(session, 1)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["dedup"])
        self.assertTrue(session.verify_effective_audio()["ok"])
        self.assertEqual(session.effective_audio_path().read_bytes(), b"".join(
            synthetic_webm_chunks()[seq] for seq in range(3)))

    def test_final_gap_acceptance_rechecks_a_larger_concurrent_http_declaration(self):
        session = self.backend.session_manager.create_session(title="Demo accepted gap race")
        for seq in (0, 2):
            self.assertEqual(self.chunk(session, seq)[0], 200)
        body = {"session_id": session.session_id, "chunk_total": 3,
                "chunk_produced": 3, "unrecoverable_chunks": [1]}
        entered, release, patch = self.pause_after_initial_gate()
        with patch, ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.request, "/api/meetings/stop", body)
            try:
                self.assertTrue(entered.wait(timeout=5))
                self.assertEqual(self.stop(session, 5)[0], 409)
            finally:
                release.set()
            status, payload = pending.result(timeout=5)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["missing"], [3, 4])
        self.assertEqual(session.audio_gap_ack, {})
        self.assertEqual(session.status, "recording")

    def test_final_checked_stop_preserves_surviving_audio_policy_after_automatic_stop(self):
        session = self.backend.session_manager.create_session(title="Demo damaged automatic stop")
        status, payload = self.chunk(session, 0)
        self.assertEqual(status, 200, payload)
        self.assertTrue(session._stop_without_client())
        self.assertEqual(session.stop_reason, "auto")
        session.audio_path.write_bytes(b"demo")
        status, payload = self.chunk(session, 1)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["block"], "audio-damaged")
        status, payload = self.stop(session, 3)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["audio_damaged"])
        self.assertEqual(session.status, "completed")


if __name__ == "__main__":
    unittest.main()
