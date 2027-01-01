"""Regression tests for the list filter, presence, upload, intake blocking and cleanup fixes."""
from __future__ import annotations

import hashlib
import http.client
import itertools
import json
import os
import socket
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import test_access
from realminute import access, intake, live, transcribe, web
from realminute.recording import RecordingServer
from realminute.recording.inputs import sweep_orphan_upload_temps
from realminute.recording.session import RecordingSession

PEOPLE = test_access.ACCOUNTS


class _AccessCase(unittest.TestCase):
    setUp = test_access.AccessTest.__dict__["setUp"]
    request = test_access.AccessTest.__dict__["request"]
    prepare = test_access.AccessTest.__dict__["prepare"]
    listed = test_access.AccessTest.__dict__["listed"]
    upload_bytes = test_access.AccessTest.__dict__["upload_bytes"]

    def root(self):
        return Path(self.backend.session_manager.base_dir)

    def session(self, sid):
        return self.backend.session_manager.get_session(sid)


class WikiFilterTest(_AccessCase):
    def test_a_filter_sees_meetings_beyond_the_first_page_of_200(self):
        for _ in range(200):
            self.prepare("seojin")
        for access_on in (True, False):
            with mock.patch.object(web, "_ACCESS", access_on):
                listed, total = self.listed("seojin", "?wiki=none&limit=200")
                rest, _ = self.listed("seojin", "?wiki=none&limit=200&offset=200")
            self.assertEqual((total, len(listed), len(rest)), (201, 200, 1), access_on)


class ListPermissionTest(_AccessCase):
    """Judging in memory before reading details must show exactly what judging the full rows showed."""

    VIEWERS = {**PEOPLE, "guest": {"id": "guest@example.com", "name": "G", "groups": ["guest"]},
               "gone": {"id": "gone@example.com", "name": "Gone", "groups": ["team-a"]}}

    def build(self):
        kinds = ("plain", "granted", "removed", "orphan", "unassigned", "backup", "damaged", "gone-owner")
        sids = {kind: self.prepare("seojin", kind) for kind in kinds}
        folder = self.root() / "_access"
        folder.mkdir(exist_ok=True)
        (folder / f"{sids['granted']}.json").write_text(json.dumps({"grants": [
            {"group": "team-a", "role": "viewer"}, {"user": PEOPLE["yuna"]["id"], "role": "editor"}]}),
            encoding="utf-8")
        access.change_projects(self.root(), lambda data: (
            data.update(orphan_owner=PEOPLE["outsider"]["id"]),
            data["projects"].update(p1={"members": [PEOPLE["minho"]["id"]],
                                        "removed": {PEOPLE["seojin"]["id"]: "2026-01-01T00:00:00+00:00"}})))
        changes = {
            "removed": {"project_source": "fixed", "project_id": "p1"},
            "orphan": {"owner": ""},
            "unassigned": {"handed_to": {"intake": "received"}},
            "backup": {"backup_of": sids["granted"], "owner": PEOPLE["minho"]["id"]},
            "gone-owner": {"owner": "gone@example.com"},
        }
        for kind, values in changes.items():
            session = self.session(sids[kind])
            for name, value in values.items():
                setattr(session, name, value)
            session._save_metadata()
        self.session(sids["damaged"]).metadata_damaged = True

    def test_every_viewer_and_meeting_matches_judging_the_full_rows(self):
        self.build()
        search = self.backend.session_manager.search_sessions
        base = dict(query=None, status=None, since=None, kind=None, project=None, participant=None,
                    sort="date_desc")
        seen = set()
        with mock.patch.object(web, "_INACTIVE", lambda: ["gone@example.com"]):
            for name, who in self.VIEWERS.items():
                handler = object.__new__(test_access._Host)
                handler._meet_identity = lambda who=who: who
                every, _ = search(**base, limit=200, offset=0)
                expected = [r["session_id"] for r in handler._meet_visible_rows(self.backend, every)]
                seen.add(len(expected))
                for limit, offset in itertools.product((1, 3, 30), (0, 2, 99)):
                    reads = []
                    original = RecordingSession.to_dict
                    with mock.patch.object(RecordingSession, "to_dict",
                                           lambda s, **kw: reads.append(s) or original(s, **kw)):
                        rows, total = handler._meet_search_sessions(self.backend, **base, limit=limit, offset=offset)
                    self.assertEqual(([r["session_id"] for r in rows], total),
                                     (expected[offset:offset + limit], len(expected)), (name, limit, offset))
                    self.assertEqual(len(reads), len(rows), (name, limit, offset))
        self.assertGreater(len(seen), 2, "the matrix must tell viewers apart")


