"""Live channel: one WebSocket per open screen, for who is working, session changes and shared editing.

Why a socket: the screen must learn at once when a teammate starts recording, when a job moves on, and when
the meeting server goes away (the socket drops). Shared editing of one minutes document needs both
directions, which is why this is a WebSocket rather than server-sent events.

No third-party package: the framing below is the small part of RFC 6455 a browser needs (text, binary,
ping/pong, close, continuation frames, client masking).

Messages are JSON text frames.

Server to screen
    {"t": "hello", "me": {...}, "sessions": [summary...], "presence": {...}, "screen": SCREEN_PROTOCOL}
    {"t": "session", "session": summary}                    a session's visible state changed
    {"t": "presence", "presence": {"online": [names], "editing": {sid: [names]},
                                   "people": [{"who", "name", "color", "sid", "field"}...]}}
    {"t": "edit.state", "sid", "base", "updates": [b64...], "seed": bool, "seq": seq of updates[0]}
    {"t": "edit.update", "sid", "u": b64, "from": name, "seq": its number in the log}
    {"t": "edit.ack", "sid", "seq": number the sender's own update got in the log}
    {"t": "edit.compact", "sid", "n": cover updates with seq < n in the snapshot}
    {"t": "edit.reset", "sid", "doc", "version"?}         replaced outside the room: retain drafts, join saved text again
    {"t": "memo.line", "sid", "id", "line": {text, clock_ts, audio_sec, source} | null, "token": str | null,
     "after": id | null, "rev"}                            a memo line was stored (null: deleted); sent to every
                                                            screen, the saving one too, in rev order per meeting
    {"t": "typing", "sid", "field", "on": bool, "screen", "who", "name", "color"}   another screen on this meeting
                                                            started or stopped typing in a box
    {"t": "error", "error": "..."}
Minutes admissions optionally carry a client "join" token. State and subsequent messages echo that token
and a server "room" generation; updated clients must return both on updates/snapshots. Relays capture
the recipient admission before releasing the room lock, so delayed publications cannot enter a new join.
Minutes state also includes "recoveries": archived {id, base, updates} for explicit private draft review.
Every edit.* message may carry "doc"; "minutes" (the default) is the only shared document. The memo is saved line
by line through POST /api/meetings/memo (realminute.memo_lines) and announced with memo.line.
Screen to server
    {"t": "edit.join", "sid", "base"} / {"t": "edit.leave", "sid"}
    {"t": "edit.update", "sid", "u": b64} / {"t": "edit.snapshot", "sid", "u": b64, "n": boundary from edit.compact}
    {"t": "focus", "sid", "field", "recording": {"sid", "paused"}?}
    {"t": "typing", "sid", "field", "on": bool}              typing started or stopped in that box (field names as focus)

people has one entry per open screen: screen (unique per connection), who (a short hash of the user id, the same on every screen of that person),
a `recording` value when present holds the meeting this screen is recording and whether it is paused,
a color number no other person online has, and where that screen is (sid "" = no meeting open, field "" = only
looking). Focus is shown to teammates only.

Shared editing keeps the server ignorant of the document format: updates are opaque (Yjs on the screen).
Every update is appended to `<session>/collab/edit.jsonl` before it is relayed, so a restart loses nothing;
screens rejoin and merge. The log belongs to one base version: when the current minutes version is no longer
the log's base and nobody is in the room, the old log is kept as `edit-<base>.jsonl` and a new one starts.
The first screen to join an empty log is asked to seed it with the current text (`seed: true`); only one
screen is asked until the seed arrives.
"""
from __future__ import annotations

import base64
import functools
import datetime
import hashlib
import json
import logging
import os
import socket
import struct
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .fileio import open_session_write, read_session_bytes, require_session_folders
from .minutes_artifacts import MinutesArtifacts

from realminute import access

_LOG = logging.getLogger(__name__)

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 2 * 1024 * 1024          # one message (a snapshot of a long minutes document fits)
MAX_LOG_LINES = 400                  # ask for a snapshot past this many updates
PING_SEC = 20                        # Cloudflare closes idle sockets after 100 s
COLORS = 8                           # palette size on the screen (apps/web lib/live-core.ts PALETTE)
FOCUS_MAX = 200                      # longest sid or field name a screen may report (sids carry the title)
IDLE_SEC = 60                        # nothing (not even a pong) for this long: the screen is gone
SCREEN_PROTOCOL = 3
DOCS = {"minutes": "edit.jsonl"}
EDIT_ACTIVE_SEC = 120
LIVE_STAGES = {"queued", "running", "transcribed", "authoring"}  # apps/web lib/policy.ts WORKING_STAGES
SUMMARY_KEYS = ("session_id", "title", "owner", "owner_name", "status", "transcribe_status",
                "review_stage", "minutes_current_version", "recording_source", "note_revision",
                # 회의 정보(머리글의 정본). info_rev는 참석자 입력·사업까지 묶은 짧은 해시다.
                "venue", "agenda", "participants_status", "meeting_date", "meeting_time", "info_rev",
                "project", "project_id", "project_source",
                # 함께 녹음(#314): 붙은 예비 녹음과, 녹음이 기기에서 끝났는지(manual)·서버가 끝냈는지(auto).
                "stop_reason", "backup_sources",
                # 끊긴 녹음(#626): 서버가 끝내지 않으므로 목록·회의 화면이 실시간으로
                # 바뀌고 알림을 보내야 한다. 값은 세션 _live_fields에서 계산된다.
                "recording_stalled", "paused_end_allowed", "audio_silence_sec", "paused",
                "recording_relay", "relay_behind_parts", "relay_sealed",
                "recording_finish_requested", "recording_finish_pending", "recording_upload_complete",
                "recording_finish_unverified", "recording_finish_main_unverified", "recording_finish_acknowledged")


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")


