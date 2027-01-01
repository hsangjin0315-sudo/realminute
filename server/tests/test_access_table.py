from __future__ import annotations

import contextlib
import io
import itertools
import json
import tempfile
import unittest
from pathlib import Path

from realminute import access
from realminute.access import EDIT, MANAGE, NONE, VIEW

ME, OTHER = "me@example.com", "other@example.com"
ROLES = ("admin", "general", "guest")
OWNS = ("preparer", "sole", "recorder", "other", "legacy_mine", "legacy_other")
MEMBERSHIPS = ("outside", "member", "removed")
PERSONAL = ("-", "view", "view+listen", "edit", "block")
GROUP = ("-", "view", "view+listen", "edit")
PROJECTS = ("general", "private", "none", "unknown", "unreadable")
LEGACY = ("", "owner", "익명", None)
LEAD_STATES = ("present", "removed", "past", "inactive")
FILES = ("ok", "bad-grants", "bad-history")

LEAD = {"preparer", "sole", "legacy_mine"}
NOT_LEAD = {"recorder", "other", "legacy_other"}
STRANGER = {"other", "legacy_other"}
STAFF = {"admin", "general"}
IN = {"outside", "member"}
NOT_BLOCK = {"-", "view", "view+listen", "edit"}
NOT_EDIT = {"-", "view", "view+listen"}
HERE = {"here"}
ANY_LEAD = {"here", "gone"}
ANY = {"outside", "member", "removed"}


def row(basis, expect, role=STAFF, own=set(OWNS), member=IN, personal=set(PERSONAL), group=set(GROUP),
        lead=ANY_LEAD, files={"ok"}, past={"no"}):
    return basis, expect, (role, own, member, personal, group, lead, files, past)


def view(basis, listens, personal, group):
    return row(basis, (VIEW, listens), role={"admin"}, own=STRANGER, member={"outside"}, personal=personal, group=group)


TABLE = (
    row("T2 A-45 guest", (NONE, False), role={"guest"}, member=ANY, lead=ANY_LEAD | {"me_inactive"},
        files={"ok", "bad"}, past={"no", "yes"}),
    row("T1 A-53 an inactive account", (NONE, False), member=ANY, lead={"me_inactive"}, files={"ok", "bad"},
        past={"no", "yes"}),
    row("T0 D-07 a file cannot be read", (NONE, False), member=ANY, files={"bad"}, past={"no", "yes"}),
    row("T3 A-55 removed", (NONE, False), member={"removed"}, past={"no", "yes"}),
    row("T4 A-17 a block holds after leaving an earlier project", (NONE, False), personal={"block"}, past={"yes"}),
    row("T5-1 A-57 the lead is gone, past removal aside", (MANAGE, True), member={"member"}, personal=NOT_BLOCK,
        lead={"gone"}, past={"yes"}),
    row("T6 A-52 project member, past removal aside", (EDIT, True), member={"member"}, personal=NOT_BLOCK,
        lead=HERE, past={"yes"}),
    row("T11 A-55 A-57 out of an earlier project", (NONE, False), member={"outside"}, personal=NOT_BLOCK,
        past={"yes"}),
    row("T4 A-17 personal block", (NONE, False), own=NOT_LEAD, personal={"block"}),
    row("T5 A-16 A-48 the lead manages", (MANAGE, True), own=LEAD),
    row("T5-1 A-57 the lead is gone", (MANAGE, True), own=NOT_LEAD, member={"member"}, personal=NOT_BLOCK,
        lead={"gone"}),
    row("T6 A-52 project member", (EDIT, True), own=NOT_LEAD, member={"member"}, personal=NOT_BLOCK, lead=HERE),
    row("T7 personal edit", (EDIT, True), role={"admin"}, own=NOT_LEAD, member={"outside"}, personal={"edit"}),
    row("T7 group edit", (EDIT, True), role={"admin"}, own=NOT_LEAD, member={"outside"}, personal=NOT_EDIT,
        group={"edit"}),
    row("T8 A-16 recorder, administrator", (EDIT, True), role={"admin"}, own={"recorder"}, member={"outside"},
        personal=NOT_EDIT, group=NOT_EDIT),
    row("T8 A-16 recorder", (EDIT, True), role={"general"}, own={"recorder"}, member={"outside"}, personal=NOT_BLOCK),
    view("T9 A-50 view with listening", True, {"view+listen"}, {"-", "view+listen"}),
    view("T9 A-50 view with listening, by group", True, {"-"}, {"view+listen"}),
    view("T10 A-50 view only", False, {"view"}, NOT_EDIT),
    view("T10 A-50 view only, by group", False, {"-"}, {"view"}),
    view("T10 A-50 one grant does not allow listening", False, {"view+listen"}, {"view"}),
    row("T11 A-14 A-52 nothing given", (NONE, False), role={"admin"}, own=STRANGER, member={"outside"},
        personal={"-"}, group={"-"}),
    row("T11 A-14 A-52 a grant gives nobody but an administrator anything", (NONE, False), role={"general"},
        own=STRANGER, member={"outside"}, personal=NOT_BLOCK),
)


