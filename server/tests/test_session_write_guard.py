"""A session whose metadata.json cannot be restored is listed as damaged and never changed (#35).

Damaged sessions stay registered so people can see and recover them. That makes them reachable
from every write path, so the write paths share one lookup, `SessionManager.get_session_for_write`,
which raises `SessionDamagedError` before any file, job or chat record is touched. These tests keep
that structure honest:

- a source scan fails when code outside a short read-only allowlist looks sessions up without the
  write lookup, so a new write path cannot quietly use the read accessor;
- every POST/DELETE route of the meeting routes is enumerated from the source and must refuse a
  damaged session with 409 and leave the session folder and the job store byte-identical;
- every server method that changes a session refuses it too.
"""
from __future__ import annotations

import ast
import http.client
import json
import re
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote, urlparse, parse_qs

import realminute
from realminute import web
from realminute.recording import (
    DAMAGED_SESSION_ERROR,
    RecordingServer,
    SessionDamagedError,
    SessionManager,
)

SRC = Path(realminute.__file__).resolve().parent

# Functions allowed to look sessions up without the write lookup. Each one only reads, registers,
# or removes a session after the write lookup already accepted it. Adding a name here needs a reason.
READ_ONLY_LOOKUPS = {
    ("recording/manager.py", "SessionManager.__init__"): "creates the empty registry",
    ("recording/manager.py", "SessionManager._load_existing_sessions"): "registers sessions at startup",
    ("recording/manager.py", "SessionManager.create_session"): "picks a free id and registers a new session",
    ("recording/manager.py", "SessionManager.get_session"): "the read accessor itself",
    ("recording/manager.py", "SessionManager.get_session_for_write"): "the write lookup itself",
    ("recording/manager.py", "SessionManager.list_sessions"): "listing",
    ("recording/manager.py", "SessionManager.start_playback_backfill.run"):
        "writes only the derived playback copy, never session state",
    ("recording/manager.py", "SessionManager.search_sessions"): "listing",
    ("recording/manager.py", "SessionManager.facets"): "listing filters",
    ("recording/manager.py", "SessionManager.delete_session"): "unregisters after get_session_for_write",
    ("recording/manager.py", "SessionManager.restore_session"): "recovery from the trash registers the session",
    ("recording/manager.py", "SessionManager.sweep_empty_preparing"):
        "collects ids only; each candidate goes through get_session_for_write",
    ("recording/backups.py", "BackupManager.__init__"):
        "reads recovered backup entries; refresh_meeting looks up the parent with get_session_for_write",
    ("recording/server.py", "RecordingServer.check_all_audio"):
        "collects ids only; each candidate goes through get_session_for_write",
    ("pretranscribe.py", "PretranscribeWorker._step"):
        "collects ids only; each candidate goes through get_session_for_write",
    ("recording/server.py", "RecordingServer._mark_interrupted_authoring"): "startup cleanup, skips damaged",
    ("recording/server.py", "RecordingServer._release_stale_authoring"): "startup cleanup, skips damaged",
    ("solo.py", "SoloHandler._dispatch"): "browser sign-in sessions, not meetings",
    ("solo.py", "serve"): "creates the browser sign-in store, not meetings",
    ("solo_accounts.py", "active_work_reason"): "reads whether any meeting is recording",
    ("web.py", "MeetingsHandlerMixin._route_meetings_get"): "GET only",
    ("web.py", "MeetingsHandlerMixin._meet_session"): "uses the write lookup for anything but GET/HEAD",
    ("web.py", "MeetingsHandlerMixin._handle_meet_start"):
        "finds a device session id; binding and reuse follow get_session_for_write",
    ("web.py", "MeetingsHandlerMixin._meet_device_recovery_access"): "reads backup ownership for meeting detail",
    ("web.py", "MeetingsHandlerMixin._meet_job_payload"): "job status display",
    ("web.py", "MeetingsHandlerMixin._meet_can_record.can_record"):
        "reads recording status for the live channel",
    ("web.py", "MeetingsHandlerMixin._meet_upload_key_hit"):
        "dedupe lookup; adopting the session goes through _meet_session",
    ("web.py", "MeetingsHandlerMixin._handle_meet_upload"):
        "finds the session id of an upload key; the write goes through _meet_session",
    ("personal_devices.py", "PersonalDevices._recording_start_locked"):
        "finds a device session id; binding and reuse follow get_session_for_write",
    ("recording/server.py", "RecordingServer._cancel_ingest_job"):
        "resolves the registered object for owner-identity comparison only; mutations go through cancel_request gates",
    ("web.py", "MeetingsHandlerMixin._meet_ingest_exec_wiring"):
        "passes the read accessor as the owner-identity resolver; never mutates through it, writes go through _meet_session",
    ("recording/server.py", "RecordingServer.record_may_send"): "reads the saved record press",
    ("backup_service.py", "BackupService.purge"): "refuses to purge a meeting that is still registered",
    ("web.py", "MeetingsHandlerMixin._handle_meet_shared"): "GET only; serves the pinned shared version",
    ("web.py", "MeetingsHandlerMixin._handle_meet_unassigned_start"):
        "finds a device session id; binding and reuse follow get_session_for_write",
}


