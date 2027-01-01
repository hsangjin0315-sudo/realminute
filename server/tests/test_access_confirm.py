"""Who may confirm minutes: whoever prepared the meeting (else recorded it) and administrators who see it."""
from __future__ import annotations

import hashlib
import itertools
import json
import time
import unittest
from pathlib import Path
from unittest import mock

import test_access
from realminute import access, publish, web
from test_web_confirm import FakePublisher

ACTOR, OTHER, THIRD = "actor@example.com", "other@example.com", "third@example.com"
BEFORE = "2026-01-01T00:00:00+00:00"
RELATIONS = ("preparer", "sole_recorder", "recorder_of_prepared", "none")
GRANTS = (None, "viewer", "editor", "none")
STATES = ("active", "removed", "suspended", "guest")


def expected(relation, member, grant, admin, state, private) -> int:
    if state == "removed" and not private:
        return 403 if relation in ("sole_recorder", "recorder_of_prepared") else 404
    if state in ("guest", "suspended"):
        return 404
    if relation in ("preparer", "sole_recorder"):
        return 200
    member = member and not private and state != "removed"
    sees = grant != "none" and ((grant is not None and admin) or member or relation == "recorder_of_prepared")
    if not sees:
        return 404
    return 200 if admin else 403


class ConfirmPermissionTest(unittest.TestCase):
    setUp_base = test_access.AccessTest.setUp
    request = test_access.AccessTest.request
    prepare = test_access.AccessTest.prepare
    grant = test_access.AccessTest.grant
    join = test_access.AccessTest.join
    root = test_access.AccessTest.root
    require_approval = test_access.AccessTest.require_approval
    decide = test_access.AccessTest.decide
    audit_events = test_access.AccessTest.audit_events

    def setUp(self):
        self.setUp_base()
        self.inactive, self.who = set(), {"id": ACTOR, "name": "Actor"}
        accounts = test_access.ACCOUNTS
        for name, value in (("_INACTIVE", lambda: self.inactive),
                            ("_IDENTITY", lambda h: self.who if h.headers.get("X-Demo-User") == "actor"
                             else accounts.get(h.headers.get("X-Demo-User")))):
            patch = mock.patch.object(web, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.backend.job_store.update("example-access-job", stage="cancelled")
        self.session = self.backend.session_manager.get_session(self.sid)
        self.session.meeting_date = "2026-12-22"
        version = Path(self.session.session_dir) / "minutes" / "v1"
        digest = hashlib.sha256(test_access.MINUTES.encode("utf-8")).hexdigest()
        meta = {"version": 1, "sha256": digest, "files": [{"name": "minutes.md", "kind": "main", "sha256": digest}],
                "stage": "review_pending", "validation_errors": [], "needs_confirmation": [],
                "trace": {"review": {"of_version": 1}}}
        (version / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (version.parent / "index.json").write_text(
            json.dumps({"current_version": 1, "versions": [meta]}), encoding="utf-8")

    def arrange(self, relation="none", member=True, grant=None, admin=True, state="active", private=False):
        self.who["groups"] = [group for group, on in (("admins", admin), (access.GUEST_GROUP, state == "guest")) if on]
        self.inactive.clear()
        if state == "suspended":
            self.inactive.add(ACTOR)
        owner, preparer = {"preparer": (OTHER, ACTOR), "sole_recorder": (ACTOR, None),
                           "recorder_of_prepared": (ACTOR, OTHER), "none": (OTHER, None)}[relation]
        self.session.owner = owner
        self.session.prepared_by = {"id": preparer, "name": "Preparer"} if preparer else None
        project = "" if private else "alpha"
        self.session.project, self.session.project_id = project, project
        self.session.project_source = "fixed" if project else ""
        self.session._save_metadata()
        entry = {"members": [OTHER, THIRD] + ([ACTOR] if member and state != "removed" else []),
                 "removed": {ACTOR: BEFORE} if state == "removed" else {}}
        access.change_projects(self.root(), lambda data: data["projects"].update(alpha=entry))
        self.grant(*([{"user": ACTOR, "role": grant}] if grant else []))

    def post(self, path, user="actor", **body):
        status, raw = self.request(user, "POST", f"/api/meetings/{path}", {"session_id": self.sid, "version": 1, **body})
        return status, json.loads(raw)

    def may_confirm(self):
        status, raw = self.request("actor", "GET", f"/api/meetings/minutes/versions?session_id={self.sid}")
        return json.loads(raw).get("can_confirm") if status == 200 else None

    def test_every_account_and_meeting_kind(self):
        kinds = (RELATIONS, (False, True), GRANTS, (False, True), STATES, (False, True))
        wrong = []
        for case in itertools.product(*kinds):
            self.arrange(*case)
            status, data = self.post("minutes/confirm")
            shown = self.may_confirm()
            want = expected(*case)
            button = (True,) if want == 200 else (False, None)
            if status != want or shown not in button:
                wrong.append((case, status, want, shown, data.get("error")))
        self.assertEqual(wrong[:8], [], f"{len(wrong)} wrong cells")
        self.assertIsNone(publish.read_confirmation(self.session.session_dir))

    def test_signed_out_is_refused(self):
        self.assertEqual(self.post("minutes/confirm", user=None)[0], 401)

    def confirm_with_publisher(self, private):
        self.arrange(private=private, grant="viewer")
        publisher = FakePublisher()
        with mock.patch.object(web, "_PUBLISHER", publisher), mock.patch.object(web, "_AUTO_PUBLISH", True):
            status, data = self.post("minutes/confirm", confirmed=True)
        self.assertEqual(status, 200, data)
        deadline = time.monotonic() + (10 if data["publish"] else 0)
        while time.monotonic() < deadline and not publisher.calls:
            time.sleep(0.05)
        return data, publisher.calls

    def test_an_administrator_confirmation_requests_publishing(self):
        data, calls = self.confirm_with_publisher(private=False)
        self.assertEqual(data["publish"]["status"], 202, data)
        self.assertEqual([call["version"] for call in calls], [1])
        self.assertIn(("actor", "minutes/confirm", "allowed"), self.audit_events())

    def test_a_private_meeting_is_confirmed_without_publishing(self):
        data, calls = self.confirm_with_publisher(private=True)
        self.assertEqual((data["auto_publish"], data["publish"], calls), (False, None, []))

    def test_an_administrator_waits_for_required_approval(self):
        self.require_approval()
        self.arrange(grant="viewer", member=False)
        self.join("approver")
        self.grant({"user": ACTOR, "role": "viewer"}, {"group": "approvers", "role": "viewer"})
        status, data = self.post("minutes/confirm", confirmed=True)
        self.assertEqual((status, data.get("block")), (409, "approval-required"), data)
        self.assertEqual(self.decide("approver")[0], 200)
        self.assertEqual(self.post("minutes/confirm", confirmed=True)[0], 200)

    def test_confirming_gives_an_administrator_no_other_managing_action(self):
        for grant in (None, "viewer", "editor"):
            self.arrange(grant=grant)
            for path in ("delete", "wiki/request", "wiki/approve", "wiki/resume"):
                self.assertEqual(self.post(path, confirmed=True, confirm_title="Demo review")[0], 403, (grant, path))


if __name__ == "__main__":
    unittest.main()