class PresenceTest(unittest.TestCase):
    MESSAGE = {"t": "presence", "presence": {
        "people": [{"who": str(i), "sid": sid, "field": "f", "recording": {"sid": sid}}
                   for i, sid in enumerate(("a", "a", "b", "b"))],
        "editing": {"a": [1], "b": [2]}, "editing_screens": {}}}

    def test_one_judgement_per_meeting_per_message_and_none_kept_after_it(self):
        for levels in itertools.product((0, 1), repeat=2):
            allowed = dict(zip("ab", levels))
            calls = []
            level = lambda sid: calls.append(sid) or allowed[sid]
            for _ in range(2):
                calls.clear()
                out = live.scoped(self.MESSAGE, level, "me")["presence"]
                self.assertEqual(sorted(calls), ["a", "b"], levels)
                self.assertEqual([p["sid"] for p in out["people"]],
                                 [sid if allowed[sid] else "" for sid in "aabb"], levels)
                self.assertEqual(sorted(out["editing"]), [s for s in "ab" if allowed[s]], levels)
            allowed["a"] = 1 - allowed["a"]
            out = live.scoped(self.MESSAGE, level, "me")["presence"]
            self.assertEqual("a" in out["editing"], bool(allowed["a"]), "a revoked grant applies to the next message")


class UploadSpoolTest(_AccessCase):
    PATH = "/api/meetings/upload?title=Audio"

    def staged(self):
        folder = self.root() / "_upload_staging"
        return list(folder.iterdir()) if folder.is_dir() else []

    def test_binary_audio_is_saved_from_a_file_that_is_then_removed(self):
        audio = os.urandom(3 * 1024 * 1024)
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_read_body", side_effect=AssertionError("in memory")):
            status, raw = self.upload_bytes("seojin", self.PATH, audio)
        self.assertEqual(status, 200, raw)
        data = json.loads(raw)
        self.assertEqual(data["bytes_written"], len(audio))
        self.assertEqual(self.session(data["session_id"]).audio_path.read_bytes(), audio)
        self.assertEqual(self.staged(), [])

    def test_a_cut_connection_leaves_nothing_behind(self):
        before = set(self.backend.session_manager.sessions)
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall((f"POST {self.PATH} HTTP/1.1\r\nHost: x\r\nX-Requested-With: XMLHttpRequest\r\n"
                      "X-Demo-User: seojin\r\nContent-Type: application/octet-stream\r\n"
                      "Content-Length: 1000\r\n\r\n").encode() + b"x" * 10)
        sock.shutdown(socket.SHUT_WR)
        reply = sock.recv(65536)
        sock.close()
        self.assertIn(b" 408 ", reply.split(b"\r\n")[0])
        self.assertEqual(self.staged(), [])
        self.assertEqual(set(self.backend.session_manager.sessions), before)

    def test_refused_and_failed_saves_remove_the_file(self):
        status, raw = self.upload_bytes("seojin", self.PATH + "&session_id=20200101_000000_none", b"audio")
        self.assertNotEqual(status, 200, raw)
        self.assertEqual(self.staged(), [])
        with mock.patch("shutil.copyfileobj", side_effect=OSError("disk full")):
            try:
                status, _ = self.upload_bytes("seojin", self.PATH, b"audio")
            except (OSError, http.client.HTTPException):
                status = 0
        self.assertNotEqual(status, 200)
        self.assertEqual(self.staged(), [])

    def test_the_orphan_sweep_removes_what_a_killed_process_left(self):
        left = self.root() / "_upload_staging" / "left.tmp"
        left.parent.mkdir()
        left.write_bytes(b"synthetic")
        os.utime(left, (0, 0))
        sweep_orphan_upload_temps(self.root())
        self.assertEqual(self.staged(), [])

    def test_oversized_bodies_are_refused_before_anything_is_written(self):
        with mock.patch.object(web, "_MEET_UPLOAD_MAX", 4):
            status, _ = self.upload_bytes("seojin", self.PATH, b"audio")
        self.assertEqual(status, 413)
        self.assertEqual(self.staged(), [])


