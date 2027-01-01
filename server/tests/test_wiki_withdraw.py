from __future__ import annotations

import io
import contextlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import test_access
import test_access_rollout as rollout
from realminute import access, info_cas, meeting_info, publish, solo_wiki, web
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

SEOJIN, MINHO, YUNA, ADMIN = (test_access.ACCOUNTS[name]["id"] for name in ("seojin", "minho", "yuna", "admin"))
NOBODY = {"project": "", "project_source": "", "project_id": ""}
BEFORE = "2026-01-01T00:00:00+00:00"


class FakeWiki:
    def __init__(self, state="removed", missing=()):
        self.state, self.missing, self.documents, self.calls = state, list(missing), [], []
        self.entered, self.gate = threading.Event(), threading.Event()
        self.gate.set()
        self.after_write = None

    def unavailable_reason(self):
        return ""

    def publish(self, request, checkpoint):
        self.entered.set()
        assert self.gate.wait(10)
        doc = f"meetings/{request['request_id']}.md"
        self.documents.append(doc)
        if self.after_write:
            self.after_write()
        return {"state": "done", "result": {"id": doc}}

    def unpublish(self, session_id, known_ids, keep_dir, only_known=False):
        self.calls.append((session_id, list(known_ids), only_known))
        if self.state != "removed" or self.missing:
            return {"state": self.state, "ids": [], "missing": self.missing, "error": "/srv/wiki is read only"}
        gone = [doc for doc in self.documents if not only_known or doc in known_ids]
        self.documents = [doc for doc in self.documents if doc not in gone]
        return {"state": "removed", "ids": gone, "missing": [], "error": ""}


class ManualPublisher:
    def unavailable_reason(self):
        return ""

    def publish(self, request, checkpoint):
        return {"state": "done", "result": {"id": "meetings/manual.md"}}


class WikiCase(rollout.RolloutCase):
    grant = test_access.AccessTest.grant

    def setUp(self):
        super().setUp()
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"label": "Demo project", "members": [SEOJIN, MINHO]}))
        self.edit_meta(project="Demo project", project_source="fixed", project_id="p1")
        self.publisher = self.use(FakeWiki())

    def use(self, publisher):
        patch = mock.patch.object(web, "_PUBLISHER", publisher)
        patch.start()
        self.addCleanup(patch.stop)
        return publisher

    def session(self):
        return self.backend.session_manager.get_session(self.sid)

    def folder(self) -> Path:
        return Path(self.session().session_dir)

    def edit_meta(self, **changes):
        session = self.session()
        for key, value in changes.items():
            setattr(session, key, value)
        session._save_metadata()

    def queue(self, request_id="r1", publisher=None):
        snapshot = publish.build_snapshot(self.folder(), self.sid, 1, "record", "일반 회의")["snapshot"]
        state = publish._load_state(self.folder())
        state["records"][request_id] = publish._new_record(request_id, snapshot)
        publish._save_state(self.folder(), state)

    def publish_once(self, request_id="r1"):
        self.queue(request_id)
        return publish.run_once(self.folder(), request_id, web._PUBLISHER)

    def records(self):
        return publish.load_records(self.folder())

    def project(self):
        meta = self.meta(self.sid)
        return meta.get("project_source", ""), meta.get("project_id", "")

    def call(self, user, method, path, body=None):
        status, raw = self.request(user, method, "/api/meetings/" + path, body)
        return status, json.loads(raw)

    def withdraw(self, user="seojin"):
        return self.call(user, "POST", "wiki/withdraw", {"session_id": self.sid})

    def status_of_wiki(self, user="seojin"):
        return self.call(user, "GET", f"wiki/status?session_id={self.sid}")



def save_by_info_cas(case, target):
    token = info_cas.token(info_cas.unit_value(case.session(), "project"))
    status, data = case.call("seojin", "POST", "memo", {"session_id": case.sid, "info_cas": {
        "project": {"value": target, "base": token, "write": "w1"}}})
    result = data.get("info_results", {}).get("project", {})
    return result.get("reason", "")


