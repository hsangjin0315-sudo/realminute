from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

from realminute import info_cas, live
from realminute.publish import atomic_write_json
from realminute.fields import is_finite_number, is_whole_number
from .fileio import read_session_text

WRITES_KEPT = info_cas.WRITES_KEPT
WRITE_ID = info_cas.WRITE_ID
BASE_MAX = info_cas.BASE_MAX
LINES_FILE = "memo_lines.json"
VERSION = 1
LINES_MAX = 1000

_writes_since_start: Dict[Tuple[str, str], Deque[str]] = {}
_writes_lock = threading.Lock()


def norm(text: str) -> str:
    return re.sub(r"[ \t]+\n", "\n", text).rstrip()


def token(value: Dict[str, Any]) -> str:
    audio = value.get("audio_sec")
    canonical = json.dumps(
        [norm(value["text"]), value.get("clock_ts") or None, None if audio is None else float(audio),
         value.get("source")],
        ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def wire_value(line: Dict[str, Any]) -> Dict[str, Any]:
    return {"text": line["text"], "clock_ts": line["clock_ts"], "audio_sec": line["audio_sec"],
            "source": line["source"]}


def _block(line: Dict[str, Any]) -> Dict[str, Any]:
    return {key: line[key] for key in ("id", "text", "clock_ts", "audio_sec", "source", "updated_ts")}


def blocks_of(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [_block(line) for line in state["lines"] if line["text"].strip()]


def _lenient_line(block: Dict[str, Any]) -> Dict[str, Any]:
    audio = block.get("audio_sec")
    return {
        "id": block["id"],
        "text": block.get("text") if isinstance(block.get("text"), str) else "",
        "clock_ts": (block.get("clock_ts") or None) if isinstance(block.get("clock_ts"), str) else None,
        "audio_sec": float(audio) if is_finite_number(audio) else None,
        "source": block.get("source") if isinstance(block.get("source"), str) else "none",
        "updated_ts": block.get("updated_ts") if isinstance(block.get("updated_ts"), str) else "",
        "rev": 0,
        "write": "",
    }


def _read_blocks_file(session: Any) -> Optional[List[Any]]:
    try:
        blocks = json.loads(read_session_text(session.memo_blocks_path, encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return []
    return blocks if isinstance(blocks, list) else []


def _read_blocks_strict(session: Any) -> Optional[List[Any]]:
    try:
        blocks = json.loads(read_session_text(session.memo_blocks_path, encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise DamagedMemoLines(f"memo_blocks.json is damaged: {exc}") from exc
    if not isinstance(blocks, list):
        raise DamagedMemoLines("memo_blocks.json is damaged: unexpected shape")
    return blocks


def _load(session: Any) -> Tuple[Dict[str, Any], bool]:
    path = session.inputs_dir / LINES_FILE
    try:
        raw = read_session_text(path, encoding="utf-8")
    except FileNotFoundError:
        stored = _read_blocks_strict(session)
        lines, seen = [], set()
        for block in stored or []:
            if isinstance(block, dict) and isinstance(block.get("id"), str) and block["id"] not in seen:
                seen.add(block["id"])
                lines.append(_lenient_line(block))
        state = {"version": VERSION, "rev": 0, "lines": lines}
        return state, False
    except (OSError, ValueError) as exc:
        raise DamagedMemoLines(f"{LINES_FILE} is damaged: {exc}") from exc
    state = _parse_lines_file(raw)
    stored = _read_blocks_file(session)
    return state, blocks_of(state) != (stored or [])


class DamagedMemoLines(OSError):
    pass


class ProjectionFailed(OSError):
    def __init__(self, message: str, events: List[Dict[str, Any]], rev: int):
        super().__init__(message)
        self.events = events
        self.rev = rev


def _parse_lines_file(raw: str) -> Dict[str, Any]:
    try:
        state = json.loads(raw)
    except ValueError as exc:
        raise DamagedMemoLines(f"{LINES_FILE} is damaged: {exc}") from exc
    if not isinstance(state, dict) or not isinstance(state.get("rev"), int) \
            or not isinstance(state.get("lines"), list) \
            or not all(isinstance(line, dict) and isinstance(line.get("id"), str) for line in state["lines"]):
        raise DamagedMemoLines(f"{LINES_FILE} is damaged: unexpected shape")
    if any(not _is_canonical_line(line) for line in state["lines"]):
        raise DamagedMemoLines(f"{LINES_FILE} is damaged: unexpected row shape")
    return state


def _is_canonical_line(line: Dict[str, Any]) -> bool:
    audio = line.get("audio_sec")
    return isinstance(line.get("text"), str) \
        and (line.get("clock_ts") is None or isinstance(line.get("clock_ts"), str)) \
        and (audio is None or is_finite_number(audio)) \
        and isinstance(line.get("source"), str) \
        and isinstance(line.get("updated_ts"), str) \
        and is_whole_number(line.get("rev")) \
        and isinstance(line.get("write"), str)


def _write_canonical(session: Any, state: Dict[str, Any]) -> None:
    atomic_write_json(session.inputs_dir / LINES_FILE, state)


def _write_projection(session: Any, state: Dict[str, Any]) -> None:
    session.save_memo_blocks(blocks_of(state))


def _recent(sid: str, line: Dict[str, Any]) -> Deque[str]:
    with _writes_lock:
        key = (sid, line["id"])
        disk = line.get("write") or ""
        writes = _writes_since_start.get(key)
        if writes is None:
            return deque([disk] if disk else [], maxlen=WRITES_KEPT)
        if disk and disk not in writes:
            writes.append(disk)
        return writes


def _remember(sid: str, line_id: str, write: Optional[str], on_disk: str = "") -> None:
    with _writes_lock:
        key = (sid, line_id)
        if write is None:
            _writes_since_start.pop(key, None)
            return
        writes = _writes_since_start.setdefault(key, deque([on_disk] if on_disk else [], maxlen=WRITES_KEPT))
        writes.append(write)


def forget_writes() -> None:
    with _writes_lock:
        _writes_since_start.clear()


def read_lines(session: Any) -> Dict[str, Any]:
    with session._lock:
        state, stale = _load(session)
        if stale:
            _write_projection(session, state)
    return {"memo_rev": state["rev"],
            "memo_lines": [{"id": line["id"], "value": wire_value(line), "token": token(line), "rev": line["rev"]}
                           for line in state["lines"]]}


def read_blocks(session: Any) -> List[Dict[str, Any]]:
    with session._lock:
        state, stale = _load(session)
        if stale:
            _write_projection(session, state)
    return blocks_of(state)


def parse(raw: Any) -> Optional[List[Dict[str, Any]]]:
    from realminute.recording.inputs import MEMO_BLOCK_ID_RE
    if not isinstance(raw, list) or not raw or len(raw) > LINES_MAX:
        return None
    ops, ids = [], set()
    for entry in raw:
        if not isinstance(entry, dict) or entry.get("op") not in ("put", "del"):
            return None
        line_id, base, write, group = entry.get("id"), entry.get("base"), entry.get("write"), entry.get("group")
        if not isinstance(line_id, str) or not MEMO_BLOCK_ID_RE.fullmatch(line_id) or line_id in ids:
            return None
        if not isinstance(write, str) or not WRITE_ID.fullmatch(write):
            return None
        if group is not None and (not isinstance(group, str) or not WRITE_ID.fullmatch(group)):
            return None
        if not (isinstance(base, str) and 0 < len(base) <= BASE_MAX) and not (base is None and entry["op"] == "put"):
            return None
        op = {"op": entry["op"], "id": line_id, "base": base, "write": write, "group": group}
        if entry["op"] == "put":
            if "value" not in entry:
                return None
            after = entry.get("after")
            if after is not None and not isinstance(after, str):
                return None
            op.update(value=entry["value"], after=after, place="after" in entry)
        ids.add(line_id)
        ops.append(op)
    return ops


def _clean_value(line_id: str, value: Any) -> Optional[Dict[str, Any]]:
    from realminute.recording.inputs import clean_memo_blocks
    if not isinstance(value, dict) or not isinstance(value.get("text"), str):
        return None
    cleaned, ok = clean_memo_blocks([{**value, "id": line_id}])
    if not ok or not cleaned:
        return None
    line = cleaned[0]
    line.pop("replaces", None)
    line["text"] = norm(line["text"])
    line["clock_ts"] = line["clock_ts"] or None
    return line


def _fits(lines: List[Dict[str, Any]], line_id: str, text: str) -> bool:
    from realminute.recording.inputs import MEMO_BLOCKS_MAX, MEMO_BLOCKS_TEXT_TOTAL_MAX
    others = [line for line in lines if line["id"] != line_id]
    return len(others) < LINES_MAX \
        and sum(1 for line in others if line["text"].strip()) + bool(text.strip()) <= MEMO_BLOCKS_MAX \
        and sum(len(line["text"]) for line in others) + len(text) <= MEMO_BLOCKS_TEXT_TOTAL_MAX


class _Memo:
    def __init__(self, sid: str, state: Dict[str, Any]):
        self.sid, self.state = sid, state
        self.events: List[Dict[str, Any]] = []
        self.writes_to_remember_once_stored: List[Tuple[str, Optional[str], str]] = []

    @property
    def lines(self) -> List[Dict[str, Any]]:
        return self.state["lines"]

    def find(self, line_id: str) -> Optional[Dict[str, Any]]:
        return next((line for line in self.lines if line["id"] == line_id), None)

    def after(self, line_id: str) -> Optional[str]:
        i = next(i for i, line in enumerate(self.lines) if line["id"] == line_id)
        return self.lines[i - 1]["id"] if i > 0 else None

    def place(self, line: Dict[str, Any], anchor: Optional[str], at_front: bool) -> None:
        i = next((i for i, other in enumerate(self.lines) if other["id"] == anchor), None)
        if anchor is None and at_front:
            self.lines.insert(0, line)
        elif i is None:
            self.lines.append(line)
        else:
            self.lines.insert(i + 1, line)

    def changed(self, line_id: str, line: Optional[Dict[str, Any]]) -> None:
        self.events.append({"id": line_id, "line": wire_value(line) if line else None,
                            "token": token(line) if line else None,
                            "after": self.after(line_id) if line else None, "rev": self.state["rev"]})

    def current(self, line: Dict[str, Any], with_after: bool = False) -> Dict[str, Any]:
        out = {"token": token(line), "value": wire_value(line), "rev": line["rev"]}
        if with_after:
            out["after"] = self.after(line["id"])
        return out

    def recent(self, line: Dict[str, Any]) -> Deque[str]:
        return _recent(self.sid, line)

    def holds_write(self, op: Dict[str, Any]) -> bool:
        line = self.find(op["id"])
        return line is not None and op["write"] in self.recent(line)


def _value_of(memo: _Memo, op: Dict[str, Any], skip_cap: bool = False,
              reserve: Optional[Tuple[int, int, int]] = None) -> Optional[Dict[str, Any]]:
    value = _clean_value(op["id"], op["value"])
    if value is not None and not skip_cap and not _fits(memo.lines, op["id"], value["text"]):
        return None
    if value is not None and reserve is not None \
            and not _fits_reserved(memo.lines, op["id"], value["text"], reserve):
        return None
    return value


def _over_triple(total: Tuple[int, int, int]) -> bool:
    from realminute.recording.inputs import MEMO_BLOCKS_MAX, MEMO_BLOCKS_TEXT_TOTAL_MAX
    return total[2] > LINES_MAX or total[1] > MEMO_BLOCKS_MAX or total[0] > MEMO_BLOCKS_TEXT_TOTAL_MAX


def _totals(lines: List[Dict[str, Any]]) -> Tuple[int, int, int]:
    return (sum(len(line["text"]) for line in lines),
            sum(1 for line in lines if line["text"].strip()),
            len(lines))


def _fits_reserved(lines: List[Dict[str, Any]], line_id: str, text: str,
                   reserve: Tuple[int, int, int]) -> bool:
    from realminute.recording.inputs import MEMO_BLOCKS_MAX, MEMO_BLOCKS_TEXT_TOTAL_MAX
    others = [line for line in lines if line["id"] != line_id]
    total = sum(len(line["text"]) for line in others) + len(text) + reserve[0]
    nonempty = sum(1 for line in others if line["text"].strip()) + bool(text.strip()) + reserve[1]
    count = len(lines) + (0 if any(line["id"] == line_id for line in lines) else 1) + reserve[2]
    return count <= LINES_MAX and nonempty <= MEMO_BLOCKS_MAX and total <= MEMO_BLOCKS_TEXT_TOTAL_MAX


def _apply_resent(memo: _Memo, op: Dict[str, Any]) -> Dict[str, Any]:
    if op["op"] == "put" and op["base"] is None and memo.find(op["id"]) is None:
        return {"id": op["id"], "status": "gone"}
    return _apply_one(memo, op)


def _plan_group(memo: _Memo, ops: List[Dict[str, Any]], group: str,
                prior: Tuple[int, int, int] = (0, 0, 0)) -> Dict[str, Any]:
    members = [op for op in ops if op["group"] == group]
    probe = _Memo(memo.sid, {"version": memo.state.get("version", VERSION),
                             "rev": memo.state["rev"],
                             "lines": [dict(line) for line in memo.lines]})
    accepted = True
    for op in members:
        if _apply_one(probe, op, skip_cap=True)["status"] not in ("ok", "landed"):
            accepted = False
            break
    final = _totals(probe.lines)
    if accepted and _over_triple((final[0] + prior[0], final[1] + prior[1], final[2] + prior[2])):
        accepted = False
    if accepted:
        track = _Memo(memo.sid, {"version": memo.state.get("version", VERSION),
                                 "rev": memo.state["rev"],
                                 "lines": [dict(line) for line in memo.lines]})
        return {"accepted": True, "sim": track, "final": final}
    return {"accepted": False, "verdicts": [_refused(memo, op) for op in members]}


def _reserved_growth(plans: Dict[str, Dict[str, Any]]) -> Tuple[int, int, int]:
    total = nonempty = count = 0
    for plan in plans.values():
        if not plan["accepted"]:
            continue
        now = _totals(plan["sim"].lines)
        total += plan["final"][0] - now[0]
        nonempty += plan["final"][1] - now[1]
        count += plan["final"][2] - now[2]
    return (total, nonempty, count)


def _alone(memo: _Memo, op: Dict[str, Any]) -> str:
    line = memo.find(op["id"])
    if op["op"] == "del":
        return "pending" if line is None or op["base"] == token(line) else "conflict"
    value = _value_of(memo, op)
    if value is None:
        return "invalid"
    if line is None:
        return "pending" if op["base"] is None else "gone"
    current = token(line)
    passes = op["base"] == current or op["write"] in memo.recent(line) or token(value) == current
    return "pending" if passes else "conflict"


def _refused(memo: _Memo, op: Dict[str, Any]) -> Dict[str, Any]:
    line = memo.find(op["id"])
    return {"id": op["id"], "status": _alone(memo, op), "group_failed": True,
            **(memo.current(line, with_after=True) if line else {})}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _apply_one(memo: _Memo, op: Dict[str, Any], skip_cap: bool = False,
               reserve: Optional[Tuple[int, int, int]] = None) -> Dict[str, Any]:
    line = memo.find(op["id"])
    state = memo.state
    if op["op"] == "del":
        if line is None:
            return {"id": op["id"], "status": "ok", "rev": state["rev"]}
        if op["base"] != token(line):
            return {"id": op["id"], "status": "conflict", **memo.current(line, with_after=True)}
        memo.lines.remove(line)
        state["rev"] += 1
        memo.changed(op["id"], None)
        memo.writes_to_remember_once_stored.append((op["id"], None, ""))
        return {"id": op["id"], "status": "ok", "rev": state["rev"]}
    value = _value_of(memo, op, skip_cap=skip_cap, reserve=reserve)
    if value is None:
        return {"id": op["id"], "status": "invalid", **(memo.current(line) if line else {})}
    if line is None:
        if op["base"] is not None:
            return {"id": op["id"], "status": "gone"}
        state["rev"] += 1
        line = {**value, "updated_ts": value["updated_ts"] or _now(), "rev": state["rev"], "write": op["write"]}
        memo.place(line, op["after"], op["place"])
        memo.changed(op["id"], line)
        memo.writes_to_remember_once_stored.append((op["id"], op["write"], ""))
        return {"id": op["id"], "status": "ok", **memo.current(line)}
    current = token(line)
    if op["write"] in memo.recent(line):
        return {"id": op["id"], "status": "ok" if token(value) == current else "landed", **memo.current(line)}
    if token(value) == current:
        memo.writes_to_remember_once_stored.append((op["id"], op["write"], line.get("write") or ""))
        return {"id": op["id"], "status": "ok", **memo.current(line)}
    if op["base"] != current:
        return {"id": op["id"], "status": "conflict", **memo.current(line)}
    on_disk = line.get("write") or ""
    state["rev"] += 1
    line.update({**value, "updated_ts": value["updated_ts"] or _now(), "rev": state["rev"], "write": op["write"]})
    memo.changed(op["id"], line)
    memo.writes_to_remember_once_stored.append((op["id"], op["write"], on_disk))
    return {"id": op["id"], "status": "ok", **memo.current(line)}


def _commit(session: Any, memo: _Memo, stale: bool) -> None:
    if memo.events:
        _write_canonical(session, memo.state)
    for line_id, write, on_disk in memo.writes_to_remember_once_stored:
        _remember(memo.sid, line_id, write, on_disk)
    for event in memo.events:
        live.HUB.memo_line(memo.sid, event)
    if memo.events or stale:
        try:
            _write_projection(session, memo.state)
        except OSError as exc:
            raise ProjectionFailed(f"memo_blocks.json write failed: {exc}",
                                   list(memo.events), memo.state["rev"]) from exc


def _groups_already_applied(memo: _Memo, ops: List[Dict[str, Any]]) -> set:
    return {op["group"] for op in ops if op["group"] and memo.holds_write(op)}


def apply(session: Any, ops: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
    state, stale = _load(session)
    memo = _Memo(session.session_id, state)
    resent = _groups_already_applied(memo, ops)
    plans: Dict[str, Dict[str, Any]] = {}
    results = []
    for op in ops:
        group = op["group"]
        if group and group in resent:
            results.append(_apply_resent(memo, op))
            continue
        if group:
            plan = plans.get(group)
            if plan is None:
                plan = _plan_group(memo, ops, group, _reserved_growth(plans))
                plans[group] = plan
            if not plan["accepted"]:
                results.append(plan["verdicts"].pop(0))
                continue
            results.append(_apply_one(memo, op, skip_cap=True))
            _apply_one(plan["sim"], op, skip_cap=True)
            continue
        if op["op"] == "put":
            results.append(_apply_one(memo, op, reserve=_reserved_growth(plans)))
        else:
            results.append(_apply_one(memo, op))
    _commit(session, memo, stale)
    return results, memo.events, state["rev"]


def _replace_if_unchanged(memo: _Memo, line: Dict[str, Any], block: Dict[str, Any]) -> bool:
    stored = norm(line["text"])
    if stored == norm(block["text"]):
        return True
    if stored not in map(norm, block["replaces"]["was"]):
        return False
    memo.state["rev"] += 1
    line.update({**_lenient_line(block), "id": line["id"], "rev": memo.state["rev"]})
    memo.changed(line["id"], line)
    return True


def merge_outside(session: Any, blocks: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    with session._lock:
        state, stale = _load(session)
        memo = _Memo(session.session_id, state)
        previous = None
        for block in blocks or []:
            old = memo.find(block["replaces"]["id"]) if block.get("replaces") else None
            if old is not None:
                previous = old["id"]
                if _replace_if_unchanged(memo, old, block):
                    continue
            if memo.find(block["id"]) is None:
                state["rev"] += 1
                line = {**_lenient_line(block), "rev": state["rev"]}
                memo.place(line, previous, at_front=False)
                memo.changed(block["id"], line)
            previous = block["id"]
        _commit(session, memo, stale)
        return memo.events