def encode_frame(opcode: int, payload: bytes) -> bytes:
    head = bytes([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


class ProtocolError(Exception):
    pass


def _read_exact(rfile, n: int) -> bytes:
    data = rfile.read(n)
    if data is None or len(data) < n:
        raise EOFError
    return data


def read_message(rfile, on_control: Callable[[int, bytes], None], limit: int = MAX_FRAME) -> tuple[int, bytes]:
    """Next data message (opcode 1 text or 2 binary). Control frames go to on_control in between."""
    opcode, parts, total = 0, [], 0
    while True:
        b1, b2 = _read_exact(rfile, 2)
        fin, op = b1 & 0x80, b1 & 0x0F
        if not b2 & 0x80:
            raise ProtocolError("client frames must be masked")
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", _read_exact(rfile, 2))[0]
        elif n == 127:
            n = struct.unpack("!Q", _read_exact(rfile, 8))[0]
        if n > limit or total + n > limit:
            raise ProtocolError("message too large")
        mask = _read_exact(rfile, 4)
        raw = _read_exact(rfile, n)
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(raw)) if n else b""
        if op >= 0x8:
            if not fin or n > 125:
                raise ProtocolError("bad control frame")
            on_control(op, payload)
            if op == 0x8:
                raise EOFError
            continue
        if op == 0:
            if not opcode:
                raise ProtocolError("continuation without a start")
        else:
            if opcode:
                raise ProtocolError("new message inside a fragmented one")
            opcode = op
        parts.append(payload)
        total += n
        if fin:
            return opcode, b"".join(parts)


class Conn:
    def __init__(self, wfile, user: Dict[str, str], sock: Optional[socket.socket] = None):
        self.wfile, self.user, self.sock = wfile, user, sock
        self.level: Optional[Callable[[str], int]] = None
        self.authored: Optional[Callable[[str], bool]] = None
        self.refused: Optional[Callable[[str], None]] = None
        self.known: Optional[Callable[[str], bool]] = None
        self.can_record: Optional[Callable[[str], bool]] = None
        self.caption_stream: Optional[Callable[["Conn", dict], None]] = None
        self.lock = threading.Lock()
        self.rooms: set[str] = set()
        self.closed = False
        self.last_seen = time.time()
        self.note_admission: tuple[str, str, str, str] | None = None
        self.recording: dict | None = None
        self.focus = ("", "")                    # (sid, field) this screen reports; see Hub.focus
        self.typing_in: set[tuple[str, str]] = set()
        # The user id may be a mail address: screens get only a short hash to tell people apart. Without an id
        # (a host that does not say who is asking) each screen is its own person rather than all being one.
        uid = str(user.get("id") or user.get("name") or "") or os.urandom(8).hex()
        self.who = hashlib.sha1(uid.encode("utf-8")).hexdigest()[:10]
        self.screen = uuid.uuid4().hex
        self.alone = False
        self.session_alive: Optional[Callable[[], bool]] = None

    @property
    def name(self) -> str:
        return self.user.get("name") or self.user.get("id") or "이름 없음"

    def send(self, message: Dict[str, Any]) -> bool:
        if _ended(self.session_alive):
            self.shutdown()
            return False
        # A guest may view no meeting; a row sent before its meeting can be judged would never be updated.
        if self.alone and message.get("t") == "session":
            return True
        if self.level is not None:
            message = scoped(message, self.level, self.user.get("id"), self.known)
            if message is None:
                return True
        if self.alone and "presence" in message:
            message = {**message, "presence": _presence_of(message["presence"], self.who, self.name)}
        return self.send_raw(0x1, json.dumps(message, ensure_ascii=False).encode("utf-8"))

    def admit(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """`message` as this person may send it, or None once it has been refused."""
        if self.level is None:
            return message
        t, sid = message.get("t"), str(message.get("sid") or "")
        doc = str(message.get("doc") or "minutes")
        error = None
        if t in ("edit.join", "edit.update", "edit.snapshot", "note.edit.join", "typing") \
                and self.level(sid) < access.EDIT:
            error = "이 회의를 편집할 권한이 없습니다."
            if self.refused is not None:
                self.refused(sid)
        elif t in ("edit.update", "edit.snapshot", "note.edit.join") and self.authored is not None \
                and not self.authored(sid):
            error = "작성자를 기록하지 못했습니다. 운영자에게 문의해 주세요."
        if error:
            self.send({"t": "error", "sid": sid, "doc": doc, "error": error})
            return None
        if t == "focus":
            if "recording" in message and not self._records(message["recording"]):
                message = {key: value for key, value in message.items() if key != "recording"}
            if sid and not self.level(sid):
                return {**message, "sid": "", "field": ""}
        return message

    def _records(self, recording: Any) -> bool:
        sid = recording.get("sid") if isinstance(recording, dict) else None
        if not isinstance(sid, str) or not sid:
            return False
        return self.can_record(sid) if self.can_record is not None else self.level(sid) >= access.EDIT

    def send_raw(self, opcode: int, payload: bytes) -> bool:
        if self.closed:
            return False
        try:
            with self.lock:
                self.wfile.write(encode_frame(opcode, payload))
                flush = getattr(self.wfile, "flush", None)
                if flush:
                    flush()
            return True
        except (OSError, ValueError):
            self.closed = True
            return False

    def shutdown(self) -> None:
        try:
            self.send_raw(0x8, b"")
        except OSError:
            pass
        self.closed = True
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass


def _ended(session_alive: Optional[Callable[[], bool]]) -> bool:
    if session_alive is None:
        return False
    try:
        return not session_alive()
    except Exception:
        _LOG.warning("sign-in check failed", exc_info=True)
        return True


def _scoped_presence(presence: Dict[str, Any], level: Callable[[str], int]) -> Dict[str, Any]:
    people = []
    for person in presence.get("people", []):
        if person.get("sid") and not level(person["sid"]):
            person = {**person, "sid": "", "field": ""}
        if person.get("recording") and not level(person["recording"]["sid"]):
            person = {key: value for key, value in person.items() if key != "recording"}
        people.append(person)
    return {**presence, "people": people,
            **{key: {sid: rows for sid, rows in presence.get(key, {}).items() if level(sid)}
               for key in ("editing", "editing_screens")}}


def _presence_of(presence: Dict[str, Any], who: str, name: str) -> Dict[str, Any]:
    return {"online": [name], "editing": {}, "editing_screens": {},
            "people": [person for person in presence.get("people", []) if person.get("who") == who]}


def scoped(message: Dict[str, Any], level: Callable[[str], int], uid: Optional[str],
           known: Optional[Callable[[str], bool]] = None) -> Optional[Dict[str, Any]]:
    """`message` without the meetings this person may not view, or None when nothing is left for them."""
    level = functools.cache(level)
    kind = message.get("t")
    if kind == "presence":
        return {**message, "presence": _scoped_presence(message["presence"], level)}
    if kind == "hello":
        return {**message, "presence": _scoped_presence(message["presence"], level),
                "sessions": [s for s in message["sessions"] if level(s.get("session_id"))]}
    if kind == "session":
        session = message["session"]
        preparer = session.get("prepared_by")
        preparer_id = preparer.get("id") if isinstance(preparer, dict) else None
        sid = str(session.get("session_id") or "")
        mine = bool(uid and session.get("owner") == uid and (not preparer_id or preparer_id == uid)
                    and not (known and known(sid)))
        return message if mine or level(sid) else None
    sid = message.get("sid") or message.get("session_id")
    return None if sid and kind != "error" and not level(sid) else message


def room_key(sid: str, doc: str) -> str:
    """Rooms of the minutes keep the bare session id (presence and older screens use it)."""
    return sid if doc == "minutes" else f"{doc}:{sid}"


@dataclass(frozen=True)
class SharedRestoreExpected:
    room: str
    next_seq: int
    version: int
    sha256: str
    revision: str
    session_identity: tuple[int, int]
    join: str
    screen: str

    def payload(self):
        return {**asdict(self), "session_identity": list(self.session_identity)}


class SharedRestoreConflict(ValueError):
    safe_to_show = True


class SharedRestoreUncertain(OSError):
    safe_to_show = True


RESTORE_RECEIPT_VERSION = 1


def restore_receipt_name(archive_id: str) -> str:
    return f"restore-receipt-{archive_id}.json"


def restore_source_binding(artifacts: MinutesArtifacts, version: int, base_version: int, revision: str):
    if type(version) is not int or type(base_version) is not int or min(version, base_version) <= 0:
        raise SharedRestoreConflict("저장 판본을 다시 확인해 주세요.")
    index = json.loads(artifacts.read(("minutes",), "index.json"))
    if not isinstance(index, dict) or type(index.get("current_version")) is not int or index["current_version"] != version or not any(
            isinstance(record, dict) and record.get("version") == version for record in index.get("versions", [])):
        raise SharedRestoreConflict("현재 저장 판본이 바뀌었습니다.")
    files = [(("minutes",), "index.json")]
    for saved_version in sorted({version, base_version}):
        parts = ("minutes", f"v{saved_version}")
        artifacts.read(parts, "minutes.md")
        files.append((parts, "minutes.md"))
    metadata = json.loads(artifacts.read((), "metadata.json"))
    if not isinstance(metadata, dict) or (metadata.get("note_revision") or "") != revision:
        raise SharedRestoreConflict("회의가 바뀌었습니다. 다시 열어 주세요.")
    directories = [(), ("minutes",), *[parts for parts, name in files if name == "minutes.md"]]
    binding = {"version": version, "base_version": base_version, "revision": revision,
               "directories": [[list(parts), list((os.fstat(artifacts.dirs[parts]).st_dev,
                                                    os.fstat(artifacts.dirs[parts]).st_ino))]
                               for parts in directories],
               "files": [[list(parts), name, list(artifacts.files[parts, name])] for parts, name in files]}
    artifacts.files.pop(((), "metadata.json"))
    return binding


@dataclass(frozen=True)
class SharedRestoreSource:
    version: int
    saved_text: str
    base_saved_text: str
    revision: str
    session_identity: tuple[int, int]
    artifacts: MinutesArtifacts
    validate_session: Callable[[], None]
    binding: Dict[str, Any]

    def check(self):
        self.validate_session()
        metadata = json.loads(self.artifacts.read((), "metadata.json"))
        if not isinstance(metadata, dict) or (metadata.get("note_revision") or "") != self.revision:
            raise SharedRestoreConflict("회의가 바뀌었습니다. 다시 열어 주세요.")
        self.artifacts.files.pop(((), "metadata.json"))
        self.artifacts.check()


@dataclass(frozen=True)
class RestoreCommit:
    archive_id: str
    expected: SharedRestoreExpected
    saved_text: str
    binding: Dict[str, Any]
    revision: str
    session_identity: tuple[int, int]
    validate_origin: Callable[[], None] = field(compare=False)


class Room:
    def __init__(self, sid: str, session_dir: Path, doc: str = "minutes"):
        self.sid = sid
        self.doc = doc
        self.dir = Path(session_dir) / "collab"
        self.path = self.dir / DOCS[doc]
        self.members: List[Conn] = []
        self.lock = threading.RLock()
        self.generation = uuid.uuid4().hex
        self.bindings: Dict[int, str] = {}  # Per-admission token; legacy screens use an empty token.
        self.seeding: Optional[Conn] = None
        self.restore_marker = None
        self.unavailable = False
        self.base, self.updates = self._load()
        # Each stored update has a number that only grows (its index on first write). A snapshot says
        # which prefix it covers ("n": every update with seq < n is in it); only that prefix is replaced
        # and everything from n on is kept. Numbers restart at 0 when the log file is reloaded, but so do
        # the screens (they rejoin and drop pending snapshots), so an old boundary never matches new numbers.
        self.seqs: List[int] = list(range(len(self.updates)))
        self.next_seq = len(self.updates)       # number the next appended update gets
        self.covered = 0                        # every update with seq < covered is inside the first entry

    def _load(self) -> tuple[int, List[str]]:
        try:
            raw = read_session_bytes(self.path)
            lines = raw.decode("utf-8").splitlines()
        except OSError:
            return 0, []
        base, updates = 0, []
        for i, line in enumerate(lines):
            try:
                item = json.loads(line)
            except ValueError:
                continue  # a torn last line after a crash: the rest is still good
            if i == 0 and "base" in item:
                base = int(item.get("base") or 0)
                self.restore_marker = item.get("restore")
            elif isinstance(item.get("u"), str):
                updates.append(item["u"])
        if self.restore_marker:
            try:
                binding = self.restore_marker["source_binding"]
                with MinutesArtifacts(self.dir.parent) as artifacts:
                    actual = restore_source_binding(artifacts, binding["version"],
                                                    binding["base_version"], binding["revision"])
                    if actual != binding or base != binding["version"] \
                            or artifacts.read(("collab",), self.path.name) != raw:
                        raise OSError("restored source binding changed")
                    artifacts.check()
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                try:
                    with MinutesArtifacts(self.dir.parent) as artifacts:
                        self._verify_restore_receipt(self.restore_marker, artifacts)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    self.unavailable = True
        return base, updates

    def _rewrite(self) -> None:
        if self.restore_marker:
            if self.unavailable:
                raise SharedRestoreUncertain("공유 문서 상태를 확인할 때까지 편집할 수 없습니다.")
            try:
                with MinutesArtifacts(self.dir.parent) as artifacts:
                    binding = self.restore_marker["source_binding"]
                    try:
                        current = restore_source_binding(artifacts, self.base,
                                                         binding["base_version"] if self.base == binding["version"] else self.base,
                                                         binding["revision"])
                        if self.base == binding["version"] and current != binding:
                            raise OSError("restored source binding changed")
                    except (OSError, ValueError, TypeError, KeyError, AttributeError):
                        _receipt, receipt_current = self._verify_restore_receipt(self.restore_marker, artifacts)
                        current = restore_source_binding(artifacts, receipt_current, self.base,
                                                         _receipt["revision"])
                    self.restore_marker = {**self.restore_marker, "source_binding": current}
                    data = (json.dumps({"base": self.base, "restore": self.restore_marker}) + "\n" + "".join(
                        json.dumps({"u": u}) + "\n" for u in self.updates)).encode("utf-8")
                    self._publish_restore_file(artifacts, self.path.name, data,
                                               validate=artifacts.check, replace=True)
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                self.unavailable = True
                raise SharedRestoreUncertain("공유 문서 저장 상태를 확인하지 못해 편집을 멈췄습니다.") from exc
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open_session_write(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"base": self.base, **({"restore": self.restore_marker} if self.restore_marker else {})}) + "\n")
            for u in self.updates:
                fh.write(json.dumps({"u": u}) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def restart_at(self, base: int) -> None:
        """Keep the old log beside the new one and start empty at `base`."""
        if self.updates and self.path.exists():
            archive = self.dir / f"edit-{self.base}.jsonl"
            if archive.exists():
                archive = self.dir / f"edit-{self.base}-{uuid.uuid4().hex}.jsonl"
            require_session_folders(archive)
            os.replace(self.path, archive)
        self.generation = uuid.uuid4().hex
        self.base, self.updates, self.seeding = base, [], None
        self.seqs, self.next_seq, self.covered = [], 0, 0
        self._rewrite()

    def restore_saved(self, expected: SharedRestoreExpected, source: SharedRestoreSource) -> RestoreCommit:
        archive_id = f"edit-{self.base}-{uuid.uuid4().hex}"
        artifacts = source.artifacts
        if artifacts.root != self.dir.parent.absolute():
            raise SharedRestoreConflict("공유 문서의 회의가 바뀌었습니다. 다시 열어 주세요.")
        raw = artifacts.read(("collab",), self.path.name)
        header = {"base": self.base, "restore": expected.payload(), "seqs": self.seqs,
                  "next_seq": self.next_seq, "covered": self.covered,
                  "saved_text": source.saved_text, "base_saved_text": source.base_saved_text,
                  "raw_log": base64.b64encode(raw).decode("ascii")}
        archive = (json.dumps(header) + "\n" + "".join(
            json.dumps({"u": u}) + "\n" for u in self.updates)).encode("utf-8")
        self._publish_restore_file(artifacts, archive_id + ".jsonl", archive,
                                   validate=source.check, replace=False)
        marker = {"archive_id": archive_id, "expected": expected.payload(), "source_binding": source.binding}
        replacement = (json.dumps({"base": expected.version, "restore": marker}) + "\n").encode("utf-8")
        self._publish_restore_file(artifacts, self.path.name, replacement,
                                   validate=source.check, replace=True)
        self.restore_marker = marker
        self.generation = uuid.uuid4().hex
        self.base, self.updates, self.seeding = expected.version, [], None
        self.seqs, self.next_seq, self.covered = [], 0, 0
        return RestoreCommit(archive_id, expected, source.saved_text, source.binding,
                             source.revision, source.session_identity, source.validate_session)

    def write_restore_receipt(self, commit: RestoreCommit, source: SharedRestoreSource) -> None:
        def fresh_binding():
            return restore_source_binding(source.artifacts, commit.binding["version"],
                                          commit.binding["base_version"], commit.binding["revision"])

        if fresh_binding() != commit.binding:
            raise SharedRestoreConflict("그 사이 저장 판본이 바뀌었습니다. 다시 확인한 뒤 되돌려 주세요.")
        commit.validate_origin()
        source.check()
        receipt = {"v": RESTORE_RECEIPT_VERSION, "archive_id": commit.archive_id,
                   "restored_version": commit.expected.version,
                   "target_sha256": hashlib.sha256(commit.saved_text.encode("utf-8")).hexdigest(),
                   "expected": commit.expected.payload(), "revision": commit.revision,
                   "session_identity": list(commit.session_identity),
                   "source_binding": commit.binding}
        data = (json.dumps(receipt) + "\n").encode("utf-8")
        pending = "restore-receipt-" + commit.archive_id + ".pending"
        final = restore_receipt_name(commit.archive_id)
        marker = {"archive_id": commit.archive_id, "expected": commit.expected.payload(),
                  "source_binding": commit.binding}

        def revalidate():
            active = json.loads(source.artifacts.read(("collab",), self.path.name).decode("utf-8").splitlines()[0])
            if active.get("restore") != marker:
                raise SharedRestoreConflict("그 사이 공유 본문이 바뀌었습니다. 다시 확인한 뒤 되돌려 주세요.")
            archived = source.artifacts.read(("collab",), commit.archive_id + ".jsonl")
            header = json.loads(archived.decode("utf-8").splitlines()[0])
            if header.get("restore") != commit.expected.payload() or \
                    hashlib.sha256(header["saved_text"].encode("utf-8")).hexdigest() != receipt["target_sha256"]:
                raise SharedRestoreConflict("보관 원문을 다시 확인해 주세요.")
            source.check()
            commit.validate_origin()
            if fresh_binding() != commit.binding:
                raise SharedRestoreConflict("그 사이 저장 판본이 바뀌었습니다. 다시 확인한 뒤 되돌려 주세요.")

        self._publish_restore_file(source.artifacts, pending, data,
                                   validate=revalidate, replace=False)
        staged, directory = source.artifacts.at(("collab",), pending)
        os.rename(staged, staged.parent / final if directory is None else final,
                  src_dir_fd=directory, dst_dir_fd=directory)
        if directory is not None:
            os.fsync(directory)

    def _verify_restore_receipt(self, marker, artifacts):
        receipt = json.loads(artifacts.read(
            ("collab",), restore_receipt_name(marker["archive_id"])).decode("utf-8"))
        if receipt.get("v") != RESTORE_RECEIPT_VERSION:
            raise SharedRestoreConflict("보관 영수증을 다시 확인해 주세요.")
        if receipt.get("archive_id") != marker.get("archive_id") or \
                receipt.get("expected") != marker.get("expected"):
            raise SharedRestoreConflict("보관 영수증을 다시 확인해 주세요.")
        archived = artifacts.read(("collab",), marker["archive_id"] + ".jsonl")
        header = json.loads(archived.decode("utf-8").splitlines()[0])
        if header.get("restore") != receipt.get("expected") or \
                hashlib.sha256(header["saved_text"].encode("utf-8")).hexdigest() != receipt.get("target_sha256"):
            raise SharedRestoreConflict("보관 원문을 다시 확인해 주세요.")
        identity = os.fstat(artifacts.directory(()))
        if [identity.st_dev, identity.st_ino] != receipt.get("session_identity"):
            raise SharedRestoreConflict("회의가 바뀌었습니다. 다시 열어 주세요.")
        metadata = json.loads(artifacts.read((), "metadata.json").decode("utf-8"))
        if not isinstance(metadata, dict) or \
                (metadata.get("note_revision") or "") != receipt.get("revision"):
            raise SharedRestoreConflict("회의가 바뀌었습니다. 다시 열어 주세요.")
        index = json.loads(artifacts.read(("minutes",), "index.json").decode("utf-8"))
        current = index.get("current_version") if isinstance(index, dict) else None
        if type(current) is not int or current <= 0 or not any(
                isinstance(record, dict) and record.get("version") == current
                for record in index.get("versions", [])):
            raise SharedRestoreConflict("현재 저장 판본이 바뀌었습니다.")
        if metadata.get("minutes_current_version") != current:
            raise SharedRestoreConflict("현재 저장 판본이 바뀌었습니다.")
        artifacts.read(("minutes", f"v{current}"), "minutes.md")
        artifacts.check()
        return receipt, current

    def _publish_restore_file(self, artifacts, name, data, *, validate, replace):
        temporary = f".restore-{uuid.uuid4().hex}.tmp"
        staging, directory = artifacts.at(("collab",), temporary)
        target, _ = artifacts.at(("collab",), name)
        both = {"src_dir_fd": directory, "dst_dir_fd": directory}
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_BINARY", 0), 0o600, dir_fd=directory)
        renamed = False
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                owned = os.fstat(stream.fileno())
            staged = os.stat(staging, dir_fd=directory, follow_symlinks=False)
            if (staged.st_dev, staged.st_ino) != (owned.st_dev, owned.st_ino):
                raise OSError("restore staging binding changed")
            validate()
            if replace:
                os.replace(staging, target, **both)
                renamed = True
            elif directory is None:
                os.rename(staging, target)  # never overwrites on Windows
            else:
                os.link(staging, target, follow_symlinks=False, **both)
                os.unlink(staging, dir_fd=directory)
            artifacts.files.pop((("collab",), name), None)
            if artifacts.read(("collab",), name) != data \
                    or artifacts.files[("collab",), name][:2] != (owned.st_dev, owned.st_ino):
                raise OSError("restore publication differs")
            if directory is not None:  # Windows cannot flush a directory
                os.fsync(directory)
                os.fsync(artifacts.directory(()))
            validate()
        except (OSError, ValueError, TypeError) as exc:
            if renamed:
                self.unavailable = True
                raise SharedRestoreUncertain("공유 문서 교체 상태를 확인하지 못해 편집을 멈췄습니다. 보관 원문은 유지됩니다.") from exc
            raise
        finally:
            try:
                os.unlink(staging, dir_fd=directory)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if renamed:
                    self.unavailable = True
                    raise SharedRestoreUncertain("공유 문서 교체 뒤 정리를 확인하지 못해 편집을 멈췄습니다.") from exc
                raise

    def recoveries(self) -> List[Dict[str, Any]]:
        """Read set-aside logs through the canonical session's no-follow artifact boundary."""
        result = []
        try:
            with MinutesArtifacts(self.dir.parent) as artifacts:
                for name in artifacts.names(("collab",)):
                    if not name.startswith("edit-") or not name.endswith(".jsonl"):
                        continue
                    try:
                        raw = artifacts.read(("collab",), name)
                        lines = raw.decode("utf-8").splitlines()
                    except (OSError, UnicodeError):
                        continue  # A linked/unreadable archive never prevents opening saved minutes.
                    base, updates, saved_text = 0, [], None
                    for line in lines:
                        try:
                            item = json.loads(line)
                            if not isinstance(item, dict):
                                continue
                            if "base" in item:
                                base = int(item["base"])
                                saved_text = item.get("base_saved_text", item.get("saved_text"))
                            elif isinstance(item.get("u"), str):
                                updates.append(item["u"])
                        except (ValueError, TypeError):
                            continue  # Same torn-line tolerance as the active log.
                    if updates or isinstance(saved_text, str):
                        result.append({"id": name[:-6], "base": base, "updates": updates,
                                       **({"saved_text": saved_text} if isinstance(saved_text, str) else {})})
                artifacts.check()
        except OSError:
            return []  # A changed directory binding cannot publish bytes from a replacement tree.
        return result

    def envelope(self, conn: Conn) -> Dict[str, str]:
        token = self.bindings.get(id(conn), "")
        return {"join": token, "room": self.generation} if token else {}

    def append(self, update: str) -> int:
        if self.unavailable:
            raise SharedRestoreUncertain("공유 문서 상태를 확인할 때까지 편집할 수 없습니다.")
        self.dir.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._rewrite()
        with open_session_write(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"u": update}) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        seq = self.next_seq
        self.next_seq += 1
        self.updates.append(update)
        self.seqs.append(seq)
        return seq

    def snapshot(self, update: str, n: Any = None) -> bool:
        """Replace the prefix the snapshot covers (updates with seq < n) with it and keep the rest.

        Returns True when the log was compacted. Anything else (a missing, repeated or out-of-range
        boundary) keeps the snapshot as one more update so no accepted edit is ever dropped."""
        if self.unavailable:
            raise SharedRestoreUncertain("공유 문서 상태를 확인할 때까지 편집할 수 없습니다.")
        if isinstance(n, bool):
            n = None
        try:
            bound = int(n) if n is not None else -1
        except (TypeError, ValueError):
            bound = -1
        if bound <= self.covered or bound > self.next_seq:
            return False
        kept = [(s, u) for s, u in zip(self.seqs, self.updates) if s >= bound]
        self.updates = [update] + [u for _, u in kept]
        self.seqs = [bound - 1] + [s for s, _ in kept]
        self.covered = bound
        self._rewrite()
        return True


