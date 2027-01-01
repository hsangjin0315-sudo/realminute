"""Generated client requests against a real temporary receiver; no providers."""
from __future__ import annotations

import io
import json
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from itertools import product
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import conftest  # Synthetic host setup, also when invoked directly by the web suite.

from realminute import live, memo_lines, web
from realminute.recording import RecordingServer, SessionManager, store_optional_inputs
from test_trash_memo_restore import messages
from test_web import _Host


def info_values(body):
    assert set(body) == {"session_id", "info_cas"}, body
    assert all(set(entry) == {"value", "base", "write"} for entry in body["info_cas"].values()), body
    return {unit: entry["value"] for unit, entry in body["info_cas"].items()}


class DelayedMemoHost(_Host):
    def _meet_read_body(self, limit):
        held = False
        if self.path == "/api/meetings/memo":
            with self.server.capture_lock:
                held = self.server.remaining > 0
                if held:
                    self.server.remaining -= 1
        self.held_memo = held

        def wait():
            with self.server.capture_lock:
                self.server.arrivals += 1
                if self.server.arrivals == getattr(self.server, "expected", 2):
                    self.server.arrived.set()
            assert self.server.release.wait(15), "client never released the delayed request"

        if held and self.server.boundary == "body":
            wait()  # Keep the actual generated body unread across delete/restore/dismiss.
        raw = super()._meet_read_body(limit)
        if self.path == "/api/meetings/memo":
            with self.server.capture_lock:
                self.server.wire.append((raw, {k.lower(): v for k, v in self.headers.items()}, held))
        if held and self.server.boundary == "lookup":
            wait()  # The real decoder/session lookup still run after restoration.
        return raw

    def _write_json(self, status, payload):
        if getattr(self, "held_memo", False):
            with self.server.capture_lock:
                self.server.delayed_responses.append((int(status), payload))
                if len(self.server.delayed_responses) == getattr(self.server, "expected", 2):
                    self.server.settled.set()
        super()._write_json(status, payload)

    def do_POST(self):
        if not self.path.startswith("/__test__/"):
            return super().do_POST()
        action = self.path.rsplit("/", 1)[-1]
        body = self._meet_read_json()
        if action == "arrived":
            assert self.server.arrived.wait(15), "real savers did not reach the receiver"
        elif action == "release":
            self.server.release.set()
            assert self.server.settled.wait(15), "delayed requests did not finish"
        elif action == "restart":
            self.server.backend.session_manager = SessionManager(self.server.backend.recordings_dir)
        elif action == "disconnect":
            self.server.hub._drop(self.server.viewer)
        elif action == "notices":
            if body.get("legacy"):
                # Compatibility caller, deliberately without the optional revision.
                self.server.hub.session_removed(body["sid"])
            notices = [message for message in messages(self.server.stream)
                       if message.get("t") == "session" and message.get("session", {}).get("status") == "deleted"]
            return self._write_json(200, {"ok": True, "notices": notices})
        elif action == "frames":
            viewer, stream = self.server.viewer, self.server.stream
            if body.get("viewer") == "fresh":
                if not hasattr(self.server, "fresh_stream"):
                    self.server.fresh_stream = io.BytesIO()
                    self.server.fresh_viewer = live.Conn(self.server.fresh_stream, {"id": "fresh@example.com", "name": "Example fresh viewer"})
                viewer, stream = self.server.fresh_viewer, self.server.fresh_stream
            if viewer not in self.server.hub.conns:
                self.server.hub.conns.append(viewer)
            before = len(messages(stream))
            for frame in body["frames"]:
                self.server.frames.append(frame)
                self.server.hub.handle(viewer, frame)
            return self._write_json(200, {"ok": True, "frames": messages(stream)[before:]})
        self._write_json(200, {"ok": True})


