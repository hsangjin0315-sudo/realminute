from __future__ import annotations

import contextlib
import http.client
import io
import itertools
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import test_access
import test_minutes_header
from realminute import access, publish, web
from realminute.recording import RecordingServer

STAFF = ("seojin", "minho", "yuna")
GUEST = {"id": "guest@example.com", "name": "Guest", "groups": ["guest"]}
AUDIO = b"synthetic audio " * 64


def ids(*users):
    return [test_access.ACCOUNTS[user]["id"] for user in users]


class RolloutCase(unittest.TestCase):
    request = test_access.AccessTest.request
    upload_bytes = test_access.AccessTest.upload_bytes
    record = test_access.AccessTest.record
    administrator = test_access.AccessTest.administrator
    prepare = test_access.AccessTest.prepare
    listed = test_access.AccessTest.listed

    def setUp(self):
        test_access.AccessTest.setUp(self)
        patch = mock.patch.object(web, "_LIST_PROJECTS", lambda: [{"id": "p1", "label": "Demo project"}])
        patch.start()
        self.addCleanup(patch.stop)

    def root(self) -> Path:
        return Path(self.backend.session_manager.base_dir)

    def access_off(self):
        return mock.patch.object(web, "_ACCESS", False)

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(0, access.main([args[0], str(self.root()), *args[1:]]))
        return out.getvalue()

    def migrate(self, *extra):
        accounts = [arg for uid in ids(*STAFF) for arg in ("--account", uid)]
        return self.cli("migrate", *accounts, "--project", "p1", *extra)

    def restart(self):
        self.backend = RecordingServer("127.0.0.1", 0, self.root(), bind=False)
        patch = mock.patch.object(web, "_MEET_BACKEND", self.backend)
        patch.start()
        self.addCleanup(patch.stop)

    def finished(self, user, **extra):
        sid = self.record(user, **extra)
        self.assertEqual(200, self.upload_bytes(user, f"/api/meetings/chunk?session_id={sid}&seq=0", AUDIO)[0])
        status, raw = self.request(user, "POST", "/api/meetings/stop",
                                   {"session_id": sid, "duration_seconds": 60, "chunk_total": 1, "chunk_produced": 1})
        self.assertEqual(200, status, raw)
        return sid

    def old_meetings(self):
        with self.access_off():
            return {
                "none": self.finished("minho"),
                "known": self.finished("seojin", project="Demo project", project_source="fixed", project_id="p1"),
                "unknown": self.prepare("yuna", project="Gone", project_source="fixed", project_id="gone"),
                "text": self.prepare("minho", project="Demo lab", project_source="etc"),
                "preparing": self.prepare("seojin"),
                "setup": self.sid,
            }

    def meta(self, sid):
        return json.loads(next(self.root().glob(f"{sid}/metadata.json")).read_text(encoding="utf-8"))

    def lists(self):
        return {user: sorted(self.listed(user)[0]) for user in STAFF}

    def status(self, user, sid):
        return self.request(user, "GET", f"/api/meetings/session?id={sid}")[0]