def read_lookup_sites():
    """(file, Class.function) of every use of `.get_session` or `.sessions` in the package."""
    sites = {}
    for path in sorted(SRC.rglob("*.py")):
        stack = []

        class Visitor(ast.NodeVisitor):
            def visit_ClassDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Attribute(self, node):
                if node.attr in ("get_session", "sessions"):
                    sites.setdefault((path.relative_to(SRC).as_posix(), ".".join(stack)), []).append(node.lineno)
                self.generic_visit(node)

        Visitor().visit(ast.parse(path.read_text(encoding="utf-8")))
    return sites


class ReadLookupScanTest(unittest.TestCase):
    def test_only_allowlisted_functions_bypass_the_write_lookup(self):
        sites = read_lookup_sites()
        unexpected = {k: v for k, v in sites.items() if k not in READ_ONLY_LOOKUPS}
        self.assertEqual(
            unexpected, {},
            "These functions look sessions up without SessionManager.get_session_for_write. "
            "Use it for anything that may change a session (#35), or add a read-only reason "
            "to READ_ONLY_LOOKUPS.")

    def test_allowlist_has_no_stale_entries(self):
        stale = set(READ_ONLY_LOOKUPS) - set(read_lookup_sites())
        self.assertEqual(stale, set())


def routes_in(func) -> set:
    import inspect
    return set(re.findall(r'path == "(/api/[^"]+)"', inspect.getsource(func)))


def get_routes_in(func) -> set:
    """Every /api/ path a GET dispatcher compares against, including `path in (...)` tuples."""
    import inspect
    src = inspect.getsource(func)
    found = set(re.findall(r'path == "(/api/[^"]+)"', src))
    for group in re.findall(r'path in \(([^)]*)\)', src):
        found |= set(re.findall(r'"(/api/[^"]+)"', group))
    return found


