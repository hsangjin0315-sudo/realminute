from __future__ import annotations

import itertools
import json
import tempfile
import unittest
from pathlib import Path

import test_access
from realminute import access

MINHO = test_access.ACCOUNTS["minho"]
ADMIN = test_access.ACCOUNTS["admin"]
CHOICES = {"-": None, "view": ("viewer", False), "view+listen": ("viewer", True), "edit": ("editor", False)}


class ListenRouteTest(unittest.TestCase):
    setUp = test_access.AccessTest.setUp
    request = test_access.AccessTest.request
    prepare = test_access.AccessTest.prepare
    root = test_access.AccessTest.root
    change = test_access.AccessTest.change
    join = test_access.AccessTest.join

    def stored(self):
        status, raw = self.request("seojin", "GET", f"/api/meetings/access?session_id={self.sid}")
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["grants"]

    def hears(self):
        return access.may_listen(ADMIN, "seojin@example.com", None, access.read_grants(self.root(), self.sid),
                                 admin=True)

    def test_a_saved_permission_is_read_back_until_it_is_turned_off(self):
        subject = {"user": ADMIN["id"]}
        self.assertEqual(self.change("admin", "viewer", listen=True, **subject)[0], 200)
        self.assertEqual(self.stored(), [{**subject, "role": "viewer", "listen": True}])
        self.assertTrue(self.hears())
        self.assertEqual(self.change("admin", "viewer", listen=False, **subject)[0], 200)
        self.assertEqual(self.stored(), [{**subject, "role": "viewer"}])
        self.assertFalse(self.hears())
        self.assertEqual(self.change("admin", None, **subject)[0], 200)
        self.assertEqual(self.change("seojin", "viewer", listen=True, group="team-a")[0], 403)
        self.assertEqual(self.stored(), [])

    def test_only_a_true_or_false_is_accepted(self):
        for value in ("true", 1, None, []):
            status, raw = self.change("seojin", "viewer", group="team-a", listen=value)
            self.assertEqual(status, 400, (value, raw))
        self.assertEqual(self.stored(), [])

    def test_viewers_and_editors_cannot_change_it(self):
        self.join("minho")
        for role in ("viewer", "editor"):
            with self.subTest(role=role):
                self.assertEqual(self.change("seojin", role, user=MINHO["id"])[0], 200)
                before = access.read_grants(self.root(), self.sid)
                self.assertEqual(self.change("minho", "viewer", user=MINHO["id"], listen=True)[0], 403)
                self.assertEqual(access.read_grants(self.root(), self.sid), before)

    def test_the_audit_log_tells_that_listening_was_allowed(self):
        self.assertEqual(self.change("admin", "viewer", user=ADMIN["id"], listen=True)[0], 200)
        status, raw = self.request("admin", "GET", "/api/meetings/access/audit")
        grants = [e for e in json.loads(raw)["events"] if e["action"] == "access/grant"]
        self.assertEqual([e.get("listen") for e in grants], [True], raw)


class ListenStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def hears(self, sid, admin=True):
        return access.may_listen(MINHO, "seojin@example.com", None, access.read_grants(self.root, sid),
                                 admin=admin)

    def test_every_pair_of_personal_and_group_shares(self):
        for number, (personal, group) in enumerate(itertools.product(CHOICES, CHOICES)):
            sid = f"s{number}"
            for kind, subject, choice in (("user", MINHO["id"], personal), ("group", "team-a", group)):
                if CHOICES[choice]:
                    access.set_grant(self.root, sid, kind, subject, *CHOICES[choice])
            shares = {personal, group} - {"-"}
            expected = "edit" in shares or shares == {"view+listen"}
            with self.subTest(personal=personal, group=group):
                self.assertEqual(expected, self.hears(sid))
                self.assertFalse(self.hears(sid, admin=False))

    def test_a_file_without_the_permission_reads_as_off_and_others_stay(self):
        folder = self.root / "_access"
        folder.mkdir()
        old = [{"user": MINHO["id"], "role": "viewer"}, {"group": "team-b", "role": "editor"},
               {"user": "yuna@example.com", "role": "none"}]
        (folder / "s1.json").write_text(json.dumps({"grants": old}), encoding="utf-8")
        self.assertFalse(self.hears("s1"))
        access.set_grant(self.root, "s1", "group", "team-c", "viewer", True)
        access.set_grant(self.root, "s1", "group", "team-d", "viewer")
        self.assertEqual(access.read_grants(self.root, "s1"), [
            *old, {"group": "team-c", "role": "viewer", "listen": True}, {"group": "team-d", "role": "viewer"}])

    def test_only_a_view_share_keeps_it(self):
        for role in ("editor", "none"):
            self.assertEqual(access.set_grant(self.root, role, "user", MINHO["id"], role, True),
                             [{"user": MINHO["id"], "role": role}])


if __name__ == "__main__":
    unittest.main()