class Hub:
    def __init__(self):
        self.can_edit_note: Callable[[str, str], bool] = lambda principal, _sid: bool(principal)
        self.conns: List[Conn] = []
        self.rooms: Dict[str, Room] = {}
        self.lock = threading.Lock()
        self.last_summary: Dict[str, tuple] = {}
        self.colors: Dict[str, int] = {}          # who -> color number, kept while that person has a screen open
        self.last_edit_at: Dict[str, float] = {}
        self.clock: Callable[[], float] = time.monotonic
        # Set by the host app: sid -> (session_dir, current minutes version, summary dict) or None.
        self.resolve: Optional[Callable[[str], Optional[tuple]]] = None
        # Set by the host app: () -> [summary of sessions that are live now].
        self.live_sessions: Callable[[], List[Dict[str, Any]]] = lambda: []
        self._caption_handlers = threading.local()

    # -- presence ------------------------------------------------------------
    def _is_gone(self, sid: str) -> bool:
        """True when the session no longer resolves (trashed). Kept rooms stay for
        restore-time edit.reset, but must not appear in presence or activity counts.
        Call without self.lock: resolving may acquire a recording session's lock."""
        resolve = self.resolve
        if resolve is None:
            return False
        try:
            return resolve(sid) is None
        except Exception:
            return False

    def presence(self) -> Dict[str, Any]:
        with self.lock:
            online = sorted({c.name for c in self.conns if not c.closed})
            editing: Dict[str, List[str]] = {}
            editing_screens = {}
            for room in self.rooms.values():
                names = sorted({c.name for c in room.members if not c.closed})
                if names:
                    editing[room.sid] = names
                    editing_screens[room.sid] = [{"screen": getattr(c, "screen", ""), "who": getattr(c, "who", ""),
                                                  "name": getattr(c, "user", {}).get("name") or "이름 없음"}
                                                 for c in room.members if not c.closed]
            # Not c.name: that falls back to the id, which may be a mail address.
            people = [{"screen": c.screen, "who": c.who, "name": c.user.get("name") or "이름 없음", "color": self.colors.get(c.who, 0),
                       "sid": c.focus[0], "field": c.focus[1],
                       **({"recording": c.recording} if getattr(c, "recording", None) else {})}
                      for c in self.conns if not c.closed]
        # Lifecycle saves announce while holding the session lock. Resolve only
        # after releasing the hub lock so those saves can publish and finish.
        gone = {sid for sid in editing if self._is_gone(sid)}
        for rows in (editing, editing_screens):
            for sid in gone:
                rows.pop(sid, None)
        return {"online": online, "editing": editing, "people": people, "editing_screens": editing_screens}

    def _color_for(self, who: str) -> int:
        """Call with self.lock held. A person keeps their color while any of their screens is open. A new person
        gets the color their id hashes to, or the next one nobody online has."""
        if who not in self.colors:
            taken = set(self.colors.values())
            start = int(who[:4] or "0", 16) % COLORS
            free = [(start + i) % COLORS for i in range(COLORS) if (start + i) % COLORS not in taken]
            self.colors[who] = free[0] if free else start
        return self.colors[who]

    def counts(self) -> Dict[str, int]:
        now = self.clock()
        with self.lock:
            open_conns = [c for c in self.conns if not c.closed]
            editors = [(r.sid, sum(1 for m in r.members if not m.closed)) for r in self.rooms.values()]
            for sid, at in list(self.last_edit_at.items()):
                if now - at >= EDIT_ACTIVE_SEC:
                    del self.last_edit_at[sid]
                else:
                    editors.append((sid, max(1, sum(1 for c in open_conns if c.focus[0] == sid))))
            screens = len(open_conns)
        return {"screens": screens,
                "editing": sum(count for sid, count in editors if not self._is_gone(sid))}

    def broadcast(self, message: Dict[str, Any], skip: Optional[Conn] = None) -> None:
        with self.lock:
            targets = [c for c in self.conns if c is not skip and not c.closed]
        for c in targets:
            c.send(message)

    def note_edited(self, sid: str) -> None:
        with self.lock:
            self.last_edit_at[sid] = self.clock()

    def memo_line(self, sid: str, event: Dict[str, Any]) -> None:
        self.broadcast({"t": "memo.line", "sid": sid, **event})

    def _presence_changed(self) -> None:
        self.broadcast({"t": "presence", "presence": self.presence()})

    # -- session changes -----------------------------------------------------
    def session_changed(self, summary: Dict[str, Any]) -> None:
        """Called after a session's metadata is saved. Sends only when a visible field changed."""
        sid = str(summary.get("session_id") or "")
        if not sid:
            return
        key = tuple(summary.get(k) for k in SUMMARY_KEYS)
        with self.lock:
            if self.last_summary.get(sid) == key:
                return
            self.last_summary[sid] = key
            if not self.conns:
                return
        self.broadcast({"t": "session", "session": {k: summary.get(k) for k in SUMMARY_KEYS}})

    def showing(self, sid: str) -> bool:
        with self.lock:
            return any(not c.closed and c.focus[0] == sid for c in self.conns)

    def _evict_session(self, sid: str) -> bool:
        """Drop the minutes room of a trashed session so later edits cannot resurrect it."""
        with self.lock:
            room = self.rooms.pop(sid, None)
        if room is None:
            return False
        with room.lock:
            members = list(room.members)
            room.members = []
            room.bindings.clear()
            room.seeding = None
            for m in members:
                m.rooms.discard(sid)
        return True

    def session_removed(self, sid: str, *, revision: Optional[str] = None) -> None:
        """Called after a session moved to the trash. Screens drop its row (status "deleted")."""
        evicted = self._evict_session(sid)
        with self.lock:
            self.last_summary.pop(sid, None)
            if not self.conns:
                return
        removed = {"session_id": sid, "status": "deleted"}
        if revision is not None:
            removed["note_revision"] = revision
        self.broadcast({"t": "session", "session": removed})
        if evicted:
            self._presence_changed()

    # -- one connection ------------------------------------------------------
    @property
    def caption_stream(self) -> Optional[Callable[["Conn", dict], None]]:
        return getattr(self._caption_handlers, "current", None)

    @caption_stream.setter
    def caption_stream(self, handler: Optional[Callable[["Conn", dict], None]]) -> None:
        self._caption_handlers.current = handler

    def serve(self, rfile, wfile, user: Dict[str, str], sock: Optional[socket.socket] = None,
              level: Optional[Callable[[str], int]] = None,
              authored: Optional[Callable[[str], bool]] = None,
              refused: Optional[Callable[[str], None]] = None,
              known: Optional[Callable[[str], bool]] = None,
              on_open: Optional[Callable[[Conn], None]] = None,
              on_close: Optional[Callable[[Conn], None]] = None,
              caption_stream: Optional[Callable[[Conn, dict], None]] = None,
              alone: bool = False,
              session_alive: Optional[Callable[[], bool]] = None,
              can_record: Optional[Callable[[str], bool]] = None) -> None:
        conn = Conn(wfile, user, sock)
        conn.alone = alone
        conn.level, conn.authored, conn.refused, conn.known = level, authored, refused, known
        conn.caption_stream, conn.can_record = caption_stream, can_record
        if sock is not None:
            try:
                sock.settimeout(IDLE_SEC)
            except OSError:
                pass
        if on_open is not None:
            on_open(conn)
        if conn.closed:
            if on_close is not None:
                on_close(conn)
            return
        with self.lock:
            self.conns.append(conn)
            self._color_for(conn.who)
        stop = threading.Event()
        pinger = threading.Thread(target=self._ping_loop, args=(conn, stop, session_alive), daemon=True)
        pinger.start()
        attached = True
        try:
            conn.send({"t": "hello", "me": {"id": user.get("id", ""), "name": conn.name, "who": conn.who, "screen": conn.screen},
                       "sessions": self._safe_live(), "presence": self.presence(), "screen": SCREEN_PROTOCOL,
                       "server_now": datetime.datetime.now(datetime.timezone.utc).isoformat()})
            self._presence_changed()
            while not conn.closed:
                opcode, payload = read_message(rfile, lambda op, data: self._control(conn, op, data))
                conn.last_seen = time.time()
                if opcode != 0x1:
                    continue
                if _ended(session_alive):
                    break
                try:
                    message = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    conn.send({"t": "error", "error": "형식이 잘못된 메시지입니다."})
                    continue
                if isinstance(message, dict):
                    stream = conn.caption_stream if conn.caption_stream is not None else self.caption_stream
                    if stream is not None and message.get("t") == "caption.bind":
                        self._drop(conn)
                        attached = False
                        stream(conn, message)
                        return
                    message = conn.admit(message)
                    if message is not None:
                        self.handle(conn, message)
        except (EOFError, ProtocolError, OSError, socket.timeout):
            pass
        finally:
            stop.set()
            conn.send_raw(0x8, b"")
            conn.closed = True
            if on_close is not None:
                on_close(conn)
            if attached:
                self._drop(conn)

    def _safe_live(self) -> List[Dict[str, Any]]:
        try:
            return [{k: s.get(k) for k in SUMMARY_KEYS} for s in self.live_sessions()]
        except Exception:
            return []

    def _control(self, conn: Conn, op: int, data: bytes) -> None:
        if op == 0x9:
            conn.send_raw(0xA, data)

    def _ping_loop(self, conn: Conn, stop: threading.Event,
                   session_alive: Optional[Callable[[], bool]] = None) -> None:
        while not stop.wait(PING_SEC):
            if _ended(session_alive):
                conn.shutdown()
                return
            if not conn.send_raw(0x9, b"rm"):
                return

    def _drop(self, conn: Conn) -> None:
        for sid, field in sorted(conn.typing_in):
            self._send_typing(conn, sid, field, False)
        with self.lock:
            if conn in self.conns:
                self.conns.remove(conn)
            if not any(c.who == conn.who for c in self.conns):
                self.colors.pop(conn.who, None)
            keys = list(conn.rooms)
        for key in keys:
            room = self.rooms.get(key)
            if room:
                with room.lock:
                    conn.rooms.discard(key)
                    room.bindings.pop(id(conn), None)
                    if conn in room.members:
                        room.members.remove(conn)
                    if room.seeding is conn:
                        room.seeding = None
        self._presence_changed()

    # -- messages ------------------------------------------------------------
    def handle(self, conn: Conn, message: Dict[str, Any]) -> None:
        if str(message.get("t") or "").startswith(("edit.", "note.edit.")):
            # Same ordering as restore and HTTP memo persistence: trash lock,
            # then Hub/room locks. Never acquire the trash lock under a room lock.
            from realminute.recording import _TRASH_LOCK
            with _TRASH_LOCK:
                self._handle(conn, message)
        else:
            self._handle(conn, message)

    def _handle(self, conn: Conn, message: Dict[str, Any]) -> None:
        t, sid = message.get("t"), str(message.get("sid") or "")
        doc = str(message.get("doc") or "minutes")
        if t in ("note.edit.join", "note.edit.leave"):
            self.note_editor(conn, sid, message)
            return
        if doc not in DOCS:
            conn.send({"t": "error", "error": "알 수 없는 문서입니다.", "sid": sid, "doc": doc})
            return
        if doc == "minutes" and t in ("edit.update", "edit.snapshot"):
            resolved = self.resolve(sid) if self.resolve else None
            if not resolved:
                self._evict_session(sid)
                conn.send({"t": "error", "sid": sid, "doc": doc, "block": "note-gone",
                           "error": "회의를 다시 열어 주세요. 적어 둔 글은 화면에 남아 있습니다."})
                return
        if t == "focus":
            self.focus(conn, sid, str(message.get("field") or ""), message.get("recording"))
        elif t == "typing":
            self.relay_typing(conn, sid, str(message.get("field") or ""), message.get("on"))
        elif t == "edit.join":
            self.join(conn, sid, doc, token=message.get("join", ""))
        elif t == "edit.leave":
            self.leave(conn, sid, doc, token=message.get("join"))
        elif t in ("edit.update", "edit.snapshot"):
            update = message.get("u")
            if not isinstance(update, str) or not update or room_key(sid, doc) not in conn.rooms:
                conn.send({"t": "error", "error": "편집 방에 들어가지 않은 상태입니다."})
                return
            try:
                base64.b64decode(update, validate=True)
            except ValueError:
                conn.send({"t": "error", "error": "편집 내용 형식이 잘못되었습니다."})
                return
            self.update(conn, sid, update, snapshot=(t == "edit.snapshot"), doc=doc,
                        n=message.get("n"), token=message.get("join", ""), generation=message.get("room", ""))

    def note_editor(self, conn: Conn, sid: str, message: Dict[str, Any]) -> None:
        request = message.get("request")
        revision = message.get("revision")
        if not conn.user.get("id") or conn.closed or not sid or len(sid) > FOCUS_MAX:
            return
        if message["t"] == "note.edit.leave":
            with self.lock:
                current = conn.note_admission
                if current and current[0] == sid and (
                    current[2] == request or current[3] == message.get("admission")
                ):
                    conn.note_admission = None
            return
        if not isinstance(request, str) or not 0 < len(request) <= 128:
            return
        resolved = self.resolve(sid) if self.resolve else None
        if not resolved:
            return
        summary = resolved[2]
        if (summary.get("note_revision") != revision
                or summary.get("recording_source") != "portal_recording"
                or not self.can_edit_note(conn.user["id"], sid)):
            return
        if (summary.get("status") != "recording" and not summary.get("recording_finish_requested")
                and not any(source.get("status") == "recording" for source in summary.get("backup_sources") or [])):
            return
        admission = uuid.uuid4().hex
        with self.lock:
            conn.note_admission = (sid, revision, request, admission)
        conn.send({"t": "note.edit.admitted", "sid": sid, "revision": revision,
                   "request": request, "admission": admission})

    def note_editor_admitted(self, sid: str, revision: str, user: str, admission: Any) -> bool:
        if not user or not isinstance(admission, str) or len(admission) != 32:
            return False
        with self.lock:
            return any(
                not conn.closed and conn.user.get("id") == user and conn.note_admission
                and conn.note_admission[:2] == (sid, revision) and conn.note_admission[3] == admission
                for conn in self.conns
            )

    def focus(self, conn: Conn, sid: str, field: str, recording: Any = None) -> None:
        if len(sid) > FOCUS_MAX or len(field) > FOCUS_MAX or ((sid or field) and not (sid + field).isprintable()):
            conn.send({"t": "error", "error": "위치 정보 형식이 잘못되었습니다."})
            return
        recording_state = None
        if isinstance(recording, dict):
            meeting, paused = recording.get("sid"), recording.get("paused")
            if isinstance(meeting, str) and len(meeting) <= FOCUS_MAX and meeting.isprintable() and isinstance(paused, bool):
                recording_state = {"sid": meeting, "paused": paused}
        if conn.focus == (sid, field) and getattr(conn, "recording", None) == recording_state:
            return
        conn.focus = (sid, field)
        conn.recording = recording_state
        self._presence_changed()

    def relay_typing(self, conn: Conn, sid: str, field: str, on: Any) -> None:
        if not isinstance(on, bool) or not sid or not field or len(sid) > FOCUS_MAX or len(field) > FOCUS_MAX \
                or not (sid + field).isprintable():
            conn.send({"t": "error", "error": "입력 중 신호 형식이 잘못되었습니다."})
            return
        (conn.typing_in.add if on else conn.typing_in.discard)((sid, field))
        self._send_typing(conn, sid, field, on)

    def _send_typing(self, conn: Conn, sid: str, field: str, on: bool) -> None:
        with self.lock:
            targets = [c for c in self.conns if c is not conn and not c.closed and c.focus[0] == sid]
            color = self.colors.get(conn.who, 0)
        message = {"t": "typing", "sid": sid, "field": field, "on": on, "screen": conn.screen, "who": conn.who,
                   "name": conn.user.get("name") or "이름 없음", "color": color}
        for c in targets:
            c.send(message)

    def _room(self, sid: str, doc: str = "minutes") -> Optional[Room]:
        resolved = self.resolve(sid) if self.resolve else None
        if not resolved:
            return None
        session_dir, _current, _summary = resolved
        key = room_key(sid, doc)
        with self.lock:
            room = self.rooms.get(key)
            if room is None:
                room = self.rooms[key] = Room(sid, session_dir, doc)
        return room

    def join(self, conn: Conn, sid: str, doc: str = "minutes", *, token: str = "") -> None:
        room = self._room(sid, doc)
        if room is None:
            conn.send({"t": "error", "error": "회의록을 찾을 수 없습니다.", "sid": sid, "doc": doc})
            return
        for key in list(conn.rooms):
            if key != room_key(sid, doc):
                other = self.rooms.get(key)
                if other is not None:
                    self.leave(conn, other.sid, other.doc)
        with room.lock:
            # Resolve inside the publication lock, never use a version captured before a plain save.
            if room.unavailable:
                conn.send({"t": "error", "sid": sid, "doc": doc, "block": "restore-uncertain",
                           "error": "공유 문서 교체 상태를 확인할 때까지 편집이 중단됩니다. 보관 초안은 유지됩니다."})
                return
            resolved = self.resolve(sid) if self.resolve else None
            if not resolved:
                return
            current = int(resolved[1] or 0)
            if not room.members and room.base != current:
                room.restart_at(current)
            room.bindings[id(conn)] = token if isinstance(token, str) else ""
            if conn not in room.members:
                room.members.append(conn)
            conn.rooms.add(room_key(sid, doc))
            seed = not room.updates and (room.seeding is None or room.seeding is conn)
            if seed:
                room.seeding = conn
            state = {"t": "edit.state", "sid": sid, "doc": doc, "base": room.base, "updates": list(room.updates),
                     "seed": seed, "seq": room.seqs[0] if room.updates else room.next_seq,
                     **room.envelope(conn), "recoveries": room.recoveries()}
        conn.send(state)
        self._presence_changed()

    def leave(self, conn: Conn, sid: str, doc: str = "minutes", *, token: Optional[str] = None) -> None:
        key = room_key(sid, doc)
        room = self.rooms.get(key)
        if room:
            with room.lock:
                if token is not None and room.bindings.get(id(conn), "") != token:
                    return
                conn.rooms.discard(key)
                room.bindings.pop(id(conn), None)
                if conn in room.members:
                    room.members.remove(conn)
                if room.seeding is conn:
                    room.seeding = None
        self._presence_changed()

    def update(self, conn: Conn, sid: str, update: str, snapshot: bool = False, doc: str = "minutes",
               n: Any = None, token: str = "", generation: str = "") -> None:
        # A deleted session has no live directory: refuse before any mkdir+write
        # recreates it as an orphan that blocks restore (#578). Handles direct
        # calls that bypass _handle's refusal (stale callbacks, shortcuts).
        resolved = self.resolve(sid) if self.resolve else None
        if not resolved:
            self._evict_session(sid)
            return
        room = self.rooms.get(room_key(sid, doc))
        if room is None:
            return
        with room.lock:
            # The caller's preliminary membership check can race a reset. Validate again at append,
            # including admission identity so a queued old update cannot enter after leave/rejoin.
            if room.unavailable or conn not in room.members or room_key(sid, doc) not in conn.rooms:
                return
            binding = room.bindings.get(id(conn), "")
            if token != binding or ((binding or room.restore_marker) and generation != room.generation):
                return
            if snapshot:
                if room.snapshot(update, n):
                    if room.seeding is conn:
                        room.seeding = None
                    return  # a snapshot carries nothing the others do not already have
                # Not bound to the current log (old screen, replay, or a guess): keep it as one more
                # update rather than let it replace history it may not contain.
                seq = room.append(update)
                if room.seeding is conn:
                    room.seeding = None
            else:
                seq = room.append(update)
                if room.seeding is conn:
                    room.seeding = None
            others = [(m, room.envelope(m)) for m in room.members if m is not conn and not m.closed]
            sender = room.envelope(conn)
            # A legacy or stale snapshot must not trigger another request/response cycle.
            # Keep and relay it safely; a subsequent ordinary edit can request compaction.
            compact = not snapshot and len(room.updates) > MAX_LOG_LINES
            compact_n = room.next_seq
        for m, envelope in others:
            m.send({"t": "edit.update", "sid": sid, "doc": doc, "u": update, "from": conn.name, "seq": seq, **envelope})
        # The sender never gets its own update back, so it learns its number here. Without this a
        # lone editor's contiguous prefix never moves and its compaction answer never becomes due.
        conn.send({"t": "edit.ack", "sid": sid, "doc": doc, "seq": seq, **sender})
        if compact:
            conn.send({"t": "edit.compact", "sid": sid, "doc": doc, "n": compact_n, **sender})

    @contextmanager
    def minutes_write(self, sid: str):
        """Serialize HTTP persistence and its room publication with joins and appends."""
        room = self._room(sid)
        if room is None:
            yield None
        else:
            with room.lock:
                yield room

    def check_shared_admission(self, room, admission, user, *, legacy=False):
        if room is None or room.unavailable:
            raise SharedRestoreConflict("공유 문서를 다시 열어 주세요.")
        if legacy and not admission and room.restore_marker is None:
            return
        if not isinstance(admission, dict) or any(
                not isinstance(admission.get(key), str) or not 0 < len(admission[key]) <= 128
                for key in ("room", "join", "screen")):
            raise SharedRestoreConflict("공유 편집 연결을 다시 확인해 주세요.")
        if admission["room"] != room.generation or not any(
                not member.closed and room.sid in member.rooms
                and getattr(member, "screen", None) == admission["screen"]
                and room.bindings.get(id(member)) == admission["join"]
                and getattr(member, "user", {}).get("id") == user.get("id") for member in room.members):
            raise SharedRestoreConflict("그 사이 공유 편집 방이 바뀌었습니다. 다시 열어 확인해 주세요.")

    def restore_expected(self, room, admission, source: SharedRestoreSource):
        return SharedRestoreExpected(room.generation, room.next_seq, source.version,
                                     hashlib.sha256(source.saved_text.encode("utf-8")).hexdigest(),
                                     source.revision, source.session_identity, admission["join"], admission["screen"])

    def restore_shared(self, room, expected: SharedRestoreExpected, source: SharedRestoreSource):
        return room.restore_saved(expected, source)

    def restore_finalize(self, room, commit: RestoreCommit, source: SharedRestoreSource) -> None:
        room.write_restore_receipt(commit, source)

    def restore_abort(self, room, retired) -> None:
        self._retire_minutes(room)
        for member, envelope in retired:
            member.send({"t": "error", "sid": room.sid, "doc": "minutes", "block": "restore-uncertain",
                         "error": "공유 문서 교체 상태를 확인하지 못해 편집을 멈췄습니다. 보관 초안을 검토해 주세요.", **envelope})

    def restore_commit(self, room, retired) -> None:
        self._retire_minutes(room)
        for member, envelope in retired:
            member.send({"t": "edit.reset", "sid": room.sid, "doc": "minutes", "version": room.base, **envelope})

    def _retire_minutes(self, room):
        for member in room.members:
            member.rooms.discard(room.sid)
        room.members = []
        room.bindings.clear()

    def minutes_replaced(self, sid: str, version: int) -> None:
        room = self._room(sid)
        if room is None:
            return
        with room.lock:
            if room.unavailable:
                raise SharedRestoreUncertain("공유 문서 상태를 확인할 때까지 저장할 수 없습니다.")
            retired = [(m, room.envelope(m)) for m in room.members if not m.closed]
            room.restart_at(int(version))
            self._retire_minutes(room)
        for m, envelope in retired:
            m.send({"t": "edit.reset", "sid": sid, "doc": "minutes", "version": int(version), **envelope})
        self._presence_changed()

    def saved(self, sid: str, version: int, by: str = "", by_screen: str = "") -> None:
        """A minutes document was saved as `version`. A room on it keeps going on top of that version."""
        room = self.rooms.get(sid)
        if room is None:
            return
        with room.lock:
            if room.unavailable:
                raise SharedRestoreUncertain("공유 문서 상태를 확인할 때까지 저장할 수 없습니다.")
            room.base = int(version)
            room._rewrite()
            members = [(m, room.envelope(m)) for m in room.members if not m.closed]
        for m, envelope in members:
            m.send({"t": "edit.saved", "sid": sid, "version": int(version), "by": by, "by_screen": by_screen, **envelope})


