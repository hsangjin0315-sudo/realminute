"""Making projects and putting people in and out of them, with synthetic accounts."""
from __future__ import annotations

import itertools
import json
import unittest
from unittest import mock

import test_access
import test_access_projects as base
from realminute import access, web

GUEST = {"id": "guest@example.com", "name": "Guest", "groups": ["guest"]}
MINHO, YUNA, SEOJIN = base.MINHO, base.YUNA, base.SEOJIN
OUTSIDER, ADMIN = base.OUTSIDER, base.ADMIN
ACCOUNTS = {**test_access.ACCOUNTS, "haru": GUEST}
DIRECTORY = [
    {"id": person["id"], "name": person["name"], "email": person["id"], "groups": person.get("groups", []),
     "status": "active"} for person in ACCOUNTS.values()
]


def account(uid, name, status="active", groups=(), email=None):
    return {"id": uid, "name": name, "email": email or f"{uid[-4:]}@example.com", "groups": list(groups),
            "status": status}


class ManageTableTest(unittest.TestCase):
    def test_every_combination(self):
        inputs = itertools.product(("signed-out", "guest", "inactive", "general"), (False, True),
                                   (False, True), (False, True), (False, True))
        for actor, admin, made_it, may_create, removed in inputs:
            who = {"id": "" if actor == "signed-out" else "me",
                   "groups": ["guest"] if actor == "guest" else []}
            entry = {"created_by": "me" if made_it else "other",
                     "removed": {"me": base.BEFORE} if removed else {}}
            if actor != "general":
                expect = False  # T20
            elif admin:
                expect = True  # T21
            elif made_it and removed:
                expect = False  # T22
            else:
                expect = made_it and may_create  # T23, T24
            with self.subTest(actor=actor, admin=admin, made_it=made_it, may_create=may_create, removed=removed):
                got = access.can_manage_project(who, entry, ["me"] if may_create else [], admin=admin,
                                                inactive={"me"} if actor == "inactive" else set())
                self.assertEqual(got, expect)


