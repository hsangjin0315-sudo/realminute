from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import test_access
from realminute import access, access_migration, live, pretranscribe, web
from realminute.recording import SessionManager
from test_recording_segments import _tone_chunks

TITLE = "Synthetic unclaimed call"
MEMO = "Synthetic unclaimed memo"
FILE_NAME = "synthetic-plan.txt"
FILE = b"synthetic attachment"
GUEST = {"id": "guest@example.com", "name": "Guest", "groups": ["guest"]}
SECOND = {"id": "second@example.com", "name": "Second admin", "groups": ["admins"]}
GONE = {"id": "gone@example.com", "name": "Gone", "groups": [], "status": "suspended"}
EVERYONE = ("seojin", "minho", "guest", "admin", "second")
READS = (*test_access.CONTENT_PATHS[:-1], "/api/meetings/audio?session_id={sid}", "/api/meetings/inputs?session_id={sid}",
         "/api/meetings/attachments?session_id={sid}", "/api/meetings/photos?session_id={sid}",
         "/api/meetings/recovery/status?session_id={sid}")
BEGIN, CHUNK, FINISH, ATTACH, ASSIGN, LIST = (
    "/api/meetings/unassigned" + tail for tail in ("/start", "/chunk", "/stop", "/attachment", "/assign", ""))


def sha(data):
    return hashlib.sha256(data).hexdigest()