class MigrationTest(RolloutCase):
    def test_every_account_keeps_the_same_meetings_and_edits_and_hears_them(self):
        meetings = self.old_meetings()
        with self.access_off():
            before = self.lists()
        out = self.migrate()
        self.assertIn("프로젝트를 못 찾는 회의: 0", out)
        self.assertNotIn("Demo", out)
        self.restart()
        self.assertEqual(before, self.lists())
        for user in STAFF:
            for name in ("none", "known"):
                sid = meetings[name]
                status, raw = self.request(user, "POST", "/api/meetings/memo",
                                           {"session_id": sid, "memo_text": "Synthetic edit"})
                self.assertEqual(200, status, (user, name, raw))
                self.assertEqual(200, self.request(user, "GET", f"/api/meetings/audio?session_id={sid}")[0],
                                 (user, name))
        self.assertEqual(("fixed", "p1"), (self.meta(meetings["known"])["project_source"],
                                           self.meta(meetings["known"])["project_id"]))
        for name in ("none", "unknown", "text", "preparing"):
            self.assertEqual(access.COMMON_PROJECT_ID, self.meta(meetings[name])["project_id"], name)
        self.assertEqual("Demo lab", self.meta(meetings["text"])["project"])

    def test_a_later_private_meeting_stays_private_however_often_the_migration_runs(self):
        self.old_meetings()
        self.migrate()
        self.restart()
        private = self.finished("seojin")
        self.assertIn("이미 이전", self.migrate())
        self.restart()
        self.assertEqual(200, self.status("seojin", private))
        self.assertEqual(404, self.status("minho", private))
        self.assertNotIn(private, self.listed("minho")[0])

    def test_a_run_that_dies_halfway_finishes_only_the_meetings_it_chose(self):
        meetings = self.old_meetings()
        from realminute import access_migration
        write, calls = access_migration._write_meeting, []

        def die_on_second(*args):
            if calls:
                raise KeyboardInterrupt
            calls.append(1)
            write(*args)

        with mock.patch.object(access_migration, "_write_meeting", die_on_second), \
                self.assertRaises(KeyboardInterrupt):
            self.migrate()
        self.assertIn("이전 상태: 진행 중", self.cli("report"))
        self.restart()
        private = self.prepare("seojin")
        self.assertIn("이어서", self.migrate())
        self.restart()
        self.assertEqual(404, self.status("minho", private))
        self.assertEqual(200, self.status("yuna", meetings["none"]))
        self.assertEqual(200, self.status("yuna", meetings["preparing"]))

    def test_a_run_that_dies_before_the_members_are_written_can_run_again(self):
        meetings = self.old_meetings()
        with mock.patch.object(access, "change_projects", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.migrate()
        self.migrate()
        self.restart()
        self.assertEqual(200, self.status("yuna", meetings["none"]))

    def test_undo_restores_what_the_migration_wrote_and_leaves_what_moved_since(self):
        meetings = self.old_meetings()
        before = {name: self.meta(sid) for name, sid in meetings.items()}
        self.migrate()
        moved = self.meta(meetings["none"])
        moved["project_id"] = "p1"
        (self.root() / meetings["none"] / "metadata.json").write_text(json.dumps(moved), encoding="utf-8")
        self.assertIn("그 뒤 옮겨서 그대로 둔 회의: 1", self.cli("undo"))
        self.assertEqual("p1", self.meta(meetings["none"])["project_id"])
        for name in ("unknown", "text", "preparing"):
            now = self.meta(meetings[name])
            self.assertEqual([before[name].get(k) for k in ("project_source", "project_id")],
                             [now.get(k) for k in ("project_source", "project_id")], name)
        self.assertEqual([], access.read_projects(self.root())["projects"][access.COMMON_PROJECT_ID]["members"])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.migrate()

    def test_a_meeting_that_once_left_an_unlisted_project_is_found(self):
        meetings = self.old_meetings()
        path = self.root() / meetings["known"] / "metadata.json"
        meta = self.meta(meetings["known"])
        meta["project_history"] = [{"id": "closed", "left_at": "2026-01-02T00:00:00+00:00"}]
        path.write_text(json.dumps(meta), encoding="utf-8")
        self.assertIn("프로젝트를 못 찾는 회의: 0", self.migrate())
        self.restart()
        self.assertEqual(200, self.status("yuna", meetings["known"]))

    def test_a_missing_project_list_stops_the_migration(self):
        self.old_meetings()
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            self.cli("migrate", "--account", ids("minho")[0])
        self.assertIn("--project", err.getvalue())
        self.assertIsNone(access.read_projects(self.root()).get("projects"))

    def test_report_names_an_unreadable_meeting_without_its_title(self):
        folder = self.root() / "20260101_090000_Synthetic secret title"
        folder.mkdir()
        (folder / "metadata.json").write_text("{", encoding="utf-8")
        out = self.cli("report")
        self.assertIn("20260101_090000", out)
        self.assertNotIn("secret", out)

    def test_the_common_project_is_offered_only_while_access_is_on(self):
        self.migrate()
        data = json.loads(self.request("minho", "GET", "/api/meetings/projects")[1])
        self.assertEqual(["공용", "Demo project"], [p["label"] for p in data["projects"]])
        self.assertIs(True, data["access"])
        with self.access_off():
            data = json.loads(self.request("minho", "GET", "/api/meetings/projects")[1])
        self.assertEqual(["Demo project"], [p["label"] for p in data["projects"]])
        self.assertNotIn("access", data)


class OldShapeTest(RolloutCase):
    def rewrite(self, sid, **values):
        meta = {**self.meta(sid), **values}
        (self.root() / sid / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")

    def test_ownerless_meetings_are_read_edited_and_heard_and_managed_by_the_named_owner(self):
        with self.access_off():
            old = [self.finished("minho") for _ in range(3)]
        for sid, owner in zip(old, ("", "owner", "익명")):
            self.rewrite(sid, owner=owner, prepared_by={})
        self.migrate("--orphan-owner", ids("yuna")[0])
        self.restart()
        for sid in old:
            for user in STAFF:
                self.assertEqual(200, self.request(user, "POST", "/api/meetings/memo",
                                                   {"session_id": sid, "memo_text": "Synthetic"})[0])
                self.assertEqual(200, self.request(user, "GET", f"/api/meetings/audio?session_id={sid}")[0])
            self.assertEqual(200, self.request("yuna", "GET", f"/api/meetings/access?session_id={sid}")[0])
            self.assertEqual(403, self.request("minho", "GET", f"/api/meetings/access?session_id={sid}")[0])

    def trash(self, user):
        status, raw = self.request(user, "GET", "/api/meetings/sessions?status=deleted")
        self.assertEqual(200, status, raw)
        return [row["session_id"] for row in json.loads(raw)["sessions"]]

    def test_trash_shows_only_what_an_account_manages_once_access_is_on(self):
        with self.access_off():
            sid = self.finished("seojin")
            status, raw = self.request("seojin", "POST", "/api/meetings/delete",
                                       {"session_id": sid, "confirm_title": "Demo call"})
            self.assertEqual(200, status, raw)
            self.assertEqual([sid], self.trash("minho"))
        self.assertIn("프로젝트를 못 찾는 회의: 0", self.migrate())
        self.restart()
        self.assertEqual([sid], self.trash("seojin"))
        self.assertEqual([], self.trash("minho"))

    def test_two_folders_with_one_meeting_id_are_both_moved(self):
        with self.access_off():
            sid = self.finished("minho")
        copy = self.root() / "_trash" / f"{sid}__2"
        copy.mkdir(parents=True)
        (copy / "metadata.json").write_text(json.dumps(self.meta(sid)), encoding="utf-8")
        self.assertIn("「공용」으로 옮긴 회의: 3", self.migrate())
        self.assertEqual(access.COMMON_PROJECT_ID, self.meta(sid)["project_id"])
        moved = json.loads((copy / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(access.COMMON_PROJECT_ID, moved["project_id"])

    def test_a_block_and_an_earlier_removal_survive(self):
        with self.access_off():
            sid = self.finished("minho")
            known = self.finished("seojin", project="Demo project", project_source="fixed", project_id="p1")
        (self.root() / "_access").mkdir(exist_ok=True)
        (self.root() / "_access" / f"{sid}.json").write_text(
            json.dumps({"grants": [{"user": ids("yuna")[0], "role": "none"}]}), encoding="utf-8")
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"members": [], "removed": {ids("yuna")[0]: "2026-01-02T00:00:00+00:00"}}))
        out = self.migrate()
        self.assertIn("다시 넣지 않음: 1", out)
        self.assertIn("차단이 남은 회의: 1", out)
        self.restart()
        self.assertEqual(404, self.status("yuna", sid))
        self.assertEqual(404, self.status("yuna", known))
        self.assertEqual(200, self.status("minho", known))

    def test_a_backup_recording_follows_its_meeting(self):
        with self.access_off():
            sid = self.record("minho")
            status, raw = self.request("yuna", "POST", "/api/meetings/start",
                                       {"backup_of": sid, "time_zone": "Asia/Seoul", "mime_type": "audio/webm"})
            self.assertEqual(200, status, raw)
            backup = json.loads(raw)["session_id"]
        self.assertIn("프로젝트를 못 찾는 회의: 0", self.migrate())
        self.restart()
        self.assertEqual(200, self.upload_bytes("yuna", f"/api/meetings/chunk?session_id={backup}&seq=0", AUDIO)[0])
        self.assertEqual(200, self.status("minho", sid))

    def test_editing_the_minutes_of_a_moved_meeting_keeps_its_project_text(self):
        self.migrate()
        self.restart()
        self.backend.job_store.update("example-access-job", stage="cancelled")
        index = self.root() / self.sid / "minutes" / "index.json"
        index.write_text(json.dumps({"current_version": 1, "versions": [{"version": 1}]}), encoding="utf-8")
        (index.parent / "v1" / "minutes.md").write_text(test_minutes_header.MINUTES, encoding="utf-8")
        stored = self.meta(self.sid)["project"]
        status, raw = self.request("minho", "POST", "/api/meetings/minutes/edit", {
            "session_id": self.sid, "base_version": 1, "minutes": test_minutes_header.MINUTES + "- one more\n",
            "info": {"venue": "Synthetic room"}, "info_base": {"venue": "", "project": "공용"}})
        self.assertEqual(200, status, raw)
        self.assertEqual((stored, access.COMMON_PROJECT_ID),
                         (self.meta(self.sid)["project"], self.meta(self.sid)["project_id"]))


class DamagedMeetingTest(RolloutCase):
    LOST, BROKEN, TRASHED = "20260101_090000_lost", "20260102_090000_broken", "20260103_090000_gone__1"

    def damaged(self):
        for folder, meta in ((self.LOST, None), (self.BROKEN, "{"), (f"_trash/{self.TRASHED}", None)):
            (self.root() / folder).mkdir(parents=True)
            (self.root() / folder / "audio.webm").write_bytes(AUDIO)
            if meta is not None:
                (self.root() / folder / "metadata.json").write_text(meta, encoding="utf-8")
        self.restart()

    def tree(self):
        return {str(path): path.read_bytes() for path in self.root().rglob("*") if path.is_file()}

    def test_migration_writes_nothing_until_someone_is_named_for_them(self):
        self.damaged()
        before = self.tree()
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            self.migrate()
        self.assertIn("--orphan-owner", err.getvalue())
        self.assertEqual(before, self.tree())

    def test_a_meeting_without_an_owner_also_needs_someone_named(self):
        with self.access_off():
            sid = self.finished("minho")
        path = self.root() / sid / "metadata.json"
        path.write_text(json.dumps({**self.meta(sid), "owner": "", "prepared_by": {}}), encoding="utf-8")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.migrate()

    def test_the_named_owner_sees_and_hears_them_afterwards(self):
        self.damaged()
        self.migrate("--orphan-owner", ids("yuna")[0], "--confirm-unreadable", "3")
        self.restart()
        for sid in (self.LOST, self.BROKEN):
            self.assertIn(sid, self.listed("yuna")[0])
            self.assertEqual(200, self.request("yuna", "GET", f"/api/meetings/audio?session_id={sid}")[0], sid)

    def test_the_counts_match_what_the_server_lists(self):
        with self.access_off():
            self.finished("minho")
            self.damaged()
            shown = len(self.listed("minho")[0]) + len(self.listed("minho", "?status=deleted")[0])
        self.assertIn(f"회의 {shown}건",
                      self.migrate("--orphan-owner", ids("yuna")[0], "--confirm-unreadable", "3"))
        self.assertIn(f"회의 {shown}건", self.cli("report"))


class ServerDamagedMeetingTest(RolloutCase):
    VALUES = {"created_at": None, "owner": 7, "project_id": ["p1"]}

    def setUp(self):
        super().setUp()
        with self.access_off():
            self.sids = {key: self.finished("minho") for key in self.VALUES}
        for key, sid in self.sids.items():
            path = self.root() / sid / "metadata.json"
            path.write_text(json.dumps({**self.meta(sid), key: self.VALUES[key]}), encoding="utf-8")
        self.restart()

    def test_migration_writes_nothing_until_someone_is_named_for_them(self):
        before = {str(path): path.read_bytes() for path in self.root().rglob("*") if path.is_file()}
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            self.migrate()
        self.assertIn("손상된 회의 3건", err.getvalue())
        self.assertEqual(before, {str(path): path.read_bytes() for path in self.root().rglob("*") if path.is_file()})

    def test_the_named_owner_sees_and_hears_them_and_the_counts_match_the_server(self):
        with self.access_off():
            shown = len(self.listed("minho")[0])
        for out in (self.cli("report"),
                    self.migrate("--orphan-owner", ids("yuna")[0], "--confirm-unreadable", "3")):
            self.assertIn(f"회의 {shown}건", out)
            self.assertRegex(out, "읽지 못(함|한 회의): 3")
        self.restart()
        for key, sid in self.sids.items():
            self.assertIn(sid, self.listed("yuna")[0], key)
            self.assertEqual(200, self.request("yuna", "GET", f"/api/meetings/audio?session_id={sid}")[0], key)

    def test_the_tool_does_not_print_the_folder_title(self):
        folder = self.root() / "20260101_090000_Synthetic secret title"
        folder.mkdir()
        (folder / "metadata.json").write_text('{"created_at": null}', encoding="utf-8")
        run = subprocess.run([sys.executable, "-m", "realminute.access", "report", str(self.root())],
                             capture_output=True, text=True, check=True)
        self.assertIn("20260101_090000", run.stdout)
        self.assertNotIn("secret", run.stdout + run.stderr)

    def test_undo_restores_a_meeting_damaged_after_it_was_moved(self):
        self.migrate("--orphan-owner", ids("yuna")[0], "--confirm-unreadable", "3")
        path = self.root() / self.sid / "metadata.json"
        path.write_text(json.dumps({**self.meta(self.sid), "created_at": None}), encoding="utf-8")
        self.cli("undo")
        self.assertNotEqual(access.COMMON_PROJECT_ID, self.meta(self.sid).get("project_id"))


class ListenTest(RolloutCase):
    def setUp(self):
        super().setUp()
        self.sid = self.finished("seojin")

    def share(self, actor="seojin", **body):
        status, raw = self.request(actor, "POST", "/api/meetings/access", {"session_id": self.sid, **body})
        self.assertEqual(200, status, raw)

    def fetch(self, user, path, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={"X-Demo-User": user, **headers})
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.status

    def answers(self, user):
        audio = f"/api/meetings/audio?session_id={self.sid}"
        return (self.fetch(user, audio), self.fetch(user, audio, Range="bytes=0-3"),
                self.fetch(user, f"/api/meetings/recovery/audio?session_id={self.sid}&track_id={self.sid}"))

    def test_audio_follows_every_combination_of_shares(self):
        person, group = ids("admin")[0], "team-a"
        groups = [*test_access.ACCOUNTS["admin"]["groups"], group]
        patch = mock.patch.dict(test_access.ACCOUNTS, {"admin": {**test_access.ACCOUNTS["admin"], "groups": groups}})
        patch.start()
        self.addCleanup(patch.stop)
        for mine, team in itertools.product((None, False, True), repeat=2):
            self.share("admin", user=person, role=None if mine is None else "viewer", listen=bool(mine))
            access.set_grant(self.root(), self.sid, "group", group, None if team is None else "viewer", bool(team))
            if mine is None and team is None:
                continue
            heard = access.may_listen(test_access.ACCOUNTS["admin"], "seojin@example.com", None,
                                      access.read_grants(self.root(), self.sid), admin=True)
            self.assertEqual(heard, mine is not False and team is not False, (mine, team))
            audio, ranged, recovery = self.answers("admin")
            self.assertEqual((200, 206) if heard else (403, 403), (audio, ranged), (mine, team))
            if not heard:
                self.assertEqual(403, recovery, (mine, team))

    def test_a_viewer_who_recorded_the_backup_track_needs_listen_to_get_it_back(self):
        with self.access_off():
            main = self.record("seojin")
            status, raw = self.request("yuna", "POST", "/api/meetings/start",
                                       {"backup_of": main, "time_zone": "Asia/Seoul", "mime_type": "audio/webm"})
            self.assertEqual(200, status, raw)
            backup = json.loads(raw)["session_id"]
            self.assertEqual(200, self.upload_bytes("yuna", f"/api/meetings/chunk?session_id={backup}&seq=0", AUDIO)[0])
        self.sid = main
        recovery = f"/api/meetings/recovery/audio?session_id={main}&track_id={backup}"
        self.administrator("yuna")
        for listen, refused in ((False, True), (True, False)):
            self.share("yuna", user=ids("yuna")[0], role="viewer", listen=listen)
            self.assertEqual(refused, self.fetch("yuna", recovery) == 403, listen)
            for user in ("yuna", "seojin"):
                self.assertEqual(404, self.fetch(user, f"/api/meetings/audio?session_id={backup}"), user)

    def test_everyone_hears_while_access_is_off(self):
        self.administrator("minho")
        self.share("minho", user=ids("minho")[0], role="viewer", listen=False)
        with self.access_off():
            self.assertEqual((200, 206), self.answers("minho")[:2])


class PrivateWikiTest(RolloutCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(web, "_PUBLISHER", mock.Mock())
        self.publisher = patch.start()
        self.addCleanup(patch.stop)

    def post(self, route, **body):
        status, raw = self.request("seojin", "POST", "/api/meetings/wiki/" + route, {"session_id": self.sid, **body})
        return status, json.loads(raw)

    def test_no_route_publishes_a_private_meeting(self):
        for route, body in (("request", {}), ("approve", {"request_id": "r1"}), ("resume", {"request_id": "r1"})):
            status, data = self.post(route, **body)
            self.assertEqual((409, "private"), (status, data.get("block")), route)

    def test_a_project_nobody_was_added_to_is_private(self):
        sid = self.sid
        self.sid = self.prepare("seojin", project="New", project_source="fixed", project_id="p9")
        version = Path(self.backend.session_manager.get_session(self.sid).session_dir) / "minutes" / "v1"
        version.mkdir(parents=True)
        (version / "minutes.md").write_text(test_access.MINUTES, encoding="utf-8")
        (version.parent / "index.json").write_text(json.dumps({"current_version": 1}), encoding="utf-8")
        status, data = self.post("request", confirmed=True, meeting_date="2026-01-02")
        self.assertEqual(404, self.status("minho", self.sid))
        self.sid = sid
        self.assertEqual((409, "private"), (status, data.get("block")), data)

    def test_confirming_a_private_meeting_announces_no_publication(self):
        self.backend.job_store.update("example-access-job", stage="cancelled")
        publisher = mock.Mock(**{"preview_location.return_value": "Synthetic wiki"})
        with mock.patch.object(web, "_AUTO_PUBLISH", True), mock.patch.object(web, "_PUBLISHER", publisher):
            status, raw = self.request("seojin", "POST", "/api/meetings/minutes/confirm", {"session_id": self.sid})
            self.assertEqual(200, status, raw)
            self.assertIs(False, json.loads(raw)["auto_publish"])
            raw = self.request("seojin", "GET", f"/api/meetings/minutes/versions?session_id={self.sid}")[1]
            self.assertIs(False, json.loads(raw)["auto_publish"])

    def nobody_else_in_p1(self):
        meta = json.loads((self.root() / self.sid / "metadata.json").read_text(encoding="utf-8"))
        meta.update(project_source="fixed", project_id="p1", project="Demo project")
        (self.root() / self.sid / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        self.restart()
        for members in ([], ids("seojin")):
            access.change_projects(self.root(), lambda data: data["projects"].update(p1={"members": members}))
            yield members

    def test_no_route_publishes_a_project_only_its_owner_can_see(self):
        for members in self.nobody_else_in_p1():
            self.assertEqual(404, self.status("minho", self.sid))
            for route, body in (("request", {"confirmed": True, "meeting_date": "2026-01-02"}),
                                ("approve", {"request_id": "r1"}), ("resume", {"request_id": "r1"})):
                status, data = self.post(route, **body)
                self.assertEqual((409, "private"), (status, data.get("block")), (members, route, data))

    def test_a_queued_request_for_such_a_project_never_reaches_the_publisher(self):
        for members in self.nobody_else_in_p1():
            session_dir = self.root() / self.sid
            snapshot = publish.build_snapshot(session_dir, self.sid, 1, "record", "일반 회의")["snapshot"]
            state = publish._load_state(session_dir)
            state["records"]["r1"] = publish._new_record("r1", snapshot)
            publish._save_state(session_dir, state)
            out = publish.run_once(session_dir, "r1", self.publisher)
            self.assertEqual("private_meeting", out["record"]["block"], (members, out))
        self.publisher.publish.assert_not_called()

    def queue_and_run(self):
        session_dir = self.root() / self.sid
        snapshot = publish.build_snapshot(session_dir, self.sid, 1, "record", "일반 회의")["snapshot"]
        state = publish._load_state(session_dir)
        state["records"]["r1"] = publish._new_record("r1", snapshot)
        publish._save_state(session_dir, state)
        return publish.run_once(session_dir, "r1", self.publisher)["record"].get("block")

    def test_members_who_cannot_read_do_not_make_a_meeting_public(self):
        def unknown():
            raise RuntimeError("synthetic account store failure")

        for _ in self.nobody_else_in_p1():
            pass
        access.change_projects(self.root(), lambda data: data["projects"].update(p1={"members": ids("seojin", "minho")}))
        blocked = [{"user": ids("minho")[0], "role": "none"}]
        for name, inactive, grants in (("suspended", lambda: ids("minho"), []), ("blocked", None, blocked),
                                       ("accounts unknown", unknown, [])):
            access._grants_path(self.root(), self.sid).write_text(json.dumps({"grants": grants}), encoding="utf-8")
            with self.subTest(name), mock.patch.object(web, "_INACTIVE", inactive):
                for route, body in (("request", {"confirmed": True, "meeting_date": "2026-01-02"}),
                                    ("approve", {"request_id": "r1"}), ("resume", {"request_id": "r1"})):
                    status, data = self.post(route, **body)
                    self.assertEqual((409, "private"), (status, data.get("block")), (route, data))
                self.assertEqual("private_meeting", self.queue_and_run())
        self.publisher.publish.assert_not_called()

    def test_one_member_who_can_read_makes_it_public(self):
        for _ in self.nobody_else_in_p1():
            pass
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"members": ids("seojin", "minho", "yuna")}))
        with mock.patch.object(web, "_INACTIVE", lambda: ids("minho")):
            self.assertEqual(200, self.status("yuna", self.sid))
            self.assertNotEqual("private_meeting", self.queue_and_run())
        self.publisher.publish.assert_called_once()

    def test_a_request_body_cannot_name_a_project_for_a_private_meeting(self):
        status, data = self.post("request", confirmed=True, project="Demo project", project_id="p1",
                                 meeting_date="2026-01-02")
        self.assertEqual((409, "private"), (status, data.get("block")))

    def test_a_queued_request_is_dropped_when_its_meeting_became_private(self):
        session_dir = Path(self.backend.session_manager.get_session(self.sid).session_dir)
        snapshot = publish.build_snapshot(session_dir, self.sid, 1, "record", "일반 회의")["snapshot"]
        state = publish._load_state(session_dir)
        state["records"]["r1"] = publish._new_record("r1", snapshot)
        publish._save_state(session_dir, state)
        out = publish.run_once(session_dir, "r1", self.publisher)
        self.assertEqual("private_meeting", out["record"]["block"], out)
        self.publisher.publish.assert_not_called()


