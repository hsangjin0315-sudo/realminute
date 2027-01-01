from __future__ import annotations

import json
from unittest import mock

import pytest

import test_access_rollout as rollout
from realminute import access, publish, web

LEAD, MATE, ADMIN, GUEST = "lead@example.com", "mate@example.com", "admin@example.com", "guest@example.com"
NAMED = {"label": "Demo project", "created_by": ADMIN}
KINDS = {"private": ("etc", None), "no choice": ("", None), "no entry": ("fixed", None),
         "host listed": ("fixed", {}), "named": ("fixed", NAMED)}
MEMBERS = {"none": [], "lead": [LEAD], "mate": [MATE], "both": [LEAD, MATE]}
STATES = ("sound", "damaged", "bad grants", "bad projects", "lead suspended", "lead blocked", "lead removed",
          "mate suspended")


def build(root, kind, members, state):
    source, entry = KINDS[kind]
    folder = root / "demo"
    folder.mkdir()
    (root / "_access").mkdir()
    meta = {"session_id": "demo", "owner": LEAD, "project_source": source,
            "project_id": "p1" if source == "fixed" else ""}
    if state == "damaged":
        meta["metadata_damaged"] = True
    (folder / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    gone = {LEAD: "2026-01-01T00:00:00+00:00"} if state == "lead removed" else {}
    projects = {} if entry is None else {"p1": {**entry, "members": MEMBERS[members], "removed": gone}}
    (root / "_access" / "projects.json").write_text(
        "{" if state == "bad projects" else json.dumps({"projects": projects}), encoding="utf-8")
    blocked = [{"user": LEAD, "role": "none"}] if state == "lead blocked" else []
    (root / "_access" / "demo.json").write_text(
        "{" if state == "bad grants" else json.dumps({"grants": blocked}), encoding="utf-8")
    return folder, meta


def publishable(kind, members, state) -> bool:
    if KINDS[kind][1] is None or state in ("bad grants", "bad projects"):
        return False
    listed = set(MEMBERS[members])
    out = {"lead suspended": LEAD, "lead removed": LEAD, "mate suspended": MATE}.get(state)
    if kind != "named" or state == "damaged":
        listed.discard(LEAD)
    return bool(listed - {out})


def seen(kind, members, state):
    """(view level, may listen) per account, as the list, reading, editing and audio routes judge it."""
    E, M, N = (access.EDIT, True), (access.MANAGE, True), (access.NONE, False)
    entry, listed = KINDS[kind][1], set(MEMBERS[members])
    if state == "bad grants" or (state == "bad projects" and KINDS[kind][0] == "fixed"):
        return {LEAD: N, MATE: N, ADMIN: N, GUEST: N}
    removed = state == "lead removed" and entry is not None
    lead = N if state == "lead suspended" or removed else M
    mate = N
    if entry is not None and MATE in listed and state != "mate suspended":
        mate = M if state == "lead suspended" or removed else E
    return {LEAD: lead, MATE: mate, ADMIN: N, GUEST: N}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("members", MEMBERS)
@pytest.mark.parametrize("kind", KINDS)
def test_the_wiki_verdict_and_who_may_see(tmp_path, monkeypatch, kind, members, state):
    inactive = {"lead suspended": {LEAD}, "mate suspended": {MATE}}.get(state, set())
    monkeypatch.setattr(access, "_keeps_history", lambda: True)
    monkeypatch.setattr(access, "_inactive", lambda: inactive)
    folder, meta = build(tmp_path, kind, members, state)
    grants = access.read_grants(tmp_path, "demo")
    facts = access.judged_facts(meta, grants, access.read_projects(tmp_path), inactive)
    got = {uid: (access.level(who, LEAD, None, grants, admin=uid == ADMIN, **facts),
                 access.may_listen(who, LEAD, None, grants, admin=uid == ADMIN, **facts))
           for uid in (LEAD, MATE, ADMIN, GUEST)
           for who in [{"id": uid, "groups": ["guest"] if uid == GUEST else []}]}

    assert got == seen(kind, members, state)
    assert access.private_meeting(folder) is not publishable(kind, members, state)


class NamedProjectRouteTest(rollout.RolloutCase):
    def test_a_named_project_with_one_member_reaches_the_publisher_and_stays_closed_to_others(self):
        path = self.root() / self.sid / "metadata.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        meta.update(project_source="fixed", project_id="p1", project="Demo project")
        path.write_text(json.dumps(meta), encoding="utf-8")
        self.restart()
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"label": "Demo project", "members": rollout.ids("seojin")}))
        publisher = mock.Mock(**{"preview_location.return_value": "Synthetic wiki"})
        with mock.patch.object(web, "_PUBLISHER", publisher), mock.patch.object(web, "_AUTO_PUBLISH", True):
            raw = self.request("seojin", "GET", f"/api/meetings/minutes/versions?session_id={self.sid}")[1]
            self.assertIs(True, json.loads(raw)["auto_publish"])
            session_dir = self.root() / self.sid
            snapshot = publish.build_snapshot(session_dir, self.sid, 1, "record", "일반 회의")["snapshot"]
            state = publish._load_state(session_dir)
            state["records"]["r1"] = publish._new_record("r1", snapshot)
            publish._save_state(session_dir, state)
            publish.run_once(session_dir, "r1", publisher)
        publisher.publish.assert_called_once()
        self.assertEqual(404, self.status("minho", self.sid))