HUB = Hub()


def handshake_response(headers) -> Optional[str]:
    """The Sec-WebSocket-Accept value when the request is a valid upgrade, else None."""
    if (headers.get("Upgrade", "").lower() != "websocket"
            or "upgrade" not in headers.get("Connection", "").lower()
            or headers.get("Sec-WebSocket-Version", "") != "13"):
        return None
    key = headers.get("Sec-WebSocket-Key", "")
    if not key or len(key) > 64:
        return None
    return accept_key(key)


def summary_of(session: Any) -> Dict[str, Any]:
    base = {k: getattr(session, k, None) for k in SUMMARY_KEYS}
    try:
        fields = session._live_fields() if hasattr(session, "_live_fields") else {}
    except Exception:
        fields = {}
    if isinstance(fields, dict):
        for k in SUMMARY_KEYS:
            if k in fields:
                base[k] = fields[k]
    # relay progress lives outside _live_fields' always-present keys.
    try:
        relay = session._relay_fields() if hasattr(session, "_relay_fields") else {}
    except Exception:
        relay = {}
    if isinstance(relay, dict):
        for k in SUMMARY_KEYS:
            if k in relay:
                base[k] = relay[k]
    return base


def is_live(summary: Dict[str, Any]) -> bool:
    return (summary.get("status") == "recording" or summary.get("recording_finish_pending")
            or summary.get("transcribe_status") == "transcribing"
            or summary.get("review_stage") in LIVE_STAGES)