class GuestHandoverTest(RolloutCase):
    def setUp(self):
        super().setUp()
        for patch in (mock.patch.dict(test_access.ACCOUNTS, {"guest": GUEST,
                          "second": {"id": "second@example.com", "groups": ["admins"], "name": "Second"}}),
                      mock.patch.object(web, "_PEOPLE", lambda: [
                          {**account, "status": "active"} for account in test_access.ACCOUNTS.values()]),
                      mock.patch.object(web, "_ACCOUNTS", lambda: [
                          {"id": uid, "name": uid.split("@")[0]} for uid in ids(*STAFF)])):
            patch.start()
            self.addCleanup(patch.stop)

    def hand(self, sid, account, user="guest"):
        return self.request(user, "POST", "/api/meetings/hand", {"session_id": sid, "account": account})[0]

    def stop(self, sid=None):
        sid = sid or self.record("guest")
        self.assertEqual(200, self.upload_bytes("guest", f"/api/meetings/chunk?session_id={sid}&seq=0", AUDIO)[0])
        status, raw = self.request("guest", "POST", "/api/meetings/stop",
                                   {"session_id": sid, "duration_seconds": 60, "chunk_total": 1, "chunk_produced": 1,
                                    "memo_blocks": [{"id": "note1", "text": "Synthetic handover memo"}]})
        self.assertEqual(200, status, raw)
        return sid, raw

    def key(self, raw, name):
        return next(a["id"] for a in json.loads(raw)["hand"] if a["name"] == name)

    def test_the_guest_sees_display_names_and_no_account_id_or_email(self):
        accounts = [{"id": "local:1111", "name": "local:1111"}, {"id": "local:2222", "name": "boss@example.com"},
                    {"id": "local:3333", "name": ""}, {"id": ids("minho")[0], "name": "Minho"},
                    {"id": ids("yuna")[0], "name": "Minho"}]
        with mock.patch.object(web, "_ACCOUNTS", lambda: accounts):
            sid, raw = self.stop()
            for secret in [a["id"] for a in accounts] + ["boss@example.com"]:
                self.assertNotIn(secret, raw)
            self.assertEqual(["이름 없는 계정 (1)", "이름 없는 계정 (2)", "이름 없는 계정 (3)", "Minho (1)", "Minho (2)"],
                             [a["name"] for a in json.loads(raw)["hand"]])
            self.assertEqual(200, self.hand(sid, self.key(raw, "Minho (2)")))
        self.assertEqual(200, self.status("yuna", sid))
        self.assertEqual(404, self.status("minho", sid))

    def test_a_choice_from_one_recording_does_not_work_on_another(self):
        _, first = self.stop()
        sid, _ = self.stop()
        self.assertEqual(400, self.hand(sid, self.key(first, "minho")))

    def test_an_account_id_is_not_a_choice(self):
        sid, _ = self.stop()
        self.assertEqual(400, self.hand(sid, ids("minho")[0]))

    def test_a_refused_guest_request_changes_nothing(self):
        status, raw = self.request("minho", "POST", "/api/meetings/start",
                                   {"title": "Demo call", "time_zone": "Asia/Seoul", "relay": "cloud",
                                    "relay_item": "synthetic-item"})
        self.assertEqual(200, status, raw)
        sid = json.loads(raw)["session_id"]
        path = self.root() / sid / "metadata.json"

        def seen():
            return path.read_bytes(), [self.status(user, sid) for user in (*STAFF, "admin")]

        before = seen()
        status, raw = self.request("guest", "POST", "/api/meetings/start",
                                   {"title": "Demo call", "time_zone": "Asia/Seoul", "relay": "cloud",
                                    "relay_item": "synthetic-item"})
        self.assertEqual(404, status, raw)
        self.assertEqual(before, seen())

    def self_grant(self, sid, role="viewer", listen=False, user="admin"):
        return self.request(user, "POST", "/api/meetings/access",
                            {"session_id": sid, "user": ids(user)[0], "role": role, "listen": listen})[0]

    def assignment_rows(self, who="admin"):
        status, raw = self.request(who, "GET", "/api/meetings/unassigned")
        self.assertEqual(200, status, raw)
        return json.loads(raw)["recordings"]

    def assign(self, ref, who="minho", actor="admin"):
        return self.request(actor, "POST", "/api/meetings/unassigned/assign",
                            {"session_id": ref, "account": ids(who)[0]})[0]

    def events(self, sid, action):
        return [event for path in (self.root() / "_audit").glob("*.jsonl")
                for row in path.read_text(encoding="utf-8").splitlines()
                if (event := json.loads(row))["session_id"] == sid and event["action"] == action]

    def test_an_unclaimed_recording_needs_an_explicit_admin_grant(self):
        sid = self.finished("guest")
        self.assertEqual(404, self.status("admin", sid))
        self.assertNotIn(sid, self.listed("admin")[0])
        row, = self.assignment_rows()
        self.assertEqual({"session_id", "state", "recorded_at"}, set(row))
        self.assertNotIn(sid, row["session_id"])
        self.assertEqual(200, self.self_grant(row["session_id"]))
        self.assertEqual(200, self.status("admin", sid))
        self.assertIn(sid, self.listed("admin")[0])
        self.assertEqual(404, self.status("second", sid))
        self.assertEqual(404, self.status("minho", sid))
        self.assertEqual(404, self.status("guest", sid))
        self.assertEqual(404, self.status("admin", self.sid))

    def heard(self, sid):
        audio = f"/api/meetings/audio?session_id={sid}"
        return {user: (ListenTest.fetch(self, user, audio), ListenTest.fetch(self, user, audio, Range="bytes=0-3"))
                for user in (*STAFF, "admin", "guest")}

    def test_administrators_hear_an_unclaimed_recording_only_with_a_listen_grant(self):
        sid, raw = self.stop()
        refused = dict.fromkeys((*STAFF, "admin", "guest"), (404, 404))
        self.assertEqual(refused, self.heard(sid))
        self.assertEqual(200, self.self_grant(sid))
        self.assertEqual({**refused, "admin": (403, 403)}, self.heard(sid))
        self.assertEqual(200, self.self_grant(sid, listen=True))
        self.assertEqual({**refused, "admin": (200, 206)}, self.heard(sid))
        self.assertEqual(200, self.hand(sid, self.key(raw, "minho")))
        self.assertEqual({**refused, "minho": (200, 206), "admin": (200, 206)}, self.heard(sid))
        self.assertEqual(200, self.self_grant(sid, role=None))
        self.assertEqual({**refused, "minho": (200, 206)}, self.heard(sid))

    def test_guest_can_hand_over_the_recording_it_prepared(self):
        for actor in ("guest", "admin"):
            with self.subTest(actor=actor):
                sid = self.prepare("guest")
                self.assertEqual(sid, self.record("guest", prepared_session_id=sid, adopt_only=True))
                self.assertEqual([], self.assignment_rows())
                _, raw = self.stop(sid)
                account = self.key(raw, "minho")
                row, = self.assignment_rows()
                self.assertEqual(404, self.status("admin", sid))
                self.assertEqual((404, 404), self.heard(sid)["admin"])
                status = self.hand(sid, account) if actor == "guest" else self.assign(row["session_id"])
                self.assertEqual(200, status)
                self.assertEqual([], self.assignment_rows())
                self.assertEqual(200, self.status("minho", sid))
                self.assertEqual((200, 206), self.heard(sid)["minho"])
                for who in ("admin", "guest"):
                    self.assertEqual(404, self.status(who, sid))
                    self.assertEqual((404, 404), self.heard(sid)[who])

    def test_audio_by_account_owner_and_share(self):
        shares = {"none": None, "view": {"role": "viewer"}, "view+listen": {"role": "viewer", "listen": True},
                  "edit": {"role": "editor"}}
        by_share = {"none": 404, "view": 403, "view+listen": 200, "edit": 200}
        with self.access_off():
            owned = self.finished("seojin")
        unclaimed, _ = self.stop()
        claimed, raw = self.stop()
        self.assertEqual(200, self.hand(claimed, self.key(raw, "seojin")))
        for sid, always in ((owned, "seojin"), (claimed, "seojin"), (unclaimed, None)):
            for user, (share, grant) in itertools.product(("seojin", "minho", "admin", "guest"), shares.items()):
                uid = test_access.ACCOUNTS[user]["id"]
                access._grants_path(self.root(), sid).parent.mkdir(exist_ok=True)
                access._grants_path(self.root(), sid).write_text(
                    json.dumps({"grants": [{"user": uid, **grant}] if grant else []}), encoding="utf-8")
                expected = 200 if user == always else by_share[share] if user == "admin" else 404
                with self.subTest(sid=sid, user=user, share=share):
                    self.assertEqual(expected, self.heard(sid)[user][0])

    def test_assignment_from_the_minimal_list_keeps_the_same_recording_and_grants(self):
        sid = self.record("guest", title="Synthetic private handover")
        self.assertEqual([], self.assignment_rows())
        status, raw = self.request("admin", "GET", "/api/meetings/access")
        self.assertEqual(200, status, raw)
        reference, = [row["ref"] for row in json.loads(raw)["meetings"] if row["owner"] == GUEST["id"]]
        self.assertEqual(404, self.assign(reference))
        self.stop(sid)
        session = self.backend.session_manager.get_session(sid)
        minutes = session.session_dir / "minutes"
        (minutes / "v1").mkdir(parents=True)
        (minutes / "v1" / "minutes.md").write_text(test_access.MINUTES, encoding="utf-8")
        (minutes / "index.json").write_text('{"current_version": 1}', encoding="utf-8")
        transcript = session.session_dir / "transcript.txt"
        transcript.write_text(test_access.SECRET, encoding="utf-8")
        files = {path.relative_to(session.session_dir): path.read_bytes() for path in session.session_dir.rglob("*")
                 if path.is_file() and path.name != "metadata.json"}
        meta = self.meta(sid)
        row, = self.assignment_rows()
        ref = row["session_id"]
        self.assertNotIn(sid, json.dumps(row))
        self.assertNotIn("Synthetic private handover", json.dumps(row))
        self.assertEqual(409, self.assign(ref, "admin"))
        self.assertEqual(403, self.assign(ref, actor="seojin"))
        self.assertEqual(403, self.assign(ref, actor="guest"))
        self.assertEqual(404, self.assign(sid))
        self.assertEqual(200, self.self_grant(ref, listen=True, user="second"))
        access.set_grant(self.root(), sid, "user", ids("yuna")[0], "none")
        grants = access.read_grants(self.root(), sid)
        grant_events = self.events(sid, "access/grant")
        self.assertEqual(409, self.assign(ref, "yuna"))
        for who in ("admin", "seojin", "guest", "yuna"):
            for route in ("inputs?part=memo", "minutes?version=1", "transcript?version=1", "audio?raw=1"):
                status, raw = self.request(who, "GET", f"/api/meetings/{route}&session_id={sid}")
                self.assertEqual(404, status, (who, route, raw))
        self.assertEqual(200, self.assign(ref))
        self.assertEqual([], self.assignment_rows())
        self.assertEqual(grants, access.read_grants(self.root(), sid))
        self.assertEqual(grant_events, self.events(sid, "access/grant"))
        for field in ("session_id", "owner", "prepared_by", "project", "project_source", "project_id", "chunk_index"):
            self.assertEqual(meta[field], self.meta(sid)[field], field)
        for path, body in files.items():
            self.assertEqual(body, (session.session_dir / path).read_bytes(), path)
        status, raw = self.request("minho", "GET", f"/api/meetings/inputs?part=memo&session_id={sid}")
        self.assertEqual(200, status, raw)
        self.assertIn("Synthetic handover memo", raw)
        status, raw = self.request("minho", "GET", f"/api/meetings/minutes?version=1&session_id={sid}")
        self.assertEqual(200, status, raw)
        self.assertIn(test_access.SECRET, raw)
        self.assertEqual((200, 206), self.heard(sid)["minho"])
        self.assertEqual((404, 404), self.heard(sid)["admin"])
        self.assertEqual(206, ListenTest.fetch(self, "second", f"/api/meetings/audio?session_id={sid}", Range="bytes=0-3"))
        assigned, = self.events(sid, "unassigned/assign")
        self.assertEqual((ids("admin")[0], {"user": ids("minho")[0]}, "allowed"),
                         (assigned["actor"], assigned["subject"], assigned["result"]))

    def test_self_grants_are_isolated_audited_and_keep_the_previous_value_on_audit_failure(self):
        sid, _ = self.stop()
        ref = self.assignment_rows()[0]["session_id"]
        for claimed in (False, True):
            if claimed:
                self.assertEqual(200, self.assign(ref))
            self.assertEqual(404, self.status("admin", sid))
            self.assertEqual(200, self.self_grant(ref))
            self.assertEqual(200, self.status("admin", sid))
            self.assertEqual((403, 403), self.heard(sid)["admin"])
            self.assertEqual(404, self.status("second", sid))
            with mock.patch.object(access, "append_line", side_effect=OSError("synthetic audit failure")):
                self.assertEqual(503, self.self_grant(ref, listen=True))
            self.assertEqual((403, 403), self.heard(sid)["admin"])
            self.assertEqual(200, self.self_grant(ref, listen=True))
            self.assertEqual((200, 206), self.heard(sid)["admin"])
            with mock.patch.object(access, "append_line", side_effect=OSError("synthetic audit failure")):
                self.assertEqual(503, self.self_grant(ref, role=None))
            self.assertEqual((200, 206), self.heard(sid)["admin"])
            self.assertEqual(200, self.self_grant(ref))
            self.assertEqual((403, 403), self.heard(sid)["admin"])
            self.assertEqual(200, self.self_grant(ref, role=None))
            self.assertEqual((404, 404), self.heard(sid)["admin"])
        changes = self.events(sid, "access/grant") + self.events(sid, "access/revoke")
        self.assertTrue(all(e["actor"] == ids("admin")[0] and e["subject"] == {"user": ids("admin")[0]}
                            and e["result"] == "allowed" for e in changes))
        self.assertEqual([False, True, False] * 2 + [False] * 2, [e.get("listen", False) for e in changes])

    def test_guest_and_administrator_choices_keep_the_first_target_in_either_order(self):
        for first in ("guest", "admin"):
            with self.subTest(first=first):
                sid, raw = self.stop()
                ref = self.assignment_rows()[0]["session_id"]
                guest = self.key(raw, "minho")
                if first == "guest":
                    self.assertEqual(200, self.hand(sid, guest))
                    self.assertEqual(409, self.assign(ref, "yuna"))
                    self.assertEqual(200, self.assign(ref))
                else:
                    self.assertEqual(200, self.assign(ref))
                    self.assertEqual(409, self.hand(sid, self.key(raw, "yuna")))
                    self.assertEqual(200, self.hand(sid, guest))
                self.assertEqual([], self.assignment_rows())
                self.restart()
                with mock.patch.object(web, "_HIDDEN_KEY", b"synthetic restarted hidden reference key"):
                    self.assertEqual(200, self.assign(ref))
                    self.assertEqual(409, self.assign(ref, "yuna"))
                self.assertEqual(1, len(self.events(sid, "hand") + self.events(sid, "unassigned/assign")))
                self.assertEqual(200, self.status("minho", sid))
                self.assertEqual(404, self.status("yuna", sid))

    def test_failed_handover_stays_unassigned_after_reload_and_legacy_trash_is_retained(self):
        sid, _ = self.stop(self.record("guest", title="unassigned"))
        path = self.root() / sid / "metadata.json"
        meta = self.meta(sid)
        meta.pop("client_finalized")
        path.write_text(json.dumps(meta), encoding="utf-8")
        self.restart()
        ref = self.assignment_rows()[0]["session_id"]
        audio = self.backend.session_manager.get_session(sid).audio_path.read_bytes()
        with mock.patch.object(access, "append_line", side_effect=OSError("synthetic audit failure")):
            self.assertEqual(503, self.assign(ref))
        session = self.backend.session_manager.get_session(sid)
        self.assertEqual([], self.events(sid, "unassigned/assign"))

        def refuse_metadata_write(path, data):
            self.assertEqual(session.meta_path, path)
            self.assertEqual(ids("minho")[0], data["handed_to"]["id"])
            self.assertEqual({"id": ""}, session.handed_to)
            raise OSError("synthetic metadata write failure")

        with mock.patch("realminute.recording.session.atomic_write_json", side_effect=refuse_metadata_write):
            self.assertEqual(503, self.assign(ref))
        self.assertEqual(meta, self.meta(sid))
        self.assertEqual(["allowed", "failed"], [e["result"] for e in self.events(sid, "unassigned/assign")])
        self.restart()
        self.assertEqual(404, self.status("minho", sid))
        manager = self.backend.session_manager
        deleted = manager.delete_session(sid)
        self.assertTrue(deleted["ok"], deleted)
        trash = Path(deleted["trash_dir"])
        path = trash / "metadata.json"
        stashed = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**stashed, "purge_after": "2020-01-01T00:00:00"}), encoding="utf-8")
        self.assertEqual([], self.assignment_rows())
        self.assertEqual([], self.backend.sweep_expired_trash())
        self.assertEqual(audio, (trash / session.audio_path.name).read_bytes())
        self.assertTrue(manager.restore_session(sid)["ok"])
        ref = self.assignment_rows()[0]["session_id"]
        self.assertEqual(200, self.assign(ref))
        self.assertEqual(200, self.status("minho", sid))
        self.assertEqual(audio, manager.get_session(sid).audio_path.read_bytes())

    def test_excluded_accounts_cannot_assign_or_take_a_guest_recording(self):
        sid, raw = self.stop()
        session = self.backend.session_manager.get_session(sid)
        session.project_source, session.project_id = "fixed", "p1"
        session._save_metadata()
        access.change_projects(self.root(), lambda data: data["projects"].update(p1={
            "members": ids("seojin"), "removed": dict.fromkeys(ids("admin", "yuna"), "2026-01-02T00:00:00+00:00")}))
        self.assertEqual([], self.assignment_rows())
        ref = self.assignment_rows("second")[0]["session_id"]
        self.assertEqual(404, self.assign(ref))
        self.assertEqual(409, self.assign(ref, "yuna", actor="second"))
        self.assertEqual(400, self.hand(sid, self.key(raw, "yuna")))
        self.assertEqual(200, self.status("seojin", sid))
        self.assertEqual(404, self.status("yuna", sid))
        with mock.patch.object(web, "_INACTIVE", lambda: ids("second", "minho")):
            self.assertEqual(403, self.assign(ref, actor="second"))
            self.assertEqual(404, self.status("second", sid))
        self.assertEqual(200, self.assign(ref, actor="second"))
        self.assertEqual(200, self.status("minho", sid))
        self.assertEqual("p1", self.meta(sid)["project_id"])

    def test_the_guest_hands_it_to_one_account_once(self):
        sid, raw = self.stop()
        self.assertEqual(400, self.hand(sid, "nobody@example.com"))
        self.assertEqual(200, self.hand(sid, self.key(raw, "minho")))
        self.assertEqual(200, self.hand(sid, self.key(raw, "minho")))
        self.assertEqual(409, self.hand(sid, self.key(raw, "yuna")))
        self.assertEqual(200, self.status("minho", sid))
        self.assertEqual(404, self.status("admin", sid))
        self.restart()
        self.assertEqual(200, self.status("minho", sid))
        self.assertEqual(200, self.request("minho", "GET", f"/api/meetings/access?session_id={sid}")[0])

    def test_only_the_guest_who_recorded_picks(self):
        sid, raw = self.stop()
        self.assertIn(self.hand(sid, self.key(raw, "yuna"), user="yuna"), (403, 404))
        self.assertEqual(400, self.hand(sid, self.key(raw, "yuna"), user="admin"))


