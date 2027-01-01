from __future__ import annotations

import itertools
import json
import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import test_access
import test_access_rollout as rollout
from realminute import access, job, markdown_html, web
from realminute.text_runner import TextRunner

LEAD, MATE, OUT, ADMIN = (test_access.ACCOUNTS[name]["id"] for name in ("seojin", "minho", "outsider", "admin"))
SECRET = test_access.SECRET


class ShareCase(rollout.RolloutCase):
    def setUp(self):
        super().setUp()
        for name in ("meet_markdown_render", "meet_security"):
            patch = mock.patch.object(web, name, markdown_html)
            patch.start()
            self.addCleanup(patch.stop)
        self.meta(project_source="fixed", project_id="p1", project="Demo project", title="Demo review",
                  title_source="explicit")
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"label": "Demo project", "created_by": ADMIN, "members": [LEAD, MATE], "removed": {}}))

    def meta(self, **fields):
        path = self.root() / self.sid / "metadata.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        meta.update(fields)
        path.write_text(json.dumps(meta), encoding="utf-8")
        self.restart()

    def version(self, number, text):
        minutes = self.root() / self.sid / "minutes"
        (minutes / f"v{number}").mkdir(exist_ok=True)
        (minutes / f"v{number}" / "minutes.md").write_text(text, encoding="utf-8")
        (minutes / "index.json").write_text(json.dumps({"current_version": number}), encoding="utf-8")

    def post(self, actor, **body):
        status, raw = self.request(actor, "POST", "/api/meetings/access", {"session_id": self.sid, **body})
        return status, json.loads(raw)

    def share(self, actor="seojin", user=OUT, days=14, version=1):
        return self.post(actor, user=user, role="outside", days=days, version=version)

    def stop(self, actor="seojin", user=OUT):
        return self.post(actor, user=user, role="outside", days=0)

    def shares(self, actor="outsider"):
        status, raw = self.request(actor, "GET", "/api/meetings/shared")
        self.assertEqual(200, status, raw)
        return json.loads(raw)["shares"]

    def read(self, actor="outsider", ref=None):
        ref = ref or web._hidden_ref(self.sid)
        status, raw = self.request(actor, "GET", f"/api/meetings/shared?ref={quote(ref)}")
        return status, json.loads(raw)

    def closed(self, actor="outsider"):
        self.assertEqual([], self.shares(actor))
        self.assertEqual(404, self.read(actor)[0])

    def grants(self):
        return access.read_grants(self.root(), self.sid)

    def write_grants(self, grants):
        path = self.root() / "_access" / f"{self.sid}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"grants": grants}), encoding="utf-8")

    def level(self, uid):
        meta = json.loads((self.root() / self.sid / "metadata.json").read_text(encoding="utf-8"))
        grants = self.grants()
        facts = access.judged_facts(meta, grants, access.read_projects(self.root()), ())
        return access.level({"id": uid}, meta.get("owner"), meta.get("prepared_by"), grants, **facts)