def save_by_memo(case, target):
    status, data = case.call("seojin", "POST", "memo", {"session_id": case.sid, **target})
    return data.get("block", "")


def save_by_stop(case, target):
    case.session().status = "completed"
    status, data = case.call("seojin", "POST", "stop", {"session_id": case.sid, **target})
    assert status == 200, data
    return data.get("project_refused", "")


def save_by_undo(case, target):
    session = case.session()
    change, = meeting_info.record_changes(session, [("project", target["project"], session.project)],
                                          by="ai", version=1)
    session._save_metadata()
    status, data = case.call("seojin", "POST", "info/undo",
                             {"session_id": case.sid, "change_id": change["id"], "direction": "undo"})
    return data.get("block", "")


SAVES = {"info_cas": save_by_info_cas, "memo": save_by_memo, "stop": save_by_stop, "info_undo": save_by_undo}
OTHER_PUBLIC = {"project": "Other project", "project_source": "fixed", "project_id": "p2"}


class SaveTableTest(WikiCase):
    def arrange(self, published):
        self.edit_meta(project="Demo project", project_source="fixed", project_id="p1")
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p2={"label": "Other project", "members": [SEOJIN, MINHO]}))
        (publish.ingest_state_path(self.folder())).unlink(missing_ok=True)
        if published:
            self.assertEqual("done", self.publish_once()["record"]["state"])

    def test_every_save_route_refuses_exactly_what_the_table_says(self):
        for name, save in SAVES.items():
            targets = [("private", NOBODY)] + ([] if name == "info_undo" else [("public", OTHER_PUBLIC)])
            for published in (False, True):
                for held in (False, True):
                    for kind, target in targets:
                        with self.subTest(route=name, published=published, held=held, target=kind):
                            self.arrange(published)
                            want = "" if kind == "public" else "wiki_busy" if held \
                                else "wiki_published" if published else ""
                            with publish.wiki_lock(self.folder()) if held \
                                    else contextlib.nullcontext(True) as mine:
                                self.assertTrue(mine)
                                got = save(self, target)
                            self.assertEqual(want, got if got.startswith("wiki") else "")
                            if want:
                                self.assertEqual(("fixed", "p1"), self.project())

    def test_a_meeting_that_is_private_already_saves(self):
        self.arrange(published=True)
        access.change_projects(self.root(), lambda data: data["projects"]["p1"].update(members=[]))
        self.assertEqual("", save_by_info_cas(self, NOBODY))
        self.assertEqual(("", ""), self.project())

    def test_access_off_has_no_private_meetings_to_protect(self):
        self.arrange(published=True)
        with self.access_off():
            self.assertEqual("", save_by_info_cas(self, NOBODY))
        self.assertEqual(("", ""), self.project())

    def test_a_project_nobody_else_reads_counts_as_private(self):
        self.arrange(published=True)
        for project, reason in (({"members": [SEOJIN]}, "wiki_published"),
                                ({"label": "Empty project", "members": []}, "forbidden")):
            with self.subTest(reason=reason):
                access.change_projects(self.root(), lambda data: data["projects"].update(p3=project))
                got = save_by_info_cas(self, {
                    "project": "Empty project", "project_source": "fixed", "project_id": "p3"})
                self.assertEqual((reason, ("fixed", "p1")), (got, self.project()))