class UnassignedRecordingTest(unittest.TestCase):
    request = test_access.AccessTest.request
    upload_bytes = test_access.AccessTest.upload_bytes
    prepare = test_access.AccessTest.prepare
    root = test_access.AccessTest.root
    listed = test_access.AccessTest.listed
    audit_events = test_access.AccessTest.audit_events

    def setUp(self):
        test_access.AccessTest.setUp(self)
        self.people = [{**account, "email": account["id"], "groups": account.get("groups", []), "status": "active"}
                       for account in (*test_access.ACCOUNTS.values(), GUEST, SECOND)] + [{**GONE, "email": GONE["id"]}]
        for patch in (mock.patch.dict(test_access.ACCOUNTS, {"guest": GUEST, "second": SECOND, "gone": GONE}),
                      mock.patch.object(web, "_PEOPLE", lambda: self.people),
                      mock.patch.object(web, "_INACTIVE", lambda: [GONE["id"]])):
            patch.start()
            self.addCleanup(patch.stop)
        self.chunks = _tone_chunks(617, 3)
        self.key = uuid.uuid4().hex

    def ask(self, user, method, path, body=None, status=200):
        got, raw = self.request(user, method, path, body)
        self.assertEqual(got, status, (path, raw))
        for secret in (TITLE, MEMO, FILE_NAME):
            self.assertNotIn(secret, raw, path)
        return json.loads(raw)

    def begin(self, user="admin", status=200, **extra):
        return self.ask(user, "POST", BEGIN, {
            "device_recording_key": self.key, "mime_type": "audio/webm", "time_zone": "Asia/Seoul",
            "recording_started_at": "2026-12-20T10:00:00+09:00", **extra}, status)

    def send(self, sid, seq, user="admin", status=200, data=None):
        got, raw = self.upload_bytes(user, f"{CHUNK}?session_id={sid}&seq={seq}", data or self.chunks[seq])
        self.assertEqual(got, status, raw)
        return json.loads(raw)

    def attach(self, sid, user="admin", status=200):
        got, raw = self.upload_bytes(user, f"{ATTACH}?session_id={sid}&filename={FILE_NAME}", FILE)
        self.assertEqual(got, status, raw)

    def finish(self, sid, user="admin", status=200, **extra):
        return self.ask(user, "POST", FINISH, {
            "session_id": sid, "duration_seconds": 60, "chunk_total": 3, "chunk_produced": 3, "title": TITLE,
            "participants_text": "Synthetic attendee", "project": "Synthetic project", "project_source": "fixed",
            "project_id": "demo", "memo_blocks": [{"id": "L1", "text": MEMO}], "attachments": [sha(FILE)], **extra}, status)

    def received(self):
        sid = self.begin()["session_id"]
        for seq in range(3):
            self.send(sid, seq)
        self.attach(sid)
        self.assertTrue(self.finish(sid)["complete"])
        return sid

    def assign(self, sid, to="seojin", user="admin", status=200):
        account = test_access.ACCOUNTS.get(to, {"id": to})["id"]
        return self.ask(user, "POST", ASSIGN, {"session_id": sid, "account": account}, status)

    def rows(self, user="admin"):
        return {row["session_id"]: row["state"] for row in self.ask(user, "GET", LIST)["recordings"]}

    def session(self, sid):
        return self.backend.session_manager.get_session(sid)

    def intakes(self):
        return [sid for sid in self.backend.session_manager.sessions if sid != self.sid]

    def restart(self, root=None):
        self.backend.recordings_dir = root or self.root()
        self.backend.session_manager = SessionManager(self.backend.recordings_dir)
        self.backend.session_manager.backups = self.backend.backup_manager

    def lose_bindings(self):
        for path in (self.root() / "_device_recording_keys").iterdir():
            path.unlink()

    def hears(self, user, sid):
        got, raw = self.request(user, "GET", f"/api/meetings/audio?session_id={sid}")
        return got == 200

    def assert_hidden(self, sid, users=EVERYONE):
        for user in users:
            for path in READS:
                self.ask(user, "GET", path.format(sid=sid), status=404)
            for route, body in (("memo", {"memo_text": "x"}), ("transcribe", {}), ("delete", {}), ("discard", {})):
                got, raw = self.request(user, "POST", f"/api/meetings/{route}", {"session_id": sid, **body})
                self.assertEqual(got, 404, (user, route, raw))
            self.assertNotIn(sid, self.listed(user)[0])
            self.assertNotIn(sid, self.listed(user, "?q=Synthetic")[0])

    def test_the_intake_keeps_every_byte_and_input_and_gives_nobody_the_meeting(self):
        sid = self.received()
        session = self.session(sid)
        self.assertEqual(session.audio_path.read_bytes(), b"".join(self.chunks))
        self.assertEqual((session.status, session.duration_seconds), ("completed", 60))
        self.assertEqual((session.title, session.project, session.project_id), (TITLE, "Synthetic project", ""))
        self.assertEqual([block["text"] for block in web.memo_lines.read_blocks(session)], [MEMO])
        self.assertEqual((session.owner or "", session.owner_name or ""), ("", ""))
        self.assertIsNone(self.backend.job_store.latest(sid, "minutes"))
        self.assert_hidden(sid)
        self.assertEqual(self.rows(), {sid: "received"})
        listed = self.ask("admin", "GET", LIST)
        self.assertEqual(set(listed["recordings"][0]), {"session_id", "recorded_at", "state"})
        shown = [row["session_id"] for row in self.ask("admin", "GET", "/api/meetings/access")["meetings"]]
        self.assertEqual(shown, [self.sid])
        self.assertNotIn(sid, [row["session_id"] for row in live.HUB.live_sessions()] if live.HUB.live_sessions else [])

    def test_only_a_signed_in_active_administrator_takes_in_lists_or_assigns(self):
        for user in ("seojin", "guest", "gone"):
            self.begin(user, status=403)
            self.ask(user, "GET", LIST, status=403)
        self.begin(None, status=401)
        self.assertEqual(self.intakes(), [])
        sid = self.begin()["session_id"]
        self.send(sid, 0, "seojin", status=403)
        self.attach(sid, "guest", status=403)
        self.finish(sid, "seojin", status=403)
        for seq in range(3):
            self.send(sid, seq)
        self.attach(sid)
        self.finish(sid)
        self.assign(sid, user="seojin", status=403)

    def test_the_intake_routes_accept_no_other_meeting(self):
        self.send(self.sid, 0, status=404)
        self.finish(self.sid, status=404)
        self.assign(self.sid, status=404)

    def test_an_unfinished_intake_cannot_be_assigned_and_resumes_after_a_restart(self):
        sid = self.begin()["session_id"]
        self.send(sid, 0)
        self.assertEqual(self.rows(), {sid: "receiving"})
        self.assign(sid, status=409)
        self.finish(sid, status=409)
        self.assert_hidden(sid)
        self.restart()
        again = self.begin("second")
        self.assertEqual((again["session_id"], again["complete"], again["attachments"]), (sid, False, []))
        self.assertEqual(again["receipts"]["0"]["sha"], sha(self.chunks[0]))
        for seq in range(3):
            self.send(sid, seq, "second")
        self.finish(sid, "second", status=409)
        self.assertEqual(self.rows(), {sid: "receiving"})
        self.attach(sid, "second")
        self.assertEqual(self.begin()["attachments"], [sha(FILE)])
        self.assertTrue(self.finish(sid, "second")["complete"])
        self.assertEqual(self.session(sid).audio_path.read_bytes(), b"".join(self.chunks))

    def test_inputs_that_were_not_saved_keep_the_intake_open(self):
        sid = self.begin()["session_id"]
        for seq in range(3):
            self.send(sid, seq)
        self.attach(sid)
        with mock.patch.object(web.memo_lines, "merge_outside", side_effect=OSError("synthetic full disk")):
            self.finish(sid, status=409)
        self.assign(sid, status=409)
        self.assertTrue(self.finish(sid)["complete"])
        self.assertEqual([block["text"] for block in web.memo_lines.read_blocks(self.session(sid))], [MEMO])

    def test_repeats_and_two_administrators_make_one_recording(self):
        with ThreadPoolExecutor(max_workers=4) as callers:
            sids = {reply["session_id"] for reply in callers.map(self.begin, ["admin", "second"] * 3)}
        self.assertEqual(len(sids), 1)
        sid = self.received()
        self.assertEqual({sid}, sids)
        self.assertTrue(self.begin("second")["complete"])
        self.assign(sid)
        self.assertTrue(self.begin("second")["complete"])
        self.assertEqual(self.intakes(), [sid])

    def test_the_claim_and_the_intake_of_one_recording_exclude_each_other(self):
        def claim(status):
            who = test_access.ACCOUNTS["seojin"]["id"]
            return self.ask("seojin", "POST", "/api/meetings/start", {
                "device_recording_key": self.key, "device_principal": sha(who.encode()), "claimed_account": who,
                "mime_type": "audio/webm"}, status)

        claimed = claim(200)["session_id"]
        self.assertEqual(self.begin(status=409)["block"], "device-claimed")
        self.lose_bindings()
        self.assertEqual(self.begin(status=409)["block"], "device-claimed")
        self.assertEqual(self.intakes(), [claimed])
        self.key = uuid.uuid4().hex
        sid = self.received()
        self.assertEqual(claim(409)["block"], "device-received")
        self.lose_bindings()
        self.assertEqual(claim(409)["block"], "device-received")
        self.assertEqual(self.begin()["session_id"], sid)
        self.assertEqual(sorted(self.intakes()), sorted([claimed, sid]))
        self.assertEqual(self.rows(), {sid: "received"})

    def test_a_claimed_backup_recording_is_not_taken_in(self):
        who = test_access.ACCOUNTS["seojin"]["id"]
        main = self.ask("seojin", "POST", "/api/meetings/start", {"mime_type": "audio/webm"})["session_id"]
        claimed = self.ask("seojin", "POST", "/api/meetings/start", {
            "device_recording_key": self.key, "device_principal": sha(who.encode()), "claimed_account": who,
            "mime_type": "audio/webm", "backup_of": main})
        self.assertEqual(claimed["backup_of"], main)
        self.assertEqual(self.begin(status=409)["block"], "device-claimed")
        self.lose_bindings()
        self.assertEqual(self.begin(status=409)["block"], "device-claimed")
        self.assertEqual(self.rows(), {})

    def test_an_unreadable_state_is_never_answered_as_taken_in(self):
        sid = self.begin()["session_id"]
        for seq in range(3):
            self.send(sid, seq)
        path = self.session(sid).session_dir / "metadata.json"
        stored = json.loads(path.read_text(encoding="utf-8"))
        for text in (json.dumps({**stored, "handed_to": {"id": ""}}), json.dumps({**stored, "handed_to": None}), "{"):
            path.write_text(text, encoding="utf-8")
            self.restart()
            self.assertNotIn("complete", self.begin(status=409))
            self.assertEqual(self.intakes(), [sid])

    def test_only_an_owner_or_an_open_or_closed_intake_answers_for_the_recording(self):
        sid = self.begin()["session_id"]
        for seq in range(3):
            self.send(sid, seq)
        path = self.session(sid).session_dir / "metadata.json"
        stored = json.loads(path.read_text(encoding="utf-8"))
        bindings = {file: file.read_bytes() for file in (self.root() / "_device_recording_keys").iterdir()}
        bare = {key: value for key, value in stored.items() if key != "handed_to"}
        damaged = (bare, {**stored, "handed_to": {"id": 5}}, {**stored, "handed_to": {"id": ["x"]}},
                   {**stored, "handed_to": {"id": 5, "intake": "unknown"}})
        for bound in (True, False):
            for meta in damaged + (({},) if bound else ()):
                with self.subTest(bound=bound, meta=meta.get("handed_to", sorted(meta)[:1])):
                    for file, data in bindings.items():
                        file.write_bytes(data)
                    path.write_text(json.dumps(meta), encoding="utf-8")
                    self.restart()
                    if not bound:
                        self.lose_bindings()
                    reply = self.begin(status=409)
                    self.assertEqual(reply["block"], "intake-damaged")
                    self.assertNotIn("complete", reply)
                    self.assertEqual(self.intakes(), [sid])
        for handed_to, complete in (({"id": "", "intake": "receiving"}, False), ({"id": "", "intake": "received"}, True),
                                    ({"id": "seojin@example.com"}, True)):
            with self.subTest(handed_to=handed_to):
                path.write_text(json.dumps({**stored, "handed_to": handed_to}), encoding="utf-8")
                self.restart()
                self.assertIs(self.begin()["complete"], complete)
                self.assertEqual(self.intakes(), [sid])

    def test_the_assigned_account_gets_the_meeting_and_the_administrator_does_not(self):
        sid = self.received()
        self.assign(sid)
        self.assertEqual(self.rows(), {})
        self.assertTrue(self.hears("seojin", sid))
        self.assertIn(sid, self.listed("seojin")[0])
        status, raw = self.request("seojin", "GET", f"/api/meetings/session?id={sid}")
        self.assertEqual(status, 200)
        self.assertIn(TITLE, raw)
        self.assert_hidden(sid, ("minho", "guest", "admin", "second"))
        self.assign(sid)
        self.assertEqual(self.assign(sid, "minho", "second", status=409)["block"], "handed")
        self.assertEqual(self.session(sid).handed_to["id"], "seojin@example.com")

        grant = {"session_id": sid, "user": "admin@example.com", "role": "viewer", "listen": True}
        self.ask("admin", "POST", "/api/meetings/access", grant)
        self.assertTrue(self.hears("admin", sid))
        self.assertIn(("admin", "access/grant", "allowed"), self.audit_events())

    def test_no_access_is_granted_before_an_owner_is_assigned(self):
        sid = self.received()
        self.ask("admin", "POST", "/api/meetings/access",
                 {"session_id": sid, "user": "admin@example.com", "role": "editor"}, status=409)
        self.assertEqual(access.read_grants(self.root(), sid), [])
        self.assert_hidden(sid)

    def test_only_another_active_account_that_is_no_guest_can_be_assigned(self):
        sid = self.received()
        for to in ("guest", "gone", "nobody@example.com", "admin"):
            self.assign(sid, to, status=409)
        with mock.patch.object(web, "_PEOPLE", mock.Mock(side_effect=OSError("synthetic outage"))):
            self.assign(sid, status=503)
        self.assertEqual(self.rows(), {sid: "received"})
        offered = {account["id"] for account in self.ask("admin", "GET", LIST)["accounts"]}
        self.assertEqual(offered & {"guest@example.com", "gone@example.com", "admin@example.com"}, set())
        self.assertIn("seojin@example.com", offered)

    def test_two_administrators_assigning_at_once_settle_on_one_account(self):
        sid = self.received()

        def assign(pair):
            user, to = pair
            return self.request(user, "POST", ASSIGN, {"session_id": sid, "account": test_access.ACCOUNTS[to]["id"]})[0]

        with ThreadPoolExecutor(max_workers=2) as callers:
            self.assertEqual(sorted(callers.map(assign, (("admin", "seojin"), ("second", "minho")))), [200, 409])
        self.assertEqual(self.hears("seojin", sid) + self.hears("minho", sid), 1)

    def test_nothing_is_taken_in_or_assigned_without_its_audit_record(self):
        refuse = mock.patch.object(access, "append_line", side_effect=OSError("synthetic full disk"))
        with refuse:
            self.begin(status=503)
        sid = self.received()
        with refuse:
            self.assign(sid, status=503)
        self.assertEqual(self.rows(), {sid: "received"})
        self.assign(sid)
        lines = [json.loads(line) for path in (self.root() / "_audit").glob("*.jsonl")
                 for line in path.read_text(encoding="utf-8").splitlines()]
        kept = [line for line in lines if line["action"].startswith("unassigned/")]
        self.assertEqual({(line["action"], line["result"]) for line in kept},
                         {("unassigned/start", "allowed"), ("unassigned/stop", "allowed"), ("unassigned/assign", "allowed")})
        self.assertEqual(kept[-1]["subject"], {"user": "seojin@example.com"})
        self.assertFalse(any(secret in json.dumps(kept) for secret in (TITLE, MEMO, FILE_NAME)))

    def test_an_assignment_that_was_not_saved_changes_nothing(self):
        sid = self.received()
        with mock.patch.object(type(self.session(sid)), "_save_metadata", side_effect=OSError("synthetic full disk")):
            self.assign(sid, status=503)
        self.assertEqual(self.rows(), {sid: "received"})
        self.assertFalse(self.hears("seojin", sid))
        self.assign(sid)
        self.restart()
        self.assertTrue(self.hears("seojin", sid))

    def test_a_restored_backup_keeps_each_state_hidden_and_usable(self):
        done = self.received()
        assigned_key, self.key = self.key, uuid.uuid4().hex
        half = self.begin()["session_id"]
        self.send(half, 0)
        half_key, self.key = self.key, uuid.uuid4().hex
        given = self.received()
        self.assign(given)
        audio = self.session(done).audio_path.read_bytes()
        copies = tempfile.TemporaryDirectory()
        self.addCleanup(copies.cleanup)
        restored = Path(copies.name) / "recordings"
        shutil.copytree(self.root(), restored)
        self.assertNotEqual(assigned_key, half_key)
        self.restart(restored)
        self.assertEqual(self.rows(), {done: "received", half: "receiving"})
        self.assert_hidden(done)
        self.assert_hidden(half)
        self.assertTrue(self.hears("seojin", given))
        self.assertEqual(self.session(done).audio_path.read_bytes(), audio)

        access_migration.migrate(restored, ["seojin@example.com", "minho@example.com"], ["demo"],
                                 orphan_owner="minho@example.com")
        self.restart(restored)
        self.assert_hidden(done)
        self.assign(done)
        self.assertTrue(self.hears("seojin", done))
        self.assertFalse(self.hears("minho", done))

        self.key = half_key
        self.assertEqual(self.begin()["session_id"], half)
        for seq in (1, 2):
            self.send(half, seq)
        self.attach(half)
        self.assertTrue(self.finish(half)["complete"])

    def test_an_unreadable_state_stays_hidden_and_is_reported(self):
        sid = self.received()
        (self.root() / "_access").mkdir(exist_ok=True)
        (self.root() / "_access" / "projects.json").write_text(json.dumps(
            {"projects": {}, "orphan_owner": "minho@example.com"}), encoding="utf-8")
        path = self.session(sid).session_dir / "metadata.json"
        stored = json.loads(path.read_text(encoding="utf-8"))
        for text in ("{", json.dumps({**stored, "handed_to": None}), json.dumps({**stored, "handed_to": {"id": ""}})):
            path.write_text(text, encoding="utf-8")
            self.restart()
            for user in EVERYONE:
                self.assertFalse(self.hears(user, sid))
                self.assertNotIn(sid, self.listed(user)[0])
            self.assertEqual(self.rows(), {sid: "damaged"})
            self.assign(sid, status=409)

    def test_an_ordinary_meeting_titled_unassigned_stays_listed(self):
        made = SessionManager(self.root()).create_session(title="unassigned", owner="seojin@example.com")
        self.restart()
        self.assertIn(made.session_id, self.listed("seojin")[0])
        self.assertEqual(self.rows(), {})

    def test_a_server_that_does_not_judge_access_keeps_it_closed(self):
        sid = self.received()
        with mock.patch.object(web, "_ACCESS", False):
            self.assertNotIn(sid, self.listed("minho")[0])
            self.assertFalse(self.hears("minho", sid))
            self.assertEqual(self.request("admin", "POST", BEGIN, {"device_recording_key": self.key})[0], 404)

    def test_audio_is_not_transcribed_while_it_arrives(self):
        sid = self.begin(recording_started_at=datetime.now(timezone.utc).isoformat())["session_id"]
        self.send(sid, 0)
        transcriber = mock.Mock(PRETRANSCRIBE_COMPATIBLE=True, PRETRANSCRIBE_DIRNAME="pre", CHUNK_THRESHOLD_SEC=0, CHUNK_SECONDS=1)
        transcriber.detect_max_volume_db.return_value = None
        transcriber.pretranscribe_chunk.return_value = "new"
        worker = pretranscribe.PretranscribeWorker(
            self.backend.session_manager, self.backend.job_store, self.root(),
            lambda: transcriber, lambda language: "transcribe", client_factory=mock.Mock())
        with mock.patch.object(type(self.session(sid)), "recording_elapsed_sec", return_value=600), \
                mock.patch.dict("os.environ", {pretranscribe.PRETRANSCRIBE_ENV: "1"}), \
                mock.patch.object(self.backend.job_store, "has_active", return_value=False):
            worker.run_once()
            transcriber.pretranscribe_chunk.assert_not_called()
            self.session(sid).handed_to = {}
            worker.run_once()
            transcriber.pretranscribe_chunk.assert_called_once()


if __name__ == "__main__":
    unittest.main()