class DamagedFixture:
    """A synthetic meeting with audio, memo, attachment and an awaiting-answer job, then its
    metadata.json is truncated, as after a crash in the middle of a write."""

    JOB_ID = "job-damaged-demo"

    def make_damaged(self, base: Path) -> str:
        mgr = SessionManager(base_dir=base)
        s = mgr.create_session(title="Demo damaged meeting", project="Demo")
        s.append_chunk_checked(b"A" * 100, seq=0)
        s.save_memo_raw("original memo")
        s.attachments_dir.mkdir(parents=True, exist_ok=True)
        (s.attachments_dir / "agenda.txt").write_bytes(b"synthetic agenda")
        sid = s.session_dir.name
        from realminute.job import JobStore
        store = JobStore(base / "_jobs")
        store.create(self.JOB_ID, sid, "minutes", {"dry_run": False})
        store.update(self.JOB_ID, stage="awaiting_answer", result={
            "questions": [{"id": "q1", "question": "When was the meeting?"}],
            "pending_resume": {"opencode_session": "demo", "profile": {}, "meeting_meta": {}},
        })
        s.meta_path.write_text('{"session_id": "' + sid + '", "title": "Dem', encoding="utf-8")
        self.base = base
        self.sid = sid
        self.session_dir = s.session_dir
        self.at_corruption = self.session_files()
        return sid

    def session_files(self):
        return {p.relative_to(self.session_dir).as_posix(): p.read_bytes()
                for p in sorted(self.session_dir.rglob("*")) if p.is_file()}

    def assert_restart_left_folder_alone(self):
        """Startup recovery (job recovery, stale-authoring cleanup) must not touch the folder."""
        self.assertEqual(self.session_files(), self.at_corruption)

    def snapshot(self):
        files = {}
        for root in (self.session_dir, self.base / "_jobs"):
            for p in sorted(root.rglob("*")):
                if p.is_file() and p.name != ".submit.lock":
                    files[p.relative_to(self.base).as_posix()] = p.read_bytes()
        trash = self.base / "_trash"
        files["_trash"] = sorted(x.name for x in trash.iterdir()) if trash.is_dir() else []
        return files


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write(self, status, content_type: str, body: bytes, **_kw) -> None:  # host order
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(status, "application/json; charset=utf-8",
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _write_html(self, status, html: str, **_kw) -> None:
        self._write(status, "text/html; charset=utf-8", html.encode("utf-8"))

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        if self._route_meetings_get(parsed.path, parse_qs(parsed.query or ""), parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_POST(self):  # noqa: N802
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_DELETE(self):  # noqa: N802
        if self._route_meetings_delete(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


ANSWER = {"job_id": DamagedFixture.JOB_ID, "answers": [{"id": "q1", "answer": "Yesterday"}]}

# Every write route of the meetings API. None marks a route that never resolves an existing
# session; anything else is (query, body) that gets past input validation to the session lookup.
MEETINGS_ROUTES = {
    ("POST", "/api/meetings/caption-input/open"): ("", {"sample_rate": 16000}),
    ("POST", "/api/meetings/caption-input/frame"): (
        "run=" + "0" * 32 + "&seq=0&sample_offset=0&sample_rate=16000", b"\0\0"),
    ("POST", "/api/meetings/caption-input/close"): ("", {"run": "0" * 32}),
    ("POST", "/api/meetings/captions/snapshot"): ("", {"run": "0" * 32}),
    ("POST", "/api/meetings/captions/translation"): ("", {"run": "0" * 32, "target_language": "en"}),
    ("POST", "/api/meetings/start"): None,  # creates a new session
    ("POST", "/api/meetings/authoring-choices"): None,
    ("POST", "/api/meetings/reference-consent"): None,
    ("POST", "/api/meetings/hand"): ("", {"account": "example"}),
    ("POST", "/api/meetings/restore"): None,  # recovery from the trash; damaged sessions never get there
    ("POST", "/api/meetings/chunk"): ("seq=0", b"EVIL"),
    ("POST", "/api/meetings/upload"): ("", b"EVIL"),
    ("POST", "/api/meetings/attachment"): ("filename=x.txt", b"EVIL"),
    ("POST", "/api/meetings/photo"): ("filename=x.jpg", b"EVIL"),
    ("POST", "/api/meetings/photo/delete"): ("", {"photo_id": "x.jpg"}),
    ("POST", "/api/meetings/stop"): ("", {"duration_seconds": 5.0}),
    ("POST", "/api/meetings/stop-stalled"): ("", {}),
    ("POST", "/api/meetings/finalize-received"): ("", {}),
    ("POST", "/api/meetings/recovery/analyze"): ("track_id={sid}", b"EVIL"),
    ("POST", "/api/meetings/recovery/apply"): (
        "", {"track_id": "{sid}", "candidate_id": "0" * 32, "confirm": True}),
    ("POST", "/api/meetings/relay-seen"): ("", {"quiet_sec": 1}),
    ("POST", "/api/meetings/pause"): ("", {"paused": True}),
    ("POST", "/api/meetings/transcribe"): ("", {"memo_text": "overwrite"}),
    ("POST", "/api/meetings/trim"): ("", {"end_sec": 4.0}),
    ("POST", "/api/meetings/trim/suggest"): ("", {}),
    ("POST", "/api/meetings/answer"): ("", ANSWER),
    ("POST", "/api/meetings/questions/dismiss"): ("", {}),
    ("POST", "/api/meetings/revise"): ("", {"request_text": "Shorter please"}),
    ("POST", "/api/meetings/cancel"): ("", {}),
    ("POST", "/api/meetings/memo"): ("", {"memo_text": "overwrite"}),
    ("POST", "/api/meetings/hwpx/render"): ("", {"version": 1}),
    ("POST", "/api/meetings/wiki/request"): ("", {"version": 1}),
    ("POST", "/api/meetings/wiki/approve"): ("", {"version": 1}),
    ("POST", "/api/meetings/wiki/resume"): ("", {"version": 1}),
    ("POST", "/api/meetings/wiki/withdraw"): ("", {}),
    ("POST", "/api/meetings/review/resume"): ("", {"version": 1}),
    ("POST", "/api/meetings/minutes/edit"): ("", {"base_version": 1, "minutes": "# x"}),
    ("POST", "/api/meetings/minutes/share-brief"): ("", {"brief": "x", "source_sha256": "0" * 64}),
    ("POST", "/api/meetings/minutes/restore-shared"): ("", {}),
    ("POST", "/api/meetings/info/undo"): ("", {"change_id": "c1", "direction": "undo"}),
    ("POST", "/api/meetings/minutes/preview"): ("", {"minutes": "# x"}),
    ("POST", "/api/meetings/minutes/confirm"): ("", {"version": 1, "confirmed": True}),
    ("POST", "/api/meetings/delete"): ("", {"confirm_title": "Demo damaged meeting"}),
    ("POST", "/api/meetings/discard"): ("", {}),
    ("DELETE", "/api/meetings/attachment"): ("", {"attachment_id": "agenda.txt"}),
}

GET_QUERY = ("session_id={sid}&sid={sid}&job_id=" + DamagedFixture.JOB_ID
             + "&version=1&photo_id=x.jpg&filename=x.jpg&attachment_id=agenda.txt")


def get(port, path):
    """Any status is fine for a read; only the files matter. Some routes need host modules
    this minimal host lacks and drop the connection, which is fine too."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    except (http.client.HTTPException, OSError):
        return None
    finally:
        conn.close()


def request(port, method, path, body):
    headers = {"X-Requested-With": "XMLHttpRequest"}
    if isinstance(body, (bytes, bytearray)):
        data = bytes(body)
        headers["Content-Type"] = "application/octet-stream"
    else:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw.decode("utf-8"))
    except ValueError:
        return resp.status, {"raw": raw[:200]}


def build_request(sid, spec, json_needs_sid=True):
    query, body = spec
    encoded_sid = quote(sid)
    qs = f"session_id={encoded_sid}" + ("&" + query.replace("{sid}", encoded_sid) if query else "")
    if isinstance(body, dict) and "job_id" in body:
        return "", body
    if isinstance(body, dict):
        if body.get("track_id") == "{sid}":
            body = dict(body, track_id=sid)
        return "", dict(body, session_id=sid)
    return "?" + qs, body


class MeetingsRoutesRefuseDamagedTest(DamagedFixture, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.make_damaged(base)
        self.runner = mock.MagicMock(name="authoring_runner")
        # A fresh server over the folder is the restart that registers the damaged session.
        self.backend = RecordingServer("127.0.0.1", 0, base, bind=False,
                                       authoring_runner=self.runner)
        self.assertTrue(self.backend.session_manager.get_session(self.sid).metadata_damaged)
        self.assert_restart_left_folder_alone()
        self.assertEqual(self.backend.job_store.load(self.JOB_ID)["stage"], "awaiting_answer")
        self._saved = web._MEET_BACKEND
        web._MEET_BACKEND = self.backend
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        web._MEET_BACKEND = self._saved
        self.backend.job_runner.close(timeout=2)
        self.tmp.cleanup()

    def test_route_table_covers_every_write_route(self):
        # The write routes live in two tables that one dispatcher walks (web.py).
        found = ({("POST", p) for p in web._MEET_POST_ROUTES}
                 | {("DELETE", p) for p in web._MEET_DELETE_ROUTES})
        self.assertEqual(found, set(MEETINGS_ROUTES))

    def test_every_write_route_refuses_and_changes_nothing(self):
        before = self.snapshot()
        port = self.http.server_address[1]
        with mock.patch.object(self.backend.job_runner, "submit") as submit:
            for (method, path), spec in MEETINGS_ROUTES.items():
                if spec is None:
                    continue
                suffix, body = build_request(self.sid, spec)
                status, res = request(port, method, path + suffix, body)
                self.assertEqual(status, 409, (method, path, res))
                self.assertEqual(res.get("block"), "metadata-damaged", (method, path, res))
                self.assertEqual(self.snapshot(), before, (method, path))
        submit.assert_not_called()
        self.runner.assert_not_called()
        self.assertEqual(self.runner.method_calls, [])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.session_dir / "job.lock").exists())
        self.assertEqual(self.backend.job_store.load(self.JOB_ID)["stage"], "awaiting_answer")

    def test_answer_resume_refuses_without_lock_job_or_chat_change(self):
        """#70 review: /api/meetings/answer resumed an awaiting job of a damaged session."""
        before = self.snapshot()
        status, res = request(self.http.server_address[1], "POST", "/api/meetings/answer", ANSWER)
        self.assertEqual(status, 409, res)
        self.assertEqual(res["block"], "metadata-damaged")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.session_dir / "job.lock").exists())
        self.assertFalse((self.session_dir / "chat").exists())
        self.runner.assert_not_called()
        self.assertEqual(self.runner.method_calls, [])

    def test_every_read_route_leaves_the_session_alone(self):
        from realminute.web import MeetingsHandlerMixin
        routes = get_routes_in(MeetingsHandlerMixin._route_meetings_get)
        self.assertIn("/api/meetings/session", routes)
        before = self.snapshot()
        port = self.http.server_address[1]
        for path in sorted(routes):
            get(port, path + "?" + GET_QUERY.format(sid=quote(self.sid)))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.runner.method_calls, [])

    def test_reads_still_work(self):
        port = self.http.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/api/meetings/sessions")
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 200)
        listed = {s["session_id"]: s for s in data["sessions"]}
        self.assertTrue(listed[self.sid]["metadata_damaged"])