class MayHaveTest(WikiCase):
    def may(self, **record):
        publish.ingest_dir(self.folder()).mkdir(exist_ok=True)
        publish._save_state(self.folder(), {"records": {"r1": record} if record else {}, "applied": []})
        return publish.wiki_may_have(self.folder())

    def test_what_counts_as_possibly_on_the_wiki(self):
        self.assertFalse(publish.wiki_may_have(self.folder()))
        self.assertFalse(self.may())
        self.assertFalse(self.may(state="pending", attempts=0))
        for block in ("private_meeting", "staging_failed", "version_changed", "runner_missing"):
            self.assertFalse(self.may(state="failed", attempts=1, block=block), block)
            self.assertTrue(self.may(state="failed", attempts=2, block=block), block)
        for record in ({"state": "done"}, {"state": "running"}, {"state": "failed", "block": None},
                       {"state": "failed", "block": "runner_error"}, {"state": "needs_review"},
                       {"state": "failed", "block": "private_after_publish"},
                       {"state": "failed", "block": "version_changed", "sent": True}):
            self.assertTrue(self.may(attempts=1, **record), record)

    def test_a_publisher_block_named_like_an_early_stop_does_not_hide_its_document(self):
        with mock.patch.object(self.publisher, "publish",
                               return_value={"state": "failed", "block": "version_changed", "error": "synthetic"}):
            self.publish_once()
        self.assertTrue(publish.wiki_may_have(self.folder()))

    def test_applied_entries_an_outside_link_and_a_broken_state_file_count(self):
        publish.ingest_dir(self.folder()).mkdir(exist_ok=True)
        publish._save_state(self.folder(), {"records": {}, "applied": [{"id": "meetings/a.md"}]})
        self.assertTrue(publish.wiki_may_have(self.folder()))
        publish.ingest_state_path(self.folder()).write_text("{", encoding="utf-8")
        self.assertTrue(publish.wiki_may_have(self.folder()))
        publish.ingest_state_path(self.folder()).unlink()
        (publish.ingest_dir(self.folder()) / publish.EXISTING_LINK_FILENAME).write_text("{}", encoding="utf-8")
        self.assertTrue(publish.wiki_may_have(self.folder()))



class WithdrawTest(WikiCase):
    def test_the_document_goes_first_and_then_the_meeting_is_private(self):
        self.publish_once()
        status, data = self.withdraw()
        self.assertEqual(200, status, data)
        self.assertEqual(([], ("", "")), (self.publisher.documents, self.project()))
        self.assertEqual([], self.records())
        entry, = publish._load_state(self.folder())["withdrawn"]
        self.assertEqual((SEOJIN, ["meetings/r1.md"]), (entry["by"], entry["ids"]))
        self.assertFalse(publish.wiki_may_have(self.folder()))
        self.assertTrue(access.private_meeting(self.folder()))

    def test_a_meeting_with_nothing_on_the_wiki_just_becomes_private(self):
        self.assertEqual(200, self.withdraw()[0])
        self.assertEqual(("", ""), self.project())
        self.assertEqual([], self.publisher.calls)

    def left_behind(self, retry):
        before = publish._load_state(self.folder())
        self.edit_meta(project="Demo project", project_source="fixed", project_id="p1")
        got, data = self.withdraw()
        self.assertEqual((200, True, True), (got, data.get("made_private"), data.get("remaining")), data)
        self.assertEqual(("", ""), self.project())
        self.assertEqual(before, publish._load_state(self.folder()))
        self.assertNotIn("/srv", json.dumps(data))
        self.assertNotIn(str(self.root()), json.dumps(data))
        status = self.status_of_wiki()[1]
        self.assertEqual((True, retry, ["meetings/r1.md"]),
                         (status["private_leftover"], status["withdraw_button"], status["leftover_documents"]))
        return data

    def test_a_document_that_cannot_be_withdrawn_is_left_and_shown(self):
        self.publish_once()
        for publisher, retry in (
                (FakeWiki("failed"), True),
                (FakeWiki("manual"), True),
                (FakeWiki(missing=["meetings/r1.md", "/srv/wiki/x.md", "../y.md"]), True),
                (FakeWiki("nonsense"), True),
                (ManualPublisher(), False),
                (publish.AdapterPublisher(object()), False),
                (None, False)):
            with self.subTest(publisher=publisher, retry=retry), mock.patch.object(web, "_PUBLISHER", publisher):
                self.assertEqual(["meetings/r1.md"], self.left_behind(retry)["documents"])

    def test_a_publisher_that_raises_leaves_it_and_can_be_retried(self):
        self.publish_once()
        with mock.patch.object(self.publisher, "unpublish", side_effect=OSError("/srv/wiki")):
            self.left_behind(True)
        status, data = self.withdraw()
        self.assertEqual((200, False, False), (status, data["made_private"], data["remaining"]), data)
        self.assertFalse(self.status_of_wiki()[1]["private_leftover"])

    def test_a_document_published_outside_the_app_is_left(self):
        self.publish_once()
        (publish.ingest_dir(self.folder()) / publish.EXISTING_LINK_FILENAME).write_text("{}", encoding="utf-8")
        self.left_behind(False)
        self.assertEqual([], self.publisher.calls)

    def test_a_publication_in_progress_refuses(self):
        with publish.wiki_lock(self.folder()):
            status, data = self.withdraw()
        self.assertEqual((409, "busy"), (status, data.get("block")), data)
        self.assertEqual(("fixed", "p1"), self.project())

    def test_a_broken_state_file_is_kept_aside(self):
        publish.ingest_dir(self.folder()).mkdir(exist_ok=True)
        publish.ingest_state_path(self.folder()).write_text("{", encoding="utf-8")
        self.assertEqual(200, self.withdraw()[0])
        self.assertFalse(publish.wiki_may_have(self.folder()))
        kept = publish.ingest_dir(self.folder()) / "withdrawn" / "0" / "state.broken.json"
        self.assertEqual("{", kept.read_text(encoding="utf-8"))

    def test_a_queued_request_that_was_withdrawn_ends_its_job(self):
        self.publish_once()
        self.backend.job_store.create("queued-ingest", self.sid, "ingest", {"ingest_request_id": "r2"})
        self.assertEqual(200, self.withdraw()[0])
        publish.run_once(self.folder(), "r2", self.publisher, job_store=self.backend.job_store,
                         job_id="queued-ingest")
        self.assertEqual("failed", self.backend.job_store.load("queued-ingest")["stage"])



