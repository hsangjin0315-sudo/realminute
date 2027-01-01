"""Live channel (realminute.live): WebSocket framing, the hub, shared-editing rooms, and the HTTP upgrade."""
from __future__ import annotations

import base64
import http.client
import io
import itertools
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from realminute import live, web  # noqa: E402
from realminute.recording import RecordingServer  # noqa: E402


def client_frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    """A browser-style (masked) frame."""
    mask = os.urandom(4)
    head = bytes([(0x80 if fin else 0) | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack("!H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack("!Q", n)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def read_server_frame(f) -> tuple[int, bytes]:
    b1, b2 = f.read(2)
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack("!H", f.read(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", f.read(8))[0]
    return b1 & 0x0F, f.read(n)


class Client:
    """One screen talking to Hub.serve over a socket pair."""

    def __init__(self, hub: live.Hub, name: str):
        self.sock, server_side = socket.socketpair()
        self.rf = self.sock.makefile("rb")
        rfile, wfile = server_side.makefile("rb"), server_side.makefile("wb", buffering=0)
        self.thread = threading.Thread(target=hub.serve, args=(rfile, wfile, {"id": f"{name}@example.com",
                                                                               "name": name}), daemon=True)
        self.thread.start()

    def send(self, message: dict) -> None:
        self.sock.sendall(client_frame(0x1, json.dumps(message).encode()))

    def recv(self, want: str, timeout: float = 5.0) -> dict:
        self.sock.settimeout(timeout)
        while True:
            op, data = read_server_frame(self.rf)
            if op == 0x1:
                msg = json.loads(data)
                if msg.get("t") == want:
                    return msg

    def close(self) -> None:
        try:
            self.sock.sendall(client_frame(0x8, b""))
        except OSError:
            pass
        self.sock.close()
        self.thread.join(5)


class FramingTest(unittest.TestCase):
    def test_accept_key_matches_rfc6455_example(self):
        self.assertEqual(live.accept_key("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")

    def test_masked_messages_of_every_length_class(self):
        for size in (0, 5, 125, 126, 70000):
            payload = os.urandom(size)
            op, data = live.read_message(io.BytesIO(client_frame(0x2, payload)), lambda *a: None)
            self.assertEqual((op, data), (2, payload), size)

    def test_fragments_join_and_pings_answered_in_between(self):
        seen = []
        raw = client_frame(0x1, b"ab", fin=False) + client_frame(0x9, b"p") + client_frame(0x0, b"cd")
        op, data = live.read_message(io.BytesIO(raw), lambda op, d: seen.append((op, d)))
        self.assertEqual((op, data, seen), (1, b"abcd", [(0x9, b"p")]))

    def test_unmasked_or_oversized_frames_are_refused(self):
        with self.assertRaises(live.ProtocolError):
            live.read_message(io.BytesIO(live.encode_frame(0x1, b"x")), lambda *a: None)
        big = bytes([0x82, 0x80 | 127]) + struct.pack("!Q", live.MAX_FRAME + 1)
        with self.assertRaises(live.ProtocolError):
            live.read_message(io.BytesIO(big), lambda *a: None)

    def test_close_frame_ends_the_stream(self):
        with self.assertRaises(EOFError):
            live.read_message(io.BytesIO(client_frame(0x8, b"")), lambda *a: None)


class _HubFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "s1"
        self.dir.mkdir()
        self.version = 3
        self.hub = self.new_hub()
        self.clients: list[Client] = []

    def tearDown(self):
        for c in self.clients:
            c.close()
        self.tmp.cleanup()

    def new_hub(self) -> live.Hub:
        hub = live.Hub()
        hub.resolve = lambda sid: (self.dir, self.version, {"session_id": sid}) if sid == "s1" else None
        hub.live_sessions = lambda: [{"session_id": "s9", "status": "recording", "owner_name": "Demo Kim"}]
        return hub

    def client(self, name: str, hub: live.Hub | None = None) -> Client:
        c = Client(hub or self.hub, name)
        self.clients.append(c)
        return c


class HubTest(_HubFixture):
    def test_hello_lists_live_sessions_and_presence_follows_screens(self):
        a = self.client("Ana")
        hello = a.recv("hello")
        self.assertEqual(hello["me"]["name"], "Ana")
        self.assertEqual(hello["sessions"][0]["owner_name"], "Demo Kim")
        b = self.client("Ben")
        b.recv("hello")
        deadline = time.time() + 5
        while time.time() < deadline:
            if "Ben" in a.recv("presence")["presence"]["online"]:
                break
        else:
            self.fail("Ana never heard that Ben came online")
        self.assertEqual(self.hub.counts()["screens"], 2)

    def test_focus_shows_where_each_person_is_with_their_own_color(self):
        a, b = self.client("Ana"), self.client("Ben")
        me = a.recv("hello")["me"]
        b.recv("hello")
        self.assertNotIn("@", json.dumps(self.hub.presence()["people"]))   # no user ids (mail addresses) on screen
        b.send({"t": "focus", "sid": "s1", "field": "memo:b-7"})
        deadline = time.time() + 5
        while time.time() < deadline:
            people = a.recv("presence")["presence"]["people"]
            ben = [p for p in people if p["name"] == "Ben"]
            if ben and ben[0]["field"]:
                break
        else:
            self.fail("Ana never saw where Ben is")
        self.assertEqual((ben[0]["sid"], ben[0]["field"]), ("s1", "memo:b-7"))
        ana = [p for p in people if p["name"] == "Ana"][0]
        self.assertEqual(ana["who"], me["who"])
        self.assertNotEqual(ana["color"], ben[0]["color"])
        # Being in a box is not editing: restarts must not wait for it.
        self.assertEqual(self.hub.counts()["editing"], 0)
        b.send({"t": "focus", "sid": "s1", "field": "memo:\n"})
        self.assertIn("위치", b.recv("error")["error"])

    def test_people_never_carry_the_user_id_even_without_a_name(self):
        nameless = Client.__new__(Client)
        nameless.sock, server_side = socket.socketpair()
        nameless.rf = nameless.sock.makefile("rb")
        nameless.thread = threading.Thread(target=self.hub.serve, args=(server_side.makefile("rb"),
                                           server_side.makefile("wb", buffering=0), {"id": "dee@example.com"}),
                                           daemon=True)
        nameless.thread.start()
        self.clients.append(nameless)
        nameless.recv("hello")
        self.assertNotIn("@", json.dumps(self.hub.presence()["people"]))

    def test_a_person_keeps_one_color_across_screens_until_the_last_closes(self):
        a1, a2 = self.client("Ana"), self.client("Ana")
        a1.recv("hello"), a2.recv("hello")
        colors = {p["color"] for p in self.hub.presence()["people"]}
        self.assertEqual(len(colors), 1)
        a2.close()
        self.clients.remove(a2)
        deadline = time.time() + 5
        while time.time() < deadline and len(self.hub.presence()["people"]) > 1:
            time.sleep(0.02)
        self.assertEqual(len(self.hub.colors), 1)
        a1.close()
        self.clients.remove(a1)
        while time.time() < deadline and self.hub.colors:
            time.sleep(0.02)
        self.assertEqual(self.hub.colors, {})

    def test_first_joiner_seeds_once_updates_relay_and_reach_disk(self):
        a, b = self.client("Ana"), self.client("Ben")
        a.recv("hello"), b.recv("hello")
        a.send({"t": "edit.join", "sid": "s1"})
        sa = a.recv("edit.state")
        b.send({"t": "edit.join", "sid": "s1"})
        sb = b.recv("edit.state")
        self.assertEqual((sa["seed"], sb["seed"], sa["base"]), (True, False, 3))
        u = base64.b64encode(b"seed-update").decode()
        a.send({"t": "edit.update", "sid": "s1", "u": u})
        got = b.recv("edit.update")
        self.assertEqual((got["u"], got["from"]), (u, "Ana"))
        self.assertEqual(self.hub.counts()["editing"], 2)
        lines = (self.dir / "collab" / "edit.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(lines[0]), {"base": 3})
        self.assertEqual(json.loads(lines[-1]), {"u": u})
        self.assertEqual(self.hub.presence()["editing"]["s1"], ["Ana", "Ben"])

    def test_log_survives_a_restart(self):
        a = self.client("Ana")
        a.recv("hello")
        a.send({"t": "edit.join", "sid": "s1"})
        a.recv("edit.state")
        u = base64.b64encode(b"typed").decode()
        a.send({"t": "edit.update", "sid": "s1", "u": u})
        deadline = time.time() + 5
        while time.time() < deadline and "typed" not in str(self.hub.rooms["s1"].updates and
                                                            base64.b64decode(self.hub.rooms["s1"].updates[-1])):
            time.sleep(0.02)
        restarted = self.new_hub()
        c = self.client("Ana", restarted)
        c.recv("hello")
        c.send({"t": "edit.join", "sid": "s1"})
        state = c.recv("edit.state")
        self.assertEqual((state["updates"], state["seed"]), ([u], False))

    def test_new_minutes_version_starts_a_fresh_log_and_keeps_the_old(self):
        room = live.Room("s1", self.dir)
        room.restart_at(3)
        room.append(base64.b64encode(b"old").decode())
        self.version = 5
        hub = self.new_hub()
        a = self.client("Ana", hub)
        a.recv("hello")
        a.send({"t": "edit.join", "sid": "s1"})
        state = a.recv("edit.state")
        self.assertEqual((state["base"], state["updates"], state["seed"]), (5, [], True))
        self.assertTrue((self.dir / "collab" / "edit-3.jsonl").is_file())

    def test_updates_outside_a_room_or_not_base64_are_refused(self):
        a = self.client("Ana")
        a.recv("hello")
        a.send({"t": "edit.update", "sid": "s1", "u": "AAAA"})
        self.assertIn("편집 방", a.recv("error")["error"])
        a.send({"t": "edit.join", "sid": "nope"})
        self.assertIn("찾을 수 없", a.recv("error")["error"])

    def test_session_changes_are_sent_only_when_something_visible_changed(self):
        a = self.client("Ana")
        a.recv("hello")
        row = {"session_id": "s1", "status": "recording", "owner_name": "Ana"}
        self.hub.session_changed(row)
        self.assertEqual(a.recv("session")["session"]["status"], "recording")
        self.hub.session_changed(dict(row))            # same again: nothing
        self.hub.session_changed({**row, "status": "completed"})
        self.assertEqual(a.recv("session")["session"]["status"], "completed")

    def test_save_moves_the_room_base_and_tells_members(self):
        a = self.client("Ana")
        a.recv("hello")
        a.send({"t": "edit.join", "sid": "s1"})
        a.recv("edit.state")
        self.hub.saved("s1", 4, "Ben")
        msg = a.recv("edit.saved")
        self.assertEqual((msg["version"], msg["by"]), (4, "Ben"))
        self.assertEqual(self.hub.rooms["s1"].base, 4)

    def test_compact_snapshot_keeps_updates_accepted_while_in_flight(self):
        """#321: a snapshot bound to log boundary n keeps updates appended after n."""
        class _Screen:
            def __init__(self, name):
                self.name = name
                self.rooms = set()
                self.closed = False
                self.sent = []
            def send(self, message):
                self.sent.append(message)
                return True

        def enc(s):
            return base64.b64encode(s.encode()).decode()

        old_max = live.MAX_LOG_LINES
        live.MAX_LOG_LINES = 8
        try:
            a, b = _Screen("Ana"), _Screen("Ben")
            self.hub.join(a, "s1")
            self.hub.join(b, "s1")
            room = self.hub.rooms["s1"]
            state = [m for m in a.sent if m.get("t") == "edit.state"][-1]
            self.assertEqual(state["seq"], 0)
            for i in range(9):
                self.hub.update(a, "s1", enc(f"u{i}"))
            compacts = [m for m in a.sent if m.get("t") == "edit.compact"]
            self.assertTrue(compacts)
            n = compacts[-1]["n"]
            self.assertIsInstance(n, int)
            relayed = [m for m in b.sent if m.get("t") == "edit.update"][-1]
            self.assertIsInstance(relayed["seq"], int)
            # B's edit is accepted after the compact request but before A's snapshot.
            ub = enc("B-newer")
            self.hub.update(b, "s1", ub)
            snap = enc("A-snapshot")
            self.hub.update(a, "s1", snap, snapshot=True, n=n)
            self.assertEqual(room.updates[0], snap)
            self.assertIn(ub, room.updates)
            # A snapshot carries nothing new: nobody is told about it.
            self.assertFalse([m for m in b.sent if m.get("t") == "edit.update"
                              and m.get("u") == snap])
            # Durable: a restart replays the snapshot and the kept suffix.
            self.assertEqual(live.Room("s1", self.dir).updates, room.updates)
            c = _Screen("Cai")
            self.hub.join(c, "s1")
            joined = [m for m in c.sent if m.get("t") == "edit.state"][-1]
            self.assertEqual(joined["updates"], room.updates)
        finally:
            live.MAX_LOG_LINES = old_max

    def test_stale_or_invalid_snapshot_boundary_never_drops_updates(self):
        """#321: a repeated, zero, negative or far-future boundary is kept as an
        ordinary update instead of replacing the log."""
        class _Screen:
            def __init__(self, name):
                self.name = name
                self.rooms = set()
                self.closed = False
                self.sent = []
            def send(self, message):
                self.sent.append(message)
                return True

        def enc(s):
            return base64.b64encode(s.encode()).decode()

        a = _Screen("Ana")
        self.hub.join(a, "s1")
        room = self.hub.rooms["s1"]
        for i in range(3):
            self.hub.update(a, "s1", enc(f"u{i}"))
        n = room.next_seq
        first = enc("snap-1")
        self.hub.update(a, "s1", first, snapshot=True, n=n)
        self.assertEqual(room.updates, [first])
        for bad in (n, 0, -3, 10 ** 18):
            self.hub.update(a, "s1", enc(f"stale-{bad}"), snapshot=True, n=bad)
        self.assertEqual(room.updates[0], first)
        self.assertEqual(len(room.updates), 5)
        self.assertEqual(live.Room("s1", self.dir).updates, room.updates)

    def test_legacy_snapshot_responses_do_not_request_more_snapshots(self):
        """A pre-boundary browser answers compact without n, including after reconnect."""
        class _Screen:
            def __init__(self, name):
                self.name = name
                self.rooms = set()
                self.closed = False
                self.sent = []
                self.pending = []
            def send(self, message):
                self.sent.append(message)
                if message.get("t") == "edit.compact":
                    self.pending.append(message)
                return True

        def enc(s):
            return base64.b64encode(s.encode()).decode()

        old_max = live.MAX_LOG_LINES
        live.MAX_LOG_LINES = 2
        try:
            for doc in ("minutes",):
                with self.subTest(doc=doc):
                    hub = self.new_hub()
                    a, b = _Screen("Ana"), _Screen("Ben")
                    hub.handle(a, {"t": "edit.join", "sid": "s1", "doc": doc})
                    hub.handle(b, {"t": "edit.join", "sid": "s1", "doc": doc})
                    originals = [enc(f"{doc}-u{i}") for i in range(3)]
                    for u in originals:
                        hub.handle(a, {"t": "edit.update", "sid": "s1", "doc": doc, "u": u})
                    room = hub.rooms[live.room_key("s1", doc)]
                    before = room.path.read_bytes()
                    self.assertEqual(len(a.pending), 1)
                    snapshot = enc(f"{doc}-legacy-state")
                    responses = 0
                    # Bound the simulated event loop so a regression fails instead of hanging.
                    while a.pending and responses < 4:
                        a.pending.pop(0)
                        hub.handle(a, {"t": "edit.snapshot", "sid": "s1", "doc": doc, "u": snapshot})
                        responses += 1
                    self.assertEqual(responses, 1)
                    self.assertEqual(a.pending, [])
                    self.assertEqual(room.updates, originals + [snapshot])
                    self.assertTrue(room.path.read_bytes().startswith(before))
                    self.assertEqual(live.Room("s1", self.dir, doc).updates, room.updates)
                    # Duplicate/late legacy responses are still acknowledged and relayed safely.
                    for seq in (4, 5):
                        hub.handle(a, {"t": "edit.snapshot", "sid": "s1", "doc": doc, "u": snapshot})
                        self.assertEqual(a.sent[-1], {"t": "edit.ack", "sid": "s1", "doc": doc, "seq": seq})
                        self.assertEqual(b.sent[-1]["u"], snapshot)
                        self.assertEqual(b.sent[-1]["seq"], seq)
                        self.assertEqual(a.pending, [])
                        self.assertTrue(room.path.read_bytes().startswith(before))
                    self.assertEqual(room.updates, originals + [snapshot] * 3)
                    # An ordinary edit still requests compaction, and a modern response completes it.
                    hub.handle(a, {"t": "edit.update", "sid": "s1", "doc": doc, "u": enc("next-edit")})
                    self.assertEqual(len(a.pending), 1)
                    request = a.pending.pop()
                    compacted = enc("modern-state")
                    hub.handle(a, {"t": "edit.snapshot", "sid": "s1", "doc": doc,
                                   "u": compacted, "n": request["n"]})
                    self.assertEqual(a.pending, [])
                    self.assertEqual(room.updates, [compacted])
                    reloaded = live.Room("s1", self.dir, doc)
                    self.assertEqual((reloaded.base, reloaded.updates), (room.base, [compacted]))
        finally:
            live.MAX_LOG_LINES = old_max

    def test_invalid_snapshot_responses_preserve_history_without_feedback(self):
        class _Screen:
            def __init__(self):
                self.name = "Ana"
                self.rooms = set()
                self.closed = False
                self.sent = []
            def send(self, message):
                self.sent.append(message)
                return True

        old_max = live.MAX_LOG_LINES
        live.MAX_LOG_LINES = 2
        try:
            for doc in ("minutes",):
                hub, a = self.new_hub(), _Screen()
                hub.handle(a, {"t": "edit.join", "sid": "s1", "doc": doc})
                room = hub.rooms[live.room_key("s1", doc)]
                for _ in range(3):
                    hub.update(a, "s1", "AAAA", doc=doc)
                n = room.next_seq
                hub.update(a, "s1", "AQAA", snapshot=True, doc=doc, n=n)
                for _ in range(3):
                    hub.update(a, "s1", "AgAA", doc=doc)
                before = room.path.read_bytes()
                expected = list(room.updates)
                requests = len([m for m in a.sent if m.get("t") == "edit.compact"])
                for bad in (n, 0, -3, 10 ** 18, None, True, "invalid"):
                    with self.subTest(doc=doc, n=bad):
                        hub.handle(a, {"t": "edit.snapshot", "sid": "s1", "doc": doc, "u": "AwAA", "n": bad})
                        expected.append("AwAA")
                        self.assertEqual(room.updates, expected)
                        self.assertEqual(len([m for m in a.sent if m.get("t") == "edit.compact"]), requests)
                        self.assertEqual(a.sent[-1]["t"], "edit.ack")
                        self.assertTrue(room.path.read_bytes().startswith(before))
                        reloaded = live.Room("s1", self.dir, doc)
                        self.assertEqual((reloaded.base, reloaded.updates), (room.base, expected))
        finally:
            live.MAX_LOG_LINES = old_max

    def test_sender_ack_lets_a_lone_editor_answer_compact(self):
        """#321 review: a lone editor gets no remote edit.update, so without an
        edit.ack for its own updates its prefix stays at -1 and compaction stalls."""
        class _Screen:
            def __init__(self, name):
                self.name = name
                self.rooms = set()
                self.closed = False
                self.sent = []
            def send(self, message):
                self.sent.append(message)
                return True

        def enc(s):
            return base64.b64encode(s.encode()).decode()

        old_max = live.MAX_LOG_LINES
        live.MAX_LOG_LINES = 4
        try:
            a = _Screen("Ana")
            self.hub.join(a, "s1")
            room = self.hub.rooms["s1"]
            for i in range(5):
                self.hub.update(a, "s1", enc(f"u{i}"))
            acks = [m for m in a.sent if m.get("t") == "edit.ack"]
            self.assertEqual([m["seq"] for m in acks], [0, 1, 2, 3, 4])
            compacts = [m for m in a.sent if m.get("t") == "edit.compact"]
            self.assertTrue(compacts)
            n = compacts[-1]["n"]
            self.assertEqual(n, 5)
            # The fixed client advances its contiguous prefix on ack alone.
            applied, seen = -1, set()
            for m in acks:
                seen.add(m["seq"])
                while applied + 1 in seen:
                    seen.discard(applied + 1)
                    applied += 1
            self.assertGreaterEqual(applied, n - 1)
            snap = enc("lone-snapshot")
            self.hub.update(a, "s1", snap, snapshot=True, n=n)
            self.assertEqual(room.updates, [snap])
            self.assertEqual(live.Room("s1", self.dir).updates, [snap])
        finally:
            live.MAX_LOG_LINES = old_max

class SharedAdmissionTableTest(unittest.TestCase):
    def test_only_the_joined_screen_of_the_same_account_is_admitted(self):
        account = {"id": "local:editor", "name": "Demo editor", "groups": ["admin"]}
        members = {"request shape": dict(account), "account record": {**account, "email": "editor@example.com"}}
        requesters = {"same": account, "renamed": {**account, "name": "Renamed"},
                      "other": {**account, "id": "local:other"}, "signed out": {}}
        for held, requester, room_id, join, screen, closed, joined in itertools.product(
                members, requesters, ("current", "stale"), ("current", "stale"), ("current", "other"),
                (False, True), (False, True)):
            member = SimpleNamespace(user=members[held], screen="screen", closed=closed,
                                     rooms={"sid"} if joined else set())
            room = SimpleNamespace(generation="current", unavailable=False, restore_marker=None, sid="sid",
                                   members=[member], bindings={id(member): "current"})
            admission = {"room": room_id, "join": join, "screen": "screen" if screen == "current" else "x"}
            allowed = (requester in ("same", "renamed") and room_id == join == screen == "current"
                       and not closed and joined)
            with self.subTest(held=held, requester=requester, admission=admission, closed=closed, joined=joined):
                if allowed:
                    live.Hub().check_shared_admission(room, admission, requesters[requester])
                else:
                    with self.assertRaises(live.SharedRestoreConflict):
                        live.Hub().check_shared_admission(room, admission, requesters[requester])


class TypingTest(_HubFixture):
    def screens(self, *places):
        clients = []
        for name, sid in places:
            c = self.client(name)
            c.recv("hello")
            if sid:
                c.send({"t": "focus", "sid": sid, "field": ""})
            clients.append(c)
        deadline = time.time() + 5
        want = sorted(sid for _, sid in places)
        while time.time() < deadline and sorted(p["sid"] for p in self.hub.presence()["people"]) != want:
            time.sleep(0.02)
        return clients

    def test_hello_carries_the_screen_protocol(self):
        hello = self.client("Ana").recv("hello")
        self.assertEqual(hello["screen"], live.SCREEN_PROTOCOL)
        self.assertIsInstance(hello["me"]["screen"], str)

    def test_typing_reaches_other_screens_on_the_same_meeting_only(self):
        ana, ben, cai = self.screens(("Ana", "s1"), ("Ben", "s1"), ("Cai", "s2"))
        ana.send({"t": "typing", "sid": "s1", "field": "info:venue", "on": True})
        got = ben.recv("typing")
        ana_person = next(p for p in self.hub.presence()["people"] if p["name"] == "Ana")
        self.assertEqual(got, {"t": "typing", "sid": "s1", "field": "info:venue", "on": True,
                               "screen": ana_person["screen"], "who": ana_person["who"], "name": "Ana",
                               "color": ana_person["color"]})
        self.assertNotIn("@", json.dumps(got))
        self.assertEqual(self.hub.counts()["editing"], 0)
        ana.send({"t": "typing", "sid": "s1", "field": "info:venue", "on": False})
        self.assertFalse(ben.recv("typing")["on"])
        for other in (ana, cai):
            with self.assertRaises(socket.timeout):
                other.recv("typing", timeout=0.3)

    def test_closing_while_typing_tells_the_others_it_stopped(self):
        ana, ben = self.screens(("Ana", "s1"), ("Ben", "s1"))
        ana.send({"t": "typing", "sid": "s1", "field": "info:title", "on": True})
        self.assertTrue(ben.recv("typing")["on"])
        ana.close()
        self.clients.remove(ana)
        off = ben.recv("typing")
        self.assertEqual((off["field"], off["on"], off["name"]), ("info:title", False, "Ana"))

    def test_closing_turns_off_every_box_still_on_after_another_box_stopped(self):
        ana, ben = self.screens(("Ana", "s1"), ("Ben", "s1"))
        ana.send({"t": "typing", "sid": "s1", "field": "info:title", "on": True})
        ana.send({"t": "typing", "sid": "s1", "field": "info:venue", "on": True})
        ana.send({"t": "typing", "sid": "s1", "field": "info:title", "on": False})
        self.assertEqual([ben.recv("typing")["on"] for _ in range(3)], [True, True, False])
        ana.close()
        self.clients.remove(ana)
        off = ben.recv("typing")
        self.assertEqual((off["field"], off["on"]), ("info:venue", False))

    def test_bad_typing_messages_are_refused(self):
        (ana,) = self.screens(("Ana", "s1"))
        for message in ({"sid": "s1", "field": "info:venue", "on": "yes"}, {"sid": "s1", "field": "", "on": True},
                        {"sid": "s1", "field": "info:\n", "on": True}):
            ana.send({"t": "typing", **message})
            self.assertIn("입력 중", ana.recv("error")["error"])


class DocumentTest(_HubFixture):
    def test_unknown_document_is_refused(self):
        a = self.client("Ana")
        a.recv("hello")
        for doc in ("slides", "memo"):
            a.send({"t": "edit.join", "sid": "s1", "doc": doc})
            error = a.recv("error")
            self.assertEqual((error["error"], error["doc"]), ("알 수 없는 문서입니다.", doc))
        self.assertEqual(self.hub.rooms, {})

    def test_looking_at_a_note_does_not_hold_off_restarts_but_joining_the_minutes_does(self):
        a, b = self.client("Ana"), self.client("Ben")
        a.recv("hello"), b.recv("hello")
        a.send({"t": "focus", "sid": "s1", "field": "memo:b1"})
        deadline = time.time() + 5
        while time.time() < deadline and not any(p["sid"] == "s1" for p in self.hub.presence()["people"]):
            time.sleep(0.02)
        self.assertEqual(self.hub.counts()["editing"], 0)
        b.send({"t": "edit.join", "sid": "s1"})
        b.recv("edit.state")
        self.assertEqual(self.hub.counts()["editing"], 1)
        self.assertEqual(set(self.hub.presence()), {"online", "editing", "people", "editing_screens"})

    def test_removed_session_is_announced(self):
        a = self.client("Ana")
        a.recv("hello")
        a.send({"t": "edit.join", "sid": "s1"})
        a.recv("edit.state")
        self.hub.session_removed("s1")
        self.assertEqual(a.recv("session")["session"], {"session_id": "s1", "status": "deleted"})
        self.assertEqual(self.hub.rooms, {})


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write_json(self, status, payload) -> None:
        body = json.dumps(payload).encode()
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        if not self._route_meetings_get(parsed.path, parse_qs(parsed.query), parsed):
            self._write_json(404, {"ok": False})


class UpgradeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def test_upgrade_handshake_and_hello_through_the_meetings_handler(self):
        sock = socket.create_connection(self.server.server_address, timeout=5)
        sock.sendall(b"GET /api/meetings/ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
        f = sock.makefile("rb")
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            head += f.read(1)
        self.assertEqual(head.split(b"\r\n")[0], b"HTTP/1.1 101 Switching Protocols")  # browsers need 1.1
        self.assertIn(b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", head)
        op, data = read_server_frame(f)
        self.assertEqual(json.loads(data)["t"], "hello")
        sock.sendall(client_frame(0x8, b""))
        sock.close()

    def test_plain_get_is_refused_and_live_counts_are_readable(self):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        conn.request("GET", "/api/meetings/ws")
        self.assertEqual(conn.getresponse().status, 400)
        conn.close()
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        conn.request("GET", "/api/meetings/live")
        body = json.loads(conn.getresponse().read())
        conn.close()
        self.assertEqual(set(body) >= {"screens", "editing", "presence"}, True)


class MinutesRoomSwitchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dirs = {}
        for sid in ("s1", "s2"):
            d = Path(self.tmp.name) / sid
            d.mkdir()
            self.dirs[sid] = d
        self.hub = live.Hub()
        self.hub.resolve = lambda sid: (self.dirs[sid], 1, {"session_id": sid}) if sid in self.dirs else None
        self.clients: list[Client] = []

    def tearDown(self):
        for c in self.clients:
            c.close()
        self.tmp.cleanup()

    def client(self, name: str) -> Client:
        c = Client(self.hub, name)
        self.clients.append(c)
        return c

    def test_joining_another_meetings_minutes_leaves_the_old_room(self):
        a = self.client("Ana")
        a.recv("hello")
        a.send({"t": "edit.join", "sid": "s1"})
        a.recv("edit.state")
        a.send({"t": "edit.join", "sid": "s2"})
        state = a.recv("edit.state")
        self.assertEqual((state["sid"], state["doc"]), ("s2", "minutes"))
        conn = self.hub.rooms["s2"].members[0]
        self.assertNotIn(conn, self.hub.rooms["s1"].members)
        self.assertEqual(conn.rooms, {"s2"})
        # What the screen sends to the old room is refused instead of landing in its log.
        u = base64.b64encode(b"stale-writes").decode()
        a.send({"t": "edit.update", "sid": "s1", "u": u})
        self.assertIn("편집 방", a.recv("error")["error"])
        # The new room still works.
        a.send({"t": "edit.update", "sid": "s2", "u": u})
        deadline = time.time() + 5
        log = self.dirs["s2"] / "collab" / "edit.jsonl"
        while time.time() < deadline and not (log.is_file() and u in log.read_text()):
            time.sleep(0.02)
        self.assertIn(u, log.read_text())


if __name__ == "__main__":
    unittest.main()