class BlockedAccountsRouteTest(_AccessCase):
    ROWS = [{"id": "a", "status": "active"}, {"id": "s", "status": "suspended"}, {"id": "d", "status": "deleted"}]

    def ask(self, user, people):
        with mock.patch.object(web, "_PEOPLE", people):
            status, raw = self.request(user, "POST", "/api/meetings/relay-seen", {"intake_accounts": True})
        return status, json.loads(raw)

    def test_only_administrators_get_the_suspended_and_deleted_accounts(self):
        status, data = self.ask("admin", lambda: self.ROWS)
        self.assertEqual((status, data["blocked"]), (200, ["d", "s"]))
        self.assertLessEqual(data["version"], time.time_ns() // 1000)
        self.assertEqual(self.ask("seojin", lambda: self.ROWS)[0], 403)

    def test_a_host_without_accounts_or_a_failed_read_sends_no_empty_list(self):
        status, data = self.ask("admin", None)
        self.assertEqual((status, "blocked" in data), (200, False))

        def broken():
            raise OSError("database")

        status, data = self.ask("admin", broken)
        self.assertEqual((status, "blocked" in data), (503, False))


class BlockedAccountsPullTest(unittest.TestCase):
    def puller(self, server, worker):
        self.puts, self.logged = [], []

        def fake(method, url, body=None, headers=None):
            if url.endswith("/api/meetings/relay-seen"):
                status, data = server
                return status, json.dumps(data).encode()
            self.puts.append((method, url, json.loads(body)))
            return worker, b"{}"

        return intake.Puller("https://intake.example", "t", "http://backend.example", Path("unused"), http=fake,
                             log=self.logged.append)

    def run_rounds(self, puller, rounds=2):
        results = []
        for _ in range(rounds):
            puller._sync_blocked(results)
        return results

    def test_every_round_sends_the_list_so_a_failure_is_retried(self):
        puller = self.puller((200, {"version": 7, "blocked": ["s"]}), 500)
        results = self.run_rounds(puller)
        self.assertEqual(self.puts, [("PUT", "https://intake.example/intake/v1/pull/blocked-accounts",
                                      {"version": 7, "blocked": ["s"]})] * 2)
        self.assertEqual([r["outcome"] for r in results], ["retry", "retry"])

    def test_old_server_and_old_worker_are_not_errors(self):
        for server, worker in (((200, {"ok": True, "erase": []}), 200),
                               ((200, {"version": 1, "blocked": ["s"]}), 405)):
            self.assertEqual(self.run_rounds(self.puller(server, worker)), [], (server, worker))
        self.assertEqual(len(self.logged), 1, "an old Worker is named once")

    def test_an_unreadable_list_is_not_sent(self):
        for status in (403, 503, 0):
            results = self.run_rounds(self.puller((status, {}), 200), rounds=1)
            self.assertEqual((self.puts, [r["outcome"] for r in results]), ([], ["retry"]), status)


class FileNotReadyTest(unittest.TestCase):
    def test_a_file_still_processing_after_the_wait_is_a_named_error(self):
        def urlopen(request, timeout=None):
            url = request.full_url
            body = {"file": {"state": "PROCESSING", "name": "files/x"}} if "upload-target" in url else {"state": "PROCESSING"}
            reply = mock.MagicMock()
            reply.__enter__.return_value.headers = {"X-Goog-Upload-URL": "https://upload-target.example"}
            reply.__enter__.return_value.read.return_value = json.dumps(body).encode()
            return reply

        with tempfile.TemporaryDirectory() as tmp, mock.patch("urllib.request.urlopen", urlopen), \
                mock.patch("time.sleep"):
            audio = Path(tmp) / "a.wav"
            audio.write_bytes(b"synthetic")
            with self.assertRaisesRegex(transcribe.FileNotReadyError, "준비가 늦어"):
                transcribe.GeminiTranscribeClient(api_key="synthetic").upload_file(audio)

    def test_it_is_retried_within_the_existing_bound(self):
        attempts = len(transcribe.NETWORK_RETRY_BACKOFF_SEC)
        for failures, succeeds in ((1, True), (attempts, True), (attempts + 1, False)):
            calls = []

            def call():
                calls.append(1)
                if len(calls) <= failures:
                    raise transcribe.FileNotReadyError("늦음")
                return {"ok": 1}

            with mock.patch("time.sleep"):
                run = lambda: transcribe._transcribe_chunk_with_quota_retry(None, Path("x"), None, "m", "d", 3, call=call)
                if succeeds:
                    self.assertEqual(run(), {"ok": 1})
                else:
                    with self.assertRaises(transcribe.FileNotReadyError):
                        run()
            self.assertEqual(len(calls), min(failures, attempts) + 1)


class CleanupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "recordings"
        self.backend = self.server()

    def server(self):
        return RecordingServer("127.0.0.1", 0, self.dir, bind=False)

    def test_the_stall_sweep_reads_no_meeting_details_and_skips_unassigned_ones(self):
        manager = self.backend.session_manager
        kept, unassigned = manager.create_session(title="a"), manager.create_session(title="b")
        unassigned.handed_to = {"intake": "received"}
        looked = []
        original = manager.get_session_for_write
        with mock.patch.object(RecordingSession, "to_dict", side_effect=AssertionError("read")), \
                mock.patch.object(manager, "get_session_for_write",
                                  lambda sid: looked.append(sid) or original(sid)):
            self.backend.sweep_stalled()
        self.assertEqual(looked, [kept.session_id])

    def erase_file(self):
        return self.dir / "_cloud_erase.json"

    def test_a_missing_erase_list_is_empty_and_an_unreadable_one_is_never_overwritten(self):
        self.assertEqual(self.backend.cloud_erase_pending(), [])
        for damage, error in (("{broken", ValueError), ('{"a": 1}', ValueError), (None, OSError)):
            if damage is None:
                self.erase_file().unlink()
                self.erase_file().mkdir()
            else:
                self.erase_file().write_text(damage, encoding="utf-8")
            for call in (self.backend.cloud_erase_pending, lambda: self.backend.cloud_erase_add("new"),
                         lambda: self.backend.cloud_erase_ack(["old"])):
                with self.assertRaises(error):
                    call()
            if damage is not None:
                self.assertEqual(self.erase_file().read_text(encoding="utf-8"), damage)

    def test_a_purge_that_cannot_record_the_erase_is_finished_after_a_restart(self):
        old = (datetime.now() - timedelta(days=1)).isoformat()
        trash = self.dir / "_trash" / "20200101_000000_a__20200101T000000"
        trash.mkdir(parents=True)
        (trash / "metadata.json").write_text(json.dumps({"purge_after": old}), encoding="utf-8")
        self.erase_file().write_text("{broken", encoding="utf-8")
        self.assertEqual(self.backend.sweep_expired_trash(), [])
        self.assertTrue((trash / "metadata.json").is_file())
        self.erase_file().write_text('["earlier"]', encoding="utf-8")
        self.assertEqual(self.server().sweep_expired_trash(), [trash.name])
        self.assertEqual(self.backend.cloud_erase_pending(), ["earlier", "20200101_000000_a"])


if __name__ == "__main__":
    unittest.main()