class RoleTest(WikiCase):
    def arrange(self, role, private):
        removed = {SEOJIN: BEFORE} if role in ("co-manager",) else {}
        removed.update({YUNA: BEFORE} if role == "removed" else {})
        members = {"editor": [SEOJIN, MINHO], "co-manager": [MINHO], "removed": [SEOJIN, MINHO]} \
            .get(role, [SEOJIN, MINHO])
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"label": "Demo project", "members": [] if private else members, "removed": removed}))
        grants = {"viewer": [{"user": YUNA, "role": "viewer"}], "admin": [{"user": ADMIN, "role": "viewer"}],
                  "blocked": [{"user": MINHO, "role": "none"}]}.get(role, [])
        self.grant(*grants)
        self.edit_meta(project="Demo project", project_source="fixed", project_id="p1")
        publish.ingest_dir(self.folder()).mkdir(exist_ok=True)
        publish._save_state(self.folder(), {"records": {}, "applied": [{"id": "meetings/a.md"}]})

    def row(self, user, role, private):
        self.arrange(role, private)
        status, data = self.status_of_wiki(user)
        button = data.get("withdraw_button") if status == 200 else status
        if status == 200:
            self.assertEqual(private, data["private_leftover"], (role, private))
        return button, self.withdraw(user)[0]

    def test_the_owner(self):
        self.assertEqual((False, 200), self.row("seojin", "owner", private=False))
        self.assertEqual((True, 200), self.row("seojin", "owner", private=True))

    def test_a_co_manager_may_only_clear_what_is_already_private(self):
        self.assertEqual((False, 403), self.row("minho", "co-manager", private=False))
        self.assertEqual(("fixed", "p1"), self.project())

    def test_an_editor_and_a_viewer_may_not(self):
        self.assertEqual((False, 403), self.row("minho", "editor", private=False))
        self.assertEqual((404, 404), self.row("yuna", "viewer", private=False))
        self.assertEqual((404, 404), self.row("yuna", "viewer", private=True))

    def test_an_administrator_needs_to_see_the_meeting_first(self):
        self.assertEqual((404, 404), self.row("admin", "admin-unseen", private=False))
        self.assertEqual((True, 200), self.row("admin", "admin", private=False))
        self.assertEqual((True, 200), self.row("admin", "admin", private=True))

    def test_accounts_kept_out(self):
        self.assertEqual((404, 404), self.row("outsider", "stranger", private=False))
        self.assertEqual((404, 404), self.row("minho", "blocked", private=False))
        self.assertEqual((404, 404), self.row("yuna", "removed", private=False))
        self.assertEqual(("fixed", "p1"), self.project())



