from __future__ import annotations

import json
import unittest

import test_access

LEVELS = (("manage", "seojin", True), ("edit", "minho", True), ("view", "admin", False))


class OpenScreenAccessTest(unittest.TestCase):
    request = test_access.AccessTest.request
    prepare = test_access.AccessTest.prepare
    grant = test_access.AccessTest.grant
    join = test_access.AccessTest.join

    def setUp(self):
        test_access.AccessTest.setUp(self)
        self.join("seojin", "minho")
        self.grant({"user": test_access.ACCOUNTS["admin"]["id"], "role": "viewer"})

    def test_the_meeting_says_who_may_change_it(self):
        for level, user, may in LEVELS:
            with self.subTest(level=level):
                status, raw = self.request(user, "GET", f"/api/meetings/session?id={self.sid}")
                reply = json.loads(raw)
                self.assertEqual((200, may), (status, reply["session"].get("can_edit")), reply)
