"""Group access to meetings, with synthetic accounts. The sign-in itself belongs to the host."""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import socket
import struct
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from realminute import access, approval, fileio, live, share_brief, web
from realminute.recording import RecordingServer
from test_web import _Host

ACCOUNTS = {
    "seojin": {"id": "seojin@example.com", "name": "Seojin", "groups": ["sales"]},
    "minho": {"id": "minho@example.com", "name": "Minho", "groups": ["team-a"]},
    "yuna": {"id": "yuna@example.com", "name": "Yuna", "groups": ["team-b"]},
    "outsider": {"id": "outsider@example.com", "name": "Outsider"},
    "admin": {"id": "admin@example.com", "name": "Admin", "groups": ["admins"]},
    "approver": {"id": "approver@example.com", "name": "Approver", "groups": ["approvers"]},
}
SECRET = "Synthetic launch date is Friday"
MINUTES = f"# Demo review\n\n## Launch\n\n- {SECRET}\n"
CONTENT_PATHS = (
    "/api/meetings/session?id={sid}",
    "/api/meetings/session?id={sid}&finish_check=1",
    "/api/meetings/session?id={sid}&device_receipts=1",
    "/api/meetings/minutes?session_id={sid}",
    "/api/meetings/minutes/download?session_id={sid}",
    "/api/meetings/minutes/brief?session_id={sid}",
    "/api/meetings/minutes/share-brief?session_id={sid}",
    "/api/meetings/minutes/versions?session_id={sid}",
    "/api/meetings/compare?session_id={sid}",
    "/api/meetings/transcript?session_id={sid}",
    "/api/meetings/chat?session_id={sid}",
    "/api/meetings/job?job_id=example-access-job",
)


class AccessTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(live, "HUB", live.Hub()))
        self.backend = RecordingServer("127.0.0.1", 0, Path(tmp.name) / "recordings", bind=False)
        for name, value in (("_MEET_BACKEND", self.backend), ("_ACCESS", True), ("_PUBLISHER", None),
                            ("_AUTO_PUBLISH", False), ("_ACCESS_ADMINS", frozenset({"admins"})),
                            ("_APPROVERS", frozenset()),
                            ("_IDENTITY", lambda handler: ACCOUNTS.get(handler.headers.get("X-Demo-User")))):
            patch = mock.patch.object(web, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        self.sid = self.prepare("seojin")
        session = self.backend.session_manager.get_session(self.sid)
        version = Path(session.session_dir) / "minutes" / "v1"
        version.mkdir(parents=True)
        (version / "minutes.md").write_text(MINUTES, encoding="utf-8")
        (version.parent / "index.json").write_text(json.dumps({"current_version": 1}), encoding="utf-8")
        self.backend.job_store.create("example-access-job", self.sid, "minutes", {})
        share_brief.save_manual_share_brief(
            session.session_dir, 1, hashlib.sha256(MINUTES.encode("utf-8")).hexdigest(), SECRET)

    def request(self, user, method, path, body=None):
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        if user:
            headers["X-Demo-User"] = user
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, data.decode("utf-8", "replace")

    def prepare(self, user, title="Demo review", **extra):
        status, raw = self.request(user, "POST", "/api/meetings/start",
                                   {"prepare": True, "title": title, "time_zone": "Asia/Seoul", **extra})
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["session_id"]

    def grant(self, *grants):
        folder = Path(self.backend.session_manager.base_dir) / "_access"
        folder.mkdir(exist_ok=True)
        (folder / f"{self.sid}.json").write_text(json.dumps({"grants": list(grants)}), encoding="utf-8")

    def join(self, *users, sid=None):
        session = self.backend.session_manager.get_session(sid or self.sid)
        session.project, session.project_source, session.project_id = "alpha", "fixed", "alpha"
        session._save_metadata()

        def add(data):
            for user in users:
                access.add_member(access.project_entry(data, "alpha"), ACCOUNTS.get(user, {}).get("id", user))

        access.change_projects(self.backend.session_manager.base_dir, add)

    def leave(self, sid=None):
        session = self.backend.session_manager.get_session(sid or self.sid)
        session.project = session.project_source = session.project_id = ""
        session._save_metadata()

    def administrator(self, user):
        groups = [*ACCOUNTS[user].get("groups", ()), "admins"]
        patch = mock.patch.dict(ACCOUNTS, {user: {**ACCOUNTS[user], "groups": groups}})
        patch.start()
        self.addCleanup(patch.stop)

    def listed(self, user, query=""):
        status, raw = self.request(user, "GET", "/api/meetings/sessions" + query)
        self.assertEqual(status, 200, raw)
        data = json.loads(raw)
        return [row["session_id"] for row in data["sessions"]], data.get("total")

    def test_account_without_a_grant_reads_nothing(self):
        self.grant({"group": "team-a", "role": "viewer"})
        for path in CONTENT_PATHS:
            path = path.format(sid=self.sid)
            status, raw = self.request("yuna", "GET", path)
            self.assertEqual(status, 404, (path, raw))
            self.assertNotIn(SECRET, raw, path)
        self.assertEqual(self.listed("yuna"), ([], None))
        self.assertEqual(self.listed("yuna", "?limit=10"), ([], 0))

    def test_the_recording_reaches_only_accounts_that_may_listen(self):
        session = self.backend.session_manager.get_session(self.sid)
        session.audio_path.write_bytes(b"synthetic audio")
        audio = f"/api/meetings/audio?session_id={self.sid}"
        viewer = {"group": "team-a", "role": "viewer"}
        for grants in ([{**viewer, "listen": True}], [{"group": "team-a", "role": "editor"}]):
            self.grant(*grants)
            status, raw = self.request("minho", "GET", audio)
            self.assertEqual(status, 404, (grants, raw))
            self.assertNotIn("synthetic audio", raw)
        self.administrator("minho")
        for grants, user, expected in (
                ([], "seojin", 200), ([], "yuna", 404), ([], None, 401),
                ([viewer], "minho", 403),
                ([{**viewer, "listen": True}], "minho", 200),
                ([{**viewer, "listen": True}, {"user": "minho@example.com", "role": "viewer"}], "minho", 403),
                ([{"group": "team-a", "role": "editor"}], "minho", 200)):
            self.grant(*grants)
            status, raw = self.request(user, "GET", audio)
            self.assertEqual(status, expected, (grants, user, raw))
            if expected != 200:
                self.assertNotIn("synthetic audio", raw)

    def test_signed_out_request_is_refused(self):
        for path in ("/api/meetings/sessions", f"/api/meetings/minutes/brief?session_id={self.sid}"):
            status, raw = self.request(None, "GET", path)
            self.assertEqual(status, 401, raw)
            self.assertNotIn(SECRET, raw)

    def test_recorder_and_granted_group_read_the_body_and_share_brief(self):
        self.grant({"group": "team-a", "role": "viewer"})
        status, raw = self.request("minho", "GET", f"/api/meetings/minutes?session_id={self.sid}")
        self.assertEqual(status, 404, raw)
        self.assertNotIn(SECRET, raw)
        self.administrator("minho")
        for user in ("seojin", "minho"):
            for path in ("minutes", "minutes/brief"):
                status, raw = self.request(user, "GET", f"/api/meetings/{path}?session_id={self.sid}")
                self.assertEqual(status, 200, raw)
                self.assertIn(SECRET, raw)
            self.assertEqual(self.listed(user, "?limit=10"), ([self.sid], 1))

    def test_the_saved_share_brief_follows_meeting_access(self):
        path = f"/api/meetings/minutes/share-brief?session_id={self.sid}"
        save = {"session_id": self.sid, "brief": "Synthetic brief",
                "source_sha256": hashlib.sha256(MINUTES.encode("utf-8")).hexdigest()}
        self.grant({"group": "team-a", "role": "viewer"})
        self.administrator("minho")
        status, raw = self.request("seojin", "POST", "/api/meetings/minutes/share-brief", save)
        self.assertEqual(status, 200, raw)
        status, raw = self.request("minho", "GET", path)
        self.assertEqual(status, 200, raw)
        self.assertIn("Synthetic brief", raw)
        status, raw = self.request("minho", "POST", "/api/meetings/minutes/share-brief", save)
        self.assertEqual(status, 403, raw)
        status, raw = self.request("yuna", "GET", path)
        self.assertEqual(status, 404, raw)
        self.assertNotIn("Synthetic brief", raw)
        for _ in range(2):
            self.request("minho", "GET", path)
        self.assertEqual(self.audit_events().count(("minho", "minutes/share-brief", "allowed")), 3)

    def test_share_brief_audit_separates_read_and_save(self):
        path = f"/api/meetings/minutes/share-brief?session_id={self.sid}"
        save = {"session_id": self.sid, "brief": "Synthetic brief",
                "source_sha256": hashlib.sha256(MINUTES.encode("utf-8")).hexdigest()}
        self.grant({"group": "team-a", "role": "viewer"})
        self.administrator("minho")
        self.assertEqual(self.request("seojin", "POST", "/api/meetings/minutes/share-brief", save)[0], 200)
        self.assertEqual(self.request("minho", "GET", path)[0], 200)
        self.assertEqual(self.request("minho", "POST", "/api/meetings/minutes/share-brief", save)[0], 403)
        self.assertEqual(self.request("yuna", "GET", path)[0], 404)
        events = self.audit_events()
        self.assertIn(("seojin", "minutes/share-brief/save", "allowed"), events)
        self.assertIn(("minho", "minutes/share-brief/save", "denied"), events)
        self.assertIn(("minho", "minutes/share-brief", "allowed"), events)
        self.assertIn(("yuna", "minutes/share-brief", "denied"), events)

    def test_pages_and_totals_count_only_visible_meetings(self):
        own = [self.prepare("yuna", f"Own {n}") for n in range(2)]
        first, total = self.listed("yuna", "?limit=1&sort=created_desc")
        second, _ = self.listed("yuna", "?limit=1&offset=1&sort=created_desc")
        self.assertEqual(total, 2)
        self.assertEqual(sorted(first + second), sorted(own))

    def test_roles_bound_what_an_account_changes(self):
        memo = {"session_id": self.sid, "info_cas": {}}
        delete = {"session_id": self.sid, "confirm_title": "Demo review"}
        self.join("yuna")
        self.grant({"group": "team-a", "role": "viewer"})
        self.assertEqual(self.request("minho", "POST", "/api/meetings/memo", memo)[0], 404)
        self.administrator("minho")
        self.assertEqual(self.request("outsider", "POST", "/api/meetings/memo", memo)[0], 404)
        self.assertEqual(self.request("minho", "POST", "/api/meetings/memo", memo)[0], 403)
        self.assertNotIn(self.request("yuna", "POST", "/api/meetings/memo", memo)[0], (401, 403, 404))
        for path in ("delete", "minutes/confirm", "wiki/request"):
            self.assertEqual(self.request("yuna", "POST", f"/api/meetings/{path}", delete)[0], 403, path)
        self.assertEqual(self.request("yuna", "POST", "/api/meetings/discard", delete)[0], 404)
        self.assertEqual(self.request("outsider", "POST", "/api/meetings/answer",
                                      {"job_id": "example-access-job", "answers": [{"id": "q1", "answer": "x"}]})[0], 404)
        self.assertEqual(self.request("outsider", "POST", "/api/meetings/questions/dismiss",
                                      {"session_id": self.sid})[0], 404)
        self.assertIsNotNone(self.backend.session_manager.get_session(self.sid))

    def test_revoking_a_grant_applies_to_the_next_request(self):
        path = f"/api/meetings/minutes?session_id={self.sid}"
        self.grant({"group": "team-a", "role": "viewer"})
        self.assertEqual(self.request("minho", "GET", path)[0], 404)
        self.administrator("minho")
        self.assertEqual(self.request("minho", "GET", path)[0], 200)
        self.grant()
        self.assertEqual(self.request("minho", "GET", path)[0], 404)

    def test_another_account_cannot_take_over_a_prepared_meeting(self):
        self.grant({"group": "team-a", "role": "viewer"}, {"group": "team-b", "role": "viewer"})
        self.administrator("minho")
        for user, refusal in (("minho", 403), ("outsider", 404), ("yuna", 404)):
            status, raw = self.request(user, "POST", "/api/meetings/start",
                                       {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
            self.assertEqual(status, 200, raw)
            self.assertNotEqual(json.loads(raw)["session_id"], self.sid)
            status, raw = self.request(user, "POST", "/api/meetings/start",
                                       {"backup_of": self.sid, "time_zone": "Asia/Seoul"})
            self.assertEqual(status, refusal, raw)
        self.assertEqual(self.backend.session_manager.get_session(self.sid).owner, "seojin@example.com")

    def test_an_upload_cannot_reach_another_accounts_meeting(self):
        def upload(user, query, audio=b"synthetic audio"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("POST", "/api/meetings/upload?title=Upload&" + query, body=audio, headers={
                "X-Requested-With": "XMLHttpRequest", "Content-Type": "audio/webm", "X-Demo-User": user})
            response = conn.getresponse()
            data = response.read()
            conn.close()
            return response.status, json.loads(data)

        status, data = upload("outsider", f"prepared_session_id={self.sid}")
        self.assertEqual(status, 200, data)
        self.assertNotEqual(data["session_id"], self.sid)
        self.assertEqual(upload("outsider", f"session_id={self.sid}")[0], 404)
        key = "upload_key=example-upload-key-0001"
        self.assertEqual(upload("seojin", key)[0], 200)
        status, data = upload("outsider", key)
        self.assertEqual(status, 403, data)
        self.assertNotIn("session", data)

    def test_only_the_manager_restores_a_deleted_meeting(self):
        self.backend.job_store.update("example-access-job", stage="cancelled")
        status, raw = self.request("seojin", "POST", "/api/meetings/delete",
                                   {"session_id": self.sid, "confirm_title": "Demo review"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.listed("outsider", "?status=deleted")[0], [])
        self.assertEqual(self.listed("seojin", "?status=deleted")[0], [self.sid])
        body = {"session_id": self.sid}
        self.assertEqual(self.request("outsider", "POST", "/api/meetings/restore", body)[0], 404)
        self.assertEqual(self.request("seojin", "POST", "/api/meetings/restore", body)[0], 200)

    def test_delete_needs_the_manager_and_the_stored_title(self):
        """title state x account x confirmation: only the manager, only with the stored title."""
        grants = [{"user": "minho@example.com", "role": "editor"}, {"user": "yuna@example.com", "role": "viewer"}]
        self.administrator("yuna")
        refused = {"minho": 403, "yuna": 403, "outsider": 404, "admin": 404, None: 401}
        for state, stored, shown in (("titled", "Demo review", "Demo review"), ("untitled", "", ""),
                                     ("renamed", "New name", "Demo review")):
            self.sid = self.prepare("seojin", title=shown)
            other = self.prepare("seojin", title=shown)
            self.join("minho")
            self.grant(*grants)
            session = self.backend.session_manager.get_session(self.sid)
            session.title = stored
            for user in (*refused, "seojin"):
                for confirm in (shown, stored, self.sid, "제목 없는 회의", "회의", None):
                    allowed = user == "seojin" and confirm == stored
                    if allowed:
                        continue
                    with self.subTest(state=state, user=user, confirm=confirm):
                        status, raw = self.request(user, "POST", "/api/meetings/delete",
                                                   {"session_id": self.sid, "confirm_title": confirm})
                        self.assertEqual(status, refused.get(user, 400), raw)
                        self.assertIsNotNone(self.backend.session_manager.get_session(self.sid))
            with self.subTest(state=state, allowed=True):
                status, raw = self.request("seojin", "POST", "/api/meetings/delete",
                                           {"session_id": self.sid, "confirm_title": stored})
                self.assertEqual(status, 200, raw)
                self.assertIsNone(self.backend.session_manager.get_session(self.sid))
                self.assertIsNotNone(self.backend.session_manager.get_session(other))

    def test_access_screens_get_display_names_beside_account_ids(self):
        ids = {key: account["id"] for key, account in ACCOUNTS.items()}
        self.join("minho")
        with mock.patch.object(web, "_NAMES", lambda: {a["id"]: a["name"] for a in ACCOUNTS.values()}, create=True):
            status, raw = self.request("seojin", "POST", "/api/meetings/access",
                                       {"session_id": self.sid, "user": ids["minho"], "role": "viewer"})
            self.assertEqual(status, 200, raw)
            self.assertEqual(json.loads(raw)["grants"], [{"user": ids["minho"], "role": "viewer", "name": "Minho"}])
            status, raw = self.request("seojin", "GET", f"/api/meetings/access?session_id={self.sid}")
            data = json.loads(raw)
            self.assertEqual(data["owner_name"], "Seojin")
            self.assertEqual(data["grants"][0]["name"], "Minho")
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            status, raw = self.request("admin", "GET", f"/api/meetings/access/audit?month={month}")
            event = json.loads(raw)["events"][-1]
            self.assertEqual((event["actor_name"], event["subject"]["name"]), ("Seojin", "Minho"))
        self.assertNotIn("name", access.read_grants(self.root(), self.sid)[0])

    def test_routes_without_a_per_meeting_check_are_refused(self):
        self.assertEqual(self.request("seojin", "GET", "/api/meetings/unknown")[0], 403)
        status, raw = self.request("outsider", "GET", "/api/meetings/facets")
        self.assertEqual(json.loads(raw)["projects"], [])

    def live_message(self, user, message):
        sent = []
        conn = live.Conn(io.BytesIO(), ACCOUNTS[user])
        conn.level = lambda sid: access.level(ACCOUNTS[user], "seojin@example.com", {},
                                              access.read_grants(self.root(), sid),
                                              admin=web._in_admin_group(ACCOUNTS[user])) if sid == self.sid else 0
        conn.send_raw = lambda opcode, payload: sent.append(json.loads(payload)) or True
        conn.send(message)
        return sent[0] if sent else None

    def test_live_messages_leave_out_meetings_an_account_cannot_view(self):
        self.grant({"group": "team-a", "role": "viewer"})
        row = {"session_id": self.sid, "title": "Demo review", "status": "recording"}
        presence = {"online": ["Seojin"], "editing": {self.sid: ["Seojin"]}, "editing_screens": {self.sid: []},
                    "people": [{"name": "Seojin", "sid": self.sid, "field": "memo",
                                "recording": {"sid": self.sid, "paused": False}}]}
        messages = ({"t": "session", "session": row}, {"t": "memo.line", "sid": self.sid, "text": SECRET},
                    {"t": "photos", "session_id": self.sid, "photos": []})
        for message in messages:
            self.assertIsNone(self.live_message("minho", message), message)
        self.administrator("minho")
        for message in messages:
            self.assertIsNone(self.live_message("yuna", message), message)
            self.assertEqual(self.live_message("minho", message), message)
        hello = {"t": "hello", "sessions": [row], "presence": presence}
        for message in (hello, {"t": "presence", "presence": presence}):
            raw = json.dumps(self.live_message("yuna", message))
            self.assertNotIn(self.sid, raw)
            self.assertNotIn("Demo review", raw)
            self.assertIn(self.sid, json.dumps(self.live_message("minho", message)))

    def test_the_owner_hears_of_a_new_meeting_before_it_can_be_looked_up(self):
        message = {"t": "session", "session": {"session_id": "example-unregistered", "owner": "seojin@example.com"}}
        self.assertEqual(self.live_message("seojin", message), message)
        self.assertIsNone(self.live_message("yuna", message))

    def socket_of(self, user):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET /api/meetings/ws HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                      f"X-Demo-User: {user}\r\n\r\n").encode())
        reader = sock.makefile("rb")
        self.addCleanup(reader.close)
        self.assertIn(b"101", reader.readline())
        while reader.readline() not in (b"\r\n", b""):
            pass

        def send(message):
            data = json.dumps(message).encode()
            head = bytes([0x81, 0x80 | len(data)]) if len(data) < 126 \
                else bytes([0x81, 0xFE]) + struct.pack(">H", len(data))
            mask = os.urandom(4)
            sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

        def receive():
            first, length = reader.read(2)
            if length == 126:
                length = struct.unpack(">H", reader.read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", reader.read(8))[0]
            data = reader.read(length)
            return json.loads(data) if first & 0x0F == 1 else {}

        def until(match):
            seen = []
            while True:
                seen.append(receive())
                if match(seen[-1]):
                    return seen

        return send, until

    def barrier(self, send, until):
        """Everything the server sent before answering an unreadable message."""
        send({"t": "edit.join", "sid": "example-unknown"})
        return until(lambda m: m.get("t") == "error" or m.get("sid") == "example-unknown")

    def test_live_editing_needs_edit_access_and_records_the_author(self):
        self.administrator("minho")
        for role, expected in (("viewer", []), ("editor", ["minho@example.com"])):
            self.grant({"group": "team-a", "role": role})
            send, until = self.socket_of("minho")
            send({"t": "edit.update", "sid": self.sid, "u": "eA=="})
            self.barrier(send, until)
            self.assertEqual(approval.load(self.root(), self.sid)["authors"].count("minho@example.com"),
                             len(expected), role)
        self.assertIn(("minho", "live/edit", "denied"), self.audit_events())
        self.assertIn(("minho", "live/edit", "allowed"), self.audit_events())

    def test_a_deletion_is_announced_only_to_accounts_that_could_view_the_meeting(self):
        self.join("minho")
        self.backend.job_store.update("example-access-job", stage="cancelled")
        screens = {user: self.socket_of(user) for user in ("minho", "outsider")}
        for _, until in screens.values():
            until(lambda m: m.get("t") == "hello")
        status, raw = self.request("seojin", "POST", "/api/meetings/delete",
                                   {"session_id": self.sid, "confirm_title": "Demo review"})
        self.assertEqual(status, 200, raw)
        screens["minho"][1](lambda m: m.get("t") == "session" and m["session"]["status"] == "deleted")
        self.assertNotIn(self.sid, json.dumps(self.barrier(*screens["outsider"])))

    def test_the_screens_server_check_counts_screens_without_naming_anyone(self):
        status, raw = self.request("outsider", "GET", "/api/meetings/live")
        data = json.loads(raw)
        self.assertEqual((status, sorted(data)), (200, ["editing", "ok", "screens"]), raw)

    def test_off_by_default_keeps_one_shared_workspace(self):
        with mock.patch.object(web, "_ACCESS", False):
            for user in (None, "outsider"):
                status, raw = self.request(user, "GET", f"/api/meetings/minutes/brief?session_id={self.sid}")
                self.assertEqual(status, 200, raw)
                self.assertEqual(self.listed(user)[0], [self.sid])


    def root(self):
        return self.backend.session_manager.base_dir

    def change(self, actor, role, **subject):
        return self.request(actor, "POST", "/api/meetings/access",
                            {"session_id": self.sid, "role": role, **subject})

    def audit_events(self):
        status, raw = self.request("admin", "GET", "/api/meetings/access/audit")
        self.assertEqual(status, 200, raw)
        self.assertNotIn(SECRET, raw)
        self.assertNotIn("Demo review", raw)
        return [(e["actor"].split("@")[0], e["action"], e["result"]) for e in json.loads(raw)["events"]]

    def test_a_title_in_an_old_session_id_reaches_no_admin_who_cannot_view_it(self):
        self.backend.session_manager.id_label = ""
        sid = self.backend.session_manager.create_session(
            title="Secret merger talks", owner="minho@example.com", owner_name="Minho").session_id
        self.assertIn("Secret_merger_talks", sid)

        def admin(method, path, body=None):
            status, raw = self.request("admin", method, path, body)
            self.assertNotIn("Secret", raw, path)
            return status, raw

        def row():
            status, raw = self.request("admin", "GET", "/api/meetings/access")
            self.assertEqual(status, 200, raw)
            return next(r for r in json.loads(raw)["meetings"] if r["owner"] == "minho@example.com")

        ref = row()["ref"]
        self.assertEqual(row()["session_id"], ref)
        self.assertNotIn("Secret", ref)
        self.assertEqual(self.request("seojin", "GET", f"/api/meetings/access?session_id={ref}")[0], 404)
        status, raw = admin("GET", f"/api/meetings/access?session_id={ref}")
        self.assertEqual((status, json.loads(raw)["session_id"]), (200, ref), raw)
        for role, grants in (("viewer", 1), (None, 0)):
            status, raw = admin("POST", "/api/meetings/access",
                                {"session_id": ref, "user": "minho@example.com", "role": role})
            self.assertEqual((status, json.loads(raw)["session_id"], len(json.loads(raw)["grants"])),
                             (200, ref, grants), raw)
        for path in sorted(web._ACCESS_GET - {"/api/meetings/ws", "/api/meetings/live"}):
            for query in ("", f"?session_id={ref}", f"?id={ref}", "?limit=10&q=merger", "?status=deleted"):
                admin("GET", path + query)
        status, raw = admin("GET", "/api/meetings/access/audit")
        self.assertIn(ref, [event.get("session_id") for event in json.loads(raw)["events"]])
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        stored = [e["session_id"] for e in access.read_audit(self.root(), month)[0] if e["action"] == "access/revoke"]
        self.assertEqual(stored, [sid])

        admin_grant = {"session_id": ref, "user": "admin@example.com"}
        self.assertEqual(admin("POST", "/api/meetings/access", {**admin_grant, "role": "viewer"})[0], 200)
        self.assertEqual((row()["session_id"], row()["ref"]), (sid, ref))
        status, raw = self.request("admin", "POST", "/api/meetings/access", {**admin_grant, "role": None})
        self.assertEqual(status, 200, raw)
        created = self.backend.session_manager.get_session(sid)
        created.status = "stopped"
        created._save_metadata()
        status, raw = self.request("minho", "POST", "/api/meetings/delete",
                                   {"session_id": sid, "confirm_title": "Secret merger talks"})
        self.assertEqual(status, 200, raw)
        for path in ("access", "access/audit", "sessions?status=deleted"):
            admin("GET", f"/api/meetings/{path}")

    def test_no_answer_to_a_grant_change_names_a_meeting_the_admin_cannot_view(self):
        manager = self.backend.session_manager
        manager.id_label = ""
        refs = {}
        for state in ("healthy", "damaged"):
            session = manager.create_session(title="Secret merger talks", owner=f"{state}@example.com",
                                             project_source="fixed", project_id="app-aaaaaaaaaaaa")
            self.assertIn("Secret_merger_talks", session.session_id)
            if state == "damaged":
                session.meta_path.write_text("{", encoding="utf-8")
                manager.sessions[session.session_id] = manager._load_session_dir(session.meta_path.parent)
            refs[state] = web._hidden_ref(session.session_id)
        access.change_projects(self.root(), lambda data: access.project_entry(data, "app-aaaaaaaaaaaa").update(
            label="Demo", members=["yuna@example.com"], removed={"removed@example.com": "2026-01-01T00:00:00+00:00"}))

        def change(state, role, **subject):
            status, raw = self.request("admin", "POST", "/api/meetings/access",
                                       {"session_id": refs[state], "role": role, **subject})
            self.assertNotIn("Secret", raw)
            return status, json.loads(raw)

        for state, granting in (("healthy", 200), ("damaged", 409)):
            for role in ("viewer", "editor", None):
                for subject in ({"user": "yuna@example.com"}, {"group": "team-a"}):
                    with self.subTest(state=state, role=role, subject=subject):
                        status, data = change(state, role, **subject)
                        if state == "healthy" and role and "group" in subject:
                            self.assertEqual(status, 403, data)
                            continue
                        self.assertEqual((status, data["session_id"]), (200 if role is None else granting, refs[state]))
                        if status == 409:
                            self.assertEqual(data["block"], "metadata-damaged")

        self.assertEqual(change("healthy", "viewer", user="removed@example.com")[0], 403)
        for broken, raised, expected in (("audit", OSError, 503), ("set_grant", OSError, 503),
                                         ("project_of", RuntimeError, 500)):
            with self.subTest(broken=broken), \
                    mock.patch.object(access, broken, side_effect=raised("Secret_merger_talks")):
                self.assertEqual(change("healthy", "viewer", user="yuna@example.com")[0], expected)

    def test_recorder_grants_and_revokes_and_both_are_logged(self):
        path = f"/api/meetings/minutes?session_id={self.sid}"
        self.assertEqual(self.change("seojin", "viewer", group="team-a")[0], 403)
        self.join("minho")
        self.assertEqual(self.change("seojin", "viewer", user="minho@example.com")[0], 200)
        self.assertEqual(self.request("minho", "GET", path)[0], 200)
        self.assertEqual(self.change("minho", "editor", user="minho@example.com")[0], 403)
        self.assertEqual(self.change("outsider", "viewer", user="outsider@example.com")[0], 404)
        self.assertEqual(self.change("seojin", None, user="minho@example.com")[0], 200)
        self.assertEqual(self.request("minho", "GET", path)[0], 404)
        events = self.audit_events()
        for event in (("seojin", "access/grant", "allowed"), ("minho", "access", "denied"),
                      ("outsider", "access", "denied"), ("seojin", "access/revoke", "allowed"),
                      ("minho", "minutes", "denied")):
            self.assertIn(event, events)

    def test_grant_requests_are_validated(self):
        for body in ({"role": "manage", "user": "a@example.com"}, {"user": "a@example.com"},
                     {"role": "viewer"}, {"role": "viewer", "user": "a@example.com", "group": "team-a"},
                     {"role": ["viewer"], "group": "team-a"}):
            status, raw = self.request("seojin", "POST", "/api/meetings/access", {"session_id": self.sid, **body})
            self.assertEqual(status, 400, (body, raw))

    def test_admin_reads_nothing_until_a_logged_self_grant(self):
        path = f"/api/meetings/minutes/brief?session_id={self.sid}"
        self.assertEqual(self.request("admin", "GET", path)[0], 404)
        status, raw = self.request("admin", "GET", "/api/meetings/access")
        self.assertEqual(status, 200, raw)
        self.assertIn(self.sid, raw)
        self.assertNotIn("Demo review", raw)
        self.assertEqual(self.change("admin", "viewer", user="admin@example.com")[0], 200)
        self.assertEqual(self.request("admin", "GET", path)[0], 200)
        self.assertIn(("admin", "access/grant", "allowed"), self.audit_events())
        self.assertIn(("admin", "minutes/brief", "allowed"), self.audit_events())

    def test_only_an_admin_reads_the_audit_log(self):
        self.assertEqual(self.request("seojin", "GET", "/api/meetings/access/audit")[0], 403)

    def test_no_grant_changes_without_a_record(self):
        self.join("minho")
        with mock.patch.object(access, "append_line", side_effect=OSError("synthetic full disk")):
            self.assertEqual(self.change("seojin", "viewer", user="minho@example.com")[0], 503)
        self.assertEqual(access.read_grants(self.root(), self.sid), [])

    def test_a_damaged_grants_file_is_not_overwritten(self):
        self.grant()
        path = Path(self.root()) / "_access" / f"{self.sid}.json"
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.change("seojin", "viewer", group="team-a")[0], 503)
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_access_routes_do_not_exist_with_access_control_off(self):
        with mock.patch.object(web, "_ACCESS", False):
            self.assertEqual(self.change("seojin", "viewer", group="team-a")[0], 404)
            self.assertEqual(self.request("seojin", "GET", "/api/meetings/access")[0], 404)

    def require_approval(self):
        patch = mock.patch.object(web, "_APPROVERS", frozenset({"approvers"}))
        patch.start()
        self.addCleanup(patch.stop)
        self.digest = hashlib.sha256(MINUTES.encode()).hexdigest()
        session = self.backend.session_manager.get_session(self.sid)
        session.meeting_date = "2026-12-22"
        session._save_metadata()
        meta = {"version": 1, "sha256": self.digest, "stage": "review_pending", "validation_errors": [],
                "needs_confirmation": [], "trace": {"review": {"of_version": 1}},
                "files": [{"name": "minutes.md", "kind": "main", "sha256": self.digest}]}
        minutes = Path(session.session_dir) / "minutes"
        (minutes / "v1" / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (minutes / "index.json").write_text(json.dumps({"current_version": 1, "versions": [meta]}),
                                            encoding="utf-8")
        self.backend.job_store.update("example-access-job", stage="cancelled")
        self.join("approver", "minho")

    def decide(self, user, decision="approved", **extra):
        return self.request(user, "POST", "/api/meetings/approval", {
            "session_id": self.sid, "version": 1, "sha256": self.digest, "decision": decision, **extra})

    def confirm(self):
        status, raw = self.request("seojin", "POST", "/api/meetings/minutes/confirm",
                                   {"session_id": self.sid, "version": 1, "confirmed": True})
        return status, json.loads(raw)

    def check_highlight_approval(self, index):
        self.require_approval()
        session = self.backend.session_manager.get_session(self.sid)
        path = session.session_dir / "transcription_bundle.json"
        fileio.write_session_text(path, json.dumps({"segments": [{"text": "일정 검토"}]}))
        route = "/api/meetings/transcript/highlight"
        for on in (True, False):
            status, raw = self.request("approver", "POST", route, {
                "session_id": self.sid, "index": index, "highlight": on})
            self.assertEqual(status, 200 if index == 0 else 400, raw)
        self.assertEqual(self.decide("approver")[0], 200)

    def test_private_highlight_does_not_make_an_approver_an_author(self):
        self.check_highlight_approval(0)

    def test_rejected_highlight_preserves_approval(self):
        self.check_highlight_approval(1)

    def test_confirming_waits_for_another_accounts_approval(self):
        self.require_approval()
        status, data = self.confirm()
        self.assertEqual((status, data.get("block")), (409, "approval-required"), data)
        for path in ("minutes", "minutes/download", "minutes/brief"):
            self.assertEqual(self.request("minho", "GET", f"/api/meetings/{path}?session_id={self.sid}")[0], 200)
        self.assertEqual(self.decide("seojin")[0], 403)
        self.assertEqual(self.decide("minho")[0], 403)
        self.assertEqual(self.decide("approver")[0], 200)
        status, data = self.confirm()
        self.assertEqual(status, 200, data)
        self.assertIn(("approver", "approval/approved", "allowed"), self.audit_events())

    def test_publishing_waits_for_approval_too(self):
        self.require_approval()
        publisher = mock.Mock(spec=["publish"])
        with mock.patch.object(web, "_PUBLISHER", publisher):
            status, raw = self.request("seojin", "POST", "/api/meetings/wiki/request",
                                       {"session_id": self.sid, "version": 1, "confirmed": True})
        self.assertEqual((status, json.loads(raw).get("block")), (409, "approval-required"), raw)
        publisher.publish.assert_not_called()

    def test_the_approval_record_names_people_and_never_shows_account_ids(self):
        self.require_approval()
        self.assertEqual(self.decide("approver")[0], 200)

        def approvers():
            status, raw = self.request("seojin", "GET", f"/api/meetings/approval?session_id={self.sid}")
            self.assertEqual(status, 200, raw)
            self.assertNotIn("approver@example.com", raw)
            return [item["approver"] for item in json.loads(raw)["decisions"]]

        self.assertEqual(approvers(), ["Approver"])
        with mock.patch.object(web, "_NAMES", lambda: {"approver@example.com": "New Name"}):
            self.assertEqual(approvers(), ["New Name"])
        record = approval._path(self.backend.session_manager.base_dir, self.sid)
        data = json.loads(record.read_text(encoding="utf-8"))
        del data["decisions"][0]["name"]
        record.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(approvers(), ["이름 없는 사용자"])

    def test_rejection_and_changed_text_block_again(self):
        self.require_approval()
        self.assertEqual(self.decide("approver")[0], 200)
        self.assertEqual(self.decide("approver", "rejected")[0], 400)
        self.assertEqual(self.decide("approver", "rejected", reason="Synthetic reason")[0], 200)
        self.assertEqual(self.confirm()[1]["approval"], "rejected")
        self.assertEqual(self.decide("approver")[0], 200)
        session = self.backend.session_manager.get_session(self.sid)
        (Path(session.session_dir) / "minutes" / "v1" / "minutes.md").write_text(MINUTES + "- more\n",
                                                                               encoding="utf-8")
        self.assertEqual(self.confirm()[1]["approval"], "pending")
        self.assertEqual(self.decide("approver")[0], 409)

    def test_an_approver_who_wrote_into_the_meeting_cannot_approve_it(self):
        self.require_approval()
        self.request("approver", "POST", "/api/meetings/memo", {"session_id": self.sid, "info_cas": {}})
        self.assertIn("approver@example.com", approval.load(self.root(), self.sid)["authors"])
        self.assertEqual(self.decide("approver")[0], 403)

    def test_without_approver_groups_confirming_is_unchanged(self):
        self.require_approval()
        with mock.patch.object(web, "_APPROVERS", frozenset()):
            status, data = self.confirm()
        self.assertEqual(status, 200, data)

    def upload_bytes(self, user, path, body, content_type="application/octet-stream"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", path, body=body, headers={
            "X-Requested-With": "XMLHttpRequest", "Content-Type": content_type, "X-Demo-User": user})
        response = conn.getresponse()
        data = response.read().decode("utf-8", "replace")
        conn.close()
        return response.status, data

    def record(self, user="seojin", **extra):
        status, raw = self.request(user, "POST", "/api/meetings/start",
                                   {"title": "Demo call", "time_zone": "Asia/Seoul", **extra})
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["session_id"]

    def test_sending_audio_or_stopping_a_recording_makes_an_author(self):
        self.require_approval()
        steps = {
            "chunk": lambda sid: self.upload_bytes(
                "approver", f"/api/meetings/chunk?session_id={sid}&seq=0", b"synthetic audio"),
            "stop": lambda sid: self.request("approver", "POST", "/api/meetings/stop",
                                             {"session_id": sid, "memo_text": "Synthetic memo"}),
        }
        for name, step in steps.items():
            sid = self.record()
            self.join("approver", sid=sid)
            status, raw = step(sid)
            self.assertEqual(status, 200, raw)
            self.assertIn("approver@example.com", approval.load(self.root(), sid)["authors"], name)

    def test_a_relay_item_does_not_reach_another_accounts_recording(self):
        item = {"relay": "cloud", "relay_item": "exampleitem1"}
        sid = self.record(**item)
        (Path(self.root()) / "_access").mkdir(exist_ok=True)
        (Path(self.root()) / "_access" / f"{sid}.json").write_text(
            json.dumps({"grants": [{"group": "team-a", "role": "viewer"}, {"group": "team-b", "role": "viewer"}]}),
            encoding="utf-8")
        self.administrator("minho")
        for user, refusal in (("outsider", 404), ("minho", 403), ("yuna", 404)):
            status, raw = self.request(user, "POST", "/api/meetings/start",
                                       {**item, "time_zone": "Asia/Seoul", "participants_text": "- Injected"})
            self.assertEqual(status, refusal, raw)
            self.assertNotIn(sid, raw)
        session = self.backend.session_manager.get_session(sid)
        for path in Path(session.session_dir).rglob("*"):
            if path.is_file():
                self.assertNotIn(b"Injected", path.read_bytes(), path.name)
        self.assertEqual(self.record(**item), sid)

    def test_a_session_id_does_not_carry_the_title(self):
        sid = self.prepare("seojin", "Secret merger of Example Corp")
        status, raw = self.request("admin", "GET", "/api/meetings/access")
        self.assertIn(sid, raw)
        self.assertNotIn("merger", raw)
        backup = self.record(title="Secret merger of Example Corp")
        status, raw = self.request("seojin", "POST", "/api/meetings/start",
                                   {"backup_of": backup, "time_zone": "Asia/Seoul"})
        self.assertEqual(status, 200, raw)
        self.assertNotIn("merger", json.loads(raw)["session_id"])
        self.assertNotEqual(json.loads(raw)["session_id"], backup)

    def test_local_paths_are_not_accepted_as_authoring_input(self):
        extra = {"extra_paths": [str(Path(self.root()) / self.sid / "minutes" / "v1" / "minutes.md")]}
        envelope = json.dumps({"audio_b64": base64.b64encode(b"synthetic").decode(), **extra}).encode()
        status, raw = self.upload_bytes("outsider", "/api/meetings/upload?title=Mine", envelope, "application/json")
        self.assertEqual(status, 400, raw)
        self.assertEqual(self.listed("outsider")[0], [])
        self.backend.job_store.update("example-access-job", stage="cancelled")
        status, raw = self.upload_bytes("seojin", "/api/meetings/upload?title=Audio", b"synthetic audio")
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session_id"]
        status, raw = self.request("seojin", "POST", "/api/meetings/transcribe", {"session_id": sid, **extra})
        self.assertEqual(status, 400, raw)
        self.assertFalse(self.backend.session_manager.get_session(sid).extra_paths_path.is_file())

    def test_only_an_admin_reads_or_confirms_the_cloud_erase_list(self):
        body = {"cloud_erase": True, "erased": ["exampleitem1"]}
        with mock.patch.object(self.backend, "cloud_erase_pending", return_value=["exampleitem1"]), \
                mock.patch.object(self.backend, "cloud_erase_ack") as ack:
            status, raw = self.request("seojin", "POST", "/api/meetings/relay-seen", body)
            self.assertEqual(status, 403, raw)
            self.assertNotIn("exampleitem1", raw)
            ack.assert_not_called()
            self.assertEqual(self.request("admin", "POST", "/api/meetings/relay-seen", body)[0], 200)
            ack.assert_called_once_with(["exampleitem1"])

    def test_reading_on_screen_and_refusals_are_logged(self):
        self.administrator("minho")
        self.grant({"group": "team-a", "role": "viewer"})
        for path in ("minutes", "compare", "session"):
            key = "id" if path == "session" else "session_id"
            for _ in range(2):
                self.assertEqual(self.request("minho", "GET", f"/api/meetings/{path}?{key}={self.sid}")[0], 200)
        self.assertEqual(self.request("outsider", "POST", "/api/meetings/discard", {"session_id": self.sid})[0], 404)
        self.request("seojin", "POST", "/api/meetings/info/undo", {"session_id": self.sid})
        events = self.audit_events()
        for path in ("minutes", "compare", "session"):
            self.assertEqual(events.count(("minho", path, "allowed")), 1, path)
        self.assertIn(("outsider", "discard", "denied"), events)
        self.assertIn(("seojin", "info/undo", "allowed"), events)

    def test_the_log_tells_adding_a_file_from_reading_and_removing_it(self):
        query = f"session_id={self.sid}&filename=note.txt"
        status, raw = self.upload_bytes("seojin", f"/api/meetings/attachment?{query}", b"synthetic")
        self.assertEqual(status, 200, raw)
        self.request("seojin", "GET", f"/api/meetings/attachment?{query}")
        self.request("seojin", "DELETE", "/api/meetings/attachment", {"session_id": self.sid, "filename": "note.txt"})
        actions = {action for _, action, _ in self.audit_events()}
        self.assertLessEqual({"attachment/upload", "attachment/download", "attachment/delete"}, actions)

    def test_an_editor_who_starts_a_prepared_recording_does_not_become_its_manager(self):
        self.adopt()
        self.assertEqual(self.change("minho", "viewer", user="outsider@example.com")[0], 403)
        self.assertEqual(self.change("seojin", "viewer", user="yuna@example.com")[0], 403)
        self.assertEqual(self.change("seojin", "viewer", user="minho@example.com")[0], 200)
        self.grant()
        status, raw = self.request("minho", "POST", "/api/meetings/stop", {"session_id": self.sid})
        self.assertNotIn(status, (403, 404), raw)
        self.assertIn(("minho", "start", "allowed"), self.audit_events())

    def test_unusual_characters_in_a_subject_do_not_damage_the_log(self):
        self.join("x\u2028y")
        self.assertEqual(self.change("seojin", "viewer", user="x\u2028y")[0], 200)
        self.assertEqual(self.change("seojin", "viewer", user="x\ud800y")[0], 400)
        self.assertEqual(self.audit_events(), [("seojin", "access/grant", "allowed")])

    def adopt(self, user="minho"):
        self.join(user)
        status, raw = self.request(user, "POST", "/api/meetings/start",
                                   {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul"})
        self.assertTrue(json.loads(raw).get("adopted"), raw)
        self.leave()

    def test_an_editor_cancels_the_recording_they_started(self):
        self.adopt()
        self.backend.job_store.update("example-access-job", stage="cancelled")
        session = self.backend.session_manager.get_session(self.sid)
        (Path(session.session_dir) / "minutes" / "index.json").unlink()
        session.minutes_current_version = None
        status, raw = self.request("minho", "POST", "/api/meetings/discard", {"session_id": self.sid})
        self.assertEqual(status, 404, raw)
        self.assertEqual(self.listed("seojin", "?status=deleted")[0], [])
        self.assertEqual(self.audit_events().count(("minho", "discard", "allowed")), 0)

    def test_the_preparer_can_take_access_back_from_the_recorder(self):
        self.adopt()
        path = f"/api/meetings/minutes?session_id={self.sid}"
        send, until = self.socket_of("minho")
        until(lambda m: m.get("t") == "hello")
        self.assertEqual(self.change("seojin", None, user="minho@example.com")[0], 200)
        self.assertEqual(self.request("minho", "GET", path)[0], 404)
        self.backend.session_manager.get_session(self.sid)._save_metadata()
        live.HUB.session_changed({"session_id": self.sid, "owner": "minho@example.com", "title": "Changed title"})
        self.assertNotIn("Changed title", json.dumps(self.barrier(send, until)))

    def test_every_file_download_is_logged(self):
        photos = mock.patch.object(web, "meeting_photos", mock.Mock(**{"photo_path.return_value": None}))
        photos.start()
        self.addCleanup(photos.stop)
        for name in ("a.txt", "b.txt"):
            status, raw = self.upload_bytes(
                "seojin", f"/api/meetings/attachment?session_id={self.sid}&filename={name}", b"synthetic")
            self.assertEqual(status, 200, raw)
        for name in ("a.txt", "b.txt", "a.txt"):
            self.request("seojin", "GET", f"/api/meetings/attachment?session_id={self.sid}&attachment_id={name}")
        for _ in range(2):
            self.request("seojin", "GET", f"/api/meetings/photo?photo=example.jpg&session_id={self.sid}")
        sid = self.uploaded()
        for _ in range(2):
            self.request("seojin", "GET", f"/api/meetings/audio?session_id={sid}")
        status, raw = self.request("admin", "GET", "/api/meetings/access/audit")
        events = json.loads(raw)["events"]
        count = {action: sum(e["action"] == action for e in events)
                 for action in ("attachment/download", "photo/download", "audio")}
        self.assertEqual(count, {"attachment/download": 3, "photo/download": 2, "audio": 2})
        files = [e.get("file") for e in events if e["action"] == "attachment/download"]
        self.assertEqual((len(set(files)), files[0] == files[2]), (2, True), files)
        self.assertNotIn("a.txt", raw)

    def uploaded(self, audio=b"synthetic audio " * 64):
        status, raw = self.upload_bytes("seojin", "/api/meetings/upload?title=Audio", audio)
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["session_id"]

    def test_an_open_screen_hears_of_its_accounts_new_meeting(self):
        send, until = self.socket_of("seojin")
        until(lambda m: m.get("t") == "hello")
        for extra in ({"prepare": True}, {}):
            sid = self.record(**extra)
            heard = [m for m in self.barrier(send, until) if m.get("t") == "session"]
            self.assertIn(sid, [m["session"]["session_id"] for m in heard], extra)

    def test_repeating_a_start_after_revocation_returns_nothing_about_the_meeting(self):
        self.join("minho")
        body = {"prepared_session_id": self.sid, "time_zone": "Asia/Seoul", "device_recording_key": "a" * 32,
                "device_principal": hashlib.sha256(ACCOUNTS["minho"]["id"].encode()).hexdigest()}
        status, raw = self.request("minho", "POST", "/api/meetings/start", body)
        self.assertEqual(status, 200, raw)
        self.assertEqual(self.change("seojin", None, user="minho@example.com")[0], 200)
        status, raw = self.request("minho", "POST", "/api/meetings/start", body)
        self.assertEqual(status, 404, raw)
        self.assertNotIn("Demo review", raw)

    def test_audio_requests_for_most_of_the_file_are_each_logged(self):
        sid = self.uploaded()
        url = f"/api/meetings/audio?session_id={sid}"

        def fetch(value):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", url, headers={"X-Demo-User": "seojin", "Range": value})
            response = conn.getresponse()
            response.read()
            conn.close()
            self.assertEqual(response.status, 206, value)

        for value in ("bytes=1-", "bytes=-1000", "bytes=1-", "bytes=10-20", "bytes=30-40"):
            fetch(value)
        self.assertEqual(self.audit_events().count(("seojin", "audio", "allowed")), 4)

    def access_view(self, user, query=""):
        status, raw = self.request(user, "GET", "/api/meetings/access" + query)
        return status, json.loads(raw), raw

    def test_the_access_screens_learn_who_prepared_a_meeting_and_who_is_asking(self):
        self.join("minho")
        status, raw = self.request("minho", "POST", "/api/meetings/start", {
            "prepared_session_id": self.sid, "time_zone": "Asia/Seoul", "relay": "cloud",
            "relay_item": "exampleitem1"})
        self.assertTrue(json.loads(raw).get("adopted"), raw)
        self.leave()
        preparer = {"id": "seojin@example.com", "name": "Seojin"}
        unprepared = self.record("yuna")
        for user, me in (("seojin", "seojin@example.com"), ("admin", "admin@example.com")):
            status, data, raw = self.access_view(user, f"?session_id={self.sid}")
            self.assertEqual((status, data["me"], data["owner"], data["prepared_by"]),
                             (200, me, "minho@example.com", preparer), raw)
            self.assertNotIn("exampleitem1", raw)
        status, data, raw = self.access_view("admin")
        self.assertEqual((status, data["me"]), (200, "admin@example.com"), raw)
        rows = {row["session_id"]: row["prepared_by"] for row in data["meetings"]}
        self.assertEqual(rows, {self.sid: preparer, unprepared: None})
        self.assertNotIn("exampleitem1", raw)
        for user in ("minho", "outsider"):
            for query in (f"?session_id={self.sid}", ""):
                status, data, raw = self.access_view(user, query)
                self.assertIn(status, (400, 403, 404), raw)
                self.assertNotIn("@example.com", raw)

    def test_personal_block_overrides_group_grants_and_recorder_edit(self):
        preparer = {"id": "seojin@example.com", "name": "Seojin"}
        recorder = ACCOUNTS["minho"]
        admin = ACCOUNTS["admin"]
        self.assertEqual(
            access.level(recorder, recorder["id"], preparer,
                         [{"group": "team-a", "role": "editor"},
                          {"user": recorder["id"], "role": "none"}]),
            access.NONE,
        )
        self.assertEqual(
            access.level(recorder, "seojin@example.com", preparer,
                         [{"group": "team-a", "role": "viewer"},
                          {"user": recorder["id"], "role": "editor"},
                          {"user": recorder["id"], "role": "none"}]),
            access.NONE,
        )
        with mock.patch.object(access, "ADMIN_LEVEL", access.VIEW), \
                mock.patch.object(access, "SIGNED_IN_LEVEL", access.VIEW):
            self.assertEqual(
                access.level(admin, "seojin@example.com", preparer,
                             [{"user": admin["id"], "role": "none"}], admin=True),
                access.NONE,
            )
        self.assertEqual(
            access.level(ACCOUNTS["seojin"], recorder["id"], preparer,
                         [{"user": "seojin@example.com", "role": "none"}]),
            access.MANAGE,
        )
        self.assertEqual(
            access.level(ACCOUNTS["seojin"], "seojin@example.com", {},
                         [{"user": "seojin@example.com", "role": "none"}]),
            access.MANAGE,
        )

    def test_blocked_account_loses_list_search_download_share_brief_and_live(self):
        self.adopt()
        save = {"session_id": self.sid, "brief": "Synthetic brief",
                "source_sha256": hashlib.sha256(MINUTES.encode("utf-8")).hexdigest()}
        self.assertEqual(self.request("seojin", "POST", "/api/meetings/minutes/share-brief", save)[0], 200)
        send, until = self.socket_of("minho")
        until(lambda m: m.get("t") == "hello")
        self.assertEqual(self.change("seojin", None, user="minho@example.com")[0], 200)
        self.join("minho")
        self.assertEqual(self.listed("minho"), ([], None))
        self.assertEqual(self.listed("minho", "?limit=10"), ([], 0))
        self.assertEqual(self.listed("minho", "?q=Demo&limit=10"), ([], 0))
        for path in (
            f"/api/meetings/minutes?session_id={self.sid}",
            f"/api/meetings/minutes/download?session_id={self.sid}",
            f"/api/meetings/minutes/brief?session_id={self.sid}",
            f"/api/meetings/minutes/share-brief?session_id={self.sid}",
        ):
            status, raw = self.request("minho", "GET", path)
            self.assertEqual(status, 404, (path, raw))
            self.assertNotIn(SECRET, raw, path)
            self.assertNotIn("Synthetic brief", raw, path)
        self.assertEqual(self.request("minho", "POST", "/api/meetings/minutes/share-brief", save)[0], 404)
        self.backend.session_manager.get_session(self.sid)._save_metadata()
        live.HUB.session_changed({"session_id": self.sid, "owner": "minho@example.com", "title": "Changed title"})
        self.assertNotIn("Changed title", json.dumps(self.barrier(send, until)))

    def test_blocked_approver_cannot_read_or_decide_approval(self):
        self.require_approval()
        self.grant({"group": "approvers", "role": "viewer"},
                   {"user": "approver@example.com", "role": "none"})
        status, raw = self.request("approver", "GET",
                                   f"/api/meetings/approval?session_id={self.sid}&version=1")
        self.assertEqual(status, 404, raw)
        status, raw = self.decide("approver")
        self.assertEqual(status, 404, raw)

    def test_manager_and_admin_control_survive_personal_none_entry(self):
        self.grant({"user": "seojin@example.com", "role": "none"},
                   {"user": "admin@example.com", "role": "none"},
                   {"group": "admins", "role": "viewer"})
        self.assertEqual(self.request("seojin", "GET", f"/api/meetings/minutes?session_id={self.sid}")[0], 200)
        self.join("minho")
        self.assertEqual(self.change("seojin", "viewer", user="minho@example.com")[0], 200)
        self.assertEqual(self.request("admin", "GET", f"/api/meetings/minutes?session_id={self.sid}")[0], 404)
        self.assertEqual(self.access_view("admin", f"?session_id={self.sid}")[0], 200)

    def test_blocked_recorder_cannot_discard_backup_recording(self):
        self.adopt()
        status, raw = self.request("minho", "POST", "/api/meetings/start",
                                   {"backup_of": self.sid, "time_zone": "Asia/Seoul"})
        self.assertEqual(status, 200, raw)
        backup_sid = json.loads(raw)["session_id"]
        self.assertIsNotNone(self.backend.backup_manager.get_session(backup_sid))
        self.assertEqual(self.change("seojin", None, user="minho@example.com")[0], 200)
        status, raw = self.request("minho", "POST", "/api/meetings/discard", {"session_id": backup_sid})
        self.assertEqual(status, 404, raw)
        self.assertIsNotNone(self.backend.backup_manager.get_session(backup_sid))

    def test_caption_stream_stops_accepting_pcm_after_personal_block(self):
        self.adopt()
        token = "a" * 32
        header = web._CAPTION_STREAM_HEADER
        frame1 = header.pack(0, 0) + b"\x00\x01" * 16
        frame2 = header.pack(1, 32) + b"\x00\x02" * 16
        raw_stream = bytearray()
        for frame in (frame1, frame2):
            mask = b"\x01\x02\x03\x04"
            raw_stream += bytes([0x82, 0x80 | len(frame)]) + mask + bytes(
                b ^ mask[i % 4] for i, b in enumerate(frame))
        sent = []
        allowed = [True]
        accepted = []

        class FakeReceiver:
            def bind_stream(self, session, principal, run, stream):
                return {"ok": True, "sample_rate": 16000}

            def accept(self, session, principal, run, seq, offset, sample_rate, pcm, *, stream):
                accepted.append(seq)
                allowed[0] = False
                return True, {"ok": True}

        conn = live.Conn(io.BytesIO(), ACCOUNTS["minho"])
        conn.level = lambda sid: access.EDIT if allowed[0] else access.NONE
        conn.send = lambda msg: sent.append(msg) or True
        handler = _Host.__new__(_Host)
        handler.rfile = io.BytesIO(bytes(raw_stream))
        with mock.patch.object(_Host, "_meet_caption_receiver", staticmethod(lambda backend: FakeReceiver())):
            try:
                handler._meet_caption_stream(self.backend, conn, {"sid": self.sid, "run": token})
            except EOFError:
                pass
        self.assertEqual(accepted, [0])
        self.assertEqual(sent[-1], {"t": "caption.ack", "seq": 1, "ok": False, "block": "caption-forbidden"})

    def test_live_scoped_blocks_unlisted_session_when_known_or_prepared_by_other(self):
        preparer = {"id": "seojin@example.com", "name": "Seojin"}
        message = {"t": "session", "session": {
            "session_id": "20261223_000000_prep",
            "owner": "minho@example.com",
            "prepared_by": preparer,
            "title": "Prepared meeting",
        }}
        self.assertIsNone(
            live.scoped(message, lambda sid: access.NONE, "minho@example.com", lambda sid: False)
        )
        trashed_or_revoked = {"t": "session", "session": {
            "session_id": self.sid,
            "owner": "minho@example.com",
            "title": "Revoked meeting",
        }}
        self.assertIsNone(
            live.scoped(trashed_or_revoked, lambda sid: access.NONE, "minho@example.com",
                        lambda sid: sid == self.sid)
        )

    def test_discard_hides_other_users_trashed_meeting(self):
        self.backend.job_store.update("example-access-job", stage="cancelled")
        status, raw = self.request("seojin", "POST", "/api/meetings/delete",
                                   {"session_id": self.sid, "confirm_title": "Demo review"})
        self.assertEqual(status, 200, raw)
        status, raw = self.request("outsider", "POST", "/api/meetings/discard", {"session_id": self.sid})
        self.assertEqual(status, 404, raw)
        self.assertIn(("outsider", "discard", "denied"), self.audit_events())
        status, raw = self.request("seojin", "POST", "/api/meetings/discard", {"session_id": self.sid})
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw).get("already"))


if __name__ == "__main__":
    unittest.main()