def test_generated_note_writes_cannot_cross_a_restored_incarnation(tmp_path, boundary, how, kind):
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    session = backend.session_manager.create_session(
        title="Saved example title", agenda="Saved example agenda", meeting_purpose="research")
    session.status = "completed"
    session._save_metadata()
    memo_lines.merge_outside(session, [{"id": "b1", "text": "Saved example memo"}])
    store_optional_inputs(session, participants_text="Saved example participant")
    server = ThreadingHTTPServer(("127.0.0.1", 0), DelayedMemoHost)
    server.backend, server.boundary = backend, boundary
    server.capture_lock = threading.Lock()
    server.expected = server.remaining = 2
    server.arrivals = 0
    server.arrived, server.release, server.settled = (threading.Event() for _ in range(3))
    server.wire, server.delayed_responses, server.frames = [], [], []
    server.hub = live.Hub()
    server.stream = io.BytesIO()
    server.viewer = live.Conn(server.stream, {"id": "viewer@example.com", "name": "Example viewer"})

    def resolve(sid):
        current = backend.session_manager.get_session(sid)
        return (current.session_dir, 0, current.to_dict()) if current else None

    server.hub.resolve = resolve
    server.hub.conns.append(server.viewer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    client = Path(__file__).resolve().parents[2] / "apps/web/tests/note-incarnation.client.ts"
    try:
        with mock.patch.object(web, "_MEET_BACKEND", backend), mock.patch.object(live, "HUB", server.hub):
            thread.start()
            result = subprocess.run(
                ["node", "--experimental-strip-types", "--no-warnings", str(client),
                 f"http://127.0.0.1:{server.server_address[1]}", session.session_id, how, kind],
                capture_output=True, text=True, timeout=45)
            assert result.returncode == 0, result.stdout + result.stderr
            completed = json.loads(result.stdout)
            count = server.expected
            assert [status for status, _ in server.delayed_responses] == [412] * count
            assert all(data["block"] == "note-revision" for _, data in server.delayed_responses)
            held = [(json.loads(raw), headers) for raw, headers, delayed in server.wire if delayed]
            assert len(held) == count
            info = next(body for body, _ in held if "info_cas" in body)
            assert set(info) == {"session_id", "info_cas"}
            assert {unit: entry["value"] for unit, entry in info["info_cas"].items()} == {
                "title": "Discarded example title", "agenda": "Discarded example agenda\nExample next steps",
                "meeting_purpose": "progress", "participants": {"text": "Discarded example guest", "status": ""}}
            assert all("memo_blocks" not in body and "via" not in body for body, _ in held)
            held_memos = [body for body, _ in held if "memo_lines" in body]
            assert held_memos, "the discarded edit must reach the receiver as memo_lines ops"
            assert all(set(body) == {"session_id", "memo_lines"} for body in held_memos)
            assert any((op.get("value") or {}).get("text") == "Discarded example memo"
                        for body in held_memos for op in body["memo_lines"])
            assert all(headers["x-meeting-revision"] == "" for _, headers in held)
            accepted = [(json.loads(raw), headers) for raw, headers, delayed in server.wire if not delayed]
            assert len(accepted) == 2, "only explicit acceptance sends new information/memo writes"
            assert all(headers["x-meeting-revision"] == completed["revision"] for _, headers in accepted)
            assert next(body for body, _ in accepted if "info_cas" in body)["info_cas"]["title"]["value"] == "Accepted example title"
            accepted_memos = [body for body, _ in accepted if "memo_lines" in body]
            assert accepted_memos, "the explicit acceptance must publish memo_lines ops"
            assert all(set(body) == {"session_id", "memo_lines"} for body in accepted_memos)
            assert any((op.get("value") or {}).get("text") == "Accepted example memo"
                        for body in accepted_memos for op in body["memo_lines"])
            assert all("memo_blocks" not in body and "via" not in body for body, _ in accepted)
            reloaded = SessionManager(backend.recordings_dir).get_session(session.session_id)
            assert reloaded.note_revision == completed["revision"]
            assert reloaded.agenda == "Accepted example agenda\nExample next steps"
            assert reloaded.meeting_purpose == "progress"
            assert reloaded.participants_raw_path.read_text() == "Accepted example guest"
            blocks = json.loads(reloaded.memo_blocks_path.read_text())
            assert any(block.get("text") == "Saved example memo" for block in blocks), "the saved row is preserved, not overwritten"
            assert blocks[0].get("text") == "Saved example memo", "append-only: the first row keeps the saved text"
            assert any(block.get("text") == "Accepted example memo" for block in blocks)
            accepted_ids = [block.get("id") for block in blocks if block.get("text") == "Accepted example memo"]
            assert accepted_ids and all(line_id != "b1" for line_id in accepted_ids), "the accepted text gets a fresh row id"
            lines = memo_lines.read_lines(reloaded)["memo_lines"]
            assert any(line.get("value", {}).get("text") == "Saved example memo" for line in lines)
            assert any(line.get("value", {}).get("text") == "Accepted example memo" for line in lines)
            assert all(line.get("id") != "b1" for line in lines if line.get("value", {}).get("text") == "Accepted example memo")
            if kind == "room":
                assert not [frame for frame in server.frames if str(frame.get("t", "")).startswith("edit.")], "room transport retired: LCAS saves over HTTP CAS, the room matrix entry is kept for user behavior"
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        backend.job_runner.close(timeout=2)


@contextmanager
def lifecycle_receiver(tmp_path, mode):
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    session = backend.session_manager.create_session(
        title="Saved example title", agenda="Saved example agenda", meeting_purpose="research",
        status="completed" if mode in ("reconnect", "notice") else "preparing")
    # create_session ignores `status` for this fixture, and a session that is still `recording`
    # cannot be deleted from another screen anymore (#473): set the intended status explicitly.
    session.status = "completed" if mode in ("reconnect", "notice") else "preparing"
    session._save_metadata()
    memo_lines.merge_outside(session, [{"id": "b1", "text": "Saved example memo"}])
    store_optional_inputs(session, participants_text="Saved example participant")
    server = ThreadingHTTPServer(("127.0.0.1", 0), DelayedMemoHost)
    server.backend, server.boundary = backend, "body"
    server.capture_lock = threading.Lock()
    server.remaining, server.arrivals = (2 if mode in ("device-stale", "device-detached") else 0), 0
    if mode == "device-detached":
        server.expected = server.remaining = 3
    server.arrived, server.release, server.settled = (threading.Event() for _ in range(3))
    server.wire, server.delayed_responses, server.frames = [], [], []
    server.hub, server.stream = live.Hub(), io.BytesIO()
    server.viewer = live.Conn(server.stream, {"id": "device@example.com", "name": "Example device"})

    def resolve(sid):
        current = backend.session_manager.get_session(sid)
        return (current.session_dir, 0, current.to_dict()) if current else None

    server.hub.resolve = resolve
    server.hub.conns.append(server.viewer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        with mock.patch.object(web, "_MEET_BACKEND", backend), mock.patch.object(live, "HUB", server.hub):
            thread.start()
            if mode in ("device", "device-draft"):
                assert backend.session_manager.delete_session(session.session_id)["ok"]
                assert backend.session_manager.restore_session(session.session_id)["ok"]
            yield server, session
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        backend.job_runner.close(timeout=2)


def test_reconnect_and_device_writers_use_their_opened_incarnation(tmp_path, mode, kind):
    with lifecycle_receiver(tmp_path, mode) as (server, session):
        client = Path(__file__).resolve().parents[2] / "apps/web/tests/note-lifecycle.client.ts"
        result = subprocess.run(
            ["node", "--experimental-strip-types", "--no-warnings", str(client),
             f"http://127.0.0.1:{server.server_address[1]}", session.session_id, mode, kind],
            capture_output=True, text=True, timeout=45)
        assert result.returncode == 0, result.stdout + result.stderr
        completed = json.loads(result.stdout)
        writes = [(json.loads(raw), headers, held) for raw, headers, held in server.wire]
        if mode != "device-draft" or kind == "accept":
            assert writes, "production writers must reach the real receiver"
        reloaded = SessionManager(server.backend.recordings_dir).get_session(session.session_id)
        blocks = json.loads(reloaded.memo_blocks_path.read_text())
        if mode == "reconnect":
            assert not [frame for frame in server.frames if str(frame.get("t", "")).startswith("edit.")], "room transport retired: LCAS reconnects over HTTP CAS"
            stale = [(body, headers) for body, headers, _ in writes if headers.get("x-meeting-revision") != completed["revision"]]
            assert stale, "the captured old revision must reach the real receiver before the fresh copy"
            assert any("memo_lines" in body for body, _ in stale), "the stale memo_lines attempt is visible"
            assert any((op.get("value") or {}).get("text") == "Unaccepted example reconnect draft"
                        for body, _ in stale if "memo_lines" in body for op in body["memo_lines"])
            fresh_writes = [(body, headers) for body, headers, _ in writes if headers.get("x-meeting-revision") == completed["revision"]]
            assert fresh_writes, "the freshly opened writer must save through HTTP CAS"
            assert any((op.get("value") or {}).get("text") == "Saved example memo with fresh edit"
                        for body, _ in fresh_writes if "memo_lines" in body for op in body["memo_lines"])
            assert all("memo_blocks" not in body for body, _, _ in writes)
            lines = memo_lines.read_lines(reloaded)["memo_lines"]
            assert any(line.get("value", {}).get("text") == "Saved example memo with fresh edit" for line in lines)
            if kind == "accept":
                assert any(line.get("value", {}).get("text") == "Unaccepted example reconnect draft" for line in lines), "the explicit choice persists"
            else:
                assert not any(line.get("value", {}).get("text") == "Unaccepted example reconnect draft" for line in lines), "dismissing leaves the fresh copy"
        elif mode == "device":
            assert len(writes) >= 4, "preparing and recording each save information and memo"
            assert all(headers["x-meeting-revision"] == completed["revision"] for _, headers, _ in writes)
            assert reloaded.note_revision == completed["revision"]
            assert reloaded.title == "Editable example recording title"
            assert reloaded.agenda == "Editable example prepared agenda"
            assert reloaded.meeting_purpose == "progress"
            assert reloaded.participants_raw_path.read_text() == "Editable example guest"
            assert any((op.get("value") or {}).get("text") == "Editable example recording memo"
                        for body, _, _ in writes if "memo_lines" in body for op in body["memo_lines"])
            assert any(block.get("text") == "Editable example recording memo" for block in blocks)
            assert not [frame for frame in server.frames if str(frame.get("t", "")).startswith("edit.")], "room transport retired: device adoption stays on HTTP CAS"
        elif mode == "device-stale":
            assert len(writes) == 2, "retired device requests never retry or get new revisions"
            assert [status for status, _ in server.delayed_responses] == [412, 412]
            assert all(headers["x-meeting-revision"] == completed["revision"] == "" for _, headers, _ in writes)
            assert reloaded.note_revision != completed["revision"]
            assert reloaded.title == "Saved example title"
            assert blocks[0]["text"] == "Saved example memo"
            assert any("memo_lines" in body for body, _, _ in writes), "the retired memo_lines attempt is visible"
            assert any((op.get("value") or {}).get("text") == "Retired example device memo"
                        for body, _, _ in writes if "memo_lines" in body for op in body["memo_lines"])
        else:
            assert all(headers["x-meeting-revision"] == completed["revision"] for _, headers, _ in writes)
            assert reloaded.title == ("Retained example closed-page title" if kind == "accept" else "Saved example title")
            if kind == "accept":
                assert any(block.get("text") == "Retained example closed-page memo" for block in blocks)
            else:
                assert all(block.get("text") != "Retained example closed-page memo" for block in blocks)
                assert blocks[0]["text"] == "Saved example memo"
            assert len(writes) == (2 if kind == "accept" else 0), "only explicit acceptance can publish the old local draft"


class GeneratedWireContract(unittest.TestCase):
    def test_actual_deletion_notices_keep_their_incarnation_across_restore(self):
        cases = [(phase, choice, contract) for phase, choice, contract in product(
            ("restored", "inputs"), ("accept", "dismiss"), ("versioned", "legacy"))]
        cases += [("second", "dismiss", "versioned"), ("second", "dismiss", "legacy")]
        cases += [("device", "dismiss", "versioned"), ("device", "dismiss", "legacy")]
        cases += [("reopened", choice, "versioned") for choice in ("accept", "dismiss")]
        cases += [("prefetched", choice, "versioned") for choice in ("accept", "dismiss")]
        for phase, choice, contract in cases:
            with self.subTest(phase=phase, choice=choice, contract=contract), tempfile.TemporaryDirectory() as tmp:
                mode = "notice-device" if phase == "device" else "notice"
                with lifecycle_receiver(Path(tmp), mode) as (server, session):
                    client = Path(__file__).resolve().parents[2] / "apps/web/tests/note-lifecycle.client.ts"
                    result = subprocess.run(
                        ["node", "--experimental-strip-types", "--no-warnings", str(client),
                         f"http://127.0.0.1:{server.server_address[1]}", session.session_id,
                         mode, f"{phase}:{choice}:{contract}"],
                        capture_output=True, text=True, timeout=45)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    completed = json.loads(result.stdout)
                    notices = [message["session"] for message in messages(server.stream)
                               if message.get("t") == "session" and message.get("session", {}).get("status") == "deleted"]
                    versioned = [notice for notice in notices if "note_revision" in notice]
                    self.assertEqual(versioned[0]["note_revision"], "")
                    self.assertEqual(versioned[1]["note_revision"], completed["deleted_revision"])
                    if contract == "legacy":
                        self.assertTrue(any("note_revision" not in notice for notice in notices))
                    reloaded = SessionManager(server.backend.recordings_dir).get_session(session.session_id)
                    self.assertEqual(reloaded.title, completed["title"])
                    self.assertEqual(reloaded.agenda, "Editable example agenda\nExample next steps")
                    self.assertEqual(reloaded.meeting_purpose, "cooperation")
                    self.assertEqual(reloaded.participants_raw_path.read_text(), "Editable example guest")
                    blocks = json.loads(reloaded.memo_blocks_path.read_text())
                    self.assertTrue(any(block.get("text") == "Editable example notice memo" for block in blocks),
                                     "the explicit future edit reaches the server blocks")
                    lines = memo_lines.read_lines(reloaded)["memo_lines"]
                    self.assertTrue(any(line.get("value", {}).get("text") == "Editable example notice memo" for line in lines),
                                     "the explicit future edit reaches the server lines")
                    writes = [(json.loads(raw), headers) for raw, headers, _ in server.wire]
                    self.assertEqual(len(writes), 4 if choice == "accept" else 2)
                    self.assertTrue(all(headers["x-meeting-revision"] == completed["write_revision"] for _, headers in writes))
                    info = next(body for body, _ in reversed(writes) if "info_cas" in body)
                    self.assertEqual(info["session_id"], session.session_id)
                    self.assertEqual(info_values(info), {"title": completed["title"],
                        "agenda": "Editable example agenda\nExample next steps", "meeting_purpose": "cooperation",
                        "participants": {"text": "Editable example guest", "status": ""}})
                    self.assertTrue(all(set(body) == {"session_id", "memo_lines"} for body, _ in writes if "memo_lines" in body),
                                    "memo writes carry ops and no longer carry meeting information")
                    self.assertTrue(all("memo_blocks" not in body for body, _ in writes))
                    if phase in ("reopened", "prefetched"):
                        other = SessionManager(server.backend.recordings_dir).get_session(completed["other_sid"])
                        self.assertEqual(other.title, "Other example title")
                        self.assertTrue(all(body["session_id"] == session.session_id for body, _ in writes))

    def test_detached_device_rejections_cannot_freeze_a_restored_past_note(self):
        for boundary, writer, choice in product(("404", "412", "active"), ("direct", "room"), ("accept", "dismiss")):
            status = 404 if boundary == "404" else 412
            with self.subTest(boundary=boundary, writer=writer, choice=choice), tempfile.TemporaryDirectory() as tmp:
                with lifecycle_receiver(Path(tmp), "device-detached") as (server, session):
                    server.remaining = server.expected = 2
                    client = Path(__file__).resolve().parents[2] / "apps/web/tests/note-lifecycle.client.ts"
                    result = subprocess.run(
                        ["node", "--experimental-strip-types", "--no-warnings", str(client),
                         f"http://127.0.0.1:{server.server_address[1]}", session.session_id,
                         "device-detached", f"{boundary}:{writer}:{choice}"],
                        capture_output=True, text=True, timeout=45)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    revision = json.loads(result.stdout)["revision"]
                    expected_held = 2
                    self.assertEqual([code for code, _ in server.delayed_responses], [status] * expected_held)
                    held = [(json.loads(raw), headers) for raw, headers, delayed in server.wire if delayed]
                    self.assertEqual(len(held), expected_held)
                    self.assertTrue(all(headers["x-meeting-revision"] == "" for _, headers in held))
                    self.assertEqual(info_values(next(body for body, _ in held if "info_cas" in body)), {
                        "title": "Pending example title", "agenda": "Pending example agenda\nExample next steps",
                        "meeting_purpose": "progress", "participants": {"text": "Pending example guest", "status": ""}})
                    old_revision = [(json.loads(raw), headers) for raw, headers, _ in server.wire
                                    if headers.get("x-meeting-revision") == ""]
                    self.assertFalse(any(info_values(body).get("title") == "Latest example title"
                                         for body, _ in old_revision if "info_cas" in body),
                                     "a retired departure must not cross the restored incarnation")
                    held_memos = [body for body, _ in held if "memo_lines" in body]
                    self.assertTrue(held_memos, "the pending device memo must reach the receiver as memo_lines ops")
                    self.assertTrue(any((op.get("value") or {}).get("text") == "Pending example device memo"
                                        for body in held_memos for op in body["memo_lines"]))
                    self.assertTrue(all("memo_blocks" not in body for body, _ in held))
                    accepted = [(json.loads(raw), headers) for raw, headers, delayed in server.wire if not delayed]
                    self.assertEqual(len(accepted), 4 if choice == "accept" else 2)
                    self.assertTrue(all(headers["x-meeting-revision"] == revision for _, headers in accepted))
                    information = [body for body, _ in accepted if "info_cas" in body]
                    memos = [body for body, _ in accepted if "memo_lines" in body]
                    self.assertTrue(memos, "future saves must publish memo_lines ops")
                    self.assertTrue(all(set(body) == {"session_id", "memo_lines"} for body in memos))
                    if choice == "accept":
                        self.assertEqual(info_values(information[0]), {
                            "title": "Latest example title", "agenda": "Latest example agenda\nExample next steps",
                            "meeting_purpose": "progress", "participants": {"text": "Latest example guest", "status": ""}})
                        self.assertTrue(any((op.get("value") or {}).get("text") == "Latest example device memo"
                                            for body in memos for op in body["memo_lines"]))
                    self.assertEqual(info_values(information[-1]), {
                        "title": "Editable example title", "agenda": "Editable example agenda\nExample next steps",
                        "meeting_purpose": "cooperation", "participants": {"text": "Editable example guest", "status": ""}})
                    self.assertTrue(any((op.get("value") or {}).get("text") == "Editable example restored memo"
                                        for body in memos for op in body["memo_lines"]))
                    reloaded = SessionManager(server.backend.recordings_dir).get_session(session.session_id)
                    self.assertEqual(reloaded.note_revision, revision)
                    self.assertEqual(reloaded.title, "Editable example title")
                    self.assertEqual(reloaded.agenda, "Editable example agenda\nExample next steps")
                    self.assertEqual(reloaded.meeting_purpose, "cooperation")
                    self.assertEqual(reloaded.participants_raw_path.read_text(), "Editable example guest")
                    reloaded_blocks = json.loads(reloaded.memo_blocks_path.read_text())
                    self.assertTrue(any(block.get("text") == "Editable example restored memo" for block in reloaded_blocks))
                    reloaded_lines = memo_lines.read_lines(reloaded)["memo_lines"]
                    self.assertTrue(any(line.get("value", {}).get("text") == "Editable example restored memo" for line in reloaded_lines))

    def test_all_original_receiver_interleavings(self):
        for boundary, how, kind in product(("body", "lookup"), ("local", "peer"), ("direct", "room")):
            with self.subTest(boundary=boundary, how=how, kind=kind), tempfile.TemporaryDirectory() as tmp:
                test_generated_note_writes_cannot_cross_a_restored_incarnation(Path(tmp), boundary, how, kind)

    def test_all_reconnect_and_device_interleavings(self):
        for mode, kind in (
            ("reconnect", "accept"), ("reconnect", "dismiss"),
            ("device", "direct"), ("device", "room"),
            ("device-stale", "direct"), ("device-stale", "room"),
            ("device-draft", "accept"), ("device-draft", "dismiss"),
        ):
            with self.subTest(mode=mode, kind=kind), tempfile.TemporaryDirectory() as tmp:
                test_reconnect_and_device_writers_use_their_opened_incarnation(Path(tmp), mode, kind)


if __name__ == "__main__":
    unittest.main()
