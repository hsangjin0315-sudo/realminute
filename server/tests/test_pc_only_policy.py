import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from realminute import access, web
from realminute.fileio import atomic_write_text
from realminute.personal_devices import read_pc_only
from realminute.solo_accounts import SignedInHandler


class PCOnlyPolicyTest(unittest.TestCase):
    def setUp(self):
        for name, value in (
            ("_ACCESS", True),
            ("_ACCESS_ADMINS", frozenset({"admins"})),
            ("_IDENTITY", lambda handler: handler.account),
        ):
            self.enterContext(patch.object(web, name, value))

    def handler(self, door, account, policy):
        handler = SignedInHandler.__new__(SignedInHandler)
        handler.door = door
        handler.account = account
        handler.app = SimpleNamespace(pc_only=policy)
        return handler

    def test_meeting_permissions_by_role_device_and_meeting_kind(self):
        grants = [
            {"user": "demo-admin", "role": "editor"},
            {"user": "demo-editor", "role": "editor"},
            {"user": "demo-viewer", "role": "viewer"},
            {"user": "demo-admin-viewer", "role": "viewer"},
        ]
        roles = (
            ("owner", [], access.MANAGE),
            ("admin", ["admins"], access.EDIT),
            ("editor", [], access.NONE),
            ("viewer", [], access.NONE),
            ("admin-viewer", ["admins"], access.VIEW),
            ("guest", [access.GUEST_GROUP], access.NONE),
            ("unshared", [], access.NONE),
        )
        with tempfile.TemporaryDirectory() as folder:
            policy_file = Path(folder) / "pc-only.json"
            policy_file.write_text(json.dumps(["demo-pc-only"]), encoding="utf-8")
            policy = read_pc_only(policy_file)
            for role, groups, allowed in roles:
                account = {"id": f"demo-{role}", "groups": groups}
                for door, sid, expected in (
                    ("this_pc", "demo-regular", allowed),
                    ("this_pc", "demo-pc-only", allowed),
                    ("remote", "demo-regular", allowed),
                    ("remote", "demo-pc-only", access.NONE),
                ):
                    with self.subTest(role=role, device=door, meeting=sid):
                        who = self.handler(door, account, policy)._meet_identity()
                        meeting = {"session_id": sid, "owner": "demo-owner"}
                        self.assertEqual(web._judge(who, meeting, grants, {}, frozenset()).level, expected)

    def test_guest_recording_permission_respects_device_and_meeting_kind(self):
        account = {"id": "demo-guest", "groups": [access.GUEST_GROUP]}
        for door, sid, expected in (
            ("this_pc", "demo-regular", True),
            ("this_pc", "demo-pc-only", True),
            ("remote", "demo-regular", True),
            ("remote", "demo-pc-only", False),
        ):
            with self.subTest(device=door, meeting=sid):
                handler = self.handler(door, account, {"demo-pc-only"})
                session = SimpleNamespace(session_id=sid, owner=account["id"], prepared_by=None, status="recording")
                session.finish_meeting = lambda: session
                self.assertEqual(handler._meet_guest_may(session, "pause"), expected)

    def test_unreadable_policy_denies_remote_but_preserves_local_permission(self):
        account = {"id": "demo-owner"}
        meeting = {"session_id": "demo-regular", "owner": account["id"]}
        for door, expected in (("this_pc", access.MANAGE), ("remote", access.NONE)):
            with self.subTest(device=door):
                who = self.handler(door, account, None)._meet_identity()
                self.assertEqual(web._judge(who, meeting, [], {}, frozenset()).level, expected)

    def test_policy_parser_recursion_is_reported_as_an_invalid_policy(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pc-only.json"
            atomic_write_text(path, "[]")
            with patch("realminute.personal_devices.json.loads", side_effect=RecursionError):
                with self.assertRaisesRegex(ValueError, r"invalid pc-only\.json"):
                    read_pc_only(path)

    def test_discard_retry_follows_the_policy_of_the_recording_and_its_meeting(self):
        owner = "demo-owner"
        sid = "demo-recording"
        main = SimpleNamespace(session_id="demo-main", owner=owner)
        with tempfile.TemporaryDirectory() as folder:
            manager = SimpleNamespace(base_dir=Path(folder), get_session_for_write=lambda sid: main)
            backend = SimpleNamespace(session_manager=manager)
            for groups in ([], [access.GUEST_GROUP]):
                account = {"id": owner, "groups": groups}
                for parent, policy in (
                    (None, set()),
                    (None, {sid}),
                    (main.session_id, set()),
                    (main.session_id, {sid}),
                    (main.session_id, {main.session_id}),
                ):
                    row = {"session_id": sid, "backup_of": parent, "owner": owner}
                    for door in ("this_pc", "remote"):
                        with self.subTest(groups=groups, parent=parent, policy=policy, device=door):
                            handler = self.handler(door, account, policy)
                            self.assertEqual(handler._meet_may_retry_discard(backend, [row], sid),
                                             door == "this_pc" or not policy)

    def test_project_and_member_counts_respect_the_pc_only_policy(self):
        account = {"id": "demo-admin", "groups": ["admins"]}
        project_id = "demo-project"
        members = ["demo-owner", "demo-other"]
        policy = {"demo-kept-live", "demo-kept-trash"}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            meetings = (
                ("demo-regular", "demo-regular", "demo-owner"),
                ("demo-kept-live", "demo-kept-live", "demo-other"),
                ("_trash/demo-kept-trash__20261225", None, "demo-owner"),
            )
            for dirname, sid, owner in meetings:
                directory = root / dirname
                directory.mkdir(parents=True)
                meta = {"project_id": project_id, "project_source": "fixed", "owner": owner}
                if sid is not None:
                    meta["session_id"] = sid
                atomic_write_text(directory / "metadata.json", json.dumps(meta))
            access.change_projects(root, lambda data: access.project_entry(data, project_id).update(members=members))
            backend = SimpleNamespace(session_manager=SimpleNamespace(base_dir=root))
            with patch.object(web, "_host_list_projects", return_value=list), patch.object(web, "_PEOPLE", None):
                for door, expected_total, expected_members in (
                    ("this_pc", 3, {"demo-owner": 2, "demo-other": 1}),
                    ("remote", 1, {"demo-owner": 1, "demo-other": 0}),
                ):
                    with self.subTest(device=door):
                        handler = self.handler(door, account, policy)
                        with patch.object(handler, "_meet_backend_or_503", return_value=backend), \
                                patch.object(handler, "_write_json") as reply:
                            handler._handle_meet_project_manage()
                        status, payload = reply.call_args.args
                        self.assertEqual(status, 200)
                        project, = payload["projects"]
                        self.assertEqual(project["meetings"], expected_total)
                        self.assertEqual({member["id"]: member["meetings"] for member in project["members"]},
                                         expected_members)
