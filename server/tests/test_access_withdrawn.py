from __future__ import annotations

import json
import unittest

import test_access

MINHO = test_access.ACCOUNTS["minho"]["id"]


class WithdrawnAccessTest(unittest.TestCase):
    request = test_access.AccessTest.request
    prepare = test_access.AccessTest.prepare
    grant = test_access.AccessTest.grant
    join = test_access.AccessTest.join
    leave = test_access.AccessTest.leave
    socket_of = test_access.AccessTest.socket_of
    barrier = test_access.AccessTest.barrier
    administrator = test_access.AccessTest.administrator

    def setUp(self):
        test_access.AccessTest.setUp(self)
        self.backend.job_store.update("example-access-job", stage="cancelled")
        self.administrator("minho")
        self.grant({"user": MINHO, "role": "editor"})

    def standing(self, user="minho"):
        status, raw = self.request(user, "GET", f"/api/meetings/session?id={self.sid}&part=access")
        return status, json.loads(raw).get("session")

    def inputs(self):
        return json.loads(self.request("seojin", "GET", f"/api/meetings/inputs?session_id={self.sid}")[1])

    def writes(self):
        title = self.inputs()["info"]["title"]
        value = {"text": "Typed after", "clock_ts": None, "audio_sec": None, "source": "none"}
        return (
            ("/api/meetings/memo", {"session_id": self.sid, "info_cas": {
                "title": {"value": "Typed after", "base": title["token"], "write": "example-w1"}}}),
            ("/api/meetings/memo", {"session_id": self.sid, "memo_lines": [
                {"op": "put", "id": "example-line", "base": None, "value": value, "after": None, "write": "example-w2"}]}),
            ("/api/meetings/minutes/edit", {"session_id": self.sid, "base_version": 1, "minutes": "# Typed after\n"}),
        )

    def test_an_open_screen_learns_what_is_left_of_its_access(self):
        self.assertEqual(self.standing(), (200, {"session_id": self.sid, "can_edit": True}))
        self.grant({"user": MINHO, "role": "viewer"})
        self.assertEqual(self.standing(), (200, {"session_id": self.sid, "can_edit": False}))
        self.grant()
        self.assertEqual(self.standing(), (404, None))

    def test_leaving_the_project_withdraws_a_member(self):
        self.join("seojin", "yuna")
        self.assertEqual(self.standing("yuna"), (200, {"session_id": self.sid, "can_edit": True}))
        self.leave()
        self.assertEqual(self.standing("yuna"), (404, None))

    def test_a_trashed_meeting_is_told_apart_only_to_people_who_may_view_it(self):
        self.assertEqual(self.request("seojin", "POST", "/api/meetings/delete",
                                      {"session_id": self.sid, "confirm_title": "Demo review"})[0], 200)
        self.assertEqual(self.standing()[0], 410)
        self.grant()
        self.assertEqual(self.standing()[0], 404)

    def test_every_save_is_refused_after_a_change_of_access(self):
        for grants, refusal in (([{"user": MINHO, "role": "viewer"}], 403), ([], 404)):
            self.grant(*grants)
            before = self.inputs()
            for path, body in self.writes():
                with self.subTest(refusal=refusal, path=path, body=sorted(body)):
                    self.assertEqual(self.request("minho", "POST", path, body)[0], refusal)
            self.assertEqual(self.inputs(), before)
            minutes = self.request("seojin", "GET", f"/api/meetings/minutes?session_id={self.sid}")[1]
            self.assertNotIn("Typed after", minutes)

    def test_the_same_saves_land_while_the_editor_still_has_access(self):
        for path, body in self.writes()[:2]:
            status, raw = self.request("minho", "POST", path, body)
            self.assertEqual(status, 200, (path, raw))

    def test_an_editor_already_in_the_shared_minutes_cannot_change_them_afterwards(self):
        for grants in ([{"user": MINHO, "role": "viewer"}], []):
            with self.subTest(grants=grants):
                self.grant({"user": MINHO, "role": "editor"})
                send, until = self.socket_of("minho")
                send({"t": "edit.join", "sid": self.sid, "join": "example-join"})
                room = until(lambda m: m.get("t") == "edit.state")[-1]["room"]
                update = {"t": "edit.update", "sid": self.sid, "join": "example-join", "room": room}
                send({**update, "u": "QmVmb3Jl"})
                self.assertIn("edit.ack", [m.get("t") for m in until(lambda m: m.get("t") in ("edit.ack", "error"))])
                self.grant(*grants)
                send({**update, "u": "QWZ0ZXI="})
                self.assertEqual(until(lambda m: m.get("t") in ("edit.ack", "error"))[-1]["t"], "error")
                watch, seen = self.socket_of("seojin")
                watch({"t": "edit.join", "sid": self.sid, "join": "example-owner-join"})
                state = json.dumps(seen(lambda m: m.get("t") == "edit.state")[-1])
                self.assertIn("QmVmb3Jl", state)
                self.assertNotIn("QWZ0ZXI=", state)


if __name__ == "__main__":
    unittest.main()