def grant(kind, subject, choice):
    if choice == "-":
        return []
    role = {"view": "viewer", "view+listen": "viewer", "edit": "editor", "block": "none"}[choice]
    return [{kind: subject, "role": role, **({"listen": True} if choice == "view+listen" else {})}]


def cases():
    removal = "2026-01-01T00:00:00+00:00"
    for role, own, member, personal, group, kind, state, file, past in itertools.product(
            ROLES, OWNS, MEMBERSHIPS, PERSONAL, GROUP, PROJECTS, LEAD_STATES, FILES, ("no", "yes")):
        mine = own in LEAD
        if mine and state in ("removed", "past"):
            continue
        lead = ME if mine else OTHER
        entry = {"members": [ME] if member == "member" else [],
                 "removed": {uid: removal for uid, gone in ((ME, member == "removed"), (OTHER, state == "removed"))
                             if gone}}
        data = None if kind == "unreadable" else {"projects": {"p1": entry}}
        source, pid = {"general": ("fixed", "p1"), "private": ("etc", "p1"), "none": ("", ""),
                       "unknown": ("fixed", "p2"), "unreadable": ("fixed", "p1")}[kind]
        owner, prepared_by = {
            "preparer": (OTHER, {"id": ME}), "sole": (ME, {}), "recorder": (ME, {"id": OTHER}),
            "other": (OTHER, None), "legacy_mine": ("owner", None), "legacy_other": ("익명", None)}[own]
        who = {"id": ME, "groups": ["team"] + (["guest"] if role == "guest" else [])}
        counted = member if kind == "general" else "outside"
        files = "bad" if file != "ok" or kind == "unreadable" else "ok"
        if mine and state == "inactive":
            counted_lead = "me_inactive"
        else:
            gone = past == "yes" if mine else state != "present"
            counted_lead = "gone" if kind == "general" and gone else "here"
        past_out = {uid for uid, out in ((ME, past == "yes"), (OTHER, state == "past")) if out}
        kwargs = {"project": access.project_of(data, source, pid), "admin": role == "admin",
                  "orphan_owner": ME if own == "legacy_mine" else OTHER,
                  "past_out": None if file == "bad-history" else frozenset(past_out),
                  "inactive": frozenset({lead} if state == "inactive" else ())}
        grants = None if file == "bad-grants" else grant("user", ME, personal) + grant("group", "team", group)
        yield ((role, own, counted, personal, group, counted_lead, files, past),
               (who, owner, prepared_by, grants), kwargs)


def decide(args, kwargs):
    return access.level(*args, **kwargs), access.may_listen(*args, **kwargs)