class SharedReadingTest(ShareCase):
    def test_new_response_brief_keeps_the_pinned_share_and_meeting_access(self):
        self.assertEqual(200, self.share()[0])
        before = self.grants()
        session = self.backend.session_manager.get_session(self.sid)
        body = "# Demo review\n\n## 회의 개요\n- 목적: 일정 확인\n\n## 결정\n- Synthetic later body\n"
        brief = "Synthetic later brief"
        runner = TextRunner(lambda *_: body + "<<<확인 질문>>>\n[]\n<<<공유 요약>>>\n" + json.dumps(brief),
                            response_share_brief=True)
        result = runner.draft(session.bundle_path, {"title": "Demo review", "title_source": "explicit"},
                              session.session_dir, memo="Synthetic memo", memo_only_reason="chosen")
        self.assertTrue(result["ok"], result)
        records = job.register_skill_outputs(session.session_dir, result["output_files"], {}, None,
                                             response_share_brief=result["response_share_brief"])
        self.assertEqual([r["version"] for r in records], [2])
        self.assertEqual(before, self.grants())

        path = f"/api/meetings/minutes/share-brief?session_id={self.sid}&version=2"
        for who in ("seojin", "minho"):
            status, raw = self.request(who, "GET", path)
            self.assertEqual(200, status, raw)
            self.assertEqual(brief, json.loads(raw)["brief"])
        access.change_projects(self.root(), lambda data: access.remove_member(
            self.root(), "p1", data["projects"]["p1"], MATE))
        with mock.patch.dict(test_access.ACCOUNTS, {"guest": rollout.GUEST}):
            for who in ("minho", "outsider", "guest"):
                status, raw = self.request(who, "GET", path)
                self.assertEqual(404, status, raw)
                self.assertNotIn(brief, raw)
        status, pinned = self.read()
        self.assertEqual(200, status, pinned)
        self.assertIn(SECRET, pinned["html"])
        self.assertNotIn("Synthetic later", json.dumps(pinned))
        self.assertEqual(200, self.stop()[0])
        self.closed()

    def test_the_shared_person_gets_the_pinned_text_and_title_and_nothing_else(self):
        self.assertEqual(200, self.share()[0])

        listed = self.shares()
        status, body = self.read()

        self.assertEqual([["ref", "title", "until"]], [sorted(row) for row in listed])
        self.assertEqual(200, status, body)
        self.assertEqual(["html", "ok", "title", "until"], sorted(body))
        self.assertEqual("Demo review", body["title"])
        self.assertIn(SECRET, body["html"])
        self.assertNotIn(self.sid, json.dumps([listed, body]))

    def test_no_other_route_gives_the_shared_person_the_meeting(self):
        self.assertEqual(200, self.share()[0])
        query = f"?session_id={quote(self.sid)}&id={quote(self.sid)}&job_id=example-access-job&version=1"

        for path in sorted(web._ACCESS_GET - {"/api/meetings/shared", "/api/meetings/ws",
                                              "/api/meetings/offline-worker.js"}):
            with self.subTest(method="GET", path=path):
                status, raw = self.request("outsider", "GET", path + query)
                self.assertNotIn(SECRET, raw)
                self.assertNotIn(self.sid, raw)
                if status == 200:
                    self.assertNotIn("Demo review", raw)
        for path in sorted(web._ACCESS_WRITE):
            with self.subTest(method="POST", path=path):
                status, raw = self.request("outsider", "POST", path + query,
                                           {"session_id": self.sid, "user": OUT, "role": "editor"})
                self.assertNotIn(SECRET, raw)
        self.assertEqual(["outside"], [g["role"] for g in self.grants()])

    def test_recording_transcript_and_later_versions_are_refused(self):
        self.assertEqual(200, self.share()[0])
        for name in ("audio?session_id", "transcript?session_id", "transcript/download?session_id",
                     "recovery/audio?session_id", "minutes?session_id", "minutes/html?session_id",
                     "minutes/download?session_id", "attachments?session_id", "photos?session_id"):
            with self.subTest(name):
                status, raw = self.request("outsider", "GET", f"/api/meetings/{name}={quote(self.sid)}")
                self.assertGreaterEqual(status, 400, raw)
                self.assertNotIn(SECRET, raw)

        self.version(2, "# Renamed\n\nLATER-ONLY\n")
        self.meta(title="Renamed")
        _, body = self.read()

        self.assertEqual("Demo review", body["title"])
        self.assertIn(SECRET, body["html"])
        self.assertNotIn("LATER-ONLY", body["html"])
        self.assertEqual(409, self.share(version=1)[0])
        self.assertEqual(200, self.share(version=2)[0])
        _, body = self.read()
        self.assertIn("LATER-ONLY", body["html"])
        self.assertEqual("Renamed", body["title"])

    def test_a_share_opens_no_other_meeting(self):
        other = self.prepare("seojin")
        self.assertEqual(200, self.share()[0])

        self.assertEqual(404, self.read(ref=web._hidden_ref(other))[0])
        self.assertEqual(404, self.request("outsider", "GET", f"/api/meetings/minutes?session_id={quote(other)}")[0])
        self.assertEqual(1, len(self.shares()))

    def test_a_pinned_file_that_changed_opens_nothing(self):
        self.share()
        (self.root() / self.sid / "minutes" / "v1" / "minutes.md").write_text("# other\n", encoding="utf-8")
        self.assertEqual(404, self.read()[0])

    def test_a_share_ends_at_its_time(self):
        self.share(days=7)
        row = self.grants()[0]
        left = datetime.fromisoformat(row["until"]) - datetime.now(timezone.utc)
        self.assertTrue(timedelta(days=6, hours=23) < left <= timedelta(days=7), left)

        self.write_grants([{**row, "until": datetime.now(timezone.utc).isoformat()}])

        self.closed()

    def test_a_shared_read_is_logged(self):
        self.share()
        self.read()
        month = f"{datetime.now(timezone.utc):%Y-%m}"
        events = access.read_audit(self.root(), month)[0]
        self.assertIn((OUT, "shared", "allowed"), [(e["actor"], e["action"], e["result"]) for e in events])

    def test_what_happens_later_closes_the_share(self):
        def removed():
            access.change_projects(self.root(), lambda data: data["projects"]["p1"]["removed"].update(
                {OUT: "2026-01-01T00:00:00+00:00"}))

        def private():
            self.meta(project_source="etc", project_id="")

        def damaged_grants():
            (self.root() / "_access" / f"{self.sid}.json").write_text("{", encoding="utf-8")

        def damaged_projects():
            (self.root() / "_access" / "projects.json").write_text("{", encoding="utf-8")

        def trashed():
            self.backend.job_store.update("example-access-job", stage="cancelled")
            self.assertEqual(200, self.request("seojin", "POST", "/api/meetings/delete",
                                               {"session_id": self.sid, "confirm_title": "Demo review"})[0])

        for event in (removed, private, damaged_grants, damaged_projects, trashed):
            with self.subTest(event.__name__):
                self.setUp()
                self.share()
                self.assertEqual(200, self.read()[0])
                event()
                self.closed()

    def test_a_suspended_account_and_a_guest_get_nothing(self):
        self.share()
        with mock.patch.object(web, "_INACTIVE", lambda: {OUT}):
            self.closed()
        with mock.patch.dict(test_access.ACCOUNTS["outsider"], {"groups": ["guest"]}):
            self.closed()
        self.assertEqual(1, len(self.shares()))

    def test_another_account_cannot_use_the_reference(self):
        self.share()
        self.assertEqual(404, self.read("yuna")[0])
        self.assertEqual([], self.shares("yuna"))