class UnreadableStopTest(RolloutCase):
    FOLDER = "20260101_090000_lost"

    def lose(self):
        (self.root() / self.FOLDER).mkdir()
        (self.root() / self.FOLDER / "audio.webm").write_bytes(AUDIO)

    def refused(self, *extra):
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            self.migrate(*extra)
        return err.getvalue()

    def tree(self):
        return {str(path): path.read_bytes() for path in self.root().rglob("*") if path.is_file()}

    def test_an_unreadable_meeting_stops_the_migration_until_its_count_is_confirmed(self):
        self.old_meetings()
        self.lose()
        before = self.tree()
        owner = ("--orphan-owner", ids("yuna")[0])
        for extra in (owner, (*owner, "--confirm-unreadable", "2")):
            message = self.refused(*extra)
            self.assertIn("20260101_090000", message)
            self.assertIn("--confirm-unreadable 1", message)
            self.assertNotIn("lost", message)
        self.assertEqual(before, self.tree())
        self.migrate(*owner, "--confirm-unreadable", "1")
        self.assertIn("이전 상태: 완료", self.cli("report"))
        after = self.tree()
        self.assertIn("이미 이전", self.migrate(*owner, "--confirm-unreadable", "1"))
        self.assertEqual(after, self.tree())

    def test_a_meeting_damaged_during_the_run_keeps_it_unfinished(self):
        meetings = self.old_meetings()
        from realminute import access_migration
        write = access_migration._write_meeting

        def damage_after(path, meta, values):
            write(path, meta, values)
            (self.root() / meetings["text"] / "metadata.json").write_text("{", encoding="utf-8")

        with mock.patch.object(access_migration, "_write_meeting", damage_after):
            self.refused("--orphan-owner", ids("yuna")[0])
        self.assertIn("이전 상태: 진행 중", self.cli("report"))