class DecisionTableTest(unittest.TestCase):
    def test_every_combination_matches_exactly_one_row(self):
        count = 0
        for key, args, kwargs in cases():
            count += 1
            hits = [(basis, expect) for basis, expect, sets in TABLE
                    if all(value in allowed for value, allowed in zip(key, sets))]
            self.assertEqual(1, len(hits), (key, hits))
            self.assertEqual(hits[0][1], decide(args, kwargs), (hits[0][0], key, kwargs))
        owns = len(NOT_LEAD) * len(LEAD_STATES) + len(LEAD) * len({"present", "inactive"})
        self.assertEqual(len(ROLES) * len(MEMBERSHIPS) * len(PERSONAL) * len(GROUP) * len(PROJECTS) * len(FILES)
                         * len(("no", "yes")) * owns, count)

    def test_invariants(self):
        seen = {}
        for key, args, kwargs in cases():
            role, own, member, personal, group, lead, files, past = key
            got, listens = decide(args, kwargs)
            where = (key, kwargs)
            self.assertTrue(not listens or got >= VIEW, where)
            if role == "guest" or member == "removed" or files == "bad" or lead == "me_inactive":
                self.assertEqual((NONE, False), (got, listens), where)
            if got == MANAGE:
                self.assertTrue((own in LEAD and past == "no") or (lead == "gone" and member == "member"), where)
            if past == "yes" and member != "member":
                self.assertEqual((NONE, False), (got, listens), where)
            if got == VIEW and "view+listen" not in (personal, group):
                self.assertFalse(listens, where)
            # Grants count for administrators only, so the two roles match where nothing but a block is granted.
            if role != "guest" and personal in ("-", "block") and group == "-":
                rest = (args[1], str(args[2]), str(args[3]), str(kwargs["project"]), kwargs["orphan_owner"],
                        kwargs["inactive"], kwargs["past_out"])
                self.assertEqual(seen.setdefault(rest, (got, listens)), (got, listens), ("A-14", where))

    def test_a_returning_lead_manages_again(self):
        who, colleague = {"id": ME}, {"id": OTHER}
        data = {"projects": {"p1": {"members": [OTHER], "removed": {ME: "2026-01-01T00:00:00+00:00"}}}}

        def both(**kwargs):
            project = access.project_of(data, "fixed", "p1")
            return tuple(access.level(person, ME, None, [], project=project, **kwargs) for person in (who, colleague))

        self.assertEqual((NONE, MANAGE), both())
        data["projects"]["p1"] = {"members": [ME, OTHER], "removed": {}}
        self.assertEqual((MANAGE, EDIT), both())
        self.assertEqual((NONE, MANAGE), both(inactive={ME}))
        self.assertEqual((MANAGE, EDIT), both(inactive=set()))

    def test_out_of_an_earlier_project(self):
        def at(day):
            return f"2026-01-{day:02d}T00:00:00+00:00"

        data = {"projects": {"p1": {"removed": {ME: at(5)}}}}
        self.assertEqual({ME}, access.out_of_past(data, [{"id": "p1", "left_at": at(6)}]))
        self.assertEqual({ME}, access.out_of_past(data, [{"id": "p1", "left_at": "2026-01-05T09:00:00+09:00"}]))
        self.assertEqual(set(), access.out_of_past(data, [{"id": "p1", "left_at": at(4)}]))
        data["projects"]["p1"]["removed"] = {}
        self.assertEqual(set(), access.out_of_past(data, [{"id": "p1", "left_at": at(6)}]))
        for history in (None, []):
            self.assertEqual(set(), access.out_of_past(None, history))
        for projects, history in ((None, [{"id": "p1", "left_at": at(6)}]), (data, [{"id": "gone", "left_at": at(6)}]),
                                  (data, [{"id": "p1"}]), (data, [{"id": "p1", "left_at": "2026-01-06"}]),
                                  (data, "p1"), (data, {}), (data, ["p1"])):
            with self.subTest(history=history):
                self.assertIsNone(access.out_of_past(projects, history))

    def test_legacy_owner_values(self):
        for owner in LEGACY:
            for uid in ("admin@example.com", "owner", "익명", OTHER):
                for orphan in ("admin@example.com", ""):
                    with self.subTest(owner=owner, uid=uid, orphan=orphan):
                        self.assertEqual(MANAGE if uid == orphan else NONE,
                                         access.level({"id": uid}, owner, None, [], orphan_owner=orphan))
                        self.assertEqual(NONE, access.level({"id": uid}, owner, {"id": "p@example.com"}, [],
                                                            orphan_owner=orphan))

    def test_no_identity_gets_nothing(self):
        for who in ({}, {"id": ""}, {"id": None}):
            self.assertEqual(NONE, access.level(who, "", None, [], orphan_owner=""))
            self.assertFalse(access.may_listen(who, "", None, [], orphan_owner=""))


class ProjectsFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "_access" / "projects.json"

    def write(self, text):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")

    def test_change_is_saved_and_read_back(self):
        self.assertEqual({}, access.read_projects(self.root))
        access.change_projects(self.root, lambda data: data["projects"].update(
            p1={"label": "Demo", "members": [ME], "removed": {OTHER: "2026-01-01T00:00:00+00:00"}}))
        data = access.read_projects(self.root)
        self.assertEqual("Demo", data["projects"]["p1"]["label"])
        self.assertEqual(access.Project(frozenset({ME}), frozenset({OTHER})), access.project_of(data, "fixed", "p1"))

    def test_a_damaged_file_is_not_overwritten_and_names_no_member(self):
        for text in ("{", "[]", '{"projects": []}', '{"projects": {"p1": []}}',
                     '{"projects": {"p1": {"members": "me@example.com"}}}',
                     '{"projects": {"p1": {"removed": ["me@example.com"]}}}',
                     '{"projects": {"p1": {"removed": {"me@example.com": "yesterday"}}}}',
                     '{"projects": {"p1": {"removed": {"me@example.com": "2026-01-01T00:00:00"}}}}'):
            with self.subTest(text=text):
                self.write(text)
                self.assertIsNone(access.read_projects(self.root))
                project = access.project_of(access.read_projects(self.root), "fixed", "p1")
                self.assertEqual(NONE, access.level({"id": ME}, ME, None, [], project=project))
                with self.assertRaises(ValueError):
                    access.change_projects(self.root, lambda data: None)
                self.assertEqual(text, self.path.read_text(encoding="utf-8"))

    def test_a_change_that_breaks_the_shape_is_not_saved(self):
        with self.assertRaises(ValueError):
            access.change_projects(self.root, lambda data: data["projects"].update(p1={"members": ME}))
        self.assertFalse(self.path.exists())

    def test_an_unreadable_grants_file_is_not_the_same_as_none(self):
        self.assertEqual([], access.read_grants(self.root, "s1"))
        (self.root / "_access").mkdir()
        (self.root / "_access" / "s1.json").write_text("{", encoding="utf-8")
        self.assertIsNone(access.read_grants(self.root, "s1"))
        self.assertEqual(NONE, access.level({"id": ME}, ME, None, access.read_grants(self.root, "s1")))

    def test_report_counts_meetings_without_their_content(self):
        metas = (("m1", {"owner": ME, "project_source": "fixed", "project_id": "p1"}),
                 ("m2", {"owner": "owner", "project_source": "etc"}),
                 ("m3", {"owner": "", "prepared_by": {"id": OTHER}}),
                 ("_trash/m4", {"owner": "익명"}))
        access.change_projects(self.root, lambda data: data["projects"].update(p1={"members": [ME]}))
        for name, meta in metas:
            folder = self.root / name
            folder.mkdir(parents=True)
            (folder / "metadata.json").write_text(json.dumps({"title": "Demo title", **meta}), encoding="utf-8")
        (self.root / "m5").mkdir()
        (self.root / "m5" / "metadata.json").write_text("{", encoding="utf-8")
        before = sorted((p, p.stat().st_mtime_ns) for p in self.root.rglob("*"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(0, access.main(["report", str(self.root)]))
        self.assertEqual(
            f"회의 5건 (휴지통 포함)\n프로젝트 찾음: 1\n프로젝트 못 찾음: 3\n주인 {ME}: 1\n주인 {OTHER}: 1\n"
            "주인 비었음·owner·익명: 2\n읽지 못함: 1\n  m5\n", out.getvalue())
        self.assertEqual(before, sorted((p, p.stat().st_mtime_ns) for p in self.root.rglob("*")))


if __name__ == "__main__":
    unittest.main()
