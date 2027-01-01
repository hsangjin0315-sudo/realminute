from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import test_access_rollout as rollout
from realminute import access, job, prior_minutes
from realminute.access import Audience

A, B, C = rollout.ids("seojin", "minho", "yuna")
PROJECTS = {"projects": {"p1": {"members": [A, B], "removed": {}}, "p2": {"members": [A, B], "removed": {}},
                         "alone": {"members": [A], "removed": {}}}}


def meeting(owner=A, project="p1", grants=(), projects=PROJECTS, inactive=(), **meta):
    placed = {"project_source": "fixed", "project_id": project} if project else {"project_source": "etc"}
    return Audience({"owner": owner, "project": "", **placed, **meta},
                    None if grants is None else list(grants), projects, inactive)


def user(uid, role="viewer"):
    return {"user": uid, "role": role}


def group(name, role="viewer"):
    return {"group": name, "role": role}


TABLE = {
    "same project, same members": (meeting(), meeting(), True),
    "same project, other lead": (meeting(owner=B), meeting(), True),
    "another project with the same members": (meeting(project="p2"), meeting(), False),
    "a member is shut out of the earlier one": (meeting(grants=[user(B, "none")]), meeting(), False),
    "a member is shut out of both": (meeting(grants=[user(B, "none")]), meeting(grants=[user(B, "none")]), True),
    "the new one has a guest viewer": (meeting(), meeting(grants=[user(C)]), False),
    "both have that viewer": (meeting(grants=[user(C)]), meeting(grants=[user(C, "editor")]), True),
    "only the earlier one has more viewers": (meeting(grants=[user(C)]), meeting(), True),
    "the new one is shared with a group": (meeting(), meeting(grants=[group("team-b")]), False),
    "both are shared with that group": (meeting(grants=[group("team-b")]), meeting(grants=[group("team-b")]), True),
    "a group member is shut out of the earlier one": (
        meeting(grants=[group("team-b"), user(C, "none")]), meeting(grants=[group("team-b")]), False),
    "shared with different groups": (meeting(grants=[group("team-a")]), meeting(grants=[group("team-b")]), False),
    "the lead of the new one is no member": (meeting(), meeting(owner=C), False),
    "private, same person": (meeting(project=None), meeting(project=None), True),
    "private, other project name": (
        meeting(project=None)._replace(meta={"owner": A, "project": "Demo lab"}), meeting(project=None), False),
    "private into a project of one": (meeting(project=None), meeting(project="alone"), False),
    "private into a shared project": (meeting(project=None), meeting(), False),
    "project minutes into a private one": (meeting(), meeting(project=None), False),
    "private, another person": (meeting(owner=B, project=None), meeting(project=None), False),
    "private, another person who shared it": (
        meeting(owner=B, project=None, grants=[user(A)]), meeting(project=None), False),
    "private into one that is shared": (meeting(project=None), meeting(project=None, grants=[user(B)]), False),
    "private without a known owner": (meeting(owner="", project=None), meeting(owner="", project=None), False),
    "unreadable grants": (meeting(grants=None), meeting(), False),
    "unreadable grants of the new one": (meeting(), meeting(grants=None), False),
    "unreadable projects": (meeting(projects=None), meeting(projects=None), False),
    "damaged": (meeting(metadata_damaged=True), meeting(), False),
    "a backup": (meeting(backup_of="x"), meeting(), False),
    "not yet handed over": (meeting(handed_to={"id": "", "intake": "received"}), meeting(), False),
    "nobody has the new one yet": (meeting(), meeting(handed_to={"id": ""}), False),
    "nobody has either yet": (meeting(handed_to={"id": ""}), meeting(handed_to={"id": ""}), False),
    "handed to a member": (meeting(), meeting(owner="", handed_to={"id": B}), True),
    "the shared default project": (meeting(project=access.COMMON_PROJECT_ID),
                                   meeting(project=access.COMMON_PROJECT_ID), False),
}


@pytest.mark.parametrize("name", TABLE)
def test_decision_table(name):
    earlier, new, expected = TABLE[name]
    assert prior_minutes.usable(earlier, new) is expected


def test_no_viewer_of_the_new_meeting_is_ever_unable_to_view_the_earlier_one():
    people = [{"id": uid, "groups": groups} for uid in (A, B, C, "other@example.com")
              for groups in ([], ["team-a"], ["team-b"], ["team-a", "team-b"], ["guest"])]
    grants = [(), [user(C)], [user(B, "none")], [group("team-a")], [group("team-b")],
              [group("team-a"), group("team-b")], [group("team-b"), user(C, "none")]]
    meetings = [meeting(owner=owner, project=project, grants=given)
                for owner in (A, B, C) for project in ("p1", "p2", "alone", None) for given in grants]
    used = 0
    for earlier in meetings:
        for new in meetings:
            if prior_minutes.usable(earlier, new):
                used += 1
                for who in people:
                    for admin in (False, True):
                        assert not new.views(who, admin=admin) or earlier.views(who, admin=admin), (earlier, new, who)
    assert used


