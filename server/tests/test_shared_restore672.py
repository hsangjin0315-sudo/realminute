from __future__ import annotations

import base64
import http.client
import json
import os
import stat
import threading
import uuid
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

from realminute import live, web
from realminute.job import SessionLock
from test_issue322 import PlainSaveResetTest, Screen, encoded, update
from test_recording import VALID_MINUTES_A


class SharedRestoreTest(PlainSaveResetTest):
    def room_fixture(self):
        session = self.sample()
        a, b = Screen(), Screen()
        for screen in (a, b):
            screen.screen, screen.user = uuid.uuid4().hex, {}
            self.hub.join(screen, session.session_id, token=uuid.uuid4().hex)
        self.hub.handle(a, update(session.session_id, a.state()))
        return session, a, b, self.hub.rooms[session.session_id]

    def restore_post(self, sid, **body):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            connection.request("POST", "/api/meetings/minutes/restore-shared",
                               json.dumps({"session_id": sid, **body}),
                               {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def review(self, session, screen, room):
        admission = {"room": room.generation, "join": screen.state()["join"], "screen": screen.screen}
        status, result = self.restore_post(session.session_id, admission=admission, review=True, next_seq=room.next_seq)
        self.assertEqual(status, 200, result)
        return {"admission": admission, "expected": result["expected"]}

    def test_restore_keeps_exact_log_and_metadata_and_survives_restart(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        old = room.path.read_bytes()
        index = (Path(session.session_dir) / "minutes/index.json").read_bytes()
        status, result = self.restore_post(session.session_id, **expected)
        self.assertEqual(status, 200, result)
        self.assertEqual((room.base, room.updates, room.members), (1, [], []))
        self.assertEqual((Path(session.session_dir) / "minutes/index.json").read_bytes(), index)
        archive = room.dir / (result["archive_id"] + ".jsonl")
        header = json.loads(archive.read_text().splitlines()[0])
        self.assertEqual(base64.b64decode(header["raw_log"]), old)
        self.assertEqual(header["restore"], expected["expected"])
        self.assertEqual(header["seqs"], [0])
        self.assertEqual(header["saved_text"], VALID_MINUTES_A)
        self.assertEqual(header["base_saved_text"], VALID_MINUTES_A)
        reloaded = live.Room(session.session_id, session.session_dir)
        self.assertEqual((reloaded.base, reloaded.updates), (1, []))
        self.assertEqual(reloaded.recoveries()[0]["updates"], [encoded("Demo peer text")])
        self.assertEqual(reloaded.restore_marker["archive_id"], result["archive_id"])
        reloaded._rewrite()
        self.assertEqual(live.Room(session.session_id, session.session_dir).restore_marker, reloaded.restore_marker)
        self.assertEqual(self.restore_post(session.session_id, **expected)[0], 409)
        for screen in (a, b):
            self.assertEqual(screen.messages[-1]["t"], "edit.reset")
            self.assertEqual(screen.messages[-1]["room"], expected["expected"]["room"])

    def test_peer_update_and_version_move_between_review_and_commit_refuse(self):
        for intervening in ("peer", "version", "source", "revision"):
            with self.subTest(intervening=intervening):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                if intervening == "peer":
                    self.hub.handle(b, update(session.session_id, b.state(), "Demo intervening edit"))
                elif intervening == "version":
                    result = self.backend.backfill_user_edit(session.session_id, 1, VALID_MINUTES_A, {"venue": "Demo changed venue"})
                    self.assertTrue(result["ok"], result)
                elif intervening == "source":
                    source = Path(session.session_dir) / "minutes/v1/minutes.md"
                    source.write_text(VALID_MINUTES_A + "\nDemo source moved\n")
                else:
                    session.note_revision = "demo-new-incarnation"
                before = room.path.read_bytes()
                generation = room.generation
                status, _ = self.restore_post(session.session_id, **expected)
                self.assertEqual(status, 409)
                self.assertEqual(room.path.read_bytes(), before)
                self.assertEqual(room.generation, generation)
                self.assertEqual(list(room.dir.glob("edit-*.jsonl")), [])

    def test_archive_write_file_sync_publish_and_directory_sync_fail_closed(self):
        for fault in ("open", "file_sync", "publish", "directory_sync", "collision"):
            with self.subTest(fault=fault):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                before, generation = room.path.read_bytes(), room.generation
                real_open, real_sync, real_link = os.open, os.fsync, os.link

                def opened(name, flags, *args, **kwargs):
                    if fault == "open" and str(name).startswith(".restore-"):
                        raise OSError("Demo archive write failure")
                    return real_open(name, flags, *args, **kwargs)

                def synced(fd):
                    is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
                    if (fault == "directory_sync" and is_dir) or (fault == "file_sync" and not is_dir):
                        raise OSError("Demo archive sync failure")
                    return real_sync(fd)

                def linked(*args, **kwargs):
                    if fault in ("publish", "collision"):
                        raise FileExistsError("Demo collision") if fault == "collision" else OSError("Demo publish failure")
                    return real_link(*args, **kwargs)

                file_os = SimpleNamespace(**vars(os))
                file_os.open, file_os.fsync, file_os.link = opened, synced, linked
                with mock.patch.object(live, "os", file_os):
                    status, result = self.restore_post(session.session_id, **expected)
                self.assertEqual(status, 503, result)
                self.assertEqual(room.path.read_bytes(), before)
                self.assertEqual(room.generation, generation)
                self.assertEqual(room.members, [a, b])
                self.assertFalse(room.unavailable)
                self.hub.handle(b, update(session.session_id, b.state(), "Demo still editable"))
                self.assertEqual(room.next_seq, 2)

    def test_post_rename_directory_failure_fences_writes_and_restart_reads_commit(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        real_sync = os.fsync
        directories = 0

        def synced(fd):
            nonlocal directories
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                directories += 1
                if directories == 3:
                    raise OSError("Demo active rename directory sync failure")
            return real_sync(fd)

        with mock.patch.object(live.os, "fsync", synced):
            status, result = self.restore_post(session.session_id, **expected)
        self.assertEqual((status, result["uncertain"]), (503, True))
        self.assertTrue(room.unavailable)
        committed = room.path.read_bytes()
        self.hub.handle(a, update(session.session_id, a.state(), "Demo retired update"))
        self.assertEqual(self.post(session.session_id, 1, VALID_MINUTES_A, shared_edit=True, admission=expected["admission"])[0], 409)
        self.hub.join(b, session.session_id, token="demo-rejoin")
        self.assertEqual(room.path.read_bytes(), committed)
        reloaded = live.Room(session.session_id, session.session_dir)
        self.assertEqual((reloaded.base, reloaded.updates), (1, []))
        self.assertEqual(reloaded.recoveries()[0]["updates"], [encoded("Demo peer text")])

    def test_delayed_http_shared_save_and_old_update_cannot_publish_after_same_version_reset(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        reached, resume = threading.Event(), threading.Event()
        original_read = web.MeetingsHandlerMixin._meet_read_json
        results = []

        def paused(handler, *args):
            body = original_read(handler, *args)
            if handler.path.endswith("/minutes/edit"):
                reached.set()
                if not resume.wait(5):
                    raise TimeoutError("Demo delayed HTTP save timed out")
            return body

        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_read_json", paused):
            thread = threading.Thread(target=lambda: results.append(self.post(
                session.session_id, 1, VALID_MINUTES_A.replace("A 결정", "A 결정 Demo old"),
                shared_edit=True, admission=expected["admission"])), daemon=True)
            thread.start()
            try:
                self.assertTrue(reached.wait(5))
                self.assertEqual(self.restore_post(session.session_id, **expected)[0], 200)
                self.hub.join(a, session.session_id, token="fresh")
                self.hub.handle(a, {**update(session.session_id, expected["admission"]), "t": "edit.snapshot", "n": 1})
            finally:
                resume.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0][0], 409, results)
        self.assertEqual((session.minutes_current_version, room.base, room.updates), (1, 1, []))
        self.assertEqual(self.post(session.session_id, 1, VALID_MINUTES_A, shared_edit=True)[0], 409)

    def test_job_lock_and_linked_source_refuse_without_archiving(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        writer = SessionLock(Path(session.session_dir) / "job.lock")
        self.assertTrue(writer.acquire())
        try:
            self.assertEqual(self.restore_post(session.session_id, **expected)[0], 409)
        finally:
            writer.release()
        source = Path(session.session_dir) / "minutes/v1/minutes.md"
        saved = source.with_name("saved-demo.md")
        source.rename(saved)
        source.symlink_to(saved)
        self.assertEqual(self.restore_post(session.session_id, **expected)[0], 503)
        self.assertEqual(list(room.dir.glob("edit-*.jsonl")), [])

    def test_active_staging_failure_preserves_durable_archive_and_old_active_room(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        old, generation = room.path.read_bytes(), room.generation
        publish = room._publish_restore_file

        def fail_active(*args, **kwargs):
            if kwargs["replace"]:
                raise OSError("Demo failure before active rename")
            return publish(*args, **kwargs)

        with mock.patch.object(room, "_publish_restore_file", fail_active):
            self.assertEqual(self.restore_post(session.session_id, **expected)[0], 503)
        self.assertEqual(room.path.read_bytes(), old)
        self.assertEqual(room.generation, generation)
        self.assertEqual(room.members, [a, b])
        reloaded = live.Room(session.session_id, session.session_dir)
        self.assertEqual(reloaded.updates, room.updates)
        self.assertEqual(len(reloaded.recoveries()), 1)

    def test_current_target_can_differ_from_room_base_and_keeps_both_saved_sources(self):
        session, a, b, room = self.room_fixture()
        result = self.backend.backfill_user_edit(session.session_id, 1, VALID_MINUTES_A, {"venue": "Demo new venue"})
        self.assertTrue(result["ok"], result)
        expected = self.review(session, a, room)
        self.assertEqual(expected["expected"]["version"], 2)
        self.assertEqual(room.base, 1)
        status, result = self.restore_post(session.session_id, **expected)
        self.assertEqual(status, 200, result)
        header = json.loads((room.dir / (result["archive_id"] + ".jsonl")).read_text().splitlines()[0])
        self.assertEqual(header["base_saved_text"], VALID_MINUTES_A)
        self.assertIn("Demo new venue", header["saved_text"])
        self.assertEqual((room.base, session.minutes_current_version), (2, 2))

    def test_legacy_admission_cannot_replay_into_restored_room(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        self.assertEqual(self.restore_post(session.session_id, **expected)[0], 200)
        legacy = Screen()
        self.hub.join(legacy, session.session_id)
        self.hub.update(legacy, session.session_id, encoded("Demo legacy delayed bytes"))
        self.assertEqual(room.updates, [])

    def test_source_drift_after_archive_publication_preserves_active_room(self):
        for drift in ("source", "source-inplace", "index", "revision", "session", "version"):
            with self.subTest(drift=drift):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                old = (room.path.read_bytes(), room.generation, list(room.updates), list(room.seqs),
                       room.next_seq, room.covered, list(room.members), dict(room.bindings),
                       room.seeding)
                source = Path(session.session_dir) / "minutes/v1/minutes.md"
                index = Path(session.session_dir) / "minutes/index.json"
                source_identity = source.stat()
                index_bytes = index.read_bytes()
                metadata = (Path(session.session_dir) / "metadata.json").read_bytes()
                published, resume = threading.Event(), threading.Event()
                publish = room._publish_restore_file
                results = []

                def paused(*args, **kwargs):
                    result = publish(*args, **kwargs)
                    if not kwargs["replace"]:
                        published.set()
                        if not resume.wait(5):
                            raise TimeoutError("Demo archive publication wait timed out")
                    return result

                with mock.patch.object(room, "_publish_restore_file", paused):
                    thread = threading.Thread(target=lambda: results.append(
                        self.restore_post(session.session_id, **expected)), daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(published.wait(5))
                        if drift in ("source", "index"):
                            target = source if drift == "source" else index
                            replacement = target.with_suffix(".replacement")
                            replacement.write_bytes(target.read_bytes())
                            replacement.replace(target)
                        elif drift == "source-inplace":
                            source.write_text(source.read_text() + "\nDemo changed source during archive publication\n")
                        elif drift == "revision":
                            session.note_revision = "demo-replaced-revision"
                        elif drift == "session":
                            self.backend.session_manager.sessions[session.session_id] = SimpleNamespace(**vars(session))
                        else:
                            session.minutes_current_version += 1
                    finally:
                        resume.set()
                        thread.join(8)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(results), 1)
                status, result = results[0]
                observed = {"status": status, "room_replaced": room.generation != old[1],
                            "reset_sent": any(m["t"] == "edit.reset" for m in a.messages),
                            "write_fenced": room.unavailable}
                print("archive-publication drift", drift, observed)
                self.assertIn(status, (409, 503), result)
                self.assertFalse(result.get("uncertain", False), result)
                self.assertEqual((room.path.read_bytes(), room.generation, room.updates, room.seqs,
                                  room.next_seq, room.covered, room.members, room.bindings,
                                  room.seeding), old, observed)
                self.assertFalse(room.unavailable)
                self.assertFalse(observed["reset_sent"])
                for screen in (a, b):
                    self.assertIn(session.session_id, screen.rooms)
                archives = list(room.dir.glob("edit-*.jsonl"))
                self.assertEqual(len(archives), 1)
                header = json.loads(archives[0].read_text().splitlines()[0])
                self.assertEqual(base64.b64decode(header["raw_log"]), old[0])
                self.assertEqual(header["saved_text"], VALID_MINUTES_A)
                self.assertEqual(index.read_bytes(), index_bytes)
                self.assertEqual((Path(session.session_dir) / "metadata.json").read_bytes(), metadata)
                if drift == "source":
                    self.assertNotEqual(source.stat().st_ino, source_identity.st_ino)
                reloaded = live.Room(session.session_id, session.session_dir)
                self.assertEqual(reloaded.updates, old[2])
                self.assertEqual(reloaded.recoveries()[0]["updates"], old[2])

    def test_source_drift_after_active_replace_fences_live_and_restarted_room(self):
        for drift in ("source", "index"):
            with self.subTest(drift=drift):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                old = room.path.read_bytes()
                replaced, resume = threading.Event(), threading.Event()
                replace = os.replace
                results = []

                def paused(src, dst, *args, **kwargs):
                    result = replace(src, dst, *args, **kwargs)
                    if str(src).startswith(".restore-") and dst == "edit.jsonl":
                        replaced.set()
                        if not resume.wait(5):
                            raise TimeoutError("Demo active replacement wait timed out")
                    return result

                with mock.patch.object(live.os, "replace", paused):
                    thread = threading.Thread(target=lambda: results.append(
                        self.restore_post(session.session_id, **expected)), daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(replaced.wait(5))
                        target = Path(session.session_dir) / (
                            "minutes/v1/minutes.md" if drift == "source" else "minutes/index.json")
                        replacement = target.with_suffix(".replacement")
                        replacement.write_bytes(target.read_bytes())
                        replacement.replace(target)
                    finally:
                        resume.set()
                        thread.join(8)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(results), 1)
                status, result = results[0]
                print("active-replacement drift", drift, status, result, "unavailable", room.unavailable)
                self.assertEqual((status, result.get("uncertain")), (503, True), result)
                self.assertTrue(room.unavailable)
                committed = room.path.read_bytes()
                self.assertNotEqual(committed, old)
                self.assertEqual(room.members, [])
                self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
                self.assertTrue(any(m.get("block") == "restore-uncertain" for m in a.messages))
                self.hub.handle(a, update(session.session_id, a.state(), "Demo late update"))
                self.hub.handle(a, {**update(session.session_id, a.state()), "t": "edit.snapshot", "n": 1})
                self.assertEqual(self.post(session.session_id, 1, VALID_MINUTES_A,
                                           shared_edit=True, admission=expected["admission"])[0], 409)
                self.hub.join(b, session.session_id, token="demo-rejoin")
                self.assertEqual(room.path.read_bytes(), committed)
                reloaded = live.Room(session.session_id, session.session_dir)
                self.assertTrue(reloaded.unavailable)
                self.assertEqual(reloaded.recoveries()[0]["updates"], [encoded("Demo peer text")])
                with self.assertRaises(live.SharedRestoreUncertain):
                    reloaded.append(encoded("Demo restart late update"))
                self.assertEqual(room.path.read_bytes(), committed)

    def test_post_replace_session_drift_is_uncertain_and_restart_checks_durable_source(self):
        for drift in ("revision", "session", "version", "path", "damaged"):
            with self.subTest(drift=drift):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                session_dir = Path(session.session_dir)
                replace = os.replace

                def changed(src, dst, *args, **kwargs):
                    result = replace(src, dst, *args, **kwargs)
                    if str(src).startswith(".restore-") and dst == "edit.jsonl":
                        if drift == "revision":
                            session.note_revision = "demo-new-revision"
                        elif drift == "session":
                            self.backend.session_manager.sessions[session.session_id] = SimpleNamespace(**vars(session))
                        elif drift == "version":
                            session.minutes_current_version += 1
                        elif drift == "path":
                            session.session_dir = session_dir.with_name("demo-new-path")
                        else:
                            session.metadata_damaged = "Demo metadata damaged"
                    return result

                with mock.patch.object(live.os, "replace", changed):
                    status, result = self.restore_post(session.session_id, **expected)
                self.assertEqual((status, result.get("uncertain")), (503, True), result)
                self.assertTrue(room.unavailable)
                self.assertEqual(room.members, [])
                self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
                committed = room.path.read_bytes()
                with self.assertRaises(live.SharedRestoreUncertain):
                    room.append(encoded("Demo late bytes"))
                reloaded = live.Room(session.session_id, session_dir)
                self.assertFalse(reloaded.unavailable)
                self.assertEqual(reloaded.restore_marker["expected"], expected["expected"])
                self.assertEqual(reloaded.base, 1)
                self.assertEqual(reloaded.recoveries()[0]["updates"], [encoded("Demo peer text")])
                self.assertEqual(room.path.read_bytes(), committed)

    def test_post_replace_metadata_drift_and_cleanup_error_are_uncertain(self):
        for drift in ("metadata-revision", "metadata-shape", "cleanup"):
            with self.subTest(drift=drift):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                replace, unlink = os.replace, os.unlink
                committed = False

                def changed(src, dst, *args, **kwargs):
                    nonlocal committed
                    result = replace(src, dst, *args, **kwargs)
                    if str(src).startswith(".restore-") and dst == "edit.jsonl":
                        committed = True
                        metadata = Path(session.session_dir) / "metadata.json"
                        if drift == "metadata-revision":
                            data = json.loads(metadata.read_bytes())
                            data["note_revision"] = "demo-persisted-new-revision"
                            metadata.write_text(json.dumps(data))
                        elif drift == "metadata-shape":
                            metadata.write_text("[]")
                    return result

                def failed_cleanup(name, *args, **kwargs):
                    if committed and drift == "cleanup" and str(name).startswith(".restore-"):
                        raise OSError("Demo postcommit cleanup failure")
                    return unlink(name, *args, **kwargs)

                with mock.patch.object(live.os, "replace", changed), mock.patch.object(live.os, "unlink", failed_cleanup):
                    status, result = self.restore_post(session.session_id, **expected)
                self.assertEqual((status, result.get("uncertain")), (503, True), result)
                self.assertTrue(room.unavailable)
                self.assertEqual(room.members, [])
                self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
                reloaded = live.Room(session.session_id, session.session_dir)
                self.assertEqual(reloaded.unavailable, drift != "cleanup")
                self.assertEqual(reloaded.recoveries()[0]["updates"], [encoded("Demo peer text")])

    def test_base_source_and_session_directory_drift_preserve_archived_old_state(self):
        for drift in ("base-source", "directory"):
            with self.subTest(drift=drift):
                session, a, b, room = self.room_fixture()
                self.assertTrue(self.backend.backfill_user_edit(
                    session.session_id, 1, VALID_MINUTES_A, {"venue": "Demo new venue"})["ok"])
                expected = self.review(session, a, room)
                self.assertEqual(expected["expected"]["version"], 2)
                before, generation = room.path.read_bytes(), room.generation
                original_dir = Path(session.session_dir)
                displaced_dir = original_dir.with_name(original_dir.name + "-displaced")
                publish = room._publish_restore_file

                def changed(*args, **kwargs):
                    result = publish(*args, **kwargs)
                    if not kwargs["replace"]:
                        if drift == "base-source":
                            (original_dir / "minutes/v1/minutes.md").write_text("Demo changed base source")
                        else:
                            original_dir.rename(displaced_dir)
                            original_dir.mkdir()
                    return result

                with mock.patch.object(room, "_publish_restore_file", changed):
                    status, result = self.restore_post(session.session_id, **expected)
                self.assertEqual(status, 503, result)
                self.assertFalse(result.get("uncertain", False))
                self.assertEqual(room.generation, generation)
                self.assertEqual(room.members, [a, b])
                self.assertFalse(room.unavailable)
                self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
                stored_dir = displaced_dir if drift == "directory" else original_dir
                self.assertEqual((stored_dir / "collab/edit.jsonl").read_bytes(), before)
                archives = list((stored_dir / "collab").glob("edit-*.jsonl"))
                self.assertEqual(len(archives), 1)
                header = json.loads(archives[0].read_text().splitlines()[0])
                self.assertEqual(base64.b64decode(header["raw_log"]), before)
                self.assertEqual(header["base_saved_text"], VALID_MINUTES_A)
                self.assertIn("Demo new venue", header["saved_text"])
                if drift == "directory":
                    self.assertEqual(list(original_dir.iterdir()), [])

    def test_later_shared_and_plain_saves_refresh_restart_binding_and_keep_origin(self):
        for shared in (True, False):
            with self.subTest(shared=shared):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                status, restored = self.restore_post(session.session_id, **expected)
                self.assertEqual(status, 200, restored)
                self.hub.join(a, session.session_id, token="demo-new-join")
                self.hub.handle(a, update(session.session_id, a.state(), "Demo restored edits"))
                admission = {"room": room.generation, "join": a.state()["join"], "screen": a.screen}
                status, saved = self.post(session.session_id, 1, VALID_MINUTES_A.replace(
                    "A 결정", "A 결정 Demo later saved", 1), shared_edit=shared, admission=admission)
                self.assertEqual(status, 200, saved)
                self.assertEqual(saved["version"], 2)
                reloaded = live.Room(session.session_id, session.session_dir)
                self.assertFalse(reloaded.unavailable)
                self.assertEqual(reloaded.base, 2)
                self.assertEqual(reloaded.restore_marker["archive_id"], restored["archive_id"])
                self.assertEqual(reloaded.restore_marker["expected"], expected["expected"])
                self.assertEqual(reloaded.restore_marker["source_binding"]["version"], 2)
                self.assertTrue(any(r["id"] == restored["archive_id"] for r in reloaded.recoveries()))

    def test_source_context_close_failure_after_commit_keeps_edits_fenced(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        old_generation = room.generation
        original_exit = live.MinutesArtifacts.__exit__

        def failed_exit(artifacts, *args):
            result = original_exit(artifacts, *args)
            if (("minutes",), "index.json") in artifacts.files and room.generation != old_generation:
                raise OSError("Demo source context cleanup failed after commit")
            return result

        with mock.patch.object(live.MinutesArtifacts, "__exit__", failed_exit):
            status, result = self.restore_post(session.session_id, **expected)
        self.assertEqual((status, result.get("uncertain")), (503, True), result)
        self.assertTrue(room.unavailable)
        self.assertNotEqual(room.generation, old_generation)
        committed = room.path.read_bytes()
        self.hub.join(b, session.session_id, token="demo-after-close-failure")
        self.assertEqual(room.members, [])
        self.assertEqual(self.post(session.session_id, 1, VALID_MINUTES_A,
                                   shared_edit=True, admission=expected["admission"])[0], 409)
        self.assertEqual(room.path.read_bytes(), committed)
        reloaded = live.Room(session.session_id, session.session_dir)
        self.assertFalse(reloaded.unavailable)
        self.assertEqual(reloaded.recoveries()[0]["updates"], [encoded("Demo peer text")])

    def test_info_undo_after_restore_survives_restart(self):
        from realminute import meeting_info
        session, a, b, room = self.room_fixture()
        saved = self.backend.backfill_user_edit(session.session_id, 1, VALID_MINUTES_A, {"venue": "Demo changed venue"})
        self.assertTrue(saved["ok"], saved)
        change = meeting_info.record_changes(
            session, [("venue", "Demo original venue", "Demo changed venue")], by="ai", version=2)[0]
        session._save_metadata()
        expected = self.review(session, a, room)
        status, restored = self.restore_post(session.session_id, **expected)
        self.assertEqual(status, 200, restored)
        undone = self.backend.apply_info_undo(session.session_id, change["id"], "undo")
        self.assertTrue(undone["ok"], undone)
        self.assertEqual(undone["version"], 3)
        reloaded = live.Room(session.session_id, session.session_dir)
        self.assertFalse(reloaded.unavailable)
        self.assertEqual(reloaded.base, 2)
        self.assertEqual(reloaded.restore_marker["archive_id"], restored["archive_id"])
        self.assertEqual(reloaded.restore_marker["expected"], expected["expected"])
        self.assertEqual(len(reloaded.recoveries()), 1)
        del self.hub.rooms[session.session_id]
        self.hub.join(a, session.session_id, token="demo-rejoin")
        room2 = self.hub.rooms[session.session_id]
        self.assertFalse(room2.unavailable)
        self.assertEqual(room2.base, 3)
        self.assertEqual(room2.restore_marker["archive_id"], restored["archive_id"])
        self.assertEqual(room2.restore_marker["expected"], expected["expected"])
        self.assertEqual(room2.restore_marker["source_binding"]["version"], 3)
        self.assertTrue(any(item["id"] == restored["archive_id"] for item in room2.recoveries()))

    def test_later_ordinary_publications_survive_restart(self):
        from realminute.job import set_current_minutes_version
        for kind in ("user_edit", "pointer", "metadata"):
            with self.subTest(kind=kind):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                status, restored = self.restore_post(session.session_id, **expected)
                self.assertEqual(status, 200, restored)
                minutes_dir = Path(session.session_dir) / "minutes"
                if kind == "user_edit":
                    saved = self.backend.backfill_user_edit(
                        session.session_id, 1, VALID_MINUTES_A.replace("A 결정", "A 결정 Demo later", 1))
                    self.assertTrue(saved["ok"], saved)
                    self.assertEqual(saved["version"], 2)
                elif kind == "pointer":
                    first = self.backend.backfill_user_edit(
                        session.session_id, 1, VALID_MINUTES_A.replace("A 결정", "A 결정 Demo later", 1))
                    self.assertTrue(first["ok"], first)
                    second = self.backend.backfill_user_edit(
                        session.session_id, 2, VALID_MINUTES_A.replace("A 결정", "A 결정 Demo later again", 1))
                    self.assertTrue(second["ok"], second)
                    set_current_minutes_version(minutes_dir, 2)
                    session.minutes_current_version = 2
                    session._save_metadata()
                else:
                    index_path = minutes_dir / "index.json"
                    index = json.loads(index_path.read_text(encoding="utf-8"))
                    versions = [dict(version, meeting_purpose="cooperation")
                                if version.get("version") == 1 else version
                                for version in index.get("versions", [])]
                    index_path.write_text(json.dumps({**index, "versions": versions}))
                reloaded = live.Room(session.session_id, session.session_dir)
                self.assertFalse(reloaded.unavailable, kind)
                self.assertEqual(reloaded.base, 1, kind)
                self.assertEqual(reloaded.restore_marker["archive_id"], restored["archive_id"], kind)
                self.assertEqual(reloaded.restore_marker["expected"], expected["expected"], kind)
                self.assertEqual(len(reloaded.recoveries()), 1, kind)

    def test_receipt_publication_failure_fences_but_restart_recovers(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        real_link = os.link

        def fail_receipt(src, dst, *args, **kwargs):
            if isinstance(dst, str) and dst.startswith("restore-receipt-"):
                raise OSError("Demo receipt publication failure")
            return real_link(src, dst, *args, **kwargs)

        with mock.patch.object(live.os, "link", fail_receipt):
            status, result = self.restore_post(session.session_id, **expected)
        self.assertEqual((status, result.get("uncertain")), (503, True), result)
        self.assertTrue(room.unavailable)
        self.assertEqual(room.members, [])
        self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
        self.assertTrue(any(m.get("block") == "restore-uncertain" for m in a.messages))
        committed = room.path.read_bytes()
        reloaded = live.Room(session.session_id, session.session_dir)
        self.assertFalse(reloaded.unavailable)
        self.assertEqual((reloaded.base, reloaded.updates), (1, []))
        self.assertEqual(reloaded.recoveries()[0]["updates"], [encoded("Demo peer text")])
        self.assertEqual(room.path.read_bytes(), committed)

    def test_missing_receipt_keeps_strict_restart_fence(self):
        for drift in ("clean", "index"):
            with self.subTest(drift=drift):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                status, restored = self.restore_post(session.session_id, **expected)
                self.assertEqual(status, 200, restored)
                (room.dir / ("restore-receipt-" + restored["archive_id"] + ".json")).unlink()
                if drift == "index":
                    index = Path(session.session_dir) / "minutes/index.json"
                    replacement = index.with_suffix(".replacement")
                    replacement.write_bytes(index.read_bytes())
                    replacement.replace(index)
                reloaded = live.Room(session.session_id, session.session_dir)
                self.assertEqual(reloaded.unavailable, drift != "clean", drift)
                if drift == "clean":
                    self.assertEqual((reloaded.base, reloaded.updates), (1, []))
                else:
                    self.assertEqual(len(reloaded.recoveries()), 1, drift)

    def test_finalize_window_drift_must_not_certify(self):
        from realminute import meeting_info
        for drift in ("source", "index", "revision", "info_undo"):
            with self.subTest(drift=drift):
                session, a, b, room = self.room_fixture()
                if drift == "info_undo":
                    saved = self.backend.backfill_user_edit(
                        session.session_id, 1, VALID_MINUTES_A, {"venue": "Demo changed venue"})
                    self.assertTrue(saved["ok"], saved)
                    change = meeting_info.record_changes(
                        session, [("venue", "Demo original venue", "Demo changed venue")],
                        by="ai", version=2)[0]
                    session._save_metadata()
                expected = self.review(session, a, room)
                entered, resume = threading.Event(), threading.Event()
                leases = self.backend.shared_restore_source
                calls = []
                results = []

                def paused_lease(session_id, room_base):
                    calls.append(1)
                    if len(calls) == 2:
                        entered.set()
                        if not resume.wait(5):
                            raise TimeoutError("Demo finalize window wait timed out")
                    return leases(session_id, room_base)

                with mock.patch.object(self.backend, "shared_restore_source", paused_lease):
                    thread = threading.Thread(target=lambda: results.append(
                        self.restore_post(session.session_id, **expected)), daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(entered.wait(5))
                        if drift in ("source", "index"):
                            target = Path(session.session_dir) / (
                                "minutes/v1/minutes.md" if drift == "source" else "minutes/index.json")
                            swap = target.with_suffix(".replacement")
                            swap.write_bytes(target.read_bytes())
                            swap.replace(target)
                        elif drift == "revision":
                            session.note_revision = "demo-window-revision"
                            session._save_metadata()
                        else:
                            undone = self.backend.apply_info_undo(session.session_id, change["id"], "undo")
                            self.assertTrue(undone["ok"], undone)
                    finally:
                        resume.set()
                        thread.join(8)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(results), 1)
                status, result = results[0]
                reloaded = live.Room(session.session_id, session.session_dir)
                receipts = sorted(p.name for p in room.dir.glob("restore-receipt-*.json"))
                observed = {"status": status, "receipts": receipts,
                            "restart_unavailable": reloaded.unavailable}
                print("finalize-window drift", drift, observed)
                self.assertNotEqual(status, 200, observed)
                self.assertEqual(receipts, [], observed)
                self.assertTrue(reloaded.unavailable, observed)

    def test_predecision_finalize_failure_stays_strict(self):
        for fault in ("dir_fsync", "final_validate"):
            with self.subTest(fault=fault):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                real_fsync, real_check = live.os.fsync, live.MinutesArtifacts.check
                armed = threading.Event()
                finalized = self.hub.restore_finalize

                def scoped_finalize(target_room, commit, fresh):
                    armed.set()
                    try:
                        return finalized(target_room, commit, fresh)
                    finally:
                        armed.clear()

                def synced(fd):
                    if armed.is_set() and stat.S_ISDIR(live.os.fstat(fd).st_mode):
                        raise OSError("Demo receipt directory sync failure")
                    return real_fsync(fd)

                def checked(artifacts):
                    if armed.is_set() and any(name.startswith("restore-receipt-") for _, name in artifacts.files):
                        raise OSError("Demo receipt final validation failure")
                    return real_check(artifacts)

                if fault == "dir_fsync":
                    guard = mock.patch.object(live.os, "fsync", synced)
                else:
                    guard = mock.patch.object(live.MinutesArtifacts, "check", checked)
                with mock.patch.object(self.hub, "restore_finalize", scoped_finalize), guard:
                    status, result = self.restore_post(session.session_id, **expected)
                reloaded = live.Room(session.session_id, session.session_dir)
                receipts = sorted(p.name for p in room.dir.glob("restore-receipt-*.json"))
                pendings = sorted(p.name for p in room.dir.glob("restore-receipt-*.pending"))
                observed = {"status": status, "uncertain": result.get("uncertain"), "receipts": receipts,
                            "pendings": pendings, "restart_unavailable": reloaded.unavailable}
                print("predecision finalize fault", fault, observed)
                self.assertEqual((status, result.get("uncertain")), (503, True), observed)
                self.assertEqual(receipts, [], observed)
                self.assertEqual(len(pendings), 1, observed)
                self.assertTrue(room.unavailable)
                self.assertEqual(room.members, [])
                self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
                target = Path(session.session_dir) / "minutes/index.json"
                swap = target.with_suffix(".replacement")
                swap.write_bytes(target.read_bytes())
                swap.replace(target)
                fenced = live.Room(session.session_id, session.session_dir)
                self.assertTrue(fenced.unavailable, observed)
                self.assertEqual(len(fenced.recoveries()), 1, observed)

    def test_finalize_lock_contention_refuses_without_receipt(self):
        session, a, b, room = self.room_fixture()
        expected = self.review(session, a, room)
        entered, resume = threading.Event(), threading.Event()
        leases = self.backend.shared_restore_source
        calls = []
        results = []

        def paused_lease(session_id, room_base):
            calls.append(1)
            if len(calls) == 2:
                entered.set()
                if not resume.wait(5):
                    raise TimeoutError("Demo finalize lease wait timed out")
            return leases(session_id, room_base)

        with mock.patch.object(self.backend, "shared_restore_source", paused_lease):
            thread = threading.Thread(target=lambda: results.append(
                self.restore_post(session.session_id, **expected)), daemon=True)
            thread.start()
            held = SessionLock(Path(session.session_dir) / "edit.lock")
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(held.acquire())
            finally:
                resume.set()
                thread.join(8)
            held.release()
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        status, result = results[0]
        reloaded = live.Room(session.session_id, session.session_dir)
        receipts = sorted(p.name for p in room.dir.glob("restore-receipt-*.json"))
        observed = {"status": status, "uncertain": result.get("uncertain"), "receipts": receipts,
                    "restart_unavailable": reloaded.unavailable}
        print("finalize lock contention", observed)
        self.assertEqual((status, result.get("uncertain")), (503, True), observed)
        self.assertEqual(receipts, [], observed)
        self.assertTrue(room.unavailable)
        self.assertEqual(room.members, [])
        self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
        self.assertFalse(reloaded.unavailable, observed)
        self.assertEqual((reloaded.base, reloaded.updates), (1, []))

    def test_postdecision_finalize_ambiguity_may_resolve(self):
        for fault in ("post_rename_fsync", "context_cleanup"):
            with self.subTest(fault=fault):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                real_fsync, real_exit = live.os.fsync, live.MinutesArtifacts.__exit__
                armed = threading.Event()
                finalized = self.hub.restore_finalize

                def scoped_finalize(target_room, commit, fresh):
                    armed.set()
                    try:
                        return finalized(target_room, commit, fresh)
                    finally:
                        armed.clear()

                def synced_post(fd):
                    if armed.is_set() and stat.S_ISDIR(live.os.fstat(fd).st_mode) and \
                            list(room.dir.glob("restore-receipt-*.json")):
                        raise OSError("Demo post-decision directory sync failure")
                    return real_fsync(fd)

                def exited_post(artifacts, *args):
                    try:
                        return real_exit(artifacts, *args)
                    finally:
                        if list((artifacts.root / "collab").glob("restore-receipt-*.json")):
                            raise OSError("Demo post-decision context cleanup failure")

                if fault == "post_rename_fsync":
                    guard = mock.patch.object(live.os, "fsync", synced_post)
                else:
                    guard = mock.patch.object(live.MinutesArtifacts, "__exit__", exited_post)
                with mock.patch.object(self.hub, "restore_finalize", scoped_finalize), guard:
                    status, result = self.restore_post(session.session_id, **expected)
                reloaded = live.Room(session.session_id, session.session_dir)
                receipts = sorted(p.name for p in room.dir.glob("restore-receipt-*.json"))
                observed = {"status": status, "uncertain": result.get("uncertain"), "receipts": receipts,
                            "restart_unavailable": reloaded.unavailable}
                print("postdecision finalize fault", fault, observed)
                self.assertEqual((status, result.get("uncertain")), (503, True), observed)
                self.assertEqual(len(receipts), 1, observed)
                self.assertTrue(room.unavailable)
                self.assertEqual(room.members, [])
                self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
                self.assertTrue(any(m.get("block") == "restore-uncertain" for m in a.messages))
                self.assertFalse(reloaded.unavailable, observed)
                self.assertEqual((reloaded.base, reloaded.updates), (1, []))
                self.assertEqual(reloaded.restore_marker["expected"], expected["expected"], observed)
                self.assertEqual(len(reloaded.recoveries()), 1, observed)
                target = Path(session.session_dir) / "minutes/index.json"
                swap = target.with_suffix(".replacement")
                swap.write_bytes(target.read_bytes())
                swap.replace(target)
                decided = live.Room(session.session_id, session.session_dir)
                self.assertFalse(decided.unavailable, observed)
                self.assertEqual(decided.restore_marker["expected"], expected["expected"], observed)
                self.assertEqual(decided.recoveries()[0]["updates"], [encoded("Demo peer text")], observed)

    def test_finalize_session_object_swap_refuses(self):
        for window in ("between_leases", "during_finalize"):
            with self.subTest(window=window):
                session, a, b, room = self.room_fixture()
                expected = self.review(session, a, room)
                entered, resume = threading.Event(), threading.Event()
                results = []
                if window == "between_leases":
                    leases = self.backend.shared_restore_source
                    calls = []

                    def paused_lease(session_id, room_base):
                        calls.append(1)
                        if len(calls) == 2:
                            entered.set()
                            if not resume.wait(5):
                                raise TimeoutError("Demo finalize window wait timed out")
                        return leases(session_id, room_base)

                    guard = mock.patch.object(self.backend, "shared_restore_source", paused_lease)
                else:
                    finalized = self.hub.restore_finalize

                    def paused_finalize(target_room, commit, fresh):
                        entered.set()
                        if not resume.wait(5):
                            raise TimeoutError("Demo finalize window wait timed out")
                        return finalized(target_room, commit, fresh)

                    guard = mock.patch.object(self.hub, "restore_finalize", paused_finalize)
                with guard:
                    thread = threading.Thread(target=lambda: results.append(
                        self.restore_post(session.session_id, **expected)), daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(entered.wait(5))
                        self.backend.session_manager.sessions[session.session_id] = SimpleNamespace(**vars(session))
                    finally:
                        resume.set()
                        thread.join(8)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(results), 1)
                status, result = results[0]
                archive_id = room.restore_marker["archive_id"] if room.restore_marker else None
                reloaded = live.Room(session.session_id, session.session_dir)
                receipts = sorted(p.name for p in room.dir.glob("restore-receipt-*.json"))
                observed = {"window": window, "status": status, "uncertain": result.get("uncertain"),
                            "receipts": receipts, "restart_unavailable": reloaded.unavailable}
                print("finalize incarnation swap", observed)
                self.assertEqual((status, result.get("uncertain")), (503, True), observed)
                self.assertEqual(receipts, [], observed)
                self.assertTrue(room.unavailable)
                self.assertEqual(room.members, [])
                self.assertFalse(any(m["t"] == "edit.reset" for m in a.messages))
                self.assertTrue(any(m.get("block") == "restore-uncertain" for m in a.messages))
                self.assertIsNotNone(archive_id)
                self.assertTrue((room.dir / (archive_id + ".jsonl")).is_file(), observed)
                self.assertFalse(reloaded.unavailable, observed)
                self.assertEqual((reloaded.base, reloaded.updates), (1, []))
                self.assertEqual(len(reloaded.recoveries()), 1, observed)