class ServerMethodsRefuseDamagedTest(DamagedFixture, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.make_damaged(Path(self.tmp.name))
        self.runner = mock.MagicMock(name="authoring_runner")
        self.server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name), bind=False,
                                      authoring_runner=self.runner)
        self.assert_restart_left_folder_alone()

    def tearDown(self):
        self.server.job_runner.close(timeout=2)
        self.tmp.cleanup()

    def test_write_lookup_raises_and_read_lookup_does_not(self):
        mgr = self.server.session_manager
        self.assertTrue(mgr.get_session(self.sid).metadata_damaged)
        with self.assertRaises(SessionDamagedError) as ctx:
            mgr.get_session_for_write(self.sid)
        self.assertEqual(ctx.exception.reply["block"], "metadata-damaged")
        self.assertIsNone(mgr.get_session_for_write("no-such-session"))

    def test_session_changing_methods_refuse(self):
        before = self.snapshot()
        calls = {
            "resume_minutes_job": lambda: self.server.resume_minutes_job(
                self.JOB_ID, ANSWER["answers"], background=True),
            "resume_minutes_job(foreground)": lambda: self.server.resume_minutes_job(
                self.JOB_ID, ANSWER["answers"]),
            "submit_revise_job": lambda: self.server.submit_revise_job(self.sid, "Shorter", 1),
            "submit_review_only_job": lambda: self.server.submit_review_only_job(self.sid, 1),
            "cancel_minutes_job": lambda: self.server.cancel_minutes_job(self.sid),
            "dismiss_minutes_questions": lambda: self.server.dismiss_minutes_questions(self.sid),
            "backfill_user_edit": lambda: self.server.backfill_user_edit(self.sid, 1, "# x"),
        }
        for name, call in calls.items():
            with self.subTest(name), self.assertRaises(SessionDamagedError):
                call()
        res = self.server.session_manager.delete_session(self.sid)
        self.assertEqual(res["block"], "metadata-damaged")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.session_dir / "job.lock").exists())
        self.assertEqual(self.runner.method_calls, [])

    def test_job_runners_fail_the_job_without_touching_the_session(self):
        before = self.snapshot()
        store = self.server.job_store
        runs = {
            "run_minutes_job": lambda j: self.server.run_minutes_job(j, self.sid, False, None, None),
            "run_revise_job": lambda j: self.server.run_revise_job(j, self.sid, "Shorter", 1),
            "run_review_only_job": lambda j: self.server.run_review_only_job(j, self.sid, 1, ""),
        }
        for i, (name, run) in enumerate(runs.items()):
            job_id = f"job-run-{i}"
            store.create(job_id, self.sid, "minutes", {})
            run(job_id)
            rec = store.load(job_id)
            self.assertEqual(rec["stage"], "failed", name)
            self.assertEqual(rec["error"], DAMAGED_SESSION_ERROR, name)
            store._path(job_id).unlink()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.runner.method_calls, [])


if __name__ == "__main__":
    unittest.main()