class LeftoverTest(WikiCase):
    def lose_members(self):
        access.change_projects(self.root(), lambda data: data["projects"]["p1"].update(members=[]))

    def test_a_private_meeting_still_on_the_wiki_says_so_with_or_without_a_publisher(self):
        self.publish_once()
        self.lose_members()
        self.assertIs(True, self.status_of_wiki()[1]["private_leftover"])
        with mock.patch.object(web, "_PUBLISHER", None):
            status, data = self.status_of_wiki()
        self.assertEqual((503, True, False), (status, data["private_leftover"], data["withdraw_button"]))
        self.assertIn("남았을 수 있는 문서: 1", self.report())
        self.assertEqual(200, self.withdraw()[0])
        self.assertIs(False, self.status_of_wiki()[1]["private_leftover"])
        self.assertNotIn("남았을 수 있는 문서", self.report())

    def report(self):
        with mock.patch.object(access, "_keeps_history", lambda: False):
            return self.cli("report")

    def test_back_to_a_public_project_nothing_is_published_until_asked(self):
        self.publish_once()
        self.withdraw()
        self.assertIs(False, self.status_of_wiki()[1].get("withdrawn", False))
        self.assertEqual("", save_by_info_cas(self, {
            "project": "Demo project", "project_source": "fixed", "project_id": "p1"}))
        self.assertIs(True, self.status_of_wiki()[1]["withdrawn"])
        self.assertEqual([], self.publisher.documents)