class PriorMinutesTest(rollout.RolloutCase):
    IN_P1 = {"project": "Demo project", "project_source": "fixed", "project_id": "p1"}

    def setUp(self):
        super().setUp()
        access.change_projects(self.root(), lambda data: data["projects"].update(
            {"p1": {"members": [A, B]}, "p2": {"members": [A, C]}}))

    def meeting(self, marker, user="seojin", **extra):
        sid = self.prepare(user, **(extra or self.IN_P1))
        folder = Path(self.session(sid).session_dir)
        version = folder / "minutes" / "v1"
        version.mkdir(parents=True)
        (version / "minutes.md").write_text(f"# Demo\n\n{marker}\n", encoding="utf-8")
        (version.parent / "index.json").write_text(json.dumps({"current_version": 1}), encoding="utf-8")
        return sid

    def session(self, sid):
        return self.backend.session_manager.get_session(sid)

    def given(self, sid, **kwargs):
        path = prior_minutes.prepare(self.session(sid), excerpts=kwargs.pop("excerpts", True), **kwargs)
        return path.read_text(encoding="utf-8") if path else ""

    def share(self, sid, uid, days=7, **extra):
        return self.request("seojin", "POST", "/api/meetings/access", {
            "session_id": sid, "user": uid, "role": "outside", "days": days,
            **({"version": 1} if days else {}), **extra})

    def shared_with(self, account):
        return json.loads(self.request(account, "GET", "/api/meetings/shared")[1])["shares"]

    def move(self, sid, project_id, **extra):
        status, raw = self.request("seojin", "POST", "/api/meetings/memo", {
            "session_id": sid, "project": "Demo", "project_source": "fixed" if project_id else "etc",
            "project_id": project_id, **extra})
        return status, json.loads(raw)

    def test_a_run_is_given_earlier_minutes_of_the_project_and_the_record_names_them(self):
        self.meeting("EARLIER")
        private = self.meeting("PRIVATE", project_source="etc")
        self.meeting("OTHER-PROJECT", project_source="fixed", project_id="p2")
        sid = self.meeting("CURRENT")
        self.meeting("LATER")
        text = self.given(sid)
        self.assertIn("EARLIER", text)
        for marker in ("PRIVATE", "OTHER-PROJECT", "CURRENT", "LATER"):
            self.assertNotIn(marker, text)
        self.assertEqual(1, len(self.meta(sid)["referenced_meetings"]))
        self.assertNotIn(private, json.dumps(self.meta(sid)["referenced_meetings"]))
        for path in (f"/api/meetings/session?id={sid}", "/api/meetings/sessions"):
            self.assertNotIn("referenced_meetings", self.request("seojin", "GET", path)[1])

    def test_private_minutes_stay_with_the_same_person(self):
        self.meeting("SEOJIN-PRIVATE", project_source="etc")
        self.meeting("MINHO-PRIVATE", user="minho", project_source="etc")
        text = self.given(self.meeting("CURRENT", project_source="etc"))
        self.assertIn("SEOJIN-PRIVATE", text)
        self.assertNotIn("MINHO-PRIVATE", text)

    def test_a_later_run_drops_what_may_no_longer_be_used(self):
        earlier, sid = self.meeting("EARLIER"), self.meeting("CURRENT")
        self.assertIn("EARLIER", self.given(sid))
        self.assertEqual(200, self.request("seojin", "POST", "/api/meetings/access",
                                           {"session_id": earlier, "user": B, "role": None})[0])
        self.assertEqual("", self.given(sid))
        self.assertFalse(prior_minutes.input_file(self.session(sid).session_dir).exists())
        self.assertEqual(1, len(self.meta(sid)["referenced_meetings"]), earlier)

    def test_nothing_is_given_when_it_must_not_be(self):
        self.meeting("EARLIER")
        sid = self.meeting("CURRENT")
        self.assertEqual("", self.given(sid, excerpts=False))
        with self.access_off():
            self.assertEqual("", self.given(sid))
        kept = [p.parent.name for p in self.root().glob("*/metadata.json")]
        for on_pc in (None, kept):
            access.follow_pc_only(lambda: on_pc)
            self.addCleanup(access.follow_pc_only, tuple)
            self.assertEqual("", self.given(sid))
        self.assertNotIn("referenced_meetings", self.meta(sid))

    def test_minutes_the_wiki_may_have_are_left_to_the_wiki(self):
        earlier, sid = self.meeting("EARLIER"), self.meeting("CURRENT")
        ingest = Path(self.session(earlier).session_dir) / "ingest"
        ingest.mkdir()
        (ingest / "state.json").write_text(json.dumps({"applied": [{"id": "x.md"}]}), encoding="utf-8")
        self.assertEqual("", self.given(sid))

    def test_a_share_that_adds_a_viewer_asks_first(self):
        self.meeting("EARLIER")
        sid = self.meeting("CURRENT")
        self.assertEqual(200, self.share(sid, C)[0])
        self.assertEqual(200, self.share(sid, C, days=0)[0])
        self.assertIn("EARLIER", self.given(sid))
        status, raw = self.share(sid, C)
        self.assertEqual((409, "new_viewers"), (status, json.loads(raw)["block"]))
        self.assertEqual([], self.shared_with("yuna"))
        self.assertEqual(200, self.share(sid, C, confirm_viewers=True)[0])
        self.assertEqual(1, len(self.shared_with("yuna")))
        self.assertEqual(200, self.share(sid, C, days=0)[0], "stopping never asks")

    def test_a_group_grant_adds_nobody_so_it_does_not_ask(self):
        self.meeting("EARLIER")
        sid = self.meeting("CURRENT")
        self.given(sid)
        body = {"session_id": sid, "group": "team-b", "role": "viewer"}
        self.assertEqual(403, self.request("seojin", "POST", "/api/meetings/access", body)[0])

    def test_a_move_that_adds_a_viewer_asks_first(self):
        self.meeting("EARLIER", project_source="etc")
        sid = self.meeting("CURRENT", project_source="etc")
        self.assertIn("EARLIER", self.given(sid))
        status, body = self.move(sid, "p2")
        self.assertEqual((409, "new_viewers"), (status, body["block"]))
        self.assertEqual("etc", self.meta(sid)["project_source"])
        status, body = self.move(sid, "p2", confirm_viewers=True)
        self.assertEqual(200, status, body)
        self.assertEqual("p2", self.meta(sid)["project_id"])
        self.assertEqual(200, self.move(sid, "")[0], "leaving adds nobody")

    def test_the_note_editor_move_asks_first(self):
        self.meeting("EARLIER", project_source="etc")
        sid = self.meeting("CURRENT", project_source="etc")
        self.given(sid)
        read = json.loads(self.request("seojin", "GET", f"/api/meetings/inputs?session_id={sid}&part=info")[1])
        cas = {"project": {"value": {"project": "Demo", "project_source": "fixed", "project_id": "p2"},
                           "base": read["info"]["project"]["token"], "write": "w1"}}
        body = {"session_id": sid, "info_cas": cas}
        result = json.loads(self.request("seojin", "POST", "/api/meetings/memo", body)[1])["info_results"]["project"]
        self.assertEqual(("invalid", "new_viewers"), (result["status"], result["reason"]))
        body["confirm_viewers"] = True
        result = json.loads(self.request("seojin", "POST", "/api/meetings/memo", body)[1])["info_results"]["project"]
        self.assertEqual("ok", result["status"], result)

    def test_a_meeting_that_used_nothing_moves_and_is_shared_freely(self):
        sid = self.meeting("CURRENT", project_source="etc")
        self.assertEqual(200, self.move(sid, "p2")[0])
        self.assertEqual(200, self.share(sid, B)[0])

    def test_a_share_waits_for_the_record_of_a_run_that_is_choosing(self):
        import threading
        self.meeting("EARLIER")
        sid = self.meeting("CURRENT")
        picked, answers = prior_minutes._pick, []

        def pick(session):
            found = picked(session)
            sharing = threading.Thread(target=lambda: answers.append(self.share(sid, C)[0]))
            sharing.start()
            sharing.join(0.5)
            self.assertEqual([], answers)
            self.sharing = sharing
            return found

        prior_minutes._pick = pick
        try:
            self.assertIn("EARLIER", self.given(sid))
        finally:
            prior_minutes._pick = picked
        self.sharing.join(10)
        self.assertEqual([409], answers)

    def test_every_writing_path_prepares_the_file_again(self):
        self.meeting("EARLIER")
        sid = self.meeting("CURRENT")
        session = self.session(sid)
        stale = prior_minutes.input_file(session.session_dir)
        stale.parent.mkdir(exist_ok=True)
        stale.write_text("STALE", encoding="utf-8")
        choice = SimpleNamespace(excerpts=False)
        self.backend.job_store.create("j1", sid, "minutes", {"requested_by": {"id": A, "groups": []}})
        self.assertIsNone(self.backend._prepare_references(session, choice, "j1"))
        self.assertFalse(stale.exists())
        self.assertEqual(stale, self.backend._prepare_references(session, SimpleNamespace(excerpts=True), "j1"))
        self.assertIn("앱에만 있는 이전 회의록", job.prior_minutes_clause_for((stale,)))
        self.assertEqual(
            ("a", stale), prior_minutes.replace_input(("a", Path("/old/inputs/prior_minutes.md")), stale))
