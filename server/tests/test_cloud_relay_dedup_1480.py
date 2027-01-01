from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from realminute import info_cas, meeting_info, recording
from realminute.intake import Puller
from realminute.recording import SessionManager

import test_intake
import test_web


class _Server(unittest.TestCase):
    setUpClass = test_web.WebSmokeTest.__dict__["setUpClass"]
    tearDownClass = test_web.WebSmokeTest.__dict__["tearDownClass"]
    request = test_web.WebSmokeTest.request


class CloudRelayDedup1480Test(_Server):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = test_intake.FakeIntake()
        self.puller = Puller(test_intake.INTAKE, "pull-token",
                             f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None)
        self.start = {"title": "Relay demo", "speech_language": "ko", "mime_type": "audio/webm"}

    def tearDown(self):
        self.state.cleanup()

    def _post_start(self, body):
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        return self.request("POST", "/api/meetings/start", json.dumps(body).encode(), headers)

    def test_restart_before_progress_save_resumes_the_same_session(self):
        item = "rec-1480-dup01"
        mgr = self.backend.session_manager
        before = set(mgr.sessions)
        self.fake.record(item, self.start)
        self.fake.piece(item, 0, b"RIFF" + b"\x00" * 20)
        self.fake.seal_recording(item, {"after": "stop", "duration_seconds": 1.0, "stop": {}})
        real_save = Puller._save_state

        def crash_once(self, item_id, state):
            Puller._save_state = real_save
            raise OSError("simulated puller crash after server created the session")

        Puller._save_state = crash_once
        try:
            first = self.puller.pull_once()
        finally:
            Puller._save_state = real_save
        self.assertEqual(first[0]["outcome"], "retry")
        self.assertEqual(self.puller._load_state(item), {})
        created = set(mgr.sessions) - before
        self.assertEqual(len(created), 1)
        first_sid = created.pop()
        restarted = Puller(test_intake.INTAKE, "pull-token", self.puller.backend,
                           Path(self.state.name), http=self.fake, log=lambda _m: None)
        second = restarted.pull_once()
        self.assertEqual(second, [{"id": item, "outcome": "done", "session_id": first_sid}])
        self.assertEqual(set(mgr.sessions) - before, {first_sid})

    def test_same_relay_item_twice_returns_the_same_session(self):
        mgr = self.backend.session_manager
        before = set(mgr.sessions)
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        body = json.dumps({"title": "Relay demo", "relay": "cloud",
                           "relay_item": "rec-1480-dup02"}).encode()
        first_status, first_raw = self.request("POST", "/api/meetings/start", body, headers)
        self.assertEqual(first_status, 200, first_raw)
        second_status, second_raw = self.request("POST", "/api/meetings/start", body, headers)
        self.assertEqual(second_status, 200, second_raw)
        first_sid = json.loads(first_raw)["session_id"]
        self.assertEqual(json.loads(second_raw)["session_id"], first_sid)
        self.assertEqual(set(mgr.sessions) - before, {first_sid})

    def test_reused_session_keeps_edited_inputs(self):
        mgr = self.backend.session_manager
        before = set(mgr.sessions)
        item = "rec-1480-dup03"
        first_body = {"title": "Relay demo", "relay": "cloud", "relay_item": item,
                      "participants_text": "그린시티재단: 박서연",
                      "speaker_mapping": "S1 = Demo Kim"}
        first_status, first_raw = self._post_start(first_body)
        self.assertEqual(first_status, 200, first_raw)
        first_sid = json.loads(first_raw)["session_id"]
        session = mgr.get_session(first_sid)
        session.save_participants_text("그린시티재단: 최민준")
        session.save_speaker_mapping("S1 = Edited Name")
        second_status, second_raw = self._post_start(first_body)
        self.assertEqual(second_status, 200, second_raw)
        self.assertEqual(json.loads(second_raw)["session_id"], first_sid)
        self.assertEqual(set(mgr.sessions) - before, {first_sid})
        kept = mgr.get_session(first_sid)
        self.assertEqual(kept.participants_raw_path.read_text(encoding="utf-8"), "그린시티재단: 최민준")
        self.assertEqual(kept.speaker_mapping_path.read_text(encoding="utf-8"), "S1 = Edited Name")

    def test_reused_session_fills_missing_inputs(self):
        mgr = self.backend.session_manager
        before = set(mgr.sessions)
        item = "rec-1480-dup04"
        first_body = {"title": "Relay demo", "relay": "cloud", "relay_item": item,
                      "participants_text": "그린시티재단: 박서연"}
        first_status, first_raw = self._post_start(first_body)
        self.assertEqual(first_status, 200, first_raw)
        first_sid = json.loads(first_raw)["session_id"]
        session = mgr.get_session(first_sid)
        self.assertEqual(session.participants_raw_path.read_text(encoding="utf-8"), "그린시티재단: 박서연")
        self.assertFalse(session.speaker_mapping_path.is_file())
        second_body = {"title": "Relay demo", "relay": "cloud", "relay_item": item,
                       "participants_text": "그린시티재단: 박서연",
                       "speaker_mapping": "S1 = Demo Kim"}
        second_status, second_raw = self._post_start(second_body)
        self.assertEqual(second_status, 200, second_raw)
        self.assertEqual(json.loads(second_raw)["session_id"], first_sid)
        self.assertEqual(set(mgr.sessions) - before, {first_sid})
        kept = mgr.get_session(first_sid)
        self.assertEqual(kept.participants_raw_path.read_text(encoding="utf-8"), "그린시티재단: 박서연")
        self.assertEqual(kept.speaker_mapping_path.read_text(encoding="utf-8"), "S1 = Demo Kim")

    def _post_memo(self, session, fields):
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json",
                   "X-Meeting-Revision": session.note_revision}
        return self.request("POST", "/api/meetings/memo",
                            json.dumps({"session_id": session.session_id, **fields}).encode(), headers)

    def _start_with_inputs(self, item):
        body = {**self.start, "relay": "cloud", "relay_item": item,
                "participants_text": "Demo Org: Demo Member",
                "speaker_mapping": "spk_1 = Demo Speaker"}
        status, raw = self._post_start(body)
        self.assertEqual(status, 200, raw)
        return body, self.backend.session_manager.get_session(json.loads(raw)["session_id"])

    def _assert_inputs(self, session, expected):
        paths = {"participants_text": session.participants_raw_path,
                 "speaker_mapping": session.speaker_mapping_path}
        for field, value in expected.items():
            if value is None:
                self.assertFalse(paths[field].exists(), field)
            else:
                self.assertEqual(paths[field].read_bytes(), value, field)

    def _assert_retry_after_reload(self, body, session, expected):
        manager = SessionManager(base_dir=self.backend.session_manager.base_dir)
        before = set(manager.sessions)
        metadata_before = json.loads(session.meta_path.read_bytes())
        with mock.patch.object(self.backend, "session_manager", manager):
            for _ in range(2):
                status, raw = self._post_start(body)
                self.assertEqual(status, 200, raw)
                self.assertEqual(json.loads(raw)["session_id"], session.session_id)
                self.assertEqual(set(manager.sessions), before)
                self._assert_inputs(manager.get_session(session.session_id), expected)
        reloaded = SessionManager(base_dir=manager.base_dir).get_session(session.session_id)
        self._assert_inputs(reloaded, expected)
        metadata_after = json.loads(reloaded.meta_path.read_bytes())
        for key in ("session_id", "relay_item", "title", "note_revision", "status", "recording_relay"):
            self.assertEqual(metadata_after[key], metadata_before[key], key)

    def _crash_then_clear(self, field):
        item = "rec-clear-" + field.replace("_", "-")
        start = {**self.start, "participants_text": "Demo Org: Demo Member",
                 "speaker_mapping": "spk_1 = Demo Speaker"}
        manager = self.backend.session_manager
        before = set(manager.sessions)
        self.fake.record(item, start)
        self.fake.piece(item, 0, b"RIFF" + b"\x00" * 20)
        self.fake.seal_recording(item, {"after": "stop", "duration_seconds": 1.0, "stop": {}})
        with mock.patch.object(Puller, "_save_state", side_effect=OSError("progress save interrupted")):
            first = self.puller.pull_once()
        self.assertEqual(first[0]["outcome"], "retry")
        self.assertEqual(self.puller._load_state(item), {})
        created = set(manager.sessions) - before
        self.assertEqual(len(created), 1)
        sid = created.pop()
        session = manager.get_session(sid)
        expected = {name: start[name].encode() for name in ("participants_text", "speaker_mapping")}
        status, raw = self._post_memo(session, {field: " \n "})
        self.assertEqual(status, 200, raw)
        expected[field] = None
        self._assert_inputs(session, expected)
        restored = SessionManager(base_dir=manager.base_dir)
        restarted = Puller(test_intake.INTAKE, "pull-token", self.puller.backend,
                           Path(self.state.name), http=self.fake, log=lambda _m: None)
        try:
            with mock.patch.object(self.backend, "session_manager", restored):
                second = restarted.pull_once()
        finally:
            if restarted._pool is not None:
                restarted._pool.shutdown(wait=True)
        self.assertEqual(second, [{"id": item, "outcome": "done", "session_id": sid}])
        self.assertEqual(set(restored.sessions) - before, {sid})
        self.assertEqual(self.puller._load_state(item)["session_id"], sid)
        reloaded = SessionManager(base_dir=manager.base_dir).get_session(sid)
        self._assert_inputs(reloaded, expected)
        self.assertEqual(reloaded.relay_item, item)
        self.assertEqual(reloaded.note_revision, session.note_revision)
        self.assertEqual(reloaded.title, start["title"])
        self.assertEqual(reloaded.status, "completed")
        self.assertEqual(reloaded.audio_path.read_bytes(), b"RIFF" + b"\x00" * 20)

    def test_restart_keeps_participants_cleared_through_memo(self):
        self._crash_then_clear("participants_text")

    def test_restart_keeps_speaker_mapping_cleared_through_memo(self):
        self._crash_then_clear("speaker_mapping")

    def test_reused_session_keeps_participants_cleared_through_info_cas(self):
        body, session = self._start_with_inputs("rec-clear-info-cas")
        status, raw = self._post_memo(session, {"info_cas": {"participants": {
            "value": {"text": "", "status": ""},
            "base": info_cas.read_info(session)["participants"]["token"], "write": "clear-participants"}}})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["info_results"]["participants"]["status"], "ok")
        self._assert_retry_after_reload(body, session, {
            "participants_text": None, "speaker_mapping": body["speaker_mapping"].encode()})

    def test_reused_session_keeps_participants_cleared_through_meeting_info(self):
        body, session = self._start_with_inputs("rec-clear-meeting-info")
        meeting_info.apply_info(session, {"participants_text": ""})
        session._save_metadata()
        self._assert_retry_after_reload(body, session, {
            "participants_text": None, "speaker_mapping": body["speaker_mapping"].encode()})

    def test_reused_session_keeps_clear_before_initial_input_was_saved(self):
        for field in ("participants_text", "speaker_mapping"):
            with self.subTest(field=field):
                body = {**self.start, "relay": "cloud", "relay_item": "rec-early-" + field.replace("_", "-")}
                status, raw = self._post_start(body)
                self.assertEqual(status, 200, raw)
                session = self.backend.session_manager.get_session(json.loads(raw)["session_id"])
                status, raw = self._post_memo(session, {field: ""})
                self.assertEqual(status, 200, raw)
                self._assert_retry_after_reload({**body, field: "Demo input"}, session, {
                    "participants_text": None, "speaker_mapping": None})

    def test_reused_session_keeps_empty_saved_files(self):
        body, session = self._start_with_inputs("rec-empty-input-files")
        session.save_participants_text("")
        session.save_speaker_mapping("")
        self._assert_retry_after_reload(body, session, {"participants_text": b"", "speaker_mapping": b""})

    def test_reused_prepared_session_keeps_cleared_inputs(self):
        for field in ("participants_text", "speaker_mapping"):
            with self.subTest(field=field):
                inputs = {"participants_text": "Demo Org: Demo Member",
                          "speaker_mapping": "spk_1 = Demo Speaker"}
                status, raw = self._post_start({**self.start, **inputs, "prepare": True})
                self.assertEqual(status, 200, raw)
                sid = json.loads(raw)["session_id"]
                body = {**self.start, **inputs, "relay": "cloud", "prepared_session_id": sid,
                        "relay_item": "rec-prepared-" + field.replace("_", "-")}
                status, raw = self._post_start(body)
                self.assertEqual(status, 200, raw)
                self.assertEqual(json.loads(raw)["session_id"], sid)
                self.assertTrue(json.loads(raw)["adopted"])
                session = self.backend.session_manager.get_session(sid)
                status, raw = self._post_memo(session, {field: ""})
                self.assertEqual(status, 200, raw)
                expected = {name: text.encode() for name, text in inputs.items()}
                expected[field] = None
                self._assert_retry_after_reload(body, session, expected)

    def test_reused_session_completes_interrupted_initial_inputs(self):
        for field, method in (("participants_text", "save_participants_text"),
                              ("speaker_mapping", "save_speaker_mapping")):
            with self.subTest(field=field):
                body = {**self.start, "relay": "cloud", "relay_item": "rec-partial-" + field.replace("_", "-"),
                        "participants_text": "Demo Org: Demo Member",
                        "speaker_mapping": "spk_1 = Demo Speaker"}
                session_class = self.backend.session_manager.session_class
                with mock.patch.object(session_class, method, side_effect=OSError("initial save interrupted")):
                    status, raw = self._post_start(body)
                self.assertEqual(status, 500, raw)
                error = json.loads(raw)
                self.assertFalse(error["ok"])
                self.assertIn("서버 내부 오류", error["error"])
                session = self.backend.session_manager.get_session(error["session_id"])
                path = session.participants_raw_path if field == "participants_text" else session.speaker_mapping_path
                self.assertFalse(path.exists())
                self._assert_retry_after_reload(body, session, {
                    name: body[name].encode() for name in ("participants_text", "speaker_mapping")})

    def test_failed_clear_preserves_inputs_and_allows_retry(self):
        from realminute import fileio

        for field in ("participants_text", "speaker_mapping"):
            for failure in ("publish", "unlink"):
                with self.subTest(field=field, failure=failure):
                    body, session = self._start_with_inputs("rec-fail-" + field.replace("_", "-") + "-" + failure)
                    path = session.participants_raw_path if field == "participants_text" else session.speaker_mapping_path
                    metadata = session.meta_path.read_bytes()
                    expected = {name: body[name].encode() for name in ("participants_text", "speaker_mapping")}
                    real_replace, real_unlink = fileio.os.replace, Path.unlink

                    def fail_replace(source, target):
                        if Path(target) == path.with_suffix(".cleared"):
                            raise OSError("clear publication interrupted")
                        return real_replace(source, target)

                    def fail_unlink(target, *args, **kwargs):
                        if target == path:
                            raise OSError("clear deletion interrupted")
                        return real_unlink(target, *args, **kwargs)

                    patcher = (mock.patch.object(fileio.os, "replace", side_effect=fail_replace)
                               if failure == "publish" else mock.patch.object(Path, "unlink", fail_unlink))
                    with patcher:
                        status, raw = self._post_memo(session, {field: ""})
                    self.assertEqual(status, 500, raw)
                    error = json.loads(raw)
                    self.assertFalse(error["ok"])
                    self.assertEqual(error["block"], "input-unsaved")
                    self.assertEqual(error["session_id"], session.session_id)
                    self.assertIn("서버 내부 오류", error["error"])
                    self._assert_inputs(session, expected)
                    self.assertEqual(session.meta_path.read_bytes(), metadata)
                    self._assert_retry_after_reload(body, session, expected)
                    status, raw = self._post_memo(session, {field: ""})
                    self.assertEqual(status, 200, raw)
                    expected[field] = None
                    self._assert_retry_after_reload(body, session, expected)

    def test_reused_session_does_not_overwrite_inputs_after_failed_stat(self):
        body, session = self._start_with_inputs("rec-input-stat-error")
        expected = {name: body[name].encode() for name in ("participants_text", "speaker_mapping")}
        real_stat = Path.stat

        for cleared in (False, True):
            if cleared:
                status, raw = self._post_memo(session, {"participants_text": "", "speaker_mapping": ""})
                self.assertEqual(status, 200, raw)
                expected = {"participants_text": None, "speaker_mapping": None}
            for raw_path in (session.participants_raw_path, session.speaker_mapping_path):
                path = raw_path.with_suffix(".cleared") if cleared else raw_path
                with self.subTest(path=path.name):
                    def failed_stat(target, *args, **kwargs):
                        if target == path:
                            raise PermissionError("input state unavailable")
                        return real_stat(target, *args, **kwargs)

                    with mock.patch.object(Path, "stat", failed_stat):
                        status, raw = self._post_start(body)
                    self.assertEqual(status, 500, raw)
                    error = json.loads(raw)
                    self.assertFalse(error["ok"])
                    self.assertEqual(error["session_id"], session.session_id)
                    self.assertIn("서버 내부 오류", error["error"])
                    self._assert_inputs(session, expected)
        self._assert_retry_after_reload(body, session, expected)

    def test_clear_overlapping_initial_input_recovery_stays_cleared(self):
        for field in ("participants_text", "speaker_mapping"):
            with self.subTest(field=field):
                body = {**self.start, "relay": "cloud", "relay_item": "rec-overlap-" + field.replace("_", "-")}
                status, raw = self._post_start(body)
                self.assertEqual(status, 200, raw)
                session = self.backend.session_manager.get_session(json.loads(raw)["session_id"])
                ready, resume, clear_scheduled = threading.Event(), threading.Event(), threading.Event()
                real_store = recording.store_optional_inputs

                def paused_store(target, *args, **kwargs):
                    if target is session:
                        ready.set()
                        if not resume.wait(10):
                            raise OSError("recovery was not released")
                    return real_store(target, *args, **kwargs)

                def clear_during_recovery():
                    if session._lock.acquire(blocking=False):
                        session._lock.release()
                        response = self._post_memo(session, {field: ""})
                        clear_scheduled.set()
                        return response
                    clear_scheduled.set()
                    return self._post_memo(session, {field: ""})

                retry_body = {**body, field: "Demo recovered input"}
                with mock.patch.object(recording, "store_optional_inputs", paused_store), \
                        ThreadPoolExecutor(max_workers=2) as workers:
                    start_future = workers.submit(self._post_start, retry_body)
                    try:
                        self.assertTrue(ready.wait(10))
                        clear_future = workers.submit(clear_during_recovery)
                        self.assertTrue(clear_scheduled.wait(10))
                    finally:
                        resume.set()
                    start_status, start_raw = start_future.result(timeout=10)
                    clear_status, clear_raw = clear_future.result(timeout=10)
                self.assertEqual(start_status, 200, start_raw)
                self.assertEqual(json.loads(start_raw)["session_id"], session.session_id)
                self.assertEqual(clear_status, 200, clear_raw)
                expected = {"participants_text": None, "speaker_mapping": None}
                self._assert_inputs(session, expected)
                self._assert_retry_after_reload(retry_body, session, expected)

    def test_reused_session_keeps_early_empty_participants_cas_write(self):
        for label, use_stale in (("matching-base", False), ("stale-base", True)):
            with self.subTest(case=label):
                body = {**self.start, "relay": "cloud", "relay_item": f"rec-early-cas-{label}"}
                status, raw = self._post_start(body)
                self.assertEqual(status, 200, raw)
                session = self.backend.session_manager.get_session(json.loads(raw)["session_id"])
                base = "0000000000000000" if use_stale else info_cas.read_info(session)["participants"]["token"]
                status, raw = self._post_memo(session, {"info_cas": {"participants": {
                    "value": {"text": "  ", "status": ""}, "base": base, "write": f"early-clear-{label}"}}})
                self.assertEqual(status, 200, raw)
                self.assertEqual(json.loads(raw)["info_results"]["participants"]["status"], "ok")
                self._assert_retry_after_reload(
                    {**body, "participants_text": "Demo Org: Demo Member"},
                    session,
                    {"participants_text": None, "speaker_mapping": None},
                )

    def test_empty_participants_cas_conflict_and_failed_early_clear_retry(self):
        from realminute import fileio

        body, session = self._start_with_inputs("rec-cas-conflict-nonempty")
        status, raw = self._post_memo(session, {"info_cas": {"participants": {
            "value": {"text": "", "status": ""}, "base": "0000000000000000", "write": "stale-clear"}}})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["info_results"]["participants"]["status"], "conflict")
        self._assert_inputs(session, {
            "participants_text": body["participants_text"].encode(),
            "speaker_mapping": body["speaker_mapping"].encode(),
        })
        self.assertFalse(session.participants_raw_path.with_suffix(".cleared").exists())

        early_body = {**self.start, "relay": "cloud", "relay_item": "rec-cas-early-retry"}
        status, raw = self._post_start(early_body)
        self.assertEqual(status, 200, raw)
        early = self.backend.session_manager.get_session(json.loads(raw)["session_id"])
        base = info_cas.read_info(early)["participants"]["token"]
        marker = early.participants_raw_path.with_suffix(".cleared")
        real_replace = fileio.os.replace

        def fail_marker(source, target):
            if Path(target) == marker:
                raise OSError("early clear write failed")
            return real_replace(source, target)

        payload = {"info_cas": {"participants": {
            "value": {"text": "", "status": ""}, "base": base, "write": "retry-early-clear"}}}
        with mock.patch.object(fileio.os, "replace", side_effect=fail_marker):
            status, raw = self._post_memo(early, payload)
        self.assertEqual(status, 500, raw)
        self.assertEqual(json.loads(raw)["block"], "input-unsaved")
        self.assertFalse(marker.exists())

        status, raw = self._post_memo(early, payload)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["info_results"]["participants"]["status"], "ok")
        self._assert_retry_after_reload(
            {**early_body, "participants_text": "Demo Org: Demo Member"},
            early,
            {"participants_text": None, "speaker_mapping": None},
        )