class RaceTest(WikiCase):
    def start(self):
        self.queue()
        return self.run_gated(self.publisher)

    def run_gated(self, publisher):
        publisher.gate.clear()
        thread = threading.Thread(target=publish.run_once, args=(self.folder(), "r1", publisher))
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(publisher.gate.set)
        self.assertTrue(publisher.entered.wait(10))
        return thread

    def finish(self, thread, publisher=None):
        (publisher or self.publisher).gate.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())

    def test_neither_a_save_nor_a_withdrawal_gets_in_while_publishing(self):
        thread = self.start()
        self.assertEqual("wiki_busy", save_by_info_cas(self, NOBODY))
        self.assertEqual("busy", self.withdraw()[1].get("block"))
        publish.cancel_request(self.folder(), "r1")
        self.assertEqual("busy", self.withdraw()[1].get("block"))
        self.assertEqual(("fixed", "p1"), self.project())
        self.finish(thread)
        self.assertEqual("wiki_published", save_by_info_cas(self, NOBODY))
        self.assertEqual(200, self.withdraw()[0])
        self.assertEqual([], self.publisher.documents)

    def lose_members(self):
        access.change_projects(self.root(), lambda data: data["projects"]["p1"].update(members=[]))

    def test_a_member_taken_out_while_publishing_takes_the_new_document_back(self):
        self.publisher.after_write = self.lose_members
        out = self.publish_once()
        self.assertEqual("private_meeting", out["record"]["block"])
        self.assertEqual([], self.publisher.documents)
        self.assertEqual([(self.sid, ["meetings/r1.md"], True)], self.publisher.calls)
        self.assertEqual([], self.records())
        self.assertFalse(publish.wiki_may_have(self.folder()))
        self.assertIn("비공개", publish.read_refusal(self.folder(), 1)["error"])

    def test_an_earlier_version_stays_when_the_new_one_is_taken_back(self):
        self.publish_once("r0")
        self.publisher.after_write = self.lose_members
        self.publish_once("r1")
        self.assertEqual(["meetings/r0.md"], self.publisher.documents)
        self.assertTrue(publish.wiki_may_have(self.folder()))

    def leftover(self):
        record, = self.records()
        self.assertEqual(("failed", "private_after_publish"), (record["state"], record["block"]))
        self.assertIs(True, self.status_of_wiki()[1]["private_leftover"])

    def test_a_document_that_cannot_be_taken_back_is_shown_as_left_over(self):
        self.publisher.state = "failed"
        self.publisher.after_write = self.lose_members
        self.publish_once()
        self.leftover()

    def test_a_publisher_that_raises_after_writing_leaves_a_leftover(self):
        def write_then_fail():
            self.lose_members()
            raise OSError("synthetic")

        self.publisher.after_write = write_then_fail
        self.publish_once()
        self.leftover()

    def test_a_cancelled_run_still_takes_its_document_back(self):
        thread = self.start()
        publish.cancel_request(self.folder(), "r1")
        self.lose_members()
        self.finish(thread)
        self.assertEqual([], self.publisher.documents)
        self.assertEqual([], self.records())

    def test_a_retry_beside_a_cancelled_run_leaves_nothing_unseen_on_the_wiki(self):
        for retry_ends_first in (True, False):
            for old_stays in (True, False):
                with self.subTest(retry_ends_first=retry_ends_first, old_stays=old_stays):
                    publish.ingest_state_path(self.folder()).unlink(missing_ok=True)
                    access.change_projects(self.root(), lambda data: data["projects"]["p1"].update(
                        members=[SEOJIN, MINHO]))
                    old, retry = self.use(FakeWiki("failed" if old_stays else "removed")), FakeWiki()
                    self.publisher = old
                    old_run = self.start()
                    publish.cancel_request(self.folder(), "r1")
                    retry_run = self.run_gated(retry)
                    self.lose_members()
                    ending = [(retry_run, retry), (old_run, old)]
                    for run in ending if retry_ends_first else reversed(ending):
                        self.assertEqual("busy", self.withdraw()[1].get("block"))
                        self.finish(*run)
                        self.assertIs(True, self.status_of_wiki()[1]["private_leftover"])
                    self.assertEqual((int(old_stays), 0), (len(old.documents), len(retry.documents)))
                    old.state = "removed"
                    status, data = self.withdraw()
                    self.assertEqual((200, False), (status, data["remaining"]), data)
                    self.assertEqual([], old.documents)
                    self.assertFalse(publish.wiki_may_have(self.folder()))



