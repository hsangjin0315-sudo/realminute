from __future__ import annotations

import http.client
import itertools
import base64
import hashlib
import json
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import test_access
from realminute import access, info_cas, live, meeting_info, web

MINHO, YUNA, SEOJIN = "minho@example.com", "yuna@example.com", "seojin@example.com"
OUTSIDER, ADMIN = "outsider@example.com", "admin@example.com"
BEFORE, AFTER = "2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00"


class ProjectAccessTest(unittest.TestCase):
    titles = itertools.count()
    setUp_base = test_access.AccessTest.setUp
    request = test_access.AccessTest.request
    prepare = test_access.AccessTest.prepare
    grant = test_access.AccessTest.grant
    listed = test_access.AccessTest.listed
    socket_of = test_access.AccessTest.socket_of
    barrier = test_access.AccessTest.barrier
    root = test_access.AccessTest.root
    change = test_access.AccessTest.change

    def setUp(self):
        self.setUp_base()
        self.inactive = set()
        patch = mock.patch.object(web, "_INACTIVE", lambda: self.inactive)
        patch.start()
        self.addCleanup(patch.stop)
        self.backend.job_store.update("example-access-job", stage="cancelled")
        self.session = self.backend.session_manager.get_session(self.sid)
        self.project("alpha")
        self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))

    def project(self, project_id, source="fixed", history=None):
        self.session.project, self.session.project_source, self.session.project_id = project_id, source, project_id
        if history is not None:
            self.session.project_history = history
        self.session._save_metadata()

    def projects(self, **entries):
        def change(data):
            data["projects"] = {name: {"members": list(members), "removed": dict(removed)}
                                for name, (members, removed) in entries.items()}
        access.change_projects(self.root(), change)

    def remove_lead(self):
        self.projects(alpha=([MINHO, YUNA], {SEOJIN: BEFORE}))

    def events(self):
        events, _ = access.read_audit(self.root(), f"{datetime.now(timezone.utc):%Y-%m}")
        return [(e["actor"].split("@")[0], e["action"], e["result"], e.get("via")) for e in events]

    def post(self, user, path, body, revision=True):
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json", "X-Demo-User": user}
        if revision:
            headers["X-Meeting-Revision"] = self.session.note_revision
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", path, body=json.dumps({"session_id": self.sid, **body}).encode(), headers=headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, json.loads(data)

    def delete(self, user):
        return self.post(user, "/api/meetings/delete", {"confirm_title": "Demo review"})

    def sees(self, user):
        detail = self.request(user, "GET", f"/api/meetings/session?id={self.sid}")[0]
        plain, _ = self.listed(user)
        paged, total = self.listed(user, "?limit=10")
        send, until = self.socket_of(user)
        until(lambda m: m.get("t") == "hello")
        title = f"Changed title {next(self.titles)}"
        live.HUB.session_changed({"session_id": self.sid, "owner": "", "title": title})
        heard = title in json.dumps(self.barrier(send, until))
        seen = (detail == 200, self.sid in plain, self.sid in paged and total == 1, heard)
        self.assertIn(seen, [(True,) * 4, (False,) * 4], (user, detail, plain, paged, total, heard))
        return seen[0]

    def edits(self, user):
        return self.post(user, "/api/meetings/memo", {"memo_text": "note"})[0] == 200

    def manages(self, user):
        return self.request(user, "GET", f"/api/meetings/access?session_id={self.sid}")[0] == 200

    def rights(self, user):
        return (self.sees(user), self.edits(user), self.manages(user))

    NOTHING, EDITS, MANAGES = (False, False, False), (True, True, False), (True, True, True)

    def test_members_edit_and_others_get_nothing(self):
        self.assertEqual(self.rights("seojin"), self.MANAGES)
        self.assertEqual(self.rights("minho"), self.EDITS)
        self.assertEqual(self.rights("outsider"), self.NOTHING)

    def test_a_private_meeting_ignores_project_members(self):
        self.project("alpha", source="etc")
        self.assertEqual(self.rights("minho"), self.NOTHING)
        self.assertEqual(self.rights("seojin"), self.MANAGES)

    def test_a_removed_account_keeps_nothing_it_was_granted(self):
        self.projects(alpha=([SEOJIN, MINHO], {YUNA: BEFORE}))
        self.grant({"user": YUNA, "role": "editor"}, {"group": "team-b", "role": "editor"})
        self.assertEqual(self.rights("yuna"), self.NOTHING)

    def test_members_manage_while_the_lead_is_removed_or_inactive(self):
        for name, setup in (("removed", self.remove_lead), ("inactive", lambda: self.inactive.add(SEOJIN))):
            with self.subTest(name):
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                self.inactive.clear()
                setup()
                self.assertEqual(self.rights("minho"), self.MANAGES)
                self.assertEqual(self.rights("outsider"), self.NOTHING)
                self.assertEqual(self.rights("seojin"), self.NOTHING)

    def test_an_unanswering_inactive_list_opens_no_shared_management(self):
        with mock.patch.object(web, "_INACTIVE", mock.Mock(side_effect=OSError)):
            self.assertEqual(self.rights("minho"), self.EDITS)

    def test_a_move_does_not_bring_a_removed_account_back(self):
        self.projects(alpha=([SEOJIN], {YUNA: BEFORE}), beta=([SEOJIN, MINHO], {}))
        self.grant({"user": YUNA, "role": "editor"})
        self.project("beta", history=[{"id": "alpha", "left_at": AFTER}])
        self.assertEqual(self.rights("yuna"), self.NOTHING)
        self.assertEqual(self.rights("minho"), self.EDITS)
        self.session._save_metadata()
        self.assertEqual(json.loads(self.session.meta_path.read_text(encoding="utf-8"))["project_history"],
                         [{"id": "alpha", "left_at": AFTER}])
        reloaded = type(self.backend.session_manager)(self.root())
        self.assertEqual(reloaded.get_session(self.sid).project_history, [{"id": "alpha", "left_at": AFTER}])

    def test_unreadable_files_open_nothing(self):
        path = Path(self.root()) / "_access" / "projects.json"
        saved = path.read_text(encoding="utf-8")
        path.write_text("{", encoding="utf-8")
        self.assertEqual(self.rights("seojin")[:2], (False, False))
        path.write_text(saved, encoding="utf-8")
        self.project("alpha", history="broken")
        self.assertEqual(self.rights("seojin")[:2], (False, False))

    def test_the_trash_is_for_managers_and_honours_blocks(self):
        self.remove_lead()
        self.grant({"user": YUNA, "role": "none"})
        self.assertEqual(self.delete("minho")[0], 200)
        deleted = lambda user: self.listed(user, "?status=deleted")[0]
        self.assertEqual(deleted("minho"), [self.sid])
        self.assertEqual(deleted("yuna"), [])
        self.assertEqual(self.post("yuna", "/api/meetings/restore", {})[0], 404)
        self.assertEqual(self.post("minho", "/api/meetings/restore", {})[0], 200)
        self.assertIn(("minho", "delete", "allowed", "shared"), self.events())
        self.assertIn(("minho", "restore", "allowed", "shared"), self.events())

    def test_a_shared_action_without_a_record_does_not_happen(self):
        self.remove_lead()
        unrecorded = mock.patch.object(web.access, "audit", side_effect=OSError("synthetic"))
        with unrecorded:
            for path in ("delete", "minutes/confirm", "wiki/request", "wiki/approve", "wiki/resume"):
                status, raw = self.post("minho", "/api/meetings/" + path, {"confirm_title": "Demo review"})
                self.assertEqual(status, 503, (path, raw))
            self.assertEqual(self.change("minho", "viewer", user=YUNA)[0], 503)
        self.assertIsNotNone(self.backend.session_manager.get_session(self.sid))
        self.assertEqual(access.read_grants(self.root(), self.sid), [])
        self.assertEqual(self.delete("minho")[0], 200)
        with unrecorded:
            self.assertEqual(self.post("minho", "/api/meetings/restore", {})[0], 503)
            self.assertIsNone(self.backend.session_manager.get_session(self.sid))

    def test_a_shared_manager_discards_only_with_a_record(self):
        self.request("seojin", "POST", "/api/meetings/start",
                     {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
        self.remove_lead()
        (Path(self.session.session_dir) / "minutes" / "index.json").unlink()
        self.session.minutes_current_version = None
        with mock.patch.object(web.access, "audit", side_effect=OSError("synthetic")):
            self.assertEqual(self.post("minho", "/api/meetings/discard", {})[0], 503)
        status, raw = self.post("minho", "/api/meetings/discard", {})
        self.assertEqual(status, 200, raw)
        self.assertIn(("minho", "discard", "allowed", "shared"), self.events())

    def test_who_may_block_or_be_given_access(self):
        actors = {"lead": "seojin", "member": "minho", "admin-member": "admin", "admin-outside": "admin"}
        subjects = {"member": YUNA, "outsider": OUTSIDER, "removed": "removed@example.com"}
        for actor, subject, role, gone in itertools.product(actors, subjects, (None, "viewer"), (False, True)):
            if actor == "lead" and gone:
                continue
            with self.subTest(actor=actor, subject=subject, role=role, gone=gone):
                members = [SEOJIN, MINHO, YUNA] + ([ADMIN] if actor == "admin-member" else [])
                removed = {subjects["removed"]: BEFORE}
                if gone:
                    members.remove(SEOJIN)
                    removed[SEOJIN] = BEFORE
                self.projects(alpha=(members, removed))
                self.grant({"user": subjects[subject], "role": "viewer"})
                admin = actor.startswith("admin")
                if actor == "member" and not gone:
                    expected = 403
                elif subject in ("removed", "outsider") and role is not None:
                    expected = 403
                elif gone and not admin and role is None and subject == "member":
                    expected = 403
                else:
                    expected = 200
                status, raw = self.change(actors[actor], role, user=subjects[subject])
                self.assertEqual(status, expected, raw)
                stored = [g["role"] for g in access.read_grants(self.root(), self.sid)]
                after = ["viewer"] if expected != 200 or role else ["none"] if subject == "member" else []
                self.assertEqual(stored, after)

    def test_shared_grant_changes_are_marked(self):
        self.remove_lead()
        self.assertEqual(self.change("minho", "viewer", user=YUNA)[0], 200)
        self.assertIn(("minho", "access/grant", "allowed", "shared"), self.events())

    def cas(self, user, project_id, title=None):
        before = info_cas.read_info(self.session)
        request = {"project": {"value": {"project": project_id, "project_source": "fixed", "project_id": project_id},
                               "base": before["project"]["token"], "write": f"w-{user}-{project_id}"}}
        if title:
            request["title"] = {"value": title, "base": before["title"]["token"], "write": f"t-{user}-{title}"}
        status, raw = self.post(user, "/api/meetings/memo", {"info_cas": request})
        self.assertEqual(status, 200, raw)
        return {unit: result["status"] for unit, result in raw["info_results"].items()}

    def test_only_a_manager_who_holds_the_meeting_changes_its_project(self):
        legacy = {"project_source": "etc", "project_id": ""}
        self.assertEqual(self.cas("minho", "beta", "Renamed"), {"project": "invalid", "title": "ok"})
        self.assertEqual(self.post("minho", "/api/meetings/memo", legacy)[0], 403)
        self.assertEqual(self.cas("minho", "alpha"), {"project": "ok"})
        self.assertEqual(self.session.project_id, "alpha")
        self.remove_lead()
        self.projects(alpha=([MINHO, YUNA, ADMIN], {SEOJIN: BEFORE}), beta=([ADMIN], {}))
        for user in ("minho", "admin"):
            self.assertEqual(self.cas(user, "beta"), {"project": "invalid"}, user)
            self.assertEqual(self.post(user, "/api/meetings/memo", legacy)[0], 403, user)
        self.assertEqual((self.session.project_source, self.session.project_id), ("fixed", "alpha"))
        self.projects(alpha=([SEOJIN, MINHO], {}), beta=([SEOJIN], {}))
        self.assertEqual(self.cas("seojin", "beta"), {"project": "ok"})
        self.assertEqual(self.session.project_id, "beta")

    def test_stopping_saves_the_recording_but_not_an_editors_project_change(self):
        status, raw = self.request("minho", "POST", "/api/meetings/start",
                                   {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
        self.assertTrue(json.loads(raw).get("adopted"), raw)
        status, raw = self.post("minho", "/api/meetings/stop",
                                {"project": "beta", "project_source": "fixed", "project_id": "beta",
                                 "venue": "Room"})
        self.assertNotIn(status, (403, 404), raw)
        self.assertEqual((self.session.project_id, self.session.venue), ("alpha", "Room"))

    def test_an_undo_does_not_take_a_meeting_out_of_its_project_for_an_editor(self):
        self.session.info_changes = [{"id": "c1", "field": "project", "before": "", "after": "alpha",
                                      "state": "applied"}]
        self.session._save_metadata()
        status, raw = self.post("minho", "/api/meetings/info/undo", {"change_id": "c1", "direction": "undo"})
        self.assertEqual(status, 403, raw)
        self.assertEqual(self.session.project_source, "fixed")

    def test_with_access_control_off_nothing_changes(self):
        with mock.patch.object(web, "_ACCESS", False):
            self.assertEqual(self.cas("minho", "beta"), {"project": "ok"})
            self.assertEqual(self.delete("minho")[0], 200)
        self.assertNotIn("project_history", next(
            Path(self.root()).glob("_trash/*/metadata.json")).read_text(encoding="utf-8"))


    def raw(self, user, path, data):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", path, body=data, headers={
            "X-Requested-With": "XMLHttpRequest", "Content-Type": "audio/webm", "X-Demo-User": user})
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, json.loads(body)

    def start(self, user="yuna", **extra):
        status, raw = self.request(user, "POST", "/api/meetings/start", {
            "title": "Own recording", "project": "alpha", "project_source": "fixed", "project_id": "alpha",
            "time_zone": "Asia/Seoul", **extra})
        self.assertEqual(status, 200, raw)
        data = json.loads(raw)
        return data["session_id"], data

    def chunk(self, sid, seq, user="yuna"):
        return self.raw(user, f"/api/meetings/chunk?session_id={sid}&seq={seq}", b"synthetic audio %d" % seq)

    def step(self, path, sid, user="yuna", **body):
        status, raw = self.request(user, "POST", f"/api/meetings/{path}", {"session_id": sid, **body})
        return status, json.loads(raw)

    def read(self, sid, user):
        return self.request(user, "GET", f"/api/meetings/session?id={sid}")[0]

    def remove_yuna(self, at=BEFORE):
        self.projects(alpha=([SEOJIN, MINHO], {YUNA: at}))

    def empty_meetings(self):
        return [s.session_id for s in self.backend.session_manager.sessions.values()
                if s.session_id != self.sid and s.project_id == "alpha" and not s.bytes_written]

    def saved_memo(self, sid):
        path = self.backend.session_manager.get_session(sid).memo_raw_path
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def assert_no_content(self, reply):
        self.assertNotIn("Own recording", json.dumps(reply))
        self.assertNotIn("title", reply.get("session") or {})

    def test_every_move_keeps_a_removed_account_out(self):
        for name, target, expected in (("another project", "beta", "ok"), ("private", "", "ok"),
                                       ("unlisted project", "gamma", "invalid")):
            for grants in ([{"user": YUNA, "role": "editor"}], []):
                with self.subTest(name, grants=bool(grants)):
                    self.project("alpha", history=[])
                    self.session.owner = YUNA if not grants else SEOJIN
                    self.session.prepared_by = {"id": SEOJIN, "name": "Seojin"}
                    self.session._save_metadata()
                    self.projects(alpha=([SEOJIN, MINHO], {YUNA: BEFORE}), beta=([SEOJIN], {}))
                    self.grant(*grants)
                    self.assertEqual(self.read(self.sid, "yuna"), 404)
                    source = "fixed" if target else "etc"
                    before = info_cas.read_info(self.session)["project"]["token"]
                    status, reply = self.post("seojin", "/api/meetings/memo", {"info_cas": {"project": {
                        "value": {"project": target, "project_source": source, "project_id": target},
                        "base": before, "write": f"w-{name.replace(chr(32), chr(45))}-{bool(grants)}"}}})
                    self.assertEqual(reply["info_results"]["project"]["status"], expected, reply)
                    self.assertEqual(self.read(self.sid, "yuna"), 404)
                    self.assertEqual(self.read(self.sid, "seojin"), 200)

    def test_a_recording_started_after_removal_is_private_and_completes(self):
        self.remove_yuna()
        sid, started = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.assertEqual(self.step("stop", sid, chunk_total=1)[0], 200)
        self.assertEqual((self.read(sid, "yuna"), self.read(sid, "minho")), (200, 404))
        self.assertEqual(self.empty_meetings(), [])

    def adopted_by(self, user):
        status, raw = self.request(user, "POST", "/api/meetings/start",
                                   {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
        data = json.loads(raw)
        self.assertTrue(data.get("adopted"), raw)
        return data

    def make_discardable(self):
        self.backend.job_store.update("example-access-job", stage="cancelled")
        (Path(self.session.session_dir) / "minutes" / "index.json").unlink()
        self.session.minutes_current_version = None

    def test_only_who_manages_the_meeting_cancels_its_recording(self):
        cases = (("preparer", "seojin", (), 200), ("recording member", "yuna", (), 404),
                 ("other member", "minho", (), 404), ("outsider", "outsider", (), 404),
                 ("member after the lead left", "minho", (SEOJIN,), 200))
        for name, user, gone, expected in cases:
            with self.subTest(name):
                self.setUp()
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                self.adopted_by("yuna")
                if gone:
                    self.remove_lead()
                self.assertEqual(self.chunk(self.sid, 0)[0], 200)
                self.make_discardable()
                self.session.memo_raw_path.parent.mkdir(parents=True, exist_ok=True)
                self.session.memo_raw_path.write_text("synthetic memo", encoding="utf-8")
                status, reply = self.step("discard", self.sid, user=user)
                self.assertEqual(status, expected, reply)
                if expected == 404:
                    self.assertIs(self.backend.session_manager.get_session(self.sid), self.session)
                    self.assertTrue(self.session.audio_path.exists())
                    self.assertEqual(self.saved_memo(self.sid), "synthetic memo")

    def test_the_recorder_is_told_when_cancelling_is_not_theirs(self):
        self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
        self.assertIs(self.adopted_by("yuna").get("can_discard"), False)
        status, reply = self.step("stop", self.sid, chunk_total=0)
        self.assertEqual(status, 200, reply)

    def test_a_refused_cancel_says_the_meeting_is_still_there(self):
        self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
        self.adopted_by("yuna")
        status, reply = self.step("discard", self.sid)
        self.assertEqual((status, reply.get("block")), (404, "discard-forbidden"), reply)
        status, reply = self.step("discard", self.sid, user="outsider")
        self.assertEqual((status, reply.get("block")), (404, None), reply)
        check = f"/api/meetings/session?id={self.sid}&finish_check=1"
        self.assertIs(json.loads(self.request("yuna", "GET", check)[1])["session"].get("can_discard"), False)
        self.assertNotIn("can_discard", json.loads(self.request("seojin", "GET", check)[1])["session"])

    def test_who_may_cancel_hears_nothing_about_it(self):
        self.assertNotIn("can_discard", self.adopted_by("seojin"))

    def test_a_private_recording_is_not_moved_back_by_its_stop(self):
        self.remove_yuna()
        sid, started = self.start()
        self.assertIn("notice", started)
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        status, reply = self.step("stop", sid, chunk_total=1, project="alpha",
                                  project_source="fixed", project_id="alpha")
        self.assertEqual(status, 200, reply)
        self.assertNotIn("info_warnings", reply)
        self.assertEqual(self.backend.session_manager.get_session(sid).project_id, "")
        self.assertEqual(self.read(sid, "minho"), 404)

    def test_the_same_recording_sent_again_after_removal_is_answered_without_content(self):
        for extra in ({"relay": "cloud", "relay_item": "exampleitem7"}, {"device_recording_key": "a" * 32}):
            with self.subTest(extra=list(extra)):
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                if "device_recording_key" in extra:
                    extra["device_principal"] = hashlib.sha256(YUNA.encode()).hexdigest()
                sid, _ = self.start(**extra)
                self.remove_yuna(at=AFTER)
                again, reply = self.start(**extra)
                self.assertEqual(again, sid)
                self.assert_no_content(reply)

    def test_remaining_pieces_are_accepted_after_the_recording_is_finished(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.remove_yuna()
        self.assertEqual(self.step("stop", sid, chunk_total=1, memo_text="removed memo")[0], 200)
        self.assertNotIn("removed memo", self.saved_memo(sid))
        self.assertIn(self.chunk(sid, 0)[0], (200, 409))
        self.assertEqual(self.step("stop", sid, chunk_total=1)[0], 200)

    def test_replies_to_a_removed_recorder_keep_what_the_client_acts_on(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.remove_yuna()
        status, reply = self.step("stop", sid, chunk_total=3)
        self.assertEqual((status, reply.get("block"), reply.get("gap_handoff")), (409, "chunk-gap", True), reply)
        self.assertIn("missing_ranges", reply)
        self.assert_no_content(reply)
        session = self.backend.session_manager.get_session(sid)
        self.assertEqual(session.request_recording_finish(SEOJIN, {sid}), "")
        for status, reply in (self.chunk(sid, 1), self.step("stop", sid, chunk_total=2)):
            self.assertEqual((status, reply.get("block")), (409, "finish-cutoff"), reply)
            self.assertIn("at", reply.get("recording_finish_requested") or {}, reply)
            self.assert_no_content(reply)

    def test_a_finished_recording_takes_no_more_files_from_a_removed_recorder(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.remove_yuna()
        attach = f"/api/meetings/attachment?session_id={sid}&filename=notes.txt"
        self.assertEqual(self.raw("yuna", attach, b"synthetic notes")[0], 200)
        self.assertEqual(self.step("stop", sid, chunk_total=1)[0], 200)
        for path in (attach, f"/api/meetings/photo?session_id={sid}"):
            status, reply = self.raw("yuna", path, b"synthetic notes")
            self.assertEqual((status, reply.get("block")), (403, "project-removed"), reply)

    def ended(self, how):
        sid, _ = self.start()
        session = self.backend.session_manager.get_session(sid)
        if how == "no audio":
            self.assertEqual(self.step("stop", sid, chunk_total=0)[0], 200)
            return session
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        if how == "stopped automatically":
            session.stop(reason="auto")
            return session
        self.assertEqual(self.step("stop", sid, chunk_total=1)[0], 200)
        if how == "damaged":
            session.audio_damaged = "synthetic damage"
        return session

    ENDED = ("no audio", "stopped automatically", "damaged", "complete")

    def lines(self, sid):
        path = self.backend.session_manager.get_session(sid).memo_blocks_path
        return [line["text"] for line in json.loads(path.read_text(encoding="utf-8"))] if path.exists() else []

    def content(self, session):
        inputs = Path(session.session_dir) / "inputs"
        files = {path.relative_to(inputs).as_posix(): path.read_bytes()
                 for path in sorted(inputs.rglob("*")) if path.is_file()}
        meta = json.loads(session.meta_path.read_text(encoding="utf-8"))
        return files, {key: meta.get(key) for key in (
            "title", "title_input", "venue", "agenda", "meeting_date", "project", "project_id", "participants_status",
            "audience", "profile", "author_model", "speech_language")}

    def test_a_removed_recorder_changes_nothing_in_an_ended_meeting(self):
        for how in self.ENDED:
            with self.subTest(how):
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                session = self.ended(how)
                sid = session.session_id
                for body in ({"title": "Member title", "venue": "Member room"}, {"memo_text": "member memo"},
                             {"participants_text": "Minho"}, {"speaker_mapping": "S1=Minho"}):
                    status, reply = self.step("memo", sid, user="minho", **body)
                    self.assertEqual(status, 200, reply)
                self.remove_yuna()
                before = self.content(session)
                self.assertEqual(before[1]["title"], "Member title")
                for attempt in (1, 2):
                    status, reply = self.step(
                        "stop", sid, chunk_total=len(session.chunk_index), title="Overwritten", venue="Overwritten",
                        agenda="Overwritten", meeting_date="2020-01-01", audience="external",
                        memo_text="overwritten", participants_text="Overwritten", speaker_mapping="S1=Overwritten")
                    self.assertEqual(status, 200, reply)
                    self.assert_no_content(reply)
                    self.assertEqual(self.content(session), before, attempt)
                for path in (f"attachment?session_id={sid}&filename=notes.txt", f"photo?session_id={sid}"):
                    status, reply = self.raw("yuna", "/api/meetings/" + path, b"synthetic notes")
                    self.assertEqual((status, reply.get("block")), (403, "project-removed"), reply)
                self.assertEqual(self.content(session), before)

    def test_the_first_stop_after_an_automatic_one_adds_no_removed_recorders_memo_lines(self):
        self.session = session = self.ended("stopped automatically")
        self.sid = sid = session.session_id
        line = lambda name: {"id": name, "text": f"{name} line", "clock_ts": BEFORE, "audio_sec": 1, "source": "none"}
        self.post("minho", "/api/meetings/memo", {"memo_blocks": [line("member")]})
        self.assertEqual(self.lines(sid), ["member line"])
        self.remove_yuna()
        self.assertEqual(self.chunk(sid, 1)[0], 200)
        for name in ("offline", "later"):
            status, reply = self.step("stop", sid, chunk_total=2, title="Old title", memo_blocks=[line(name)])
            self.assertEqual(status, 200, reply)
        self.assertTrue(session.recording_upload_complete())
        self.assertEqual(sorted(self.lines(sid)), ["member line"])
        self.assertEqual(session.title, "Own recording")

    def test_a_stop_already_made_adds_no_more_memo_lines(self):
        for how in ("no audio", "damaged"):
            with self.subTest(how):
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                session = self.ended(how)
                self.remove_yuna()
                status, reply = self.step(
                    "stop", session.session_id, chunk_total=len(session.chunk_index),
                    memo_blocks=[{"id": "late", "text": "late line", "clock_ts": BEFORE, "audio_sec": 1, "source": "none"}])
                self.assertEqual(status, 200, reply)
                self.assertEqual(self.lines(session.session_id), [])

    def test_a_member_recorder_still_saves_inputs_with_a_late_stop(self):
        session = self.ended("stopped automatically")
        status, reply = self.step("stop", session.session_id, chunk_total=1, title="Named late", memo_text="late memo")
        self.assertEqual(status, 200, reply)
        self.assertEqual((session.title, self.saved_memo(session.session_id)), ("Named late", "late memo"))

    def test_a_removed_recorders_finish_changes_no_text_of_a_recording_meeting(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        session = self.backend.session_manager.get_session(sid)
        for body in ({"title": "Member title", "venue": "Member room", "agenda": "Member agenda"},
                     {"memo_text": "member memo"}, {"participants_text": "Minho"}):
            status, reply = self.step("memo", sid, user="minho", **body)
            self.assertEqual(status, 200, reply)
        self.remove_yuna()
        self.assertEqual(self.chunk(sid, 1)[0], 200)
        keys = ("title", "venue", "agenda", "participants_status", "audience")
        before = self.content(session)[0], {key: self.content(session)[1].get(key) for key in keys}
        for attempt in (1, 2):
            status, reply = self.step(
                "stop", sid, chunk_total=2, title="Overwritten", venue="Overwritten", agenda="Overwritten",
                participants_status="confirmed", audience="external", memo_text="overwritten",
                participants_text="Overwritten", speaker_mapping="S1=Overwritten", memo_blocks=[self.block("late")])
            self.assertEqual(status, 200, reply)
            self.assert_no_content(reply)
            files, meta = self.content(session)
            self.assertEqual((files, {key: meta.get(key) for key in keys}), before, attempt)
            self.assertEqual(self.lines(sid), [], attempt)
            self.assertNotIn("warnings", reply)
        self.assertTrue(session.recording_upload_complete())

    def test_a_member_recorders_finish_stores_every_text_field(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        status, reply = self.step("stop", sid, chunk_total=1, title="Kept title", venue="Kept room",
                                  agenda="Kept agenda", participants_text="Yuna", memo_blocks=[self.block("kept")])
        self.assertEqual(status, 200, reply)
        files, meta = self.content(self.backend.session_manager.get_session(sid))
        self.assertEqual((meta["title"], meta["venue"], meta["agenda"]), ("Kept title", "Kept room", "Kept agenda"))
        self.assertEqual(files["participants_raw.txt"], b"Yuna")
        self.assertEqual(self.lines(sid), ["kept line"])

    def test_a_repeated_start_after_removal_stores_no_text(self):
        for extra in ({"relay": "cloud", "relay_item": "exampleitem8"}, {"device_recording_key": "b" * 32}):
            with self.subTest(extra=list(extra)):
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                if "device_recording_key" in extra:
                    extra["device_principal"] = hashlib.sha256(YUNA.encode()).hexdigest()
                sid, _ = self.start(**extra)
                session = self.backend.session_manager.get_session(sid)
                self.remove_yuna(at=AFTER)
                before = self.content(session)
                again, _ = self.start(participants_text="Overwritten", speaker_mapping="S1=Overwritten",
                                      memo_blocks=[self.block("late")], **extra)
                self.assertEqual(again, sid)
                self.assertEqual(self.content(session), before)
                self.assertEqual(self.lines(sid), [])

    def test_an_upload_into_a_meeting_after_removal_stores_no_text(self):
        sid, _ = self.start()
        session = self.backend.session_manager.get_session(sid)
        self.remove_yuna()
        status, raw = self.request("yuna", "POST", f"/api/meetings/upload?session_id={sid}", {
            "audio_b64": base64.b64encode(b"synthetic audio").decode(), "memo_text": "overwritten",
            "speaker_mapping": "S1=Overwritten", "memo_blocks": [self.block("late")]})
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.content(session)[0], {})
        self.assertEqual(self.lines(sid), [])
        self.assertTrue(session.audio_path.read_bytes())

    def test_a_recording_first_sent_after_removal_keeps_what_was_typed_before_it(self):
        self.remove_yuna(at=AFTER)
        sid, _ = self.start(relay="cloud", relay_item="exampleitem9", recording_started_at=BEFORE,
                            participants_text="Yuna", memo_blocks=[self.block("early")])
        session = self.backend.session_manager.get_session(sid)
        self.assertEqual(session.project_id, "alpha")
        self.assertEqual(self.content(session)[0]["participants_raw.txt"], b"Yuna")
        self.assertEqual(self.lines(sid), ["early line"])

    def test_a_file_first_uploaded_after_removal_keeps_what_was_typed_with_it(self):
        self.remove_yuna()
        for key in ("", "&upload_key=example-upload-key-1"):
            with self.subTest(key=key):
                status, raw = self.request("yuna", "POST", "/api/meetings/upload?title=Own" + key, {
                    "audio_b64": base64.b64encode(b"synthetic audio").decode(), "memo_blocks": [self.block("own")]})
                self.assertEqual(status, 200, raw)
                self.assertEqual(self.lines(json.loads(raw)["session_id"]), ["own line"])

    @staticmethod
    def block(name):
        return {"id": name, "text": f"{name} line", "clock_ts": BEFORE, "audio_sec": 1, "source": "none"}

    def test_a_removed_recorder_reopens_no_check_on_a_complete_recording(self):
        session = self.ended("complete")
        self.remove_yuna()
        before = session.meta_path.read_bytes()
        status, reply = self.step("stop", session.session_id, chunk_total=5)
        self.assertEqual(status, 200, reply)
        self.assertEqual(session.meta_path.read_bytes(), before)

    def move_to_beta(self, session):
        self.projects(alpha=([SEOJIN, MINHO], {YUNA: BEFORE}), beta=([SEOJIN, YUNA], {}))
        session.project = session.project_id = "beta"
        session.project_history = [{"id": "alpha", "left_at": AFTER}]
        session._save_metadata()

    def test_a_late_stop_saves_inputs_for_a_member_of_the_project_the_meeting_moved_to(self):
        for how in self.ENDED:
            with self.subTest(how):
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                session = self.ended(how)
                sid = session.session_id
                self.move_to_beta(session)
                self.assertEqual(self.read(sid, "yuna"), 200)
                status, reply = self.step(
                    "stop", sid, chunk_total=len(session.chunk_index), title="Named late", participants_text="Yuna",
                    memo_text="late memo", project="alpha", project_source="fixed", project_id="alpha",
                    memo_blocks=[{"id": "late", "text": "late line", "clock_ts": BEFORE, "audio_sec": 1, "source": "none"}])
                self.assertEqual(status, 200, reply)
                files, meta = self.content(session)
                self.assertEqual((meta["title"], meta["project_id"]), ("Named late", "beta"))
                self.assertEqual(files["participants_raw.txt"], b"Yuna")
                self.assertEqual(files["memo_raw.txt"], b"late memo")
                self.assertEqual(self.lines(sid), ["late line"])

    def test_a_refused_cancel_reads_the_same_in_the_project_the_meeting_moved_to(self):
        self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
        self.adopted_by("yuna")
        self.move_to_beta(self.session)
        status, reply = self.step("discard", self.sid)
        self.assertEqual((status, reply.get("block")), (404, "discard-forbidden"), reply)

    def test_a_removed_member_who_did_not_record_sends_nothing(self):
        self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
        for how in ("recording", *self.ENDED):
            with self.subTest(how):
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                sid = self.start()[0] if how == "recording" else self.ended(how).session_id
                self.projects(alpha=([SEOJIN, YUNA], {MINHO: BEFORE}))
                self.assertEqual(self.chunk(sid, 5, user="minho")[0], 404)
                for path, body in (("stop", {"chunk_total": 1, "title": "Overwritten"}), ("pause", {"paused": True}),
                                   ("memo", {"memo_text": "overwritten"}), ("discard", {})):
                    status, reply = self.step(path, sid, user="minho", **body)
                    self.assertEqual(status, 404, (path, reply))

    def test_only_a_finished_recording_is_reported_saved(self):
        self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
        key = {"relay": "cloud", "relay_item": "exampleitem6"}
        sid, _ = self.start(**key)
        self.remove_yuna(at=AFTER)
        self.assertNotIn("notice", self.start(**key)[1])
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.assertIn("notice", self.step("stop", sid, chunk_total=1)[1])

    def test_a_live_start_is_timed_by_the_server(self):
        self.remove_yuna()
        sid, _ = self.start(recording_started_at="2000-01-01T09:00:00+09:00")
        self.assertEqual(self.backend.session_manager.get_session(sid).project_id, "")

    def test_a_backup_recorder_removed_midway_can_finish(self):
        backup = self.backup_of_yuna()
        self.assertEqual(self.chunk(backup, 0)[0], 200)
        self.remove_yuna()
        self.assertEqual(self.chunk(backup, 1)[0], 200)
        status, reply = self.step("stop", backup, chunk_total=2)
        self.assertEqual(status, 200, reply)
        self.assert_no_content(reply)

    def test_a_repeated_phone_backup_start_is_answered_only_while_its_recorder_may_send(self):
        self.request("seojin", "POST", "/api/meetings/start",
                     {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
        phone = {"backup_of": self.sid, "device_recording_key": "a" * 32,
                 "device_principal": hashlib.sha256(YUNA.encode()).hexdigest()}
        backup, _ = self.start(**phone)
        again, reply = self.start(**phone)
        self.assertEqual((again, reply["backup_of"]), (backup, self.sid))
        self.projects(alpha=([SEOJIN, MINHO], {}))
        status, raw = self.request("yuna", "POST", "/api/meetings/start", {"time_zone": "Asia/Seoul", **phone})
        self.assertEqual(status, 404, raw)
        self.remove_yuna()
        again, reply = self.start(**phone)
        self.assertEqual(again, backup)
        self.assert_no_content(reply)
        self.assertEqual(list(self.backend.backup_manager.sessions), [backup])

    def test_a_cloud_backup_arriving_after_removal_is_kept_as_a_private_recording(self):
        self.request("seojin", "POST", "/api/meetings/start",
                     {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
        self.remove_yuna()
        sources = list(self.session.backup_sources)
        sid, reply = self.start(backup_of=self.sid, relay="cloud", relay_item="exampleitem5",
                                recording_started_at=BEFORE)
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.assertEqual(self.step("stop", sid, chunk_total=1)[0], 200)
        self.assertEqual((self.read(sid, "yuna"), self.read(sid, "minho")), (200, 404))
        self.assertEqual(self.session.backup_sources, sources)

    def test_history_is_written_only_while_access_control_is_on(self):
        for enabled, expected in ((True, ["alpha"]), (False, [])):
            with self.subTest(enabled=enabled):
                web.configure_access(enabled=enabled)
                self.project("alpha", history=[])
                meeting_info.apply_info(self.session, {"project": "beta"}, source="undo")
                self.assertEqual([past["id"] for past in self.session.project_history], expected)

    def test_a_move_without_info_cas_keeps_a_removed_account_out(self):
        self.projects(alpha=([SEOJIN, MINHO], {YUNA: BEFORE}))
        self.project("alpha", history=[])
        self.grant({"user": YUNA, "role": "editor"})
        status, reply = self.post("seojin", "/api/meetings/memo",
                                  {"project": "", "project_source": "etc", "project_id": ""})
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.read(self.sid, "yuna"), 404)

    def test_a_cloud_recording_started_before_removal_stays_in_the_project_unseen(self):
        self.remove_yuna(at=AFTER)
        sid, started = self.start(relay="cloud", relay_item="exampleitem9",
                                  recording_started_at=BEFORE)
        self.assert_no_content(started)
        self.assertEqual(self.backend.session_manager.get_session(sid).project_id, "alpha")
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        status, reply = self.step("relay-seen", sid, quiet_sec=0)
        self.assertEqual(status, 200, reply)
        status, reply = self.step("stop", sid, chunk_total=1)
        self.assertEqual(status, 200, reply)
        self.assert_no_content(reply)
        self.assertEqual((self.read(sid, "yuna"), self.read(sid, "minho")), (404, 200))

    def test_a_recorder_removed_midway_can_finish_but_not_read(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.remove_yuna()
        self.assertEqual(self.chunk(sid, 1)[0], 200)
        for path, body in (("pause", {"paused": True}), ("pause", {"paused": False}), ("stop", {"chunk_total": 2})):
            status, reply = self.step(path, sid, **body)
            self.assertEqual(status, 200, (path, reply))
            self.assert_no_content(reply)
        self.assertEqual(self.read(sid, "yuna"), 404)
        self.assertNotIn(sid, self.listed("yuna")[0])
        self.assertEqual(self.step("stop", sid, chunk_total=2, memo_text="late")[0], 200)
        self.assertNotIn("late", self.saved_memo(sid))
        for path in ("discard", "memo", "transcribe"):
            status, reply = self.step(path, sid)
            self.assertEqual(status, 403, (path, reply))
        self.assertIsNotNone(self.backend.session_manager.get_session(sid))

    def test_cancelling_after_removal_is_refused_without_reporting_the_meeting_gone(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.remove_yuna()
        self.assertEqual(self.step("discard", sid)[0], 403)
        self.assertIsNotNone(self.backend.session_manager.get_session(sid))

    def with_groups(self, *groups):
        return mock.patch.dict(test_access.ACCOUNTS, {"yuna": {**test_access.ACCOUNTS["yuna"], "groups": list(groups)}})

    def assert_still_recorded(self, sid, audio):
        session = self.backend.session_manager.get_session(sid)
        self.assertIsNotNone(session)
        self.assertEqual(session.audio_path.read_bytes(), audio)

    def test_who_cancels_their_own_project_recording(self):
        cases = (("admin", ("admins",), False, 200, None), ("member", ("team-b",), False, 200, None),
                 ("removed", ("team-b",), True, 403, "project-removed"), ("guest", ("guest",), False, 200, None),
                 ("removed guest", ("guest",), True, 404, "discard-forbidden"))
        for (name, groups, removed, expected, block), how in itertools.product(
                cases, ("recording", "stopped automatically")):
            with self.subTest(name, how=how):
                self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
                sid = self.start()[0] if how == "recording" else self.ended(how).session_id
                if how == "recording":
                    self.assertEqual(self.chunk(sid, 0)[0], 200)
                audio = self.backend.session_manager.get_session(sid).audio_path.read_bytes()
                self.assertTrue(audio)
                if removed:
                    self.remove_yuna()
                with self.with_groups(*groups):
                    status, reply = self.step("discard", sid)
                    self.assertEqual((status, reply.get("block")), (expected, block), reply)
                    if expected == 200:
                        self.assertIsNone(self.backend.session_manager.get_session(sid))
                        continue
                    self.assert_still_recorded(sid, audio)
                    status, reply = self.step("stop", sid, chunk_total=1, interrupted=True)
                    self.assertEqual(status, 200, reply)
                    self.assert_still_recorded(sid, audio)
                    self.assertIsNone(self.backend.job_store.latest(sid, "minutes"))

    def test_a_removed_guest_cancels_again_once_put_back(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.remove_yuna()
        with self.with_groups("guest"):
            self.assertEqual(self.step("discard", sid)[0], 404)
            self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
            self.assertEqual(self.step("discard", sid)[0], 200)

    def test_moving_the_meeting_does_not_let_a_removed_guest_cancel_it(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.move_to_beta(self.backend.session_manager.get_session(sid))
        with self.with_groups("guest"):
            status, reply = self.step("discard", sid)
        self.assertEqual((status, reply.get("block")), (404, "discard-forbidden"), reply)
        self.assert_still_recorded(sid, b"synthetic audio 0")

    def test_a_guest_cancels_its_backup_only_while_in_the_project(self):
        for removed, expected in ((False, 200), (True, 404)):
            with self.subTest(removed=removed):
                self.setUp()
                backup = self.backup_of_yuna()
                self.assertEqual(self.chunk(backup, 0)[0], 200)
                if removed:
                    self.remove_yuna()
                with self.with_groups("guest"):
                    status, reply = self.step("discard", backup)
                self.assertEqual(status, expected, reply)
                kept = self.backend.backup_manager.get_session(backup)
                self.assertEqual(kept is not None and kept.audio_path.exists(), removed)

    def test_a_guest_retries_a_cancel_while_the_projects_file_cannot_be_read(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        private, _ = self.start(title="Private recording", project="", project_source="etc", project_id="")
        (Path(self.root()) / "_access" / "projects.json").write_text("{", encoding="utf-8")
        with self.with_groups("guest"):
            status, reply = self.step("discard", sid)
            self.assertEqual((status, reply.get("block"), reply.get("retryable")), (503, "access-unknown", True), reply)
            self.assert_still_recorded(sid, b"synthetic audio 0")
            self.assertEqual(self.step("discard", private)[0], 200)

    def test_an_unreadable_projects_file_asks_the_recorder_to_retry(self):
        sid, _ = self.start()
        (Path(self.root()) / "_access" / "projects.json").write_text("{", encoding="utf-8")
        status, reply = self.chunk(sid, 0)
        self.assertEqual((status, reply.get("retryable")), (503, True), reply)

    def test_a_removed_accounts_upload_is_kept_in_the_project_unseen(self):
        self.remove_yuna()
        path = ("/api/meetings/upload?title=Own+recording&project=alpha&project_source=fixed&project_id=alpha"
                "&upload_key=example-upload-key-0009")
        for attempt in (1, 2):
            status, reply = self.raw("yuna", path, b"synthetic audio")
            self.assertEqual(status, 200, (attempt, reply))
            self.assert_no_content(reply)
        sid = reply["session_id"]
        self.assertEqual(self.step("stop", sid)[0], 200)
        self.assertEqual((self.read(sid, "yuna"), self.read(sid, "minho")), (404, 200))
        self.assertEqual(self.empty_meetings(), [])

    def backup_of_yuna(self):
        self.request("seojin", "POST", "/api/meetings/start",
                     {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
        status, raw = self.request("yuna", "POST", "/api/meetings/start",
                                   {"backup_of": self.sid, "time_zone": "Asia/Seoul"})
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["session_id"]

    def test_a_removed_account_does_not_restore_its_backup_into_the_meeting(self):
        backup = self.backup_of_yuna()
        self.assertEqual(self.step("discard", backup)[0], 200)
        self.remove_yuna()
        sources = list(self.session.backup_sources)
        self.assertEqual(self.step("restore", backup)[0], 404)
        self.assertEqual(self.session.backup_sources, sources)

    def test_a_member_recorder_restores_their_own_cancelled_backup(self):
        backup = self.backup_of_yuna()
        self.assertEqual(self.step("discard", backup)[0], 200)
        self.assertEqual(self.step("restore", backup)[0], 200)

    def test_who_manages_the_meeting_restores_a_backup_they_cancelled(self):
        backup = self.backup_of_yuna()
        self.remove_lead()
        with mock.patch.object(web.access, "audit", side_effect=OSError("synthetic")):
            self.assertEqual(self.step("discard", backup, user="minho")[0], 503)
        self.assertEqual(self.step("discard", backup, user="minho")[0], 200)
        self.assertIn(("minho", "discard", "allowed", "shared"), self.events())
        self.assertEqual(self.step("restore", backup, user="minho")[0], 200)

    def test_a_revocation_that_cannot_tell_membership_is_refused(self):
        self.grant({"user": MINHO, "role": "viewer"})
        (Path(self.root()) / "_access" / "projects.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.change("admin", None, user=MINHO)[0], 503)
        self.assertEqual(access.read_grants(self.root(), self.sid), [{"user": MINHO, "role": "viewer"}])

    def test_no_grant_for_an_account_removed_from_a_project_the_meeting_left(self):
        self.projects(alpha=([SEOJIN], {YUNA: BEFORE}), beta=([SEOJIN], {}))
        self.project("beta", history=[{"id": "alpha", "left_at": AFTER}])
        self.assertEqual(self.change("seojin", "viewer", user=YUNA)[0], 403)
        self.assertEqual(access.read_grants(self.root(), self.sid), [])

    def test_the_named_orphan_owner_manages_a_meeting_without_one(self):
        self.session.owner, self.session.prepared_by = "", {}
        self.session._save_metadata()
        access.change_projects(self.root(), lambda data: data.update(orphan_owner=OUTSIDER))
        self.assertEqual(self.rights("outsider"), self.MANAGES)
        self.assertEqual(self.rights("minho"), self.EDITS)

    def test_list_rows_leave_out_the_projects_a_meeting_left(self):
        self.project("alpha", history=[{"id": "alpha", "left_at": BEFORE}])
        status, raw = self.request("seojin", "GET", "/api/meetings/sessions")
        self.assertIn(self.sid, raw)
        self.assertNotIn("project_history", raw)

    def test_a_stop_does_not_undo_a_move_made_while_it_was_checked(self):
        self.projects(alpha=([SEOJIN, MINHO], {}), beta=([SEOJIN], {}))
        self.request("minho", "POST", "/api/meetings/start",
                     {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
        check = web.MeetingsHandlerMixin._meet_deny_project_change
        movers = []

        def move_after_the_check(handler, backend, session, info):
            refused = check(handler, backend, session, info)
            if info.get("venue") == "Room" and not movers:
                movers.append(threading.Thread(target=self.cas, args=("seojin", "beta")))
                movers[0].start()
                movers[0].join(1)
            return refused

        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_deny_project_change", move_after_the_check):
            self.post("minho", "/api/meetings/stop", {"project": "alpha", "project_source": "fixed",
                                                      "project_id": "alpha", "venue": "Room"})
            movers[0].join()
        self.assertEqual(self.session.project_id, "beta")

    OUTSIDE, UNREADABLE = "구성원이 아니어서", "확인하지 못해"

    def unreadable_projects(self):
        (Path(self.root()) / "_access" / "projects.json").write_text("{", encoding="utf-8")

    def assert_kept_private(self, sid, audio, existing):
        self.assertNotEqual(sid, self.sid)
        self.assertEqual(self.session.meta_path.read_bytes(), existing)
        self.assert_still_recorded(sid, audio)
        self.assertEqual(self.backend.session_manager.get_session(sid).owner, YUNA)
        (Path(self.root()) / "_access" / "projects.json").unlink()
        self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))
        self.assertEqual([self.read(sid, user) for user in ("yuna", "minho", "seojin", "admin")], [200, 404, 404, 404])

    def test_only_a_member_puts_a_new_meeting_into_a_project(self):
        cases = (("member", "yuna", "alpha", None, "alpha", None),
                 ("outsider", "outsider", "alpha", None, "", self.OUTSIDE),
                 ("administrator outside the project", "admin", "alpha", None, "", self.OUTSIDE),
                 ("unlisted project", "yuna", "gamma", None, "", self.OUTSIDE),
                 ("unreadable projects", "yuna", "alpha", self.unreadable_projects, "", self.UNREADABLE))
        for (name, user, project, setup, kept, notice), way in itertools.product(
                cases, ("start", "prepare", "upload", "upload with a key")):
            with self.subTest(name, way=way):
                self.setUp()
                existing = self.session.meta_path.read_bytes()
                if setup:
                    setup()
                if way.startswith("upload"):
                    key = "&upload_key=example-upload-key-0011" if way.endswith("key") else ""
                    status, reply = self.raw(user, "/api/meetings/upload?title=Own+recording&project_source=fixed"
                                             f"&project={project}&project_id={project}{key}", b"synthetic audio")
                    self.assertEqual(status, 200, reply)
                    sid = reply["session_id"]
                    if setup and key:
                        self.assert_kept_private(sid, b"synthetic audio", existing)
                else:
                    sid, reply = self.start(user, project=project, project_id=project,
                                            **({"prepare": True} if way == "prepare" else {}))
                session = self.backend.session_manager.get_session(sid)
                self.assertEqual(access.fixed_project(session.project_source, session.project_id), kept)
                if notice:
                    self.assertIn(notice, reply["notice"])
                else:
                    self.assertNotIn("notice", reply)

    def test_a_guest_who_is_listed_as_a_member_still_starts_outside_the_project(self):
        with self.with_groups("guest"):
            sid, reply = self.start()
        self.assertEqual(self.backend.session_manager.get_session(sid).project_id, "")
        self.assertNotIn("notice", reply)

    def test_a_removed_accounts_upload_without_a_key_is_answered_without_content(self):
        self.remove_yuna()
        status, reply = self.raw("yuna", "/api/meetings/upload?title=Own+recording&project=alpha"
                                 "&project_source=fixed&project_id=alpha", b"synthetic audio")
        self.assertEqual(status, 200, reply)
        self.assert_no_content(reply)

    def test_an_owner_moves_a_meeting_only_into_a_project_they_belong_to(self):
        for name, projects, expected in (
                ("member", {"beta": ([YUNA], {})}, "ok"), ("not a member", {"beta": ([SEOJIN], {})}, "invalid"),
                ("no such project", {}, "invalid")):
            with self.subTest(name):
                self.setUp()
                self.projects(alpha=([SEOJIN, YUNA], {}), **projects)
                self.session = self.backend.session_manager.get_session(self.start()[0])
                self.sid = self.session.session_id
                self.assertEqual(self.cas("yuna", "beta"), {"project": expected})
                self.assertEqual(self.session.project_id, "beta" if expected == "ok" else "alpha")

    def test_a_stop_with_a_foreign_project_keeps_the_recording_private(self):
        sid, _ = self.start("outsider")
        self.assertEqual(self.chunk(sid, 0, "outsider")[0], 200)
        status, reply = self.step("stop", sid, "outsider", chunk_total=1, project="alpha",
                                  project_source="fixed", project_id="alpha")
        self.assertEqual(status, 200, reply)
        session = self.backend.session_manager.get_session(sid)
        self.assertEqual((session.project_id, session.audio_path.read_bytes()), ("", b"synthetic audio 0"))

    def announced(self, user, recording, sid=""):
        send, until = self.socket_of(user)
        screen = until(lambda m: m.get("t") == "hello")[-1]["me"]["screen"]
        send({"t": "focus", "sid": sid, "field": "", "recording": recording})
        self.barrier(send, until)
        return next(conn for conn in list(live.HUB.conns) if conn.screen == screen).recording

    def test_a_screen_reports_only_a_recording_it_may_make(self):
        state = {"sid": self.sid, "paused": False}
        self.assertEqual(self.announced("minho", state), state)
        self.assertEqual(self.announced("minho", state, sid="example-unknown"), state)
        self.assertIsNone(self.announced("outsider", state))
        self.assertIsNone(self.announced("outsider", state, sid="example-unknown"))
        self.assertIsNone(self.announced("minho", {"sid": "example-unknown", "paused": False}))
        self.assertIsNone(self.announced("minho", {"sid": "", "paused": False}))

    def test_a_viewer_reports_no_recording(self):
        self.project("", source="etc")
        self.grant({"user": MINHO, "role": "viewer"})
        self.assertIsNone(self.announced("minho", {"sid": self.sid, "paused": False}))

    def test_a_recorder_removed_midway_still_reports_until_the_recording_ends(self):
        sid, _ = self.start()
        self.assertEqual(self.chunk(sid, 0)[0], 200)
        self.remove_yuna()
        state = {"sid": sid, "paused": False}
        self.assertEqual(self.announced("yuna", state), state)
        self.assertEqual(self.step("stop", sid, chunk_total=1)[0], 200)
        self.assertIsNone(self.announced("yuna", state))

    def test_a_refused_project_change_says_why(self):
        before = info_cas.read_info(self.session)["project"]["token"]
        status, reply = self.post("minho", "/api/meetings/memo", {"info_cas": {"project": {
            "value": {"project": "beta", "project_source": "fixed", "project_id": "beta"},
            "base": before, "write": "w-why"}}})
        self.assertEqual(reply["info_results"]["project"].get("reason"), "forbidden", reply)


if __name__ == "__main__":
    unittest.main()
