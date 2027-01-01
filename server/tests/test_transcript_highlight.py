from __future__ import annotations

import itertools
import json
import threading
import unittest
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import http.client

from realminute import fileio, live, web
from realminute.recording import RecordingServer
from test_web import _Host

ACCOUNTS = {
    "owner": {"id": "owner@example.com", "name": "Owner", "groups": ["team-a"]},
    "editor": {"id": "editor@example.com", "name": "Editor", "groups": ["admins"]},
    "viewer": {"id": "viewer@example.com", "name": "Viewer", "groups": ["admins"]},
    "outsider": {"id": "outsider@example.com", "name": "Outsider"},
    "guest": {"id": "guest@example.com", "name": "Guest", "groups": ["guest"]},
}
SEGMENTS = [
    {"speaker": "spk_1", "start_sec": 0, "end_sec": 3, "text": "첫 문장"},
    {"speaker": "spk_2", "start_sec": 3, "end_sec": 6, "text": "둘째 문장"},
    {"speaker": "spk_1", "start_sec": 6, "end_sec": 9, "text": "셋째 문장"},
]
HIGHLIGHT_ROUTE = "/api/meetings/transcript/highlight"


def write_bundle(session, segments=SEGMENTS):
    path = Path(session.session_dir) / "transcription_bundle.json"
    fileio.require_session_folders(path, create=True)
    fileio.write_session_text(path, json.dumps({"segments": segments}, ensure_ascii=False))


class HighlightHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.object(live, "HUB", live.Hub()))
        self.backend = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "recordings", bind=False)
        patches = {
            "_MEET_BACKEND": self.backend,
            "_ACCESS": True,
            "_PUBLISHER": None,
            "_AUTO_PUBLISH": False,
            "_ACCESS_ADMINS": frozenset({"admins"}),
            "_APPROVERS": frozenset(),
            "_IDENTITY": lambda handler: ACCOUNTS.get(handler.headers.get("X-Demo-User")),
        }
        for name, value in patches.items():
            patch = mock.patch.object(web, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        status, raw = self.request("owner", "POST", "/api/meetings/start",
                                   {"prepare": True, "title": "Synthetic highlight meeting", "time_zone": "Asia/Seoul"})
        self.assertEqual(status, HTTPStatus.OK, raw)
        self.sid = json.loads(raw)["session_id"]
        self.session = self.backend.session_manager.get_session(self.sid)
        write_bundle(self.session)
        self.grant({"user": ACCOUNTS["editor"]["id"], "role": "editor"},
                   {"user": ACCOUNTS["viewer"]["id"], "role": "viewer"})

    def request(self, user, method, path, body=None, *, xhr=True):
        headers = {"Content-Type": "application/json"}
        if xhr:
            headers["X-Requested-With"] = "XMLHttpRequest"
        if user:
            headers["X-Demo-User"] = user
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=headers)
        response = conn.getresponse()
        data = response.read().decode("utf-8", "replace")
        status = response.status
        conn.close()
        return status, data

    def grant(self, *grants):
        folder = Path(self.backend.session_manager.base_dir) / "_access"
        folder.mkdir(exist_ok=True)
        (folder / f"{self.sid}.json").write_text(json.dumps({"grants": list(grants)}), encoding="utf-8")

    def post_highlight(self, user, index, on=True, **kwargs):
        return self.request(user, "POST", HIGHLIGHT_ROUTE,
                            {"session_id": self.sid, "index": index, "highlight": on}, **kwargs)

    def highlights(self, user="owner"):
        status, raw = self.request(user, "GET", f"/api/meetings/transcript/segments?session_id={self.sid}")
        self.assertEqual(status, HTTPStatus.OK, raw)
        return json.loads(raw)["highlights"]