class FolderTest(WikiCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.wiki, self.data, self.keep = self.base / "wiki", self.base / "data", self.base / "keep"
        self.wiki.mkdir()
        self.data.mkdir()
        solo_wiki.update(self.data, wiki_dir=str(self.wiki))
        self.folder_publisher = self.use(solo_wiki.FolderPublisher(self.data))

    def docs(self, root=None):
        root = root or self.wiki
        return sorted(path.relative_to(root).as_posix() for path in root.rglob("*.md"))

    def write(self, rel, session_id="s1", body="Synthetic decision"):
        path = self.wiki / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        head = f"---\ntype: minutes\nsession_id: {session_id}\n---\n\n" if session_id else ""
        path.write_text(head + body, encoding="utf-8")
        return path

    def unpublish(self, *known, only_known=False):
        return self.folder_publisher.unpublish("s1", list(known), self.keep, only_known=only_known)

    def test_every_copy_of_this_meeting_moves_and_nothing_else(self):
        self.write("meetings/a.md", body="v1 edited by hand")
        self.write("meetings/b.md")
        self.write("projects/x/moved.md")
        self.write("meetings/other.md", session_id="s2")
        self.write("notes/plain.md", session_id="")
        out = self.unpublish("meetings/a.md", "meetings/b.md")
        self.assertEqual(("removed", []), (out["state"], out["missing"]))
        self.assertEqual(["meetings/other.md", "notes/plain.md"], self.docs())
        self.assertEqual(["meetings/a.md", "meetings/b.md", "projects/x/moved.md"], self.docs(self.keep))
        self.assertIn("v1 edited by hand", (self.keep / "meetings/a.md").read_text(encoding="utf-8"))

    def test_a_renamed_document_is_not_missing(self):
        self.write("archive/renamed.md")
        out = self.unpublish("meetings/a.md")
        self.assertEqual(("removed", []), (out["state"], out["missing"]))

    def test_a_document_without_its_header_stays_and_is_reported(self):
        self.write("meetings/a.md", session_id="")
        self.write("meetings/copy.md")
        out = self.unpublish("meetings/a.md")
        self.assertEqual(["meetings/a.md"], out["missing"])
        self.assertEqual(["meetings/a.md"], self.docs())

    def test_a_document_that_cannot_be_found_is_reported(self):
        self.assertEqual(["meetings/a.md"], self.unpublish("meetings/a.md")["missing"])
        self.write("meetings/a.md", session_id="s2")
        self.assertEqual(["meetings/a.md"], self.unpublish("meetings/a.md")["missing"])
        self.assertEqual(["meetings/a.md"], self.docs())

    def test_a_run_that_stopped_halfway_finishes_on_the_next(self):
        self.write("meetings/a.md")
        self.write("meetings/b.md")
        unlink = Path.unlink
        def fail_on_b(path, *args, **kwargs):
            if path == self.wiki.resolve() / "meetings/b.md":
                raise PermissionError("synthetic")
            unlink(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", fail_on_b):
            self.assertEqual("failed", self.unpublish("meetings/a.md", "meetings/b.md")["state"])
        out = self.unpublish("meetings/a.md", "meetings/b.md")
        self.assertEqual(("removed", []), (out["state"], out["missing"]))
        self.assertEqual([], self.docs())

    def test_a_link_out_of_the_wiki_is_not_followed(self):
        outside = self.base / "outside.md"
        outside.write_text("---\nsession_id: s1\n---\n", encoding="utf-8")
        (self.wiki / "linked.md").symlink_to(outside)
        self.assertEqual(["linked.md"], self.unpublish("linked.md")["missing"])
        self.assertTrue(outside.exists())

    def test_only_known_takes_just_those(self):
        self.write("meetings/a.md")
        self.write("meetings/b.md")
        self.unpublish("meetings/b.md", only_known=True)
        self.assertEqual(["meetings/a.md"], self.docs())

    def test_an_unreadable_folder_is_a_failure_and_a_missing_one_too(self):
        with mock.patch("os.scandir", side_effect=PermissionError("synthetic")):
            self.assertEqual("failed", self.unpublish()["state"])
        solo_wiki.update(self.data, wiki_dir=str(self.base / "gone"))
        self.assertEqual("failed", self.unpublish()["state"])

    def test_withdrawn_minutes_leave_the_search_and_can_be_published_again(self):
        other = MarkdownFolderAdapter(self.wiki, glossary_dir=self.data / "glossary")
        self.assertEqual("done", self.publish_once()["record"]["state"])
        written, = self.docs()
        self.assertEqual([written], [hit["id"] for hit in other.search("Synthetic launch")["hits"]])
        self.assertEqual(200, self.withdraw()[0])
        self.assertEqual([], other.search("Synthetic launch")["hits"])
        self.assertEqual([], self.docs())
        self.assertEqual([written], self.docs(self.folder() / "ingest" / "withdrawn" / "0"))
        self.edit_meta(project="Demo project", project_source="fixed", project_id="p1")
        self.assertEqual("done", self.publish_once("r2")["record"]["state"])
        self.assertEqual([written], self.docs())


if __name__ == "__main__":
    unittest.main()