class ProjectManageTest(unittest.TestCase):
    titles = base.ProjectAccessTest.titles
    setUp_base = base.ProjectAccessTest.setUp_base
    setUp_projects = base.ProjectAccessTest.setUp
    request = test_access.AccessTest.request
    prepare = test_access.AccessTest.prepare
    grant = test_access.AccessTest.grant
    listed = test_access.AccessTest.listed
    socket_of = test_access.AccessTest.socket_of
    barrier = test_access.AccessTest.barrier
    root = test_access.AccessTest.root
    project = base.ProjectAccessTest.project
    projects = base.ProjectAccessTest.projects
    events = base.ProjectAccessTest.events
    sees = base.ProjectAccessTest.sees
    post = base.ProjectAccessTest.post
    delete = base.ProjectAccessTest.delete
    backup_of_yuna = base.ProjectAccessTest.backup_of_yuna

    def setUp(self):
        self.setUp_projects()
        self.directory = [dict(person) for person in DIRECTORY]
        for name, value in (("_IDENTITY", lambda handler: ACCOUNTS.get(handler.headers.get("X-Demo-User"))),
                            ("_PEOPLE", lambda: self.directory),
                            ("_LIST_PROJECTS", lambda: [{"id": "alpha", "label": "Alpha"}])):
            patch = mock.patch.object(web, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def call(self, user, method, path, body=None):
        status, raw = self.request(user, method, "/api/meetings/" + path, body)
        return status, json.loads(raw)

    def manage(self, user):
        return self.call(user, "GET", "projects/manage")

    def create(self, user, label="Harbor survey"):
        return self.call(user, "POST", "projects", {"label": label})

    def member(self, user, project_id, uid, member=True):
        return self.call(user, "POST", "projects/members",
                         {"project_id": project_id, "user": uid, "member": member})

    def creator(self, user, uid, creator=True):
        return self.call(user, "POST", "projects/creators", {"user": uid, "creator": creator})

    def choices(self, user):
        status, data = self.call(user, "GET", "projects")
        self.assertEqual(status, 200, data)
        return [p["id"] for p in data["projects"]]

    def made_by_yuna(self):
        self.assertEqual(self.creator("admin", YUNA)[0], 200)
        status, data = self.create("yuna")
        self.assertEqual(status, 200, data)
        return data["id"]

    def test_only_an_admin_or_the_maker_changes_a_project(self):
        made = self.made_by_yuna()
        #           view  create add   remove creators
        table = {"admin": (200, 200, 200, 200, 200),
                 "yuna": (200, 200, 200, 200, 403),
                 "minho": (403, 403, 403, 403, 403),
                 "outsider": (403, 403, 403, 403, 403),
                 "haru": (403, 403, 403, 403, 403),
                 None: (401, 401, 401, 401, 401)}
        for user, expect in table.items():
            with self.subTest(user=user):
                before = access.read_projects(self.root())
                got = (self.manage(user)[0], self.create(user)[0], self.member(user, made, MINHO)[0],
                       self.member(user, made, MINHO, False)[0], self.creator(user, OUTSIDER, False)[0])
                self.assertEqual(got, expect)
                if expect[1] != 200:
                    self.assertEqual(access.read_projects(self.root()), before)

    def test_the_common_project_can_be_refilled_after_someone_is_taken_out(self):
        access.change_projects(self.root(), lambda data: access.add_member(
            access.project_entry(data, access.COMMON_PROJECT_ID), MINHO))
        labels = {p["id"]: p["label"] for p in self.manage("admin")[1]["projects"]}
        self.assertEqual(labels[access.COMMON_PROJECT_ID], access.COMMON_PROJECT_LABEL)
        self.assertEqual(self.member("admin", access.COMMON_PROJECT_ID, MINHO, False)[0], 200)
        self.assertEqual(self.member("admin", access.COMMON_PROJECT_ID, MINHO)[0], 200)
        self.assertIn(access.COMMON_PROJECT_ID, self.choices("minho"))

    def test_a_maker_does_not_reach_projects_someone_else_made(self):
        self.made_by_yuna()
        before = access.read_projects(self.root())
        self.assertEqual(self.member("yuna", "alpha", OUTSIDER)[0], 403)
        self.assertEqual(self.member("yuna", "alpha", MINHO, False)[0], 403)
        self.assertEqual(self.member("yuna", "unknown", MINHO)[0], 403)
        self.assertEqual(access.read_projects(self.root()), before)
        self.assertNotIn("alpha", [p["id"] for p in self.manage("yuna")[1]["projects"]])

    def test_a_removed_maker_stays_out_until_an_admin_puts_them_back(self):
        made = self.made_by_yuna()
        self.assertEqual(self.member("yuna", made, YUNA)[0], 200)
        self.assertEqual(self.member("yuna", made, YUNA, False)[0], 200)
        self.assertEqual(self.member("yuna", made, YUNA)[0], 403)
        self.assertEqual(self.manage("yuna")[1]["projects"], [])
        self.assertEqual(self.member("admin", made, YUNA)[0], 200)
        self.assertEqual(self.member("yuna", made, MINHO)[0], 200)
        self.assertEqual([m["id"] for m in self.manage("yuna")[1]["projects"][0]["members"]], [YUNA, MINHO])

    def test_a_maker_who_lost_the_permission_or_is_suspended_manages_nothing(self):
        made = self.made_by_yuna()
        self.inactive.add(YUNA)
        self.assertEqual((self.manage("yuna")[0], self.member("yuna", made, MINHO)[0]), (403, 403))
        self.inactive.clear()
        self.assertEqual(self.creator("admin", YUNA, False)[0], 200)
        self.assertEqual((self.manage("yuna")[0], self.member("yuna", made, MINHO)[0]), (403, 403))

    def test_a_removed_account_no_longer_sees_the_project(self):
        self.projects(alpha=([SEOJIN], {}))
        self.assertEqual(self.member("admin", "alpha", YUNA)[0], 200)
        self.assertEqual(self.choices("yuna"), ["alpha"])
        self.assertTrue(self.sees("yuna"))
        self.assertEqual(self.member("admin", "alpha", YUNA, False)[0], 200)
        self.assertEqual(self.choices("yuna"), [])
        self.assertFalse(self.sees("yuna"))
        self.assertEqual(self.member("admin", "alpha", YUNA)[0], 200)
        self.assertTrue(self.sees("yuna"))

    def test_the_choices_are_the_projects_the_account_is_in(self):
        made = self.made_by_yuna()
        self.assertEqual(self.choices("minho"), ["alpha"])
        self.assertEqual(self.choices("outsider"), [])
        self.assertEqual(self.choices("admin"), [])
        self.assertEqual(self.member("yuna", made, MINHO)[0], 200)
        self.assertEqual(self.choices("minho"), ["alpha", made])
        self.assertTrue(self.call("yuna", "GET", "projects")[1]["can_manage"])
        self.assertFalse(self.call("minho", "GET", "projects")[1]["can_manage"])

    def test_removal_withdraws_personal_grants_in_that_project_only(self):
        self.grant({"user": YUNA, "role": "editor"}, {"user": OUTSIDER, "role": "none"},
                   {"group": "team-b", "role": "viewer"})
        elsewhere = self.prepare("seojin", "Elsewhere")
        access.set_grant(self.root(), elsewhere, "user", YUNA, "viewer")
        self.assertEqual(self.member("admin", "alpha", YUNA, False)[0], 200)
        self.assertEqual(access.read_grants(self.root(), self.sid),
                         [{"user": OUTSIDER, "role": "none"}, {"group": "team-b", "role": "viewer"}])
        self.assertEqual(access.read_grants(self.root(), elsewhere), [{"user": YUNA, "role": "viewer"}])

    def test_removing_twice_keeps_the_first_time_and_a_stranger_is_untouched(self):
        self.assertEqual(self.member("admin", "alpha", YUNA, False)[0], 200)
        first = access.read_projects(self.root())["projects"]["alpha"]["removed"][YUNA]
        self.assertEqual(self.member("admin", "alpha", YUNA, False)[0], 200)
        self.assertEqual(self.member("admin", "alpha", OUTSIDER, False)[0], 200)
        self.assertEqual(access.read_projects(self.root())["projects"]["alpha"]["removed"], {YUNA: first})

    def test_every_change_is_audited_and_an_unwritable_log_refuses_it(self):
        made = self.made_by_yuna()
        self.member("yuna", made, MINHO)
        self.member("yuna", made, MINHO, False)
        self.assertEqual([e[:3] for e in self.events() if e[1].startswith("project/")],
                         [("admin", "project/creator/add", "allowed"), ("yuna", "project/create", "allowed"),
                          ("yuna", "project/member/add", "allowed"), ("yuna", "project/member/remove", "allowed")])
        before = access.read_projects(self.root())
        with mock.patch.object(access, "audit", side_effect=OSError):
            got = (self.create("admin")[0], self.member("admin", made, SEOJIN)[0], self.creator("admin", SEOJIN)[0])
        self.assertEqual(got, (503, 503, 503))
        self.assertEqual(access.read_projects(self.root()), before)

    def test_a_damaged_projects_file_is_reported_and_not_overwritten(self):
        path = self.root() / "_access" / "projects.json"
        path.write_text("{", encoding="utf-8")
        got = (self.manage("admin")[0], self.create("admin")[0], self.member("admin", "alpha", MINHO)[0],
               self.call("minho", "GET", "projects")[0])
        self.assertEqual(got, (503, 503, 503, 503))
        self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_guests_and_unknown_or_deleted_accounts_do_not_join(self):
        self.directory.append(account("local:gone", "Gone", status="deleted"))
        for uid in (GUEST["id"], "local:gone", "nobody@example.com"):
            self.assertEqual(self.member("admin", "alpha", uid)[0], 400, uid)
        self.assertEqual(self.creator("admin", GUEST["id"])[0], 400)
        self.assertEqual(self.member("admin", "unknown", MINHO)[0], 404)

    def test_a_maker_gets_names_and_ids_and_no_email(self):
        self.directory += [
            account("local:noname", "noname@example.com", email="noname@example.com"),
            account("local:twin1", "Twin"), account("local:twin2", "Twin"),
            account("local:away", "Away", status="suspended"), account("local:gone", "Gone", status="deleted"),
        ]
        made = self.made_by_yuna()
        self.member("admin", made, "local:away")
        status, data = self.manage("yuna")
        self.assertEqual(status, 200, data)
        shown = [p["name"] for p in data["people"]] + [m["name"] for p in data["projects"] for m in p["members"]]
        self.assertNotIn("@", json.dumps(shown))
        self.assertNotIn("email", json.dumps(data))
        self.assertEqual({key for person in data["people"] for key in person}, {"id", "name"})
        names = {person["id"]: person["name"] for person in data["people"]}
        self.assertEqual(names["local:noname"], "이름 없는 사용자")
        self.assertEqual({"local:away", "local:gone", GUEST["id"]} & set(names), set())
        self.assertIsNone(data["creators"])
        for uid in ("local:noname", "local:twin1", "local:away"):
            status, refused = self.member("yuna", made, uid)
            self.assertEqual(status, 400, uid)
            self.assertNotIn("@", refused["error"])
        self.assertEqual(self.member("admin", made, "local:twin1")[0], 200)

    def test_without_an_account_list_only_an_admin_adds(self):
        made = self.made_by_yuna()
        self.assertEqual(self.member("admin", made, MINHO)[0], 200)
        with mock.patch.object(web, "_PEOPLE", None):
            data = self.manage("yuna")[1]
            self.assertIsNone(data["people"])
            self.assertEqual(data["projects"][0]["members"], [])
            self.assertEqual(data["projects"][0]["hidden"], 1)
            self.assertNotIn(MINHO, json.dumps(data))
            self.assertEqual(self.member("yuna", made, OUTSIDER)[0], 400)
            self.assertEqual(self.member("admin", made, "new@example.com")[0], 200)

    def test_the_admin_list_counts_the_meetings_and_who_leads_them(self):
        self.member("admin", "alpha", SEOJIN)
        project = next(p for p in self.manage("admin")[1]["projects"] if p["id"] == "alpha")
        self.assertEqual((project["meetings"], [(m["id"], m["meetings"]) for m in project["members"]]),
                         (1, [(SEOJIN, 1), (MINHO, 0), (YUNA, 0)]))

    def test_removing_works_after_the_host_list_drops_the_project_or_fails(self):
        for name, listing in (("dropped", lambda: []), ("failed", mock.Mock(side_effect=OSError))):
            with self.subTest(name), mock.patch.object(web, "_LIST_PROJECTS", listing):
                self.projects(alpha=([SEOJIN, YUNA], {}))
                self.assertTrue(self.sees("yuna"))
                status, data = self.manage("admin")
                self.assertEqual(status, 200, data)
                self.assertEqual([(p["id"], [m["id"] for m in p["members"]]) for p in data["projects"]],
                                 [("alpha", [SEOJIN, YUNA])])
                self.assertEqual(self.member("admin", "alpha", YUNA, False)[0], 200)
                self.assertFalse(self.sees("yuna"))
                self.assertEqual(self.member("admin", "alpha", YUNA)[0], 404 if name == "dropped" else 503)
                self.assertEqual(self.member("admin", "unknown", YUNA, False)[0], 404 if name == "dropped" else 503)
                self.assertFalse(self.sees("yuna"))

    def test_a_failing_host_list_still_tells_who_may_manage(self):
        with mock.patch.object(web, "_LIST_PROJECTS", mock.Mock(side_effect=OSError)):
            for user, expect in (("admin", True), ("minho", False)):
                status, data = self.call(user, "GET", "projects")
                self.assertEqual((status, data.get("can_manage")), (503, expect), user)

    def test_a_grant_that_cannot_be_withdrawn_does_not_keep_the_member_in(self):
        self.grant({"user": YUNA, "role": "editor"})
        with mock.patch.object(access, "_save_grants", side_effect=OSError):
            self.assertEqual(self.member("admin", "alpha", YUNA, False)[0], 200)
        self.assertFalse(self.sees("yuna"))

    def revoke(self, user, uid):
        return self.call(user, "POST", "access", {"session_id": self.sid, "user": uid, "role": None})

    def test_a_full_grant_list_still_takes_a_block(self):
        self.grant(*({"user": f"filler-{n}", "role": "viewer"} for n in range(access.GRANTS_CAP)))
        status, data = self.revoke("seojin", YUNA)
        self.assertEqual(status, 200, data)
        self.assertFalse(self.sees("yuna"))

    def test_a_damaged_meeting_still_gives_up_its_grants(self):
        self.grant({"user": OUTSIDER, "role": "viewer"})
        self.session.metadata_damaged = "synthetic damage"
        status, data = self.revoke("admin", OUTSIDER)
        self.assertEqual((status, data.get("grants")), (200, [{"user": OUTSIDER, "role": "none"}]), data)
        status, _ = self.call("admin", "POST", "access",
                              {"session_id": self.sid, "user": OUTSIDER, "role": "viewer"})
        self.assertEqual(status, 409)

    def damage(self):
        manager = self.backend.session_manager
        path = self.session.meta_path
        good = path.read_text(encoding="utf-8")

        def load(text, damaged):
            path.write_text(text, encoding="utf-8")
            self.session = manager.sessions[self.sid] = manager._load_session_dir(path.parent)
            self.assertEqual(bool(self.session.metadata_damaged), damaged)

        load("{", True)
        return lambda: load(good, False)

    def reads(self, user):
        detail = self.request(user, "GET", f"/api/meetings/session?id={self.sid}")[0] == 200
        self.assertEqual(self.sid in self.listed(user)[0], detail)
        return detail

    def test_whoever_lost_access_stays_out_of_a_damaged_and_a_repaired_meeting(self):
        taken = [("revoke", member) for member in (True, False)] + [("remove", True)]
        for damaged, (event, member), personal, group, orphan in itertools.product(
                (False, True), taken, (None, "viewer", "editor", "none"), (False, True), (False, True)):
            with self.subTest(damaged=damaged, event=event, member=member, personal=personal, group=group,
                              orphan=orphan):
                self.projects(alpha=([SEOJIN, YUNA] if member else [SEOJIN], {}))
                access.change_projects(self.root(),
                                       lambda data: data.update(orphan_owner=YUNA if orphan else ADMIN))
                self.grant(*([{"user": YUNA, "role": personal}] if personal else []),
                           *([{"group": "team-b", "role": "editor"}] if group else []))
                repair = self.damage() if damaged else lambda: None
                try:
                    done = self.revoke("admin", YUNA) if event == "revoke" \
                        else self.member("admin", "alpha", YUNA, False)
                    self.assertEqual(done[0], 200, done)
                    self.assertFalse(self.reads("yuna"))
                    blocked = {"user": YUNA, "role": "none"} in access.read_grants(self.root(), self.sid)
                    self.assertEqual(blocked, personal == "none" if event == "remove" else member or damaged)
                finally:
                    repair()
                self.assertFalse(self.reads("yuna"))
                self.assertEqual(self.member("admin", "alpha", YUNA)[0], 200)
                self.assertEqual(self.reads("yuna"), not blocked)

    def test_a_damaged_meeting_opens_again_to_whoever_is_put_back(self):
        self.projects(alpha=([SEOJIN], {YUNA: base.BEFORE}))
        patch = mock.patch.dict(ACCOUNTS, {"yuna": {**ACCOUNTS["yuna"], "groups": ["admins"]}})
        patch.start()
        self.addCleanup(patch.stop)
        self.grant({"user": YUNA, "role": "viewer"}, {"user": OUTSIDER, "role": "viewer"})
        repair = self.damage()
        self.assertEqual((self.sees("yuna"), self.sees("outsider")), (False, False))
        self.assertEqual(self.member("admin", "alpha", YUNA)[0], 200)
        self.assertTrue(self.sees("yuna"))
        repair()
        self.assertTrue(self.sees("yuna"))

    def test_a_damaged_meeting_opens_to_nobody_while_removals_are_unknown(self):
        self.grant({"user": YUNA, "role": "editor"})
        repair = self.damage()
        path = self.root() / "_access" / "projects.json"
        good = path.read_text(encoding="utf-8")
        path.write_text("{", encoding="utf-8")
        self.assertFalse(self.sees("yuna"))
        self.assertEqual(self.member("admin", "alpha", YUNA, False)[0], 503)
        self.assertEqual(self.revoke("admin", YUNA)[0], 200)
        path.write_text(good, encoding="utf-8")
        repair()
        self.assertFalse(self.sees("yuna"))

    def test_a_removed_orphan_owner_does_not_see_a_damaged_meeting_in_the_trash(self):
        access.change_projects(self.root(), lambda data: data.update(orphan_owner=YUNA))
        self.assertEqual(self.delete("seojin")[0], 200)
        next(self.root().glob("_trash/*/metadata.json")).write_text("{", encoding="utf-8")
        self.assertEqual(self.listed("yuna", "?status=deleted")[0], [self.sid])
        self.assertEqual(self.member("admin", "alpha", YUNA, False)[0], 200)
        self.assertEqual(self.listed("yuna", "?status=deleted")[0], [])

    def test_a_removed_orphan_owner_gets_nothing_on_a_discarded_backup_of_a_damaged_meeting(self):
        access.change_projects(self.root(), lambda data: data.update(orphan_owner=OUTSIDER))
        backup = self.backup_of_yuna()
        self.assertEqual(self.call("yuna", "POST", "discard", {"session_id": backup})[0], 200)
        self.assertEqual(self.member("admin", "alpha", OUTSIDER)[0], 200)
        self.assertEqual(self.member("admin", "alpha", OUTSIDER, False)[0], 200)
        self.damage()
        self.assertEqual(self.call("outsider", "POST", "discard", {"session_id": backup})[0], 404)

    def test_a_file_damaged_after_loading_does_not_forget_the_projects_the_meeting_left(self):
        self.projects(alpha=([SEOJIN], {YUNA: base.BEFORE}), beta=([SEOJIN], {}))
        self.grant({"user": YUNA, "role": "editor"})
        self.project("beta", history=[{"id": "alpha", "left_at": base.AFTER}])
        self.session.meta_path.write_text("{", encoding="utf-8")
        self.assertFalse(self.sees("yuna"))

    def test_access_off_has_no_project_management(self):
        with mock.patch.object(web, "_ACCESS", False):
            status, _ = self.request("admin", "POST", "/api/meetings/projects", {"label": "x"})
            self.assertEqual(status, 404)
            self.assertEqual(self.request("admin", "GET", "/api/meetings/projects/manage")[0], 404)
            self.assertEqual(self.choices("outsider"), ["alpha"])


if __name__ == "__main__":
    unittest.main()