class ManualHighlightDecisionTest(HighlightHarness):
    def test_writers_and_index_boundaries_for_every_combination(self):
        writers = {"owner", "editor"}
        held = {user: set() for user in writers}
        cases = list(itertools.product(
            ("owner", "editor", "viewer", "outsider", "guest", None),
            (True, False),
            (0, 2, -1, 3, "0", True, 10**9),
        ))
        for user, on, index in cases:
            with self.subTest(user=user, on=on, index=index):
                allowed = user in writers and isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(SEGMENTS)
                status, raw = self.post_highlight(user, index, on)
                if allowed:
                    self.assertEqual(status, HTTPStatus.OK, raw)
                    data = json.loads(raw)
                    self.assertTrue(data["ok"])
                    self.assertEqual(data["index"], index)
                    self.assertEqual(data["highlight"], on)
                    if on:
                        held[user].add(index)
                    else:
                        held[user].discard(index)
                    self.assertEqual(data["highlights"], sorted(held[user]))
                else:
                    self.assertGreaterEqual(status, HTTPStatus.BAD_REQUEST, raw)
                    self.assertFalse(json.loads(raw)["ok"])
                for account in writers:
                    self.assertEqual(self.highlights(account), sorted(held[account]))

    def test_manual_mark_unmark_reload_and_account_isolation(self):
        self.assertEqual(self.highlights("owner"), [], "no automatic selection before a person marks anything")
        status, raw = self.post_highlight("owner", 1, True)
        self.assertEqual(status, HTTPStatus.OK, raw)
        self.assertEqual(json.loads(raw)["highlights"], [1])
        self.assertEqual(self.post_highlight("owner", 1, True)[0], HTTPStatus.OK, "mark is idempotent")
        self.assertEqual(self.post_highlight("owner", 0, True)[0], HTTPStatus.OK)
        self.assertEqual(self.highlights("owner"), [0, 1], "re-read after reload keeps saved marks")
        self.assertEqual(self.highlights("editor"), [], "another account does not see owner marks")
        self.assertEqual(self.post_highlight("editor", 2, True)[0], HTTPStatus.OK)
        self.assertEqual(self.highlights("editor"), [2])
        self.assertEqual(self.highlights("owner"), [0, 1], "owner marks survive another account's edit")
        self.assertEqual(self.post_highlight("owner", 1, False)[0], HTTPStatus.OK)
        self.assertEqual(self.highlights("owner"), [0])
        self.assertEqual(self.post_highlight("owner", 1, False)[0], HTTPStatus.OK, "unmark is idempotent")
        self.assertEqual(self.highlights("owner"), [0], "re-read after unmark keeps the cleared state")
        self.assertEqual(self.highlights("editor"), [2], "unmark by one account does not clear another's marks")

    def test_highlight_read_error_preserves_other_marks_and_allows_retry(self):
        for index in (0, 1):
            self.assertEqual(self.post_highlight("owner", index)[0], 200)
        path, = (self.session.session_dir / "highlights").glob("*.json")
        read = fileio.read_session_text
        for index, on, expected in ((2, True, [0, 1, 2]), (1, False, [0, 2])):
            with self.subTest(on=on):
                before = path.read_bytes()

                def fail_marks_only(candidate, *args, **kwargs):
                    if candidate == path:
                        raise OSError("temporary read failure")
                    return read(candidate, *args, **kwargs)

                with mock.patch.object(fileio, "read_session_text", fail_marks_only):
                    status, _ = self.post_highlight("owner", index, on)
                self.assertEqual((status, path.read_bytes()), (503, before))
                self.assertEqual(self.post_highlight("owner", index, on)[0], 200)
                self.assertEqual(self.highlights(), expected)

    def test_damaged_highlights_are_not_overwritten(self):
        self.assertEqual(self.post_highlight("owner", 1)[0], 200)
        path, = (self.session.session_dir / "highlights").glob("*.json")
        for damaged in ('{"highlights":', '{}', '{"highlights":[1,true]}'):
            with self.subTest(damaged=damaged):
                fileio.write_session_text(path, damaged)
                self.assertEqual(self.post_highlight("owner", 0)[0], 503)
                self.assertEqual(fileio.read_session_text(path), damaged)

    def test_speaker_names_preserve_the_original_revision_and_its_marks(self):
        url = f"/api/meetings/transcript/segments?session_id={self.sid}"
        self.assertEqual(self.post_highlight("owner", 2)[0], 200)
        separate, = (self.session.session_dir / "highlights").glob("*.json")
        untouched = separate.read_bytes()
        original = [dict(SEGMENTS[0], speaker="SPK_1"), *SEGMENTS[1:]]
        write_bundle(self.session, original[::-1])
        self.assertEqual(self.post_highlight("owner", 0)[0], 200)
        before = json.loads(self.request("owner", "GET", url)[1])
        revision = before["transcript_revision"]
        self.assertEqual(before["highlights"], [0])
        for name in ("담당자", "진행자", "", "담당자"):
            mapping = f"spk_1={name}" if name else ""
            status, raw = self.request("owner", "POST", "/api/meetings/memo",
                                       {"session_id": self.sid, "speaker_mapping": mapping})
            self.assertEqual(status, 200, raw)
            page = json.loads(self.request("owner", "GET", url)[1])
            self.assertEqual(page["segments"][0]["speaker"], name or "SPK_1")
            self.assertEqual(page["transcript_revision"], revision)
            self.assertEqual(page["highlights"], before["highlights"])
            status, raw = self.request("owner", "POST", HIGHLIGHT_ROUTE, {
                "session_id": self.sid, "index": 1, "highlight": True, "transcript_revision": revision})
            self.assertEqual(status, 200, raw)
            before = json.loads(raw)
            self.assertEqual(before["highlights"], [0, 1])
        self.assertEqual(self.post_highlight("owner", 0, False)[0], 200)
        self.assertEqual(self.highlights(), [1])
        write_bundle(self.session)
        self.assertEqual(self.highlights(), [2])
        self.assertEqual(separate.read_bytes(), untouched)
        for mark in (True, False):
            status, _ = self.request("owner", "POST", HIGHLIGHT_ROUTE, {
                "session_id": self.sid, "index": 0, "highlight": mark, "transcript_revision": revision})
            self.assertEqual(status, 409)
        write_bundle(self.session, original)
        self.assertEqual(self.highlights(), [1])

    def test_retranscription_never_marks_the_replacement_sentence(self):
        self.assertEqual(self.post_highlight("owner", 1)[0], 200)
        url = f"/api/meetings/transcript/segments?session_id={self.sid}"
        before = json.loads(self.request("owner", "GET", url)[1])
        self.assertEqual(before["highlights"], [1])
        shifted = [{"text": "안내", "start_sec": 0, "end_sec": 1}]
        shifted.extend(dict(seg, start_sec=seg["start_sec"] + 1, end_sec=seg["end_sec"] + 1) for seg in SEGMENTS)
        write_bundle(self.session, shifted)
        self.assertEqual(self.highlights(), [])
        status, _ = self.request("owner", "POST", HIGHLIGHT_ROUTE, {
            "session_id": self.sid, "index": 1, "highlight": True, "transcript_revision": before["transcript_revision"]})
        self.assertEqual(status, 409)
        self.assertEqual(self.highlights(), [])
        self.assertEqual(self.post_highlight("owner", 0)[0], 200)
        write_bundle(self.session)
        self.assertEqual(self.highlights(), [1])

    def test_sign_out_switches_the_account_without_leaking_highlights(self):
        self.assertEqual(self.post_highlight("owner", 0, True)[0], HTTPStatus.OK)
        self.assertEqual(self.request(None, "GET", f"/api/meetings/transcript/segments?session_id={self.sid}")[0],
                         HTTPStatus.UNAUTHORIZED)
        self.grant({"user": ACCOUNTS["viewer"]["id"], "role": "viewer"})
        self.assertEqual(self.highlights("viewer"), [], "signed-in viewer gets no owner highlights")
        status, _ = self.post_highlight("viewer", 1, True)
        self.assertEqual(status, HTTPStatus.FORBIDDEN, "read-only account cannot save a highlight")
        self.assertEqual(self.highlights("owner"), [0])

    def test_read_only_csrf_and_malformed_payloads_are_refused(self):
        for payload in ({}, {"session_id": self.sid},
                        {"session_id": self.sid, "index": 1},
                        {"session_id": self.sid, "index": 1, "highlight": "yes"},
                        {"session_id": self.sid, "index": 1.5, "highlight": True},
                        {"session_id": self.sid, "index": None, "highlight": True}):
            with self.subTest(payload=payload):
                status, raw = self.request("owner", "POST", HIGHLIGHT_ROUTE, payload)
                self.assertEqual(status, HTTPStatus.BAD_REQUEST, raw)
        status, raw = self.post_highlight("owner", 0, True, xhr=False)
        self.assertEqual(status, HTTPStatus.FORBIDDEN, raw)
        status, raw = self.request("viewer", "POST", HIGHLIGHT_ROUTE,
                                   {"session_id": self.sid, "index": 0, "highlight": True})
        self.assertEqual(status, HTTPStatus.FORBIDDEN, raw)
        self.assertEqual(self.highlights("owner"), [])

    def test_no_transcript_means_no_highlight_target(self):
        status, raw = self.request("owner", "POST", "/api/meetings/start",
                                   {"prepare": True, "title": "전사 없음", "time_zone": "Asia/Seoul"})
        self.assertEqual(status, HTTPStatus.OK, raw)
        sid = json.loads(raw)["session_id"]
        status, raw = self.request("owner", "POST", HIGHLIGHT_ROUTE,
                                   {"session_id": sid, "index": 0, "highlight": True})
        self.assertEqual(status, HTTPStatus.NOT_FOUND, raw)


class HighlightWithoutAccessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.object(live, "HUB", live.Hub()))
        self.backend = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "recordings", bind=False)
        for name, value in (("_MEET_BACKEND", self.backend), ("_ACCESS", False),
                            ("_PUBLISHER", None), ("_AUTO_PUBLISH", False), ("_IDENTITY", None)):
            patch = mock.patch.object(web, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        self.sid = self.backend.session_manager.create_session(title="Synthetic solo meeting").session_id
        write_bundle(self.backend.session_manager.get_session(self.sid))

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=None if body is None else json.dumps(body).encode(),
                     headers={"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        response = conn.getresponse()
        data = response.read().decode("utf-8", "replace")
        status = response.status
        conn.close()
        return status, data

    def test_mark_reload_and_clear_in_a_single_account_install(self):
        url = f"/api/meetings/transcript/segments?session_id={self.sid}"
        self.assertEqual(json.loads(self.request("GET", url)[1])["highlights"], [])
        status, raw = self.request("POST", HIGHLIGHT_ROUTE,
                                   {"session_id": self.sid, "index": 2, "highlight": True})
        self.assertEqual(status, HTTPStatus.OK, raw)
        self.assertEqual(json.loads(self.request("GET", url)[1])["highlights"], [2])
        status, raw = self.request("POST", HIGHLIGHT_ROUTE,
                                   {"session_id": self.sid, "index": 2, "highlight": False})
        self.assertEqual(status, HTTPStatus.OK, raw)
        self.assertEqual(json.loads(self.request("GET", url)[1])["highlights"], [])
        status, raw = self.request("POST", HIGHLIGHT_ROUTE,
                                   {"session_id": self.sid, "index": 9, "highlight": True})
        self.assertEqual(status, HTTPStatus.BAD_REQUEST, raw)


if __name__ == "__main__":
    unittest.main()