class SharedWritingTest(ShareCase):
    def test_refusals(self):
        good = {"user": OUT, "role": "outside", "days": 14, "version": 1}
        for label, actor, body, status in (
            ("unknown field", "seojin", {**good, "expires_at": "2027-01-01"}, 400),
            ("unoffered period", "seojin", {**good, "days": 1}, 400),
            ("boolean period", "seojin", {**good, "days": True}, 400),
            ("no version", "seojin", {"user": OUT, "role": "outside", "days": 14}, 400),
            ("group", "seojin", {"group": "team-b", "role": "outside", "days": 14, "version": 1}, 400),
            ("period on another role", "seojin", {"user": MATE, "role": "editor", "days": 7}, 400),
            ("not the current version", "seojin", {**good, "version": 2}, 409),
            ("a member", "seojin", {**good, "user": MATE}, 400),
            ("who manages it", "seojin", {**good, "user": LEAD}, 400),
            ("not the manager", "minho", good, 403),
            ("an administrator who cannot view it", "admin", good, 403),
            ("edit for someone outside", "seojin", {"user": OUT, "role": "editor"}, 403),
            ("view for someone outside", "seojin", {"user": OUT, "role": "viewer"}, 403),
            ("a group grant", "seojin", {"group": "team-b", "role": "viewer"}, 403),
        ):
            with self.subTest(label):
                got, reply = self.post(actor, **body)
                self.assertEqual(status, got, reply)
        self.assertEqual([], self.grants())

    def test_a_private_meeting_or_a_project_without_members_is_not_shared(self):
        self.meta(project_source="etc", project_id="")
        self.assertIn("비공개", self.share()[1]["error"])
        self.meta(project_source="fixed", project_id="p9")
        self.assertIn("구성원", self.share()[1]["error"])
        self.assertEqual([], self.grants())

    def test_guests_and_suspended_accounts_are_not_shared_with(self):
        people = [{"id": OUT, "status": "active", "groups": ["guest"]}]
        with mock.patch.object(web, "_PEOPLE", lambda: people):
            self.assertEqual(400, self.share()[0])
        with mock.patch.object(web, "_INACTIVE", lambda: {OUT}):
            self.assertEqual(400, self.share()[0])

    def test_sharing_writes_only_an_empty_place_or_its_own_row(self):
        self.write_grants([{"user": OUT, "role": "none"}])
        status, reply = self.share()
        self.assertEqual(409, status)
        self.assertIn("차단", reply["error"])
        self.assertEqual(200, self.stop()[0])
        self.assertEqual([{"user": OUT, "role": "none"}], self.grants())

        self.write_grants([{"user": OUT, "role": "viewer"}])
        self.assertEqual(409, self.share()[0])
        self.assertEqual(200, self.stop()[0])
        self.assertEqual([{"user": OUT, "role": "viewer"}], self.grants())

        self.write_grants([])
        self.assertEqual(200, self.share()[0])
        self.assertEqual(200, self.share()[0])
        self.assertEqual(1, len(self.grants()))

    def test_stopping_never_narrows_someone_who_became_a_member(self):
        for label, revoke in (("stop", lambda: self.stop()), ("delete", lambda: self.post("seojin", user=OUT, role=None))):
            with self.subTest(label):
                self.write_grants([])
                access.change_projects(self.root(), lambda data: data["projects"]["p1"].update(members=[LEAD, MATE]))
                self.share()
                access.change_projects(self.root(), lambda data: data["projects"]["p1"]["members"].append(OUT))
                self.assertEqual(400, self.share()[0])
                self.assertEqual(200, revoke()[0])
                self.assertEqual([], self.grants())
                self.assertEqual(access.EDIT, self.level(OUT))
                self.assertEqual(200, self.stop()[0])
                self.assertEqual([], self.grants())

    def test_an_administrator_shares_after_granting_themselves_and_stops_without(self):
        self.assertEqual(403, self.share("admin")[0])
        self.assertEqual(200, self.post("admin", user=ADMIN, role="viewer")[0])
        self.assertEqual(200, self.share("admin")[0])
        self.assertEqual(200, self.post("admin", user=ADMIN, role=None)[0])
        self.assertEqual(200, self.stop("admin")[0])
        self.closed()

    def test_the_grant_list_gives_no_title_of_the_shared_version(self):
        self.share()
        status, raw = self.request("admin", "GET", f"/api/meetings/access?session_id={quote(self.sid)}")
        self.assertEqual(200, status, raw)
        (row,) = json.loads(raw)["grants"]
        self.assertEqual({"user", "role", "version", "until"}, row.keys())

    def test_the_grant_list_marks_only_grants_known_to_open_nothing(self):
        self.write_grants([{"user": OUT, "role": "editor"}, {"user": ADMIN, "role": "viewer"},
                           {"group": "team-b", "role": "viewer"}])
        people = [{"id": OUT, "status": "active", "groups": []},
                  {"id": ADMIN, "status": "active", "groups": ["admins"]}]
        with mock.patch.object(web, "_PEOPLE", lambda: people):
            status, raw = self.request("seojin", "GET", f"/api/meetings/access?session_id={quote(self.sid)}")
        self.assertEqual(200, status, raw)
        self.assertEqual([True, None, True], [g.get("ineffective") for g in json.loads(raw)["grants"]])

    def test_an_old_share_to_someone_outside_no_longer_opens_the_meeting(self):
        self.write_grants([{"user": OUT, "role": "editor"}, {"group": "team-b", "role": "viewer"}])
        for actor in ("outsider", "yuna"):
            self.assertEqual(404, self.request(actor, "GET", f"/api/meetings/minutes?session_id={quote(self.sid)}")[0])


