from __future__ import annotations

import base64
import http.client
import io
import itertools
import json
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import pytest

from realminute import job, live, memo_lines, web
from realminute.recording import RecordingServer, SessionManager, store_optional_inputs
from reference_consent_fixture import reference_consent_given
from test_live import Client
from test_web import _Host

HEADERS = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
STALE = "0123456789abcdef"
WRITES = itertools.count()


def value(text, **meta):
    return {"text": text, "clock_ts": None, "audio_sec": None, "source": "manual", **meta}


@pytest.fixture(autouse=True)
def fresh_writes():
    memo_lines.forget_writes()
    yield
    memo_lines.forget_writes()


@pytest.fixture
def api(tmp_path, monkeypatch):
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    monkeypatch.setattr(web, "_MEET_BACKEND", backend)
    hub = live.Hub()

    def resolve(sid):
        s = backend.session_manager.get_session(sid)
        return None if s is None else (s.session_dir, 1, {"note_revision": s.note_revision})

    hub.resolve = resolve
    monkeypatch.setattr(live, "HUB", hub)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def call(method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            payload = raw if raw is not None else None if body is None else json.dumps(body).encode()
            conn.request(method, path, body=payload, headers={**HEADERS, **(headers or {})})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    yield backend, hub, call
    server.shutdown()
    server.server_close()
    thread.join()
    backend.job_runner.close()


class Note:
    def __init__(self, api, title="Demo memo lines"):
        self.backend, self.hub, self.call = api
        self.session = self.backend.session_manager.create_session(title=title)
        self.sid = self.session.session_id

    def save(self, ops, revision=None, **extra):
        rev = self.session.note_revision if revision is None else revision
        return self.call("POST", "/api/meetings/memo", {"session_id": self.sid, "memo_lines": ops, **extra},
                         {"X-Meeting-Revision": rev})

    def ok(self, ops):
        status, body = self.save(ops)
        assert status == 200, body
        return body

    def read(self):
        status, body = self.call("GET", f"/api/meetings/inputs?session_id={quote(self.sid)}&part=memo")
        assert status == 200, body
        return body

    def token(self, line_id):
        return next(line["token"] for line in self.read()["memo_lines"] if line["id"] == line_id)

    def texts(self):
        return [line["value"]["text"] for line in self.read()["memo_lines"]]

    def put(self, line_id, text, base="current", write=None, **extra):
        if base == "current":
            base = self.token(line_id)
        return {"op": "put", "id": line_id, "base": base, "value": value(text), "write": write or f"w{next(WRITES)}",
                **extra}

    def delete(self, line_id, base="current", write=None, **extra):
        if base == "current":
            base = self.token(line_id)
        return {"op": "del", "id": line_id, "base": base, "write": write or f"w{next(WRITES)}", **extra}

    def blocks_file(self):
        return json.loads(self.session.memo_blocks_path.read_text(encoding="utf-8"))

    def lines_file(self):
        return json.loads((self.session.inputs_dir / memo_lines.LINES_FILE).read_text(encoding="utf-8"))


@pytest.fixture
def note(api):
    n = Note(api)
    memo_lines.merge_outside(n.session, [{"id": "a", "text": "A0", "clock_ts": "", "audio_sec": None,
                                         "source": "manual", "updated_ts": ""},
                                        {"id": "b", "text": "B0", "clock_ts": "", "audio_sec": None,
                                         "source": "manual", "updated_ts": ""}])
    return n


def test_token_hashes_the_cleaned_line_and_ignores_updated_ts():
    base = {"text": "Demo line", "clock_ts": "", "audio_sec": 1.0, "source": "manual"}
    t = memo_lines.token(base)
    assert len(t) == 16 and int(t, 16) >= 0
    assert memo_lines.token({**base, "audio_sec": 1}) == t
    assert memo_lines.token({**base, "clock_ts": None}) == t
    assert memo_lines.token({**base, "text": "Demo line  \t"}) == t
    assert memo_lines.token({**base, "text": "Demo line \nnext"}) == memo_lines.token({**base, "text": "Demo line\nnext"})
    assert memo_lines.token({**base, "updated_ts": "2026-11-12T00:00:00.000Z"}) == t
    for changed in ({"text": "Demo line!"}, {"audio_sec": 2.0}, {"clock_ts": "2026-11-12T00:00:00.000Z"},
                    {"source": "recording"}):
        assert memo_lines.token({**base, **changed}) != t, changed


TABLE = [
    ("write already applied, value still current",
     [("put", "a", "A1", "current", "w1")], ("put", "a", "A1", "seed", "w1"), "ok", ["A1", "B0"], False),
    ("write already applied, someone changed it since",
     [("put", "a", "A1", "current", "w1"), ("put", "a", "A2", "current", "w2")],
     ("put", "a", "A1", "seed", "w1"), "landed", ["A2", "B0"], False),
    ("put, sent value equals the current value", [], ("put", "a", "A0", STALE, "w3"), "ok", ["A0", "B0"], False),
    ("put, base is the current token", [], ("put", "a", "A1", "current", "w4"), "ok", ["A1", "B0"], True),
    ("put, base is not the current token",
     [("put", "a", "A1", "current", "w1")], ("put", "a", "A9", "seed", "w9"), "conflict", ["A1", "B0"], False),
    ("put, new line after a known line", [], ("put", "c", "C", None, "w5", "a"), "ok", ["A0", "C", "B0"], True),
    ("put, new line after an unknown line goes last", [], ("put", "c", "C", None, "w5", "zz"), "ok",
     ["A0", "B0", "C"], True),
    ("put, new line after null goes first", [], ("put", "c", "C", None, "w5", None), "ok", ["C", "A0", "B0"], True),
    ("put, new line without after goes last", [], ("put", "c", "C", None, "w5"), "ok", ["A0", "B0", "C"], True),
    ("put, no line and a base: someone deleted it", [], ("put", "c", "C", STALE, "w6"), "gone", ["A0", "B0"], False),
    ("del, no line", [], ("del", "c", None, STALE, "w7"), "ok", ["A0", "B0"], False),
    ("del, base is the current token", [], ("del", "a", None, "current", "w8"), "ok", ["B0"], True),
    ("del, base is not the current token",
     [("put", "a", "A1", "current", "w1")], ("del", "a", None, "seed", "w8"), "conflict", ["A1", "B0"], False),
]

MALFORMED = [
    ("text is not a string", {"text": 5}),
    ("no text", {"clock_ts": None}),
    ("unknown source", value("A1", source="radio")),
    ("audio position past a day", value("A1", audio_sec=86401)),
    ("line longer than the cap", value("x" * 5001)),
    ("value is not an object", "A1"),
]


def _op(note, seed_tokens, spec):
    kind, line_id, text, base, write, *after = spec
    if base == "current":
        base = note.token(line_id)
    elif base == "seed":
        base = seed_tokens[line_id]
    op = {"op": kind, "id": line_id, "base": base, "write": write}
    if kind == "put":
        op["value"] = value(text)
    if after:
        op["after"] = after[0]
    return op


@pytest.mark.parametrize("case,history,spec,status,texts,moved", TABLE, ids=[row[0] for row in TABLE])
def test_apply_table(note, case, history, spec, status, texts, moved):
    seed_tokens = {line["id"]: line["token"] for line in note.read()["memo_lines"]}
    for step in history:
        assert note.ok([_op(note, seed_tokens, step)])["results"][0]["status"] == "ok"
    rev_before = note.read()["memo_rev"]
    body = note.ok([_op(note, seed_tokens, spec)])
    result = body["results"][0]
    assert (result["id"], result["status"]) == (spec[1], status)
    assert note.texts() == texts
    assert (body["memo_rev"] > rev_before) is moved
    assert note.read()["memo_rev"] == body["memo_rev"]
    if status in ("ok", "landed", "conflict") and spec[0] == "put":
        current = next(line for line in note.read()["memo_lines"] if line["id"] == spec[1])
        assert (result["token"], result["value"], result["rev"]) == (current["token"], current["value"], current["rev"])


@pytest.mark.parametrize("case,bad", MALFORMED, ids=[row[0] for row in MALFORMED])
def test_a_malformed_value_is_invalid_and_changes_nothing(note, case, bad):
    before = note.read()
    body = note.ok([{"op": "put", "id": "a", "base": note.token("a"), "value": bad, "write": "bad"}])
    assert body["results"][0]["status"] == "invalid"
    assert note.read() == before


def test_a_put_that_keeps_the_value_remembers_its_write(note):
    seed = note.token("a")
    assert note.ok([note.put("a", "A0", base=STALE, write="same")])["results"][0]["status"] == "ok"
    note.ok([note.put("a", "A1", write="other")])
    assert note.ok([note.put("a", "A0", base=seed, write="same")])["results"][0]["status"] == "landed"


def test_the_memo_cannot_grow_past_the_memo_blocks_caps(note):
    chunk = "y" * 5000
    note.ok([note.put(f"n{i}", chunk, base=None, write=f"w{i}") for i in range(3)])
    body = note.ok([note.put("n9", chunk, base=None, write="w9"), note.put("n8", "fits", base=None)])
    assert [r["status"] for r in body["results"]] == ["invalid", "ok"]


def test_a_group_with_one_refused_member_applies_nothing(note):
    seed_a = note.token("a")
    note.ok([note.put("a", "A1", write="theirs")])
    before = note.read()
    body = note.ok([
        note.put("a", "A0 moved", base=seed_a, write="g1", group="g"),
        note.put("c", "moved", base=None, write="g2", group="g", after="a"),
        note.delete("b", write="g3", group="g"),
        note.put("b2", "outside the group", base=None, write="free"),
    ])
    a, c, b, free = body["results"]
    assert (a["status"], a["group_failed"], a["value"]["text"], a["after"]) == ("conflict", True, "A1", None)
    assert a["token"] == note.token("a")
    assert (c["status"], c["group_failed"]) == ("pending", True) and "token" not in c
    assert (b["status"], b["group_failed"], b["value"]["text"]) == ("pending", True, "B0")
    assert free["status"] == "ok" and "group_failed" not in free
    after = note.read()
    assert [line["id"] for line in after["memo_lines"]] == ["a", "b", "b2"]
    assert after["memo_rev"] == before["memo_rev"] + 1


@pytest.mark.parametrize("bad,status", [
    ({"op": "put", "id": "x", "base": STALE, "value": value("X"), "write": "gx"}, "gone"),
    ({"op": "put", "id": "x", "base": None, "value": {"text": 1}, "write": "gx"}, "invalid"),
])
def test_a_gone_or_invalid_member_refuses_the_group(note, bad, status):
    body = note.ok([note.put("a", "A1", write="g1", group="g"), {**bad, "group": "g"}])
    assert [(r["status"], r["group_failed"]) for r in body["results"]] == [("pending", True), (status, True)]
    assert note.texts() == ["A0", "B0"]


def test_a_group_that_passes_applies_whole_in_rev_order(note):
    rev = note.read()["memo_rev"]
    body = note.ok([
        note.put("a", "A", write="g1", group="g"),
        note.put("c", "0 moved", base=None, write="g2", group="g", after="b"),
        note.delete("b", write="g3", group="g"),
    ])
    assert [r["status"] for r in body["results"]] == ["ok", "ok", "ok"]
    assert [r["rev"] for r in body["results"]] == [rev + 1, rev + 2, rev + 3]
    assert note.texts() == ["A", "0 moved"]


def test_a_resent_group_whose_answer_was_lost_answers_each_op_alone(note):
    body = note.ok([note.put("a", "A moved", write="g1", group="g"),
                    note.put("c", "moved", base=None, write="g2", group="g", after="a")])
    assert [r["status"] for r in body["results"]] == ["ok", "ok"]
    first_base = body["results"][0]["token"]
    note.ok([note.delete("a", write="theirs")])
    rev = note.read()["memo_rev"]
    again = note.ok([note.put("a", "A moved", base=first_base, write="g1", group="g"),
                     note.put("c", "moved", base=None, write="g2", group="g", after="a")])
    assert [(r["status"], "group_failed" in r) for r in again["results"]] == [("gone", False), ("ok", False)]
    assert (note.texts(), again["memo_rev"]) == (["moved", "B0"], rev), "nothing is applied again"


def test_restart_keeps_only_the_last_write_id_per_line(note):
    seed = note.token("a")
    note.ok([note.put("a", "A1", write="w1")])
    t1 = note.token("a")
    note.ok([note.put("a", "A2", write="w2")])
    assert note.ok([note.put("a", "A1", base=seed, write="w1")])["results"][0]["status"] == "landed"
    memo_lines.forget_writes()
    assert note.lines_file()["lines"][0]["write"] == "w2"
    assert note.ok([note.put("a", "A1", base=seed, write="w1")])["results"][0]["status"] == "conflict"
    note.ok([note.put("a", "A3", write="w3")])
    assert note.ok([note.put("a", "A2", base=t1, write="w2")])["results"][0]["status"] == "landed"


def test_a_failed_write_is_not_remembered_and_the_resend_stores(note):
    op = note.put("a", "A1", write="retry")
    real = job.atomic_write_json
    calls = []

    def fail_once(path, data):
        if path.name == memo_lines.LINES_FILE:
            calls.append(path)
            if len(calls) == 1:
                raise OSError("synthetic disk full")
        return real(path, data)

    with mock.patch.object(job, "atomic_write_json", side_effect=fail_once):
        status, body = note.save([op])
        assert (status, body["block"]) == (500, "input-unsaved")
        assert note.texts() == ["A0", "B0"]
        assert note.ok([op])["results"][0]["status"] == "ok"
    assert note.texts() == ["A1", "B0"]


def test_memo_blocks_json_follows_every_save_without_empty_lines(note):
    note.ok([note.put("e", "", base=None, after="a"), note.put("c", "C", base=None)])
    assert [line["id"] for line in note.lines_file()["lines"]] == ["a", "e", "b", "c"]
    assert [b["id"] for b in note.blocks_file()] == ["a", "b", "c"]
    note.ok([note.put("e", "E", write="fill")])
    assert [b["text"] for b in note.blocks_file()] == ["A0", "E", "B0", "C"]
    note.ok([note.put("a", "", write="clear")])
    assert [b["text"] for b in note.blocks_file()] == ["E", "B0", "C"]
    assert set(note.blocks_file()[0]) == {"id", "text", "clock_ts", "audio_sec", "source", "updated_ts"}
    assert note.blocks_file()[0]["updated_ts"]


def test_a_line_without_a_clock_keeps_null_on_disk_and_on_the_wire(note):
    note.ok([note.put("c", "C", base=None),
             {**note.put("t", "T", base=None), "value": value("T", clock_ts="2026-11-12T00:00:00.000Z")}])
    files = {"lines": note.lines_file()["lines"], "blocks": note.blocks_file()}
    status, full = note.call("GET", f"/api/meetings/inputs?session_id={quote(note.sid)}")
    assert status == 200
    files["full"] = full["memo_blocks"]
    for where, rows in files.items():
        clocks = {row["id"]: row["clock_ts"] for row in rows}
        assert clocks["a"] is None and clocks["c"] is None, where
        assert clocks["t"] == "2026-11-12T00:00:00.000Z", where
    assert [line["value"]["clock_ts"] for line in note.read()["memo_lines"]] == [None, None, None, "2026-11-12T00:00:00.000Z"]


def test_memo_lines_json_is_built_from_an_older_memo_blocks_json(api):
    n = Note(api)
    n.session.save_memo_blocks([{"id": "old1", "text": "Older line ", "clock_ts": "", "audio_sec": 3,
                                 "source": "recording", "updated_ts": ""},
                                {"id": "old2", "text": "Second", "source": "post"}])
    lines_path = n.session.inputs_dir / memo_lines.LINES_FILE
    read = n.read()
    assert not lines_path.exists(), "a read never writes"
    assert read["memo_rev"] == 0
    assert [(line["id"], line["rev"], line["value"]) for line in read["memo_lines"]] == [
        ("old1", 0, {"text": "Older line ", "clock_ts": None, "audio_sec": 3.0, "source": "recording"}),
        ("old2", 0, {"text": "Second", "clock_ts": None, "audio_sec": None, "source": "post"})]
    n.ok([n.put("old2", "Second edited", write="edit-old2")])
    assert [line["write"] for line in n.lines_file()["lines"]] == ["", "edit-old2"]
    assert n.lines_file()["rev"] == 1


def test_a_stale_memo_blocks_json_is_read_through_memo_lines_and_repaired_on_read(note):
    note.ok([note.put("a", "A1")])
    note.session.save_memo_blocks([{"id": "a", "text": "torn copy"}])
    stale = note.session.memo_blocks_path.read_bytes()
    status, full = note.call("GET", f"/api/meetings/inputs?session_id={quote(note.sid)}")
    assert status == 200
    assert [b["text"] for b in full["memo_blocks"]] == ["A1", "B0"]
    assert note.session.memo_blocks_path.read_bytes() != stale
    assert [b["text"] for b in note.blocks_file()] == ["A1", "B0"]
    assert memo_lines.merge_outside(note.session, []) == []
    assert [b["text"] for b in note.blocks_file()] == ["A1", "B0"]


def test_a_damaged_memo_lines_json_refuses_writes_instead_of_restarting_the_rev(note):
    (note.session.inputs_dir / memo_lines.LINES_FILE).write_text("{torn", encoding="utf-8")
    status, body = note.save([note.put("c", "C", base=None)])
    assert (status, body["block"]) == (500, "input-unsaved")
    status, _ = note.call("GET", f"/api/meetings/inputs?session_id={quote(note.sid)}&part=memo")
    assert status == 500


def test_a_damaged_memo_blocks_json_does_not_stop_the_note_opening(api):
    n = Note(api)
    n.session.memo_blocks_path.parent.mkdir(parents=True, exist_ok=True)
    n.session.memo_blocks_path.write_text("{damaged", encoding="utf-8")
    status, full = n.call("GET", f"/api/meetings/inputs?session_id={quote(n.sid)}")
    assert status == 200
    assert "memo_blocks" not in full
    status, _ = n.call("GET", f"/api/meetings/inputs?session_id={quote(n.sid)}&part=memo")
    assert status == 500


def test_the_rev_never_goes_back_across_a_restart(api, tmp_path):
    n = Note(api)
    n.ok([n.put("a", "A", base=None), n.put("b", "B", base=None)])
    n.ok([n.delete("b")])
    assert n.read()["memo_rev"] == 3
    memo_lines.forget_writes()
    restarted = SessionManager(base_dir=n.backend.session_manager.base_dir).get_session(n.sid)
    assert memo_lines.read_lines(restarted)["memo_rev"] == 3
    body = n.ok([n.put("c", "C", base=None)])
    assert body["memo_rev"] == body["results"][0]["rev"] == 4


def test_part_memo_reads_every_line_in_screen_order(note):
    note.ok([note.put("e", "", base=None, after="a")])
    body = note.read()
    assert set(body) == {"ok", "session_id", "memo_rev", "memo_lines"}
    assert [(line["id"], line["value"]["text"]) for line in body["memo_lines"]] == [("a", "A0"), ("e", ""), ("b", "B0")]
    assert all(set(line) == {"id", "value", "token", "rev"} for line in body["memo_lines"])
    assert all(set(line["value"]) == {"text", "clock_ts", "audio_sec", "source"} for line in body["memo_lines"])


@pytest.mark.parametrize("extra", [{"memo_blocks": []}, {"info_cas": {}}, {"title": "Demo"}, {"via": "room"}])
def test_memo_lines_with_any_other_key_is_refused(note, extra):
    status, _ = note.save([note.put("a", "A1")], **extra)
    assert status == 400
    assert note.texts() == ["A0", "B0"]


@pytest.mark.parametrize("ops", [
    [],
    [{"op": "move", "id": "a", "base": None, "write": "w", "after": None}],
    [{"op": "put", "id": "a", "base": None, "write": "w"}],
    [{"op": "put", "id": "a b", "base": None, "value": value("x"), "write": "w"}],
    [{"op": "put", "id": "a", "base": None, "value": value("x"), "write": "has space"}],
    [{"op": "del", "id": "a", "base": None, "write": "w"}],
    [{"op": "put", "id": "a", "base": None, "value": value("x"), "write": "w1"},
     {"op": "del", "id": "a", "base": STALE, "write": "w2"}],
    "not a list",
])
def test_a_malformed_request_is_refused_whole(note, ops):
    status, _ = note.save(ops)
    assert status == 400


def test_an_old_revision_is_refused_and_a_trashed_meeting_is_gone(note):
    status, body = note.save([note.put("a", "A1")], revision="old")
    assert (status, body["block"]) == (412, "note-revision")
    assert note.backend.session_manager.delete_session(note.sid)["ok"]
    status, _ = note.save([{"op": "put", "id": "a", "base": None, "value": value("A1"), "write": "w"}])
    assert status == 404


def test_restore_keeps_the_lines_and_rev_and_refuses_the_old_revision(note):
    note.ok([note.put("a", "A1")])
    old_revision, rev = note.session.note_revision, note.read()["memo_rev"]
    manager = note.backend.session_manager
    assert manager.delete_session(note.sid)["ok"]
    restored = manager.restore_session(note.sid)
    assert restored["ok"], restored
    note.session = manager.get_session(note.sid)
    assert note.session.note_revision != old_revision
    assert (note.read()["memo_rev"], note.texts()) == (rev, ["A1", "B0"])
    status, body = note.save([note.put("a", "A2")], revision=old_revision)
    assert (status, body["block"]) == (412, "note-revision")
    assert note.ok([note.put("a", "A2")])["memo_rev"] == rev + 1


def _legacy(note, blocks, revision=None, **extra):
    rev = note.session.note_revision if revision is None else revision
    return note.call("POST", "/api/meetings/memo", {"session_id": note.sid, "memo_blocks": blocks, **extra},
                     {"X-Meeting-Revision": rev, **extra.pop("headers", {})})


@pytest.mark.parametrize("extra,headers", [
    ({}, {}),
    ({"memo_update": base64.b64encode(b"old room doc").decode()}, {}),
    ({"via": "room", "memo_epoch": "e1"}, {"X-Memo-Epoch": "e1"}),
    ({"info_update": "AAE=", "info_update_epoch": "e1", "title": "Demo title"}, {}),
])
def test_a_protocol_2_full_memo_adds_only_new_lines_and_answers_412(note, extra, headers):
    note.ok([note.put("a", "A1")])
    status, body = note.call(
        "POST", "/api/meetings/memo",
        {"session_id": note.sid, **extra,
         "memo_blocks": [{"id": "a", "text": "old copy of a"}, {"id": "n1", "text": "typed in an old tab"},
                         {"id": "n2", "text": "and another"}]},
        {"X-Meeting-Revision": note.session.note_revision, **headers})
    assert (status, body["block"]) == (412, "note-revision")
    assert note.texts() == ["A1", "typed in an old tab", "and another", "B0"]
    assert note.session.title != "Demo title"


def test_a_protocol_2_full_memo_never_deletes_and_an_empty_revision_still_gets_412(note):
    status, body = note.call("POST", "/api/meetings/memo", {"session_id": note.sid, "memo_blocks": []},
                             {"X-Meeting-Revision": note.session.note_revision})
    assert (status, body["block"]) == (412, "note-revision")
    assert note.texts() == ["A0", "B0"]


def test_a_protocol_2_full_memo_from_before_a_restore_adds_nothing(note):
    status, _ = note.call("POST", "/api/meetings/memo",
                          {"session_id": note.sid, "memo_blocks": [{"id": "n1", "text": "stale tab"}]},
                          {"X-Meeting-Revision": "from-before-restore"})
    assert status == 412
    assert note.texts() == ["A0", "B0"]


def test_non_memo_fields_still_save_on_the_old_path(note):
    status, body = note.call("POST", "/api/meetings/memo",
                             {"session_id": note.sid, "speaker_mapping": "S1 = Demo Kim", "title": "Demo title"},
                             {"X-Meeting-Revision": note.session.note_revision})
    assert status == 200, body
    assert note.session.speaker_mapping_path.read_text(encoding="utf-8") == "S1 = Demo Kim"
    assert note.session.title == "Demo title"
    assert note.texts() == ["A0", "B0"]


def _record(note):
    status, _ = note.call("POST", f"/api/meetings/chunk?session_id={note.sid}&seq=0",
                          raw=b"synthetic audio chunk 0", headers={"Content-Type": "application/octet-stream"})
    assert status == 200


def _stop(note, **body):
    return note.call("POST", "/api/meetings/stop", {"session_id": note.sid, "chunk_total": 1, "chunk_produced": 1,
                                                    "duration_seconds": 60.0, **body})


def test_stop_adds_the_device_lines_and_keeps_every_other_screens_line(note):
    _record(note)
    note.ok([note.put("v1", "Viewer line", base=None, after="a")])
    status, data = _stop(note, memo_blocks=[{"id": "a", "text": "device copy of a"},
                                            {"id": "d1", "text": "Device line"}],
                         memo_update=base64.b64encode(b"device room doc").decode(), info_epoch="e1")
    assert status == 200, data
    assert note.texts() == ["A0", "Device line", "Viewer line", "B0"]
    assert [b["text"] for b in note.blocks_file()] == note.texts()
    assert note.session.memo_blocks_count() == 4
    assert "info_epoch_refused" not in data


def test_stop_with_an_empty_memo_keeps_the_server_lines(note):
    _record(note)
    status, data = _stop(note, memo_blocks=[])
    assert status == 200, data
    assert "warnings" not in data
    assert note.texts() == ["A0", "B0"]


def test_stop_keeps_the_memo_when_another_field_is_malformed(note):
    _record(note)
    status, data = _stop(note, memo_blocks=[{"id": "d1", "text": "Device line"}], participants_text=5)
    assert status == 200, data
    assert data["warning_fields"] == ["participants_text"]
    assert note.texts() == ["A0", "B0", "Device line"]


def test_start_stores_the_device_lines(api):
    _backend, _hub, call = api
    status, data = call("POST", "/api/meetings/start", {
        "title": "Demo start memo", "mime_type": "audio/webm",
        "memo_blocks": [{"id": "p1", "text": "Written before the recording"}]})
    assert status == 200, data
    n = Note.__new__(Note)
    n.backend, n.hub, n.call = api
    n.sid = data["session_id"]
    n.session = n.backend.session_manager.get_session(n.sid)
    assert n.texts() == ["Written before the recording"]
    assert n.read()["memo_rev"] == 1


def _transcribe(note, **body):
    def fake_submit(session_id, phase, request, fn_factory, on_accept=None):
        if on_accept is not None:
            on_accept()
        return {"job_id": "demo-job", "stage": "queued"}, True

    note.session.status = "completed"
    note.session.audio_path.write_bytes(b"synthetic audio")
    note.session._save_metadata()
    with mock.patch.object(_Host, "_meet_transcribe_blocked", return_value=None), \
            mock.patch.object(note.backend.job_runner, "submit", side_effect=fake_submit):
        return note.call("POST", "/api/meetings/transcribe",
                         {"session_id": note.sid, "dry_run": False, "force_short": True, **body})


def test_transcribe_adds_new_lines_and_accepts_a_body_with_fewer_lines(note):
    status, data = _transcribe(note, memo_blocks=[{"id": "a", "text": "A0", "clock_ts": "", "audio_sec": None,
                                                   "source": "manual", "updated_ts": ""},
                                                  {"id": "t1", "text": "Line sent with the request"}])
    assert status == 202, data
    assert note.texts() == ["A0", "Line sent with the request", "B0"]


def test_transcribe_with_a_saved_free_memo_still_adds_new_lines(note):
    from realminute.recording import store_optional_inputs
    store_optional_inputs(note.session, "Free memo already on the server")
    status, data = _transcribe(note, memo_text="Free memo already on the server",
                               memo_blocks=[{"id": "t1", "text": "Line sent with the request"}])
    assert status == 202, data
    assert note.texts() == ["A0", "B0", "Line sent with the request"]


def test_transcribe_with_participants_and_a_new_line_stores_both(note):
    store_optional_inputs(note.session, participants_text="Demo Kim, Demo Lee")
    status, data = _transcribe(note, participants_text="Demo Kim, Demo Lee",
                               memo_blocks=[{"id": "t1", "text": "Line sent with the request"}])
    assert status == 202, data
    assert note.texts() == ["A0", "B0", "Line sent with the request"]


def test_transcribe_refuses_a_line_the_server_holds_with_other_text(note):
    status, data = _transcribe(note, memo_blocks=[{"id": "a", "text": "device copy of a"},
                                                  {"id": "t1", "text": "New line"}])
    assert (status, data["block"]) == (409, "input-mismatch")
    assert note.texts() == ["A0", "B0"]


def test_upload_into_a_prepared_meeting_adds_only_new_lines(api):
    _backend, _hub, call = api
    status, data = call("POST", "/api/meetings/start", {"title": "Demo prepared", "prepare": True})
    assert status == 200, data
    n = Note.__new__(Note)
    n.backend, n.hub, n.call = api
    n.sid = data["session_id"]
    n.session = n.backend.session_manager.get_session(n.sid)
    n.ok([n.put("a", "Written in the note", base=None)])
    status, data = call("POST", f"/api/meetings/upload?prepared_session_id={quote(n.sid)}&mime_type=audio%2Fwebm",
                        {"audio_b64": base64.b64encode(b"synthetic upload audio").decode(),
                         "memo_blocks": [{"id": "a", "text": "device copy"}, {"id": "u1", "text": "Upload line"}]})
    assert status == 200, data
    assert data["session_id"] == n.sid
    assert n.texts() == ["Written in the note", "Upload line"]


def test_editing_counts_line_and_info_saves_for_120_seconds_without_a_room(note):
    now = [1000.0]
    note.hub.clock = lambda: now[0]
    assert note.hub.counts()["editing"] == 0
    note.ok([note.put("a", "A1")])
    assert note.hub.counts()["editing"] == 1, "nobody reports this meeting: still one"
    viewers = [live.Conn(io.BytesIO(), {"id": f"v{i}@example.com", "name": f"Viewer {i}"}) for i in range(2)]
    for v in viewers:
        v.focus = (note.sid, "")
        note.hub.conns.append(v)
    assert note.hub.counts()["editing"] == 2
    now[0] += 119
    assert note.hub.counts()["editing"] == 2
    now[0] += 2
    assert note.hub.counts()["editing"] == 0
    status, body = note.call("POST", "/api/meetings/memo",
                             {"session_id": note.sid, "info_cas": {"venue": {"value": "Room 3", "base": STALE,
                                                                             "write": "i1"}}},
                             {"X-Meeting-Revision": note.session.note_revision})
    assert status == 200, body
    assert note.hub.counts()["editing"] == 2
    now[0] += 121
    assert note.hub.counts()["editing"] == 0
    assert note.ok([note.put("a", "A1", base=STALE, write="noop")])["results"][0]["status"] == "ok"
    assert note.hub.counts()["editing"] == 0, "a save that changed nothing is not editing"


def test_a_trashed_meeting_stops_counting(note):
    note.ok([note.put("a", "A1")])
    assert note.hub.counts()["editing"] == 1
    assert note.backend.session_manager.delete_session(note.sid)["ok"]
    assert note.hub.counts()["editing"] == 0


def test_memo_line_reaches_every_screen_in_rev_order(note):
    clients = [Client(note.hub, name) for name in ("Sender", "Viewer", "Elsewhere")]
    try:
        for c in clients:
            assert c.recv("hello")["screen"] == 3
        clients[1].send({"t": "focus", "sid": note.sid, "field": ""})
        clients[2].send({"t": "focus", "sid": "another-meeting", "field": ""})
        rev = note.read()["memo_rev"]
        note.ok([note.put("a", "A1"), note.put("c", "C", base=None, after="a")])
        note.ok([note.delete("b")])
        for c in clients:
            got = [c.recv("memo.line") for _ in range(3)]
            assert [m["rev"] for m in got] == [rev + 1, rev + 2, rev + 3]
            assert got[0] == {"t": "memo.line", "sid": note.sid, "id": "a", "rev": rev + 1, "after": None,
                              "line": value("A1"), "token": note.token("a")}
            assert (got[1]["id"], got[1]["after"], got[1]["line"]["text"]) == ("c", "a", "C")
            assert (got[2]["id"], got[2]["line"], got[2]["token"], got[2]["after"]) == ("b", None, None, None)
    finally:
        for c in clients:
            c.close()


def test_typing_in_a_memo_line_reaches_the_other_screens_on_the_meeting(note):
    field = "memo:b0f6c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
    typist, viewer = Client(note.hub, "Typist"), Client(note.hub, "Viewer")
    try:
        for c in (typist, viewer):
            c.recv("hello")
            c.send({"t": "focus", "sid": note.sid, "field": ""})
        deadline = time.time() + 5
        while time.time() < deadline and sum(p["sid"] == note.sid for p in note.hub.presence()["people"]) < 2:
            time.sleep(0.01)
        typist.send({"t": "typing", "sid": note.sid, "field": field, "on": True})
        got = viewer.recv("typing")
        assert (got["sid"], got["field"], got["on"], got["name"]) == (note.sid, field, True, "Typist")
    finally:
        typist.close()
        viewer.close()


def test_concurrent_saves_reach_a_screen_in_rev_order(note):
    client = Client(note.hub, "Viewer")
    try:
        client.recv("hello")
        threads = [threading.Thread(target=note.save, args=([note.put(f"n{i}", f"line {i}", base=None)],))
                   for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        revs = [client.recv("memo.line")["rev"] for _ in range(6)]
        assert revs == sorted(revs) and len(set(revs)) == 6
    finally:
        client.close()


def test_joining_the_old_memo_room_is_an_unknown_document(note):
    client = Client(note.hub, "Old tab")
    try:
        client.recv("hello")
        client.send({"t": "edit.join", "sid": note.sid, "doc": "memo", "revision": note.session.note_revision})
        error = client.recv("error")
        assert (error["error"], error["doc"], "block" in error) == ("알 수 없는 문서입니다.", "memo", False)
        assert not (note.session.session_dir / "collab").exists()
    finally:
        client.close()


def test_screen_protocol_is_3():
    assert live.SCREEN_PROTOCOL == 3
    assert "memo" not in live.DOCS


def test_red_damaged_blocks_without_canonical_fails_closed_and_keeps_bytes(api):
    backend, _hub, _call = api
    session = backend.session_manager.create_session(title="Demo red")
    session.inputs_dir.mkdir(parents=True, exist_ok=True)
    raw = b'[{"id": "b1", "text": "important decision"'
    session.memo_blocks_path.write_bytes(raw)
    ops = memo_lines.parse([{"op": "put", "id": "b2", "base": None,
                             "value": value("new line"), "write": "w1"}])
    assert ops is not None
    with pytest.raises(memo_lines.DamagedMemoLines):
        memo_lines.apply(session, ops)
    assert session.memo_blocks_path.read_bytes() == raw
    assert not (session.inputs_dir / memo_lines.LINES_FILE).exists()
    with pytest.raises(memo_lines.DamagedMemoLines):
        memo_lines.read_lines(session)


def test_red_unreadable_blocks_without_canonical_fails_closed_and_keeps_bytes(api):
    backend, _hub, _call = api
    session = backend.session_manager.create_session(title="Demo red")
    session.inputs_dir.mkdir(parents=True, exist_ok=True)
    raw = b'[{"id": "b1", "text": "important decision"}]'
    session.memo_blocks_path.write_bytes(raw)
    real = Path.read_text

    def flaky(self, *args, **kwargs):
        if self.name == "memo_blocks.json":
            raise PermissionError("synthetic transient deny")
        return real(self, *args, **kwargs)

    ops = memo_lines.parse([{"op": "put", "id": "b2", "base": None,
                             "value": value("new line"), "write": "w1"}])
    assert ops is not None
    with mock.patch.object(Path, "read_text", flaky):
        with pytest.raises(memo_lines.DamagedMemoLines):
            memo_lines.apply(session, ops)
    assert session.memo_blocks_path.read_bytes() == raw
    assert not (session.inputs_dir / memo_lines.LINES_FILE).exists()


def test_red_blocks_damaged_with_canonical_stays_readable(note):
    note.session.memo_blocks_path.write_text("{damaged", encoding="utf-8")
    assert [line["value"]["text"] for line in
            memo_lines.read_lines(note.session)["memo_lines"]] == ["A0", "B0"]
    body = note.ok([note.put("c", "C", base=None)])
    assert body["results"][0]["status"] == "ok"
    assert [b["text"] for b in note.blocks_file()] == ["A0", "B0", "C"]


def test_red_malformed_canonical_row_raises_and_keeps_bytes(note):
    path = note.session.inputs_dir / memo_lines.LINES_FILE
    damaged = {"version": 1, "rev": 1, "lines": [{"id": "a", "rev": 1, "write": "w1"}]}
    path.write_text(json.dumps(damaged), encoding="utf-8")
    with pytest.raises(OSError):
        memo_lines.read_lines(note.session)
    with pytest.raises(OSError):
        memo_lines.read_blocks(note.session)
    assert json.loads(path.read_text(encoding="utf-8")) == damaged


def test_red_first_canonical_write_failure_broadcasts_and_remembers_nothing(note, monkeypatch):
    sent = []
    monkeypatch.setattr(note.hub, "broadcast", lambda message, skip=None: sent.append(message))
    rev = note.read()["memo_rev"]
    op = note.put("a", "A1", write="w-first-fail")
    real_write = memo_lines.atomic_write_json

    def fail_canonical(path, data):
        if path.name == memo_lines.LINES_FILE:
            raise OSError("synthetic canonical full")
        return real_write(path, data)

    monkeypatch.setattr(memo_lines, "atomic_write_json", fail_canonical)
    with pytest.raises(OSError):
        memo_lines.apply(note.session, memo_lines.parse([op]))
    assert sent == []
    assert note.lines_file()["rev"] == rev
    assert note.texts() == ["A0", "B0"]


def test_red_second_projection_write_failure_still_commits_broadcasts_counts_and_repairs(
        note, monkeypatch):
    note.hub.last_edit_at.clear()
    sent = []
    monkeypatch.setattr(note.hub, "broadcast", lambda message, skip=None: sent.append(message))
    token_before = note.token("a")
    with mock.patch.object(note.session, "save_memo_blocks",
                            side_effect=OSError("synthetic projection full")):
        note.save([note.put("a", "A2", base=token_before, write="w-proj-fail")])
    assert note.lines_file()["lines"][0]["text"] == "A2"
    assert any(isinstance(m, dict) and m.get("t") == "memo.line"
               and isinstance(m.get("line"), dict) and m["line"].get("text") == "A2" for m in sent)
    assert note.hub.counts()["editing"] == 1
    assert note.texts() == ["A2", "B0"]
    assert [b["text"] for b in note.blocks_file()] == ["A2", "B0"]


def test_red_read_repairs_a_stale_projection(note):
    note.ok([note.put("a", "A1")])
    note.session.save_memo_blocks([{"id": "a", "text": "torn copy"}])
    stale = note.session.memo_blocks_path.read_bytes()
    status, full = note.call("GET", f"/api/meetings/inputs?session_id={quote(note.sid)}")
    assert status == 200
    assert [b["text"] for b in full["memo_blocks"]] == ["A1", "B0"]
    assert note.session.memo_blocks_path.read_bytes() != stale
    assert [b["text"] for b in note.blocks_file()] == ["A1", "B0"]


def test_red_transcribe_without_memo_body_repairs_a_stale_projection(note):
    note.ok([note.put("b1", "saved memo", base=None)])
    note.session.save_memo_blocks([])
    status, data = _transcribe(note)
    assert status == 202, data
    assert [b["text"] for b in note.blocks_file()] == ["A0", "B0", "saved memo"]


def test_red_recent_consults_disk_besides_a_stale_cached_deque(note):
    note.ok([note.put("a", "A1", write="w-disk")])
    memo_lines.forget_writes()
    memo_lines._remember(note.sid, "a", "w-old")
    state = note.lines_file()
    line = next(line for line in state["lines"] if line["id"] == "a")
    assert line["write"] == "w-disk"
    assert "w-disk" in memo_lines._recent(note.sid, line)


def test_red_retry_after_restart_answers_from_disk_write(note):
    seed = note.token("a")
    note.ok([note.put("a", "A1", write="w1")])
    note.ok([note.put("a", "A2", write="w2")])
    memo_lines.forget_writes()
    rev = note.read()["memo_rev"]
    body = note.ok([note.put("a", "A2", base=seed, write="w2")])
    assert body["results"][0]["status"] == "ok"
    assert body["memo_rev"] == rev


def test_red_applied_group_retry_after_peer_delete_answers_gone_without_resurrection(note):
    note.ok([note.put("a", "cargo", write="wX")])
    tok = note.token("a")
    first = note.ok([note.put("a", "", base=tok, write="move-src", group="mv"),
                     note.put("nY", "cargo", base=None, write="move-dst", group="mv", after="a")])
    assert [r["status"] for r in first["results"]] == ["ok", "ok"]
    note.ok([note.delete("nY")])
    rev = note.read()["memo_rev"]
    ids_before = [line["id"] for line in note.read()["memo_lines"]]
    assert "nY" not in ids_before
    again = note.ok([note.put("a", "", base=tok, write="move-src", group="mv"),
                     note.put("nY", "cargo", base=None, write="move-dst", group="mv", after="a")])
    assert [(r["status"], "group_failed" in r) for r in again["results"]] == [("ok", False), ("gone", False)]
    assert again["memo_rev"] == rev
    assert [line["id"] for line in note.read()["memo_lines"]] == ids_before
    assert note.lines_file()["rev"] == rev


def test_red_applied_group_retry_after_restart_answers_gone_without_resurrection(note):
    note.ok([note.put("a", "cargo", write="wX")])
    tok = note.token("a")
    first = note.ok([note.put("a", "", base=tok, write="move-src", group="mv"),
                     note.put("nY", "cargo", base=None, write="move-dst", group="mv", after="a")])
    assert [r["status"] for r in first["results"]] == ["ok", "ok"]
    note.ok([note.delete("nY")])
    rev = note.read()["memo_rev"]
    ids_before = [line["id"] for line in note.read()["memo_lines"]]
    memo_lines.forget_writes()
    memo_lines._remember(note.sid, "a", "w-old")
    again = note.ok([note.put("a", "", base=tok, write="move-src", group="mv"),
                     note.put("nY", "cargo", base=None, write="move-dst", group="mv", after="a")])
    assert [(r["status"], "group_failed" in r) for r in again["results"]] == [("ok", False), ("gone", False)]
    assert again["memo_rev"] == rev
    assert [line["id"] for line in note.read()["memo_lines"]] == ids_before


def test_red_group_overflow_rejects_whole_without_partial_writes(note, monkeypatch):
    chunk = "x" * 5000
    note.ok([note.put(f"n{i}", chunk, base=None, write=f"fill{i}") for i in range(3)])
    assert sum(len(text) for text in note.texts()) == 15004
    sent = []
    monkeypatch.setattr(note.hub, "broadcast", lambda message, skip=None: sent.append(message))
    canonical_before = (note.session.inputs_dir / memo_lines.LINES_FILE).read_bytes()
    blocks_before = note.session.memo_blocks_path.read_bytes()
    rev = note.read()["memo_rev"]
    body = note.ok([note.put("b", "z" * 2502, write="g1", group="G"),
                    note.put("n3", "q" * 2600, base=None, write="g2", group="G"),
                    note.put("n4", "r" * 2600, base=None, write="g3", group="G")])
    assert [(r["status"], r.get("group_failed")) for r in body["results"]] == [("pending", True)] * 3
    assert body["memo_rev"] == rev
    assert note.texts() == ["A0", "B0"] + [chunk] * 3
    assert (note.session.inputs_dir / memo_lines.LINES_FILE).read_bytes() == canonical_before
    assert note.session.memo_blocks_path.read_bytes() == blocks_before
    assert sent == []


def test_red_net_neutral_group_at_full_cap_succeeds(note):
    note.ok([note.delete("a"), note.delete("b")])
    chunk = "x" * 5000
    note.ok([note.put(f"L{i}", chunk, base=None, write=f"fill{i}") for i in range(4)])
    assert sum(len(text) for text in note.texts()) == 20000
    body = note.ok([note.put("M", "m" * 5000, base=None, write="grow", group="MV", after="L3"),
                    note.delete("L0", write="shrink", group="MV")])
    assert [r["status"] for r in body["results"]] == ["ok", "ok"]
    assert sorted(note.texts()) == sorted([chunk] * 3 + ["m" * 5000])
    assert sum(len(text) for text in note.texts()) == 20000


def test_group_with_unguarded_add_between_shrink_and_growth_keeps_group_whole(note):
    note.ok([note.delete("a"), note.delete("b")])
    chunk = "x" * 5000
    note.ok([note.put(f"L{i}", chunk, base=None, write=f"fill{i}") for i in range(4)])
    assert sum(len(text) for text in note.texts()) == 20000
    tok = note.token("L0")
    body = note.ok([note.put("L0", "", base=tok, write="shrink", group="MV"),
                    note.put("P", "p" * 5000, base=None, write="steal"),
                    note.put("M", "m" * 5000, base=None, write="grow", group="MV")])
    assert [r["status"] for r in body["results"]] == ["ok", "invalid", "ok"]
    assert sorted(note.texts()) == sorted([chunk] * 3 + ["", "m" * 5000])
    assert sum(len(text) for text in note.texts()) == 20000


def test_red_stop_memo_safety_failure_still_stops_with_warning(note):
    _record(note)
    note.ok([note.put("v1", "Viewer line", base=None, after="a")])
    before = note.texts()
    canonical_before = (note.session.inputs_dir / memo_lines.LINES_FILE).read_bytes()
    with mock.patch.object(memo_lines, "merge_outside", side_effect=OSError("synthetic safety-net full")):
        status, data = _stop(note, memo_blocks=[{"id": "a", "text": "device copy of a"},
                                                {"id": "d1", "text": "Device line"}])
    assert status == 200, data
    assert data.get("ok") is True
    assert "memo_blocks" in data.get("warning_fields", [])
    assert note.texts() == before
    assert (note.session.inputs_dir / memo_lines.LINES_FILE).read_bytes() == canonical_before
    assert "memo_blocks" in {w.get("field") for w in note.session.pending_input_warnings()}


def test_red_canonical_count_and_emptiness_survive_a_stale_projection(api):
    from realminute.recording import _preparing_is_empty
    backend, _hub, _call = api
    session = backend.session_manager.create_session(status="preparing", title="")
    ops = memo_lines.parse([{"op": "put", "id": "b1", "base": None,
                             "value": value("synthetic saved memo"), "write": "w1"}])
    assert ops is not None
    memo_lines.apply(session, ops)
    assert memo_lines.read_lines(session)["memo_lines"][0]["value"]["text"] == "synthetic saved memo"
    session.save_memo_blocks([])
    assert session.memo_blocks_count() == 1
    assert not _preparing_is_empty(session, time.time() + 7200, 3600)


def test_red_damaged_canonical_is_not_pruned_as_empty(api):
    from realminute.recording import _preparing_is_empty
    backend, _hub, _call = api
    session = backend.session_manager.create_session(status="preparing", title="")
    assert _preparing_is_empty(session, time.time() + 7200, 3600)
    session.inputs_dir.mkdir(parents=True, exist_ok=True)
    (session.inputs_dir / memo_lines.LINES_FILE).write_text("{torn", encoding="utf-8")
    assert not _preparing_is_empty(session, time.time() + 7200, 3600)