class OwnerlessMeetingTest(RolloutCase):
    OWNERS = {"by_guest": GUEST["id"], "by_stranger": "old-gateway-user@example.com"}

    def legacy(self, project=True):
        extra = {"project": "Demo project", "project_source": "fixed", "project_id": "p1"} if project else {}
        with self.access_off():
            sids = {(name, place): self.finished("minho", **extra)
                    for name in self.OWNERS for place in ("live", "trash")}
        for (name, _), sid in sids.items():
            meta = {**self.meta(sid), "owner": self.OWNERS[name]}
            meta.pop("prepared_by", None)
            (self.root() / sid / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        self.restart()
        with self.access_off():
            for (_, place), sid in sids.items():
                if place == "trash":
                    status, raw = self.request("minho", "POST", "/api/meetings/delete",
                                               {"session_id": sid, "confirm_title": "Demo call"})
                    self.assertEqual(200, status, raw)
        return sids

    def managed_by_members(self, project):
        sids = self.legacy(project)
        self.migrate()
        self.restart()
        for (name, place), sid in sids.items():
            if place == "trash":
                self.assertIn(sid, self.listed("yuna", "?status=deleted")[0], name)
                status, raw = self.request("yuna", "POST", "/api/meetings/restore", {"session_id": sid})
                self.assertEqual(200, status, raw)
            status, raw = self.request("seojin", "POST", "/api/meetings/delete",
                                       {"session_id": sid, "confirm_title": "Demo call"})
            self.assertEqual(200, status, (name, place, raw))

    def test_members_delete_and_restore_what_no_account_owns_in_a_project(self):
        self.managed_by_members(True)

    def test_members_delete_and_restore_what_no_account_owns_moved_to_common(self):
        self.managed_by_members(False)

    def test_undo_forgets_which_owners_had_no_account(self):
        self.legacy()
        self.migrate()
        self.assertEqual(sorted(self.OWNERS.values()), access.read_projects(self.root())["ownerless"])
        self.cli("undo")
        self.assertEqual([], access.read_projects(self.root())["ownerless"])

    def test_the_automatic_purge_keeps_what_nobody_could_restore(self):
        with self.access_off():
            kept, purged = self.finished("minho"), self.finished("seojin")
            for user, sid in (("minho", kept), ("seojin", purged)):
                self.assertEqual(200, self.request(user, "POST", "/api/meetings/delete",
                                                   {"session_id": sid, "confirm_title": "Demo call"})[0])
        for entry in (self.root() / "_trash").iterdir():
            path = entry / "metadata.json"
            meta = json.loads(path.read_text(encoding="utf-8"))
            meta["purge_after"] = "2020-01-01T00:00:00"
            path.write_text(json.dumps(meta), encoding="utf-8")
        with mock.patch.object(web, "_INACTIVE", lambda: ids("minho")):
            self.backend.sweep_expired_trash()
        left = [entry.name.rsplit("__", 1)[0] for entry in (self.root() / "_trash").iterdir()]
        self.assertEqual([kept], left)


if __name__ == "__main__":
    unittest.main()