class ShareDecisionTableTest(unittest.TestCase):
    NOW = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
    ROW = {"user": "u", "role": "outside", "version": 1, "sha256": "h", "title": "t",
           "until": "2026-12-25T12:00:01+00:00"}
    WHO = {"signed out": {}, "guest": {"id": "u", "groups": ["guest"]}, "account": {"id": "u"}}
    GRANTS = {
        "unreadable": None, "none": [], "share": [ROW], "someone else's": [{**ROW, "user": "v"}],
        "ends now": [{**ROW, "until": "2026-12-25T12:00:00+00:00"}],
        "no version": [{k: v for k, v in ROW.items() if k != "version"}],
        "text version": [{**ROW, "version": "1"}], "true version": [{**ROW, "version": True}],
        "version zero": [{**ROW, "version": 0}],
        "no hash": [{k: v for k, v in ROW.items() if k != "sha256"}],
        "no end": [{k: v for k, v in ROW.items() if k != "until"}],
        "bad end": [{**ROW, "until": "soon"}], "end without zone": [{**ROW, "until": "2027-01-01T00:00:00"}],
        "viewer": [{"user": "u", "role": "viewer"}], "editor": [{"user": "u", "role": "editor"}],
        "blocked": [ROW, {"user": "u", "role": "none"}], "two shares": [ROW, ROW],
    }
    PROJECT = {"private": None, "unreadable": access.Project(readable=False),
               "removed": access.Project(removed=frozenset({"u"})), "named": access.Project(frozenset({"m"}))}
    PAST = {"never": frozenset(), "left": frozenset({"u"}), "unknown": None}

    def test_only_a_complete_current_share_of_a_project_meeting_opens(self):
        opened = []
        for who, grants, project, past, inactive, handed_to in itertools.product(
                self.WHO, self.GRANTS, self.PROJECT, self.PAST, (False, True), (None, {"id": "", "intake": "received"})):
            facts = {"project": self.PROJECT[project], "past_out": self.PAST[past],
                     "inactive": {"u"} if inactive else set(), "handed_to": handed_to}
            if access.outside_share(self.WHO[who], self.GRANTS[grants], now=self.NOW, **facts) is not None:
                opened.append((who, grants, project, past, inactive, handed_to))
            level = access.level(self.WHO[who], "m", None, self.GRANTS[grants], **facts)
            if grants not in ("unreadable",) and who == "account":
                self.assertEqual(access.NONE, level, (grants, project, past, inactive))

        self.assertEqual([("account", "share", "named", "never", False, None)], opened)


class OtherPeoplesWritingTest(ShareCase):

    def test_the_writing_run_for_another_meeting_is_given_nothing_of_a_private_one(self):
        self.meta(project_source="etc", project_id="")
        private = self.root() / self.sid
        other = Path(self.backend.session_manager.get_session(self.prepare("minho")).session_dir)
        with mock.patch.dict(os.environ, {"MINUTES_REFERENCE_DIRS": str(self.root())}):
            meta = {"title": "t"}
            argv = job.build_claude_authoring_argv(
                other / "transcription_bundle.json", dict(job.DEFAULT_PROFILE), meta, other)
            folders = (*job._model_documents(other).originals, *job.review_reference_folders(meta, other))

        for folder in folders:
            self.assertFalse(private.resolve().is_relative_to(Path(folder).resolve()), folder)
        whole_folder_name = re.escape(private.name) + r"(?![-\w])"
        self.assertNotRegex(" ".join(map(str, argv)), whole_folder_name)
        status, raw = self.request("seojin", "POST", "/api/meetings/wiki/request", {"session_id": self.sid})
        self.assertNotEqual(200, status, raw)


if __name__ == "__main__":
    unittest.main()
