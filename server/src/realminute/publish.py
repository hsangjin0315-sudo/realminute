"""Publishing finished minutes to a knowledge base through a host-supplied publisher.

RealMinute keeps the bookkeeping that every knowledge base needs: which version was asked for, a byte
snapshot of it, one record per request, duplicate suppression, approval of held requests, resumption, and
the status the meeting screen shows. A *publisher* does the actual writing. The host registers one with
`realminute.web.configure(publisher=...)`; without one, publishing is unavailable and the screen says so.

Publisher contract (duck-typed; only `publish` is required):

    publish(request, checkpoint) -> outcome
        request:    {request_id, session_id, version, kind, sha256, project, project_id, meeting_date,
                     requested_at, source_rel, document_id, title, staged_path, answers, memo}
                     `project` is the display label kept for receipts; `project_id` is the adapter's
                     opaque identifier ("" when the user picked a general meeting or typed free text).
                     Host publishers keep reading `project`; AdapterPublisher sends `project_id`.
                     `staged_path` is a byte-identical copy of the requested version inside the session
                    folder. `answers` are the user's answers to questions an earlier attempt asked
                    (empty on a first run). `memo` is what the publisher saved on earlier attempts.
        checkpoint: call with a dict to save publisher state *now* (before an expensive or irreversible
                    step). Saved keys come back in `memo` on the next attempt. Keys RealMinute owns
                    (`RECORD_KEYS`) are ignored.
        outcome:    {"state": "done", "result": {...}}                 — published; `result` is shown and kept
                    {"state": "needs_review", "error", "block"?, "questions"?}  — waits for a person
                    {"state": "failed", "error", "block"?}               — may be resumed (see RESUMABLE_BLOCKS)
                    Optional extras: "notes" (list of str), "evidence" (dict).
    unavailable_reason() -> str            "" when ready; otherwise requests are refused with this reason
    document_url(result) -> str | None     link the screen shows for a published version
    preview_location(document_id, version) -> str | None    where the original will be kept (shown before asking)
    existing(session_dir, version) -> dict | None           a document published outside RealMinute for
                                                            this version (see EXISTING_LINK_FILENAME)
    unpublish(session_id, known_ids, keep_dir, only_known=False) -> {state, ids, missing, error}
                        take the meeting's documents off the knowledge base, keeping them in `keep_dir`.
                        `state` is "removed", "failed" (removal not confirmed, try again) or "manual".
                        `missing` lists known documents that could not be confirmed. With `only_known`,
                        only `known_ids` are taken. Without it a meeting made private stays on the
                        knowledge base and the screen says so.

Files, all inside the session folder: `ingest/state.json` (records and applied versions),
`ingest/requests/<id>.json` (the frozen request), `ingest/staging/<id>.md` (the staged copy).
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple
from . import access
from .failure_cause import safe_to_show, external_failure_sentence, public_error, stored_error_for_reply
from .fileio import read_session_bytes, read_session_text, require_session_folders, write_session_bytes, write_session_text


_LOG = logging.getLogger(__name__)


def call_paid_model(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    # The host configures job's import-time settings before the first call.
    from realminute.job import call_paid_model as _call
    return _call(fn, *args, **kwargs)


def SessionLock(path: Path) -> Any:  # noqa: N802 — imported late: realminute.job reads host settings on import
    from realminute.job import SessionLock as _lock
    return _lock(path)


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    from realminute.job import atomic_write_json as _write
    _write(path, data)


INGEST_DIRNAME = "ingest"
INGEST_JOB_PHASE = "ingest"
#: A link to a document published outside RealMinute, written by host tooling and checked by the
#: publisher's `existing()`.
EXISTING_LINK_FILENAME = "existing_wiki.json"

#: Record state → status the screen shows.
STATE_MAP = {"pending": "pending", "running": "running", "done": "done",
             "needs_review": "needs_confirm", "failed": "failed"}
OPEN_STATES = ("pending", "running")
REQUESTED_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: Job stage for each record state when a run ends (needs_review waits for an answer).
_JOB_STAGE_FOR = {"done": "done", "failed": "failed", "needs_review": "awaiting_answer",
                  "pending": "queued", "running": "running"}

#: Block codes a resume may retry; the next run checks the version and the knowledge base again.
RESUMABLE_BLOCKS = frozenset({
    "submit_failed", "runner_missing", "runner_error", "wiki_lookup_failed",
    "wiki_reader_missing", "eligibility_busy",
})
#: Block codes a resume refuses (conflicts, failed checks, limits, structural conditions).
REFUSED_BLOCKS = frozenset({
    "wiki_changed", "receipt_unverified", "version_changed", "revision_unavailable",
    "staging_failed", "receipt_invalid", "verify_failed", "resume_limit",
    "eligibility_failed", "eligibility_blocked", "questions", "private_after_publish",
})
_NEVER_SENT = frozenset({"private_meeting", "staging_failed", "version_changed", "runner_missing"})
#: Resume attempts per request before it goes to an operator.
INGEST_RESUME_MAX = 3

#: Record keys RealMinute owns. Every other key in a record belongs to the publisher (its memo).
RECORD_KEYS = frozenset({
    "request_id", "session_id", "version", "kind", "sha256", "project", "project_id", "meeting_date",
    "requested_at", "source_rel", "document_id", "state", "block", "attempts", "steps", "result", "error",
    "created_at", "updated_at", "history", "questions", "resume_answers", "resume_count", "staged_path",
    "staged_reused", "notes", "evidence", "job_id", "session_revision", "safe_error", "sent",
})


# ---------------------------------------------------------------------------
# Paths and small helpers
# ---------------------------------------------------------------------------

def ingest_dir(session_dir: Path) -> Path:
    return Path(session_dir) / INGEST_DIRNAME


def ingest_state_path(session_dir: Path) -> Path:
    return ingest_dir(session_dir) / "state.json"


def ingest_lock_path(session_dir: Path) -> Path:
    return ingest_dir(session_dir) / ".lock"


def ingest_requests_dir(session_dir: Path) -> Path:
    return ingest_dir(session_dir) / "requests"


def ingest_staging_dir(session_dir: Path) -> Path:
    return ingest_dir(session_dir) / "staging"


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(REQUESTED_AT_FORMAT)


def document_id_for(session_title: str, session_id: str) -> str:
    """Stable document id for a meeting: `{title}_{session id}` with unsafe characters removed."""
    safe_title = re.sub(r"[^\w\s\-\.]", "", session_title or "", flags=re.UNICODE)
    safe_title = re.sub(r"\s+", "_", safe_title.strip()) or "meeting"
    sid_part = re.sub(r"[^A-Za-z0-9\-]+", "_", session_id or "").strip("_")[:40] or "session"
    return f"{safe_title}_{sid_part}"


def session_title_hint(session_dir: Path) -> str:
    """Title used for the document id: metadata.json's title, else the folder name."""
    try:
        data = json.loads(read_session_text(Path(session_dir) / "metadata.json", encoding="utf-8"))
        if isinstance(data, dict) and str(data.get("title", "")).strip():
            return str(data["title"])
    except (OSError, ValueError):
        pass
    return Path(session_dir).name


def _call_optional(publisher: Any, name: str, *args: Any) -> Any:
    fn = getattr(publisher, name, None)
    if not callable(fn):
        return None
    try:
        return fn(*args)
    except Exception:
        return None


def unavailable_reason(publisher: Any) -> str:
    """Why requests cannot run now ("" when they can)."""
    if publisher is None:
        return "위키 등록이 연결되지 않았습니다."
    fn = getattr(publisher, "unavailable_reason", None)
    if not callable(fn):
        return ""
    try:
        return str(fn() or "")
    except Exception as exc:
        return f"위키 등록 준비 실패: {type(exc).__name__}"


def preview_location(publisher: Any, document_id: str, version: int) -> Optional[str]:
    return _call_optional(publisher, "preview_location", document_id, version)


# ---------------------------------------------------------------------------
# Versions and the frozen request
# ---------------------------------------------------------------------------

def find_version_record(index: Optional[Dict[str, Any]], vnum: int) -> Optional[Dict[str, Any]]:
    if not isinstance(index, dict) or not isinstance(index.get("versions"), list):
        return None
    for v in index["versions"]:
        if isinstance(v, dict) and v.get("version") == vnum:
            return v
    return None


def version_is_external_only(record: Optional[Dict[str, Any]]) -> bool:
    """True when a version has only a submission-format file (no record-format minutes)."""
    if not isinstance(record, dict):
        return False
    files = record.get("files")
    if not isinstance(files, list) or not files:
        return False
    return all(isinstance(f, dict) and f.get("kind") == "external" for f in files)


def _read_version_file(session_dir: Path, version: Any, kind: Any
                       ) -> Tuple[Optional[Path], Optional[bytes], Optional[str]]:
    """(path, bytes, error) for one version's file."""
    minutes_dir = Path(session_dir) / "minutes"
    try:
        version_dir = minutes_dir / f"v{int(version)}"
    except (TypeError, ValueError):
        return None, None, "판본 번호가 올바르지 않습니다."
    if kind == "record":
        candidate = version_dir / "minutes.md"
    elif kind == "external":
        try:
            index = json.loads(read_session_text(minutes_dir / "index.json", encoding="utf-8"))
        except (OSError, ValueError):
            return None, None, "판본 목록(index.json)이 없습니다."
        record = find_version_record(index, int(version))
        candidate = None
        for finfo in (record or {}).get("files") or []:
            if isinstance(finfo, dict) and finfo.get("kind") == "external" and finfo.get("name"):
                candidate = version_dir / str(finfo["name"])
                break
        if candidate is None:
            return None, None, "외부제출형 파일이 없습니다. 기록형을 선택하거나 보완하세요."
    else:
        return None, None, f"산출물 종류가 올바르지 않습니다: {kind}"
    try:
        base = minutes_dir.resolve()
        resolved = candidate.resolve()
        if not resolved.is_relative_to(base) or not resolved.is_file():
            return None, None, "해당 판본 파일이 없습니다."
    except OSError:
        return None, None, "판본 경로를 확인할 수 없습니다."
    try:
        return resolved, read_session_bytes(candidate), None
    except OSError:
        return None, None, "판본 파일을 읽을 수 없습니다."


def build_snapshot(session_dir: Path, session_id: str, version: int, kind: str, project: str,
                   requested_at: Optional[str] = None, meeting_date: Optional[str] = None,
                   *, project_id: str = "") -> Dict[str, Any]:
    """Freeze a request: {"ok": True, "snapshot": {...}} or {"ok": False, "error"}. sha256 is measured."""
    if kind not in ("record", "external"):
        return {"ok": False, "error": f"산출물 종류가 올바르지 않습니다: {kind}"}
    path, data, error = _read_version_file(session_dir, version, kind)
    if error is not None or data is None:
        return {"ok": False, "error": error or "판본 파일을 읽을 수 없습니다."}
    try:
        rel = str(Path(path).relative_to(Path(session_dir).resolve()))
    except (OSError, ValueError):
        return {"ok": False, "error": "판본 경로를 확인할 수 없습니다."}
    snapshot = {
        "session_id": str(session_id),
        "version": int(version),
        "kind": str(kind),
        "sha256": hashlib.sha256(data).hexdigest(),
        "project": str(project or "").strip(),
        "project_id": str(project_id or "").strip(),
        "requested_at": requested_at or utc_now_iso(),
        "source_rel": rel,
    }
    if meeting_date:
        snapshot["meeting_date"] = str(meeting_date)
    return {"ok": True, "snapshot": snapshot}


def snapshot_request_id(snapshot: Dict[str, Any]) -> str:
    """Request id: the same click sent twice gets the same id; a later click with the same content does not
    (it is recorded, then answered from the earlier result). project_id is not part of the id (#339)."""
    canonical = json.dumps(
        {k: snapshot.get(k) for k in ("session_id", "version", "kind", "sha256", "project", "requested_at")},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _record_snapshot(record: Dict[str, Any]) -> Dict[str, Any]:
    snap = {k: record.get(k) for k in
            ("session_id", "version", "kind", "sha256", "project", "project_id", "requested_at", "source_rel")}
    if record.get("meeting_date"):
        snap["meeting_date"] = record["meeting_date"]
    return snap


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------

def _blank_state() -> Dict[str, Any]:
    return {"records": {}, "applied": [], "refusals": {}}


def _note_refusal(state: Dict[str, Any], version: Any, error: str, block: Optional[str], *, session_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Request-time refusal (503/409) kept apart from records so a held request's questions stay intact."""
    try:
        vnum = int(version)
    except (TypeError, ValueError):
        return {}
    refusals = state.setdefault("refusals", {})
    if not isinstance(refusals, dict):
        state["refusals"] = refusals = {}
    entry = {"version": vnum, "error": str(error or ""), "safe_error": True, "block": block,
             "at": datetime.datetime.now().isoformat(timespec="seconds")}
    refusals[str(vnum)] = entry
    if session_dir is not None:
        _write_refusal(session_dir, str(vnum), entry)
    return dict(entry)


def _clear_refusal(state: Dict[str, Any], version: Any, *, session_dir: Optional[Path] = None) -> None:
    try:
        key = str(int(version))
    except (TypeError, ValueError):
        return
    refusals = state.get("refusals")
    if isinstance(refusals, dict) and key in refusals:
        refusals.pop(key, None)
    if session_dir is not None:
        _write_refusal(session_dir, key, None)


def _load_refusals(session_dir: Path) -> dict:
    path = ingest_dir(session_dir) / "refusals.json"
    try:
        data = json.loads(read_session_text(path, encoding="utf-8"))
    except FileNotFoundError:
        data = _load_state(session_dir).get("refusals", {})
    if not isinstance(data, dict):
        raise ValueError("Invalid refusal state")
    return data


def _write_refusal(session_dir: Path, key: str, entry: Optional[dict]) -> None:
    # The publisher holds the ingest lock during expensive work. Refusals use
    # their own short lock and atomic file, so a busy request is durable now.
    with SessionLock(ingest_dir(session_dir) / ".refusals.lock"):
        entries = _load_refusals(session_dir)
        if entry is None:
            entries.pop(key, None)
        else:
            entries[key] = entry
        atomic_write_json(ingest_dir(session_dir) / "refusals.json", entries)


def record_refusal(session_dir: Path, version: Any, error: str, block: Optional[str]) -> Dict[str, Any]:
    """Durable request-time refusal for one version (survives reload; shown by status/list reads)."""
    return _note_refusal(_blank_state(), version, error, block, session_dir=Path(session_dir))


def read_refusal(session_dir: Path, version: Any) -> Optional[Dict[str, Any]]:
    try:
        key = str(int(version))
    except (TypeError, ValueError):
        return None
    try:
        refusals = _load_refusals(Path(session_dir))
    except Exception:
        return None
    if isinstance(refusals, dict) and isinstance(refusals.get(key), dict):
        return {**refusals[key], "error": stored_error_for_reply(refusals[key])}
    return None


def _load_state(session_dir: Path) -> Dict[str, Any]:
    path = ingest_state_path(session_dir)
    try:
        data = json.loads(read_session_text(path, encoding="utf-8"))
    except (OSError, ValueError):
        return _blank_state()
    if not isinstance(data, dict):
        return _blank_state()
    data.setdefault("records", {})
    data.setdefault("applied", [])
    data.setdefault("refusals", {})
    if not isinstance(data["records"], dict) or not isinstance(data["applied"], list):
        return _blank_state()
    if not isinstance(data["refusals"], dict):
        data["refusals"] = {}
    return data


def _save_state(session_dir: Path, state: Dict[str, Any]) -> None:
    atomic_write_json(ingest_state_path(session_dir), state)


def _touch(record: Dict[str, Any], state_name: str, note: str = "") -> None:
    record["state"] = state_name
    record["updated_at"] = datetime.datetime.now().isoformat()
    record.setdefault("history", []).append(
        {"state": state_name, "at": record["updated_at"], "note": str(note)[:500]})


def _set_block(record: Dict[str, Any], state_name: str, code: Optional[str], note: str = "") -> None:
    _touch(record, state_name, note)
    record["block"] = code


def _busy_reasons(reasons: List[str]) -> bool:
    return any("생성·수정 중" in r or "진행 중" in r for r in reasons)


def _new_record(request_id: str, snapshot: Dict[str, Any]) -> Dict[str, Any]:
    now = datetime.datetime.now().isoformat()
    record = {
        "request_id": request_id,
        "session_id": snapshot["session_id"],
        "version": snapshot["version"],
        "kind": snapshot["kind"],
        "sha256": snapshot["sha256"],
        "project": snapshot["project"],
        "project_id": str(snapshot.get("project_id") or "").strip(),
        "requested_at": snapshot["requested_at"],
        "source_rel": snapshot.get("source_rel"),
        "state": "pending",
        "block": None,
        "attempts": 0,
        "steps": {"snapshot_verified": False, "staged": False, "ingest_ok": False},
        "result": None,
        "error": None,
        "safe_error": True,
        "created_at": now,
        "updated_at": now,
        "history": [{"state": "pending", "at": now, "note": "등재 요청 접수"}],
    }
    if snapshot.get("meeting_date"):
        record["meeting_date"] = snapshot["meeting_date"]
    return record


def load_records(session_dir: Path) -> List[Dict[str, Any]]:
    return [r for r in _load_state(session_dir)["records"].values() if isinstance(r, dict)]


def load_record(session_dir: Path, request_id: str) -> Optional[Dict[str, Any]]:
    record = _load_state(session_dir)["records"].get(request_id)
    return dict(record) if isinstance(record, dict) else None


def records_for_version(session_dir: Path, vnum: int) -> List[Dict[str, Any]]:
    """Record-format requests for one version, oldest first (each re-publish is a new record)."""
    recs = [r for r in load_records(session_dir) if r.get("version") == vnum and r.get("kind") == "record"]
    recs.sort(key=lambda r: str(r.get("created_at") or ""))
    return recs


def same_publication_metadata(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """True when two snapshots/records carry the same stored publication metadata."""
    return (str((a or {}).get("meeting_date") or "").strip() == str((b or {}).get("meeting_date") or "").strip()
            and str((a or {}).get("project") or "").strip() == str((b or {}).get("project") or "").strip()
            and str((a or {}).get("project_id") or "").strip() == str((b or {}).get("project_id") or "").strip())


def metadata_conflict_message(existing: Dict[str, Any]) -> str:
    """Explicit refusal naming the earlier publication and how to correct it (#339).

    Duplicate matching ignores the version number, so a new version with
    byte-identical minutes still conflicts: the correction needs changed
    content (for example an explicit correction note), not just a new version.
    """
    date = str(existing.get("meeting_date") or "").strip() or "(날짜 없음)"
    project = str(existing.get("project") or "").strip() or "(귀속 없음)"
    pid = str(existing.get("project_id") or "").strip()
    where = f"{date} / {project}"
    if pid and pid != project:
        where += f" ({pid})"
    how = ("날짜·귀속을 바꾸려면 판본 내용에 정정 기록을 더한 새 판본을 만들어 다시 요청하세요. "
           "판본 번호만 올리고 내용이 같으면 같은 충돌로 거부됩니다.")
    if (existing or {}).get("state") == "done":
        return f"같은 내용의 판본이 이미 {where} 로 게시됐습니다. " + how
    progress = {"pending": "대기 중", "running": "진행 중",
                "needs_review": "확인 대기 중", "failed": "실패 상태로 남아"}.get(
                    str((existing or {}).get("state") or ""), "처리 중")
    return f"같은 내용의 등재 요청이 이미 {where} 로 {progress} 있습니다. " + how


def _metadata_conflict(record: Dict[str, Any]) -> Dict[str, Any]:
    return {"record": dict(record), "is_new": False, "note": "metadata_conflict",
            "error": metadata_conflict_message(record),
            "conflict": {"request_id": record.get("request_id"), "version": record.get("version"),
                         "sha256": record.get("sha256"), "meeting_date": record.get("meeting_date"),
                         "project": record.get("project"),
                         "project_id": str(record.get("project_id") or "")}}


def find_open(session_dir: Path, vnum: int, sha256: str,
              snapshot: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """A pending or running request for the same version and content (a repeated click joins it).

    With `snapshot`, only an open request with the same stored metadata matches; same bytes
    with a corrected date or project do not join (#339).
    """
    for r in records_for_version(session_dir, vnum):
        if r.get("sha256") == sha256 and r.get("state") in OPEN_STATES:
            if snapshot is not None and not same_publication_metadata(r, snapshot):
                continue
            return r
    return None


def find_done_by_content(session_dir: Path, session_id: str, sha256: str, kind: str = "record"
                         ) -> Optional[Dict[str, Any]]:
    for record in _load_state(session_dir)["records"].values():
        if (isinstance(record, dict) and record.get("state") == "done"
                and record.get("session_id") == session_id and record.get("sha256") == sha256
                and record.get("kind") == kind):
            return dict(record)
    return None


# ---------------------------------------------------------------------------
# Eligibility (machine-checkable conditions only; content judgement is the publisher's)
# ---------------------------------------------------------------------------

def _read_version_meta(session_dir: Path, version: Any) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(read_session_text(Path(session_dir) / "minutes" / f"v{int(version)}" / "meta.json", encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def check_eligibility(session_dir: Path, snapshot: Dict[str, Any], minutes_busy: bool = False
                      ) -> Tuple[bool, List[str], str]:
    """(ok, reasons, verdict). verdict "block" waits for a person, "fail" records a failure."""
    block: List[str] = []
    fail: List[str] = []
    if snapshot.get("kind") != "record":
        block.append("제출형만으로는 등재할 수 없습니다. 기록형을 선택하거나 보완하세요.")
    _path, data, error = _read_version_file(session_dir, snapshot.get("version"), snapshot.get("kind"))
    if error is not None or data is None:
        fail.append(error or "판본 파일을 읽을 수 없습니다.")
    elif hashlib.sha256(data).hexdigest() != snapshot.get("sha256"):
        fail.append("요청 뒤 판본이 바뀌었습니다. 최신 판본으로 다시 요청하세요.")
    if minutes_busy:
        block.append("생성·수정 중인 판본입니다. 작업이 끝난 뒤 요청하세요.")
    meta = _read_version_meta(session_dir, snapshot.get("version"))
    if meta is None:
        fail.append("판본 기록(meta.json)이 없습니다.")
    else:
        if meta.get("sha256") != snapshot.get("sha256"):
            fail.append("요청 뒤 판본이 바뀌었습니다. 최신 판본으로 다시 요청하세요.")
        if meta.get("validation_errors"):
            block.append("판본 구조 검증 오류가 있습니다: "
                         + "; ".join(str(e) for e in meta["validation_errors"][:3]))
        if meta.get("needs_confirmation"):
            block.append("판본에 확인 필요 항목이 남아 있습니다.")
        trace = meta.get("trace") if isinstance(meta.get("trace"), dict) else {}
        # A version a person edited on screen counts as reviewed.
        human_edited = meta.get("origin") in ("user_edit", "info_undo", "info_sync")
        if not human_edited and not isinstance(trace.get("review"), dict):
            block.append("검토 패스(2c)가 완료되지 않은 판본입니다. 회의록을 확인하고 고쳐 저장하면 검토한 판본이 됩니다.")
        if str(meta.get("stage", "")) not in (("user_edited",) if human_edited else ("review_pending",)):
            block.append(f"판본 상태({meta.get('stage') or '없음'})가 등재 대상이 아닙니다.")
    project = str(snapshot.get("project") or "").strip()
    if not project or project == "미확인":
        block.append("귀속(프로젝트 또는 일반 회의)이 확정되지 않았습니다.")
    if fail:
        return False, fail, "fail"
    if block:
        return False, block, "block"
    return True, [], "ok"


# ---------------------------------------------------------------------------
# Submit, approve, resume (each schedules a run on the caller's job runner, phase "ingest")
# ---------------------------------------------------------------------------

class IngestBusyError(RuntimeError):
    safe_to_show = True


class _job_submit_guard:
    """The job store's cross-process submit lock."""

    def __init__(self, job_store: Any):
        self.job_store = job_store
        self._guard: Any = None

    def __enter__(self) -> "_job_submit_guard":
        if not hasattr(self.job_store, "jobs_dir"):
            return self
        from realminute.job import _SubmitFileLock
        guard = _SubmitFileLock(self.job_store.jobs_dir)
        try:
            guard.__enter__()
        except TimeoutError as exc:
            raise IngestBusyError("등재 작업 잠금을 확보하지 못했습니다. 잠시 뒤 다시 시도하세요.") from exc
        self._guard = guard
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._guard is not None:
            try:
                self._guard.__exit__(*exc)
            except Exception:
                pass
            self._guard = None


@contextmanager
def _incarnation_lock(session_dir: Path, revision: Optional[str],
                      owner: Optional[_Owner]) -> Iterator[bool]:
    from realminute.recording.inputs import _TRASH_LOCK
    with _TRASH_LOCK:
        valid = session_dir.is_dir() and (revision is None or _session_revision(session_dir) == revision)
        if valid and not _owner_alive(owner):
            valid = False
        yield valid


class _Owner(NamedTuple):
    session: Any
    session_id: str
    revision: str
    resolve: Any
    standalone: bool


def _capture_owner(resolve: Any, session_id: str, revision: Optional[str]) -> _Owner:
    if resolve is None:
        return _Owner(session=None, session_id=session_id,
                      revision="" if revision is None else revision,
                      resolve=None, standalone=True)
    return _Owner(session=resolve(session_id), session_id=session_id,
                  revision="" if revision is None else revision,
                  resolve=resolve, standalone=False)


def _owner_alive(owner: _Owner) -> bool:
    if owner.standalone:
        return True
    if owner.session is None:
        return False
    try:
        current = owner.resolve(owner.session_id)
    except Exception:
        return False
    return current is owner.session


@contextmanager
def _submission_lock(session_dir: Path, *,
                     resolve: Any = None) -> Iterator[Tuple[Optional[threading.Event], Optional[str], Optional[_Owner]]]:
    from realminute.recording.inputs import _TRASH_LOCK
    lock = SessionLock(ingest_lock_path(session_dir))
    ready = threading.Event()
    with _TRASH_LOCK:
        valid = session_dir.is_dir()
        revision = _session_revision(session_dir) if valid else None
        owner = _capture_owner(resolve, session_dir.name, revision) if valid else None
        acquired = valid and lock.acquire()
    try:
        yield (ready if acquired else None), revision, owner
    finally:
        if acquired:
            try:
                lock.release()
            finally:
                ready.set()


class _ScheduleSuperseded(RuntimeError):
    safe_to_show = True


def _schedule(job_runner: Any, session_dir: Path, record: Dict[str, Any], request_id: str,
              run_fn_factory: Callable[..., Callable[[], None]], ready: threading.Event,
              revision: str, owner: _Owner) -> Dict[str, Any]:

    def factory(job_id: str) -> Callable[[], None]:
        with _incarnation_lock(session_dir, revision, owner) as valid:
            if not valid:
                raise _ScheduleSuperseded("회의가 삭제되거나 복원되어 실행 예약을 중단했습니다.")
            run = run_fn_factory(str(session_dir), request_id, job_id, _owner=owner)
            record["job_id"] = job_id
            record["session_revision"] = revision
            state = _load_state(session_dir)
            state["records"][request_id] = record
            _save_state(session_dir, state)

        def run_after_unlock() -> None:
            # The worker can dequeue before submit returns. run_once and its failure
            # recorder both need the lock still held by submit/approve/resume.
            ready.wait()
            run()

        return run_after_unlock

    try:
        job_record, _ = job_runner.submit(
            record["session_id"], INGEST_JOB_PHASE,
            {"ingest_request_id": request_id, "version": record["version"]},
            factory)
    except _ScheduleSuperseded as exc:
        return {"ok": False, "record": dict(record), "is_new": False,
                "note": "superseded", "error": public_error(exc)}
    with _incarnation_lock(session_dir, revision, owner) as valid:
        if not valid:
            return _superseded(record)
        if "request" in job_record and (job_record.get("request") or {}).get("ingest_request_id") != request_id:
            raise safe_to_show(RuntimeError("예약된 잡의 등재 요청이 일치하지 않습니다."))
        return job_record


def _wired(job_runner: Any, job_store: Any, run_fn_factory: Any) -> bool:
    return job_runner is not None and job_store is not None and run_fn_factory is not None


def submit_request(session_dir: Path, snapshot: Dict[str, Any], minutes_busy: bool = False,
                   job_runner: Any = None, job_store: Any = None,
                   run_fn_factory: Optional[Callable[..., Callable[[], None]]] = None,
                   _owner_resolve: Any = None) -> Dict[str, Any]:
    """Accept a request. Returns {record, is_new, note, job_id?, error?}.

    notes: resent (same request again), resumed (a stranded pending request was scheduled), same_content
    (already published with identical content), metadata_conflict (same bytes, corrected date/project),
    block / fail (conditions not met), joined_active, busy
    (another request is running), submit_failed, accepted.
    """
    session_dir = Path(session_dir)
    request_id = snapshot_request_id(snapshot)
    with _submission_lock(session_dir, resolve=_owner_resolve) as (ready, revision, owner):
        if revision is None:
            return _superseded(None)
        if ready is None:
            raise IngestBusyError("세션 잠금 획득 실패 (중복 실행 방지)")
        state = _load_state(session_dir)
        existing = state["records"].get(request_id)
        if isinstance(existing, dict):
            if not same_publication_metadata(existing, snapshot):
                return _metadata_conflict(existing)
            if existing.get("state") == "pending" and _wired(job_runner, job_store, run_fn_factory):
                with _job_submit_guard(job_store):
                    active = job_store.find_active(snapshot["session_id"], INGEST_JOB_PHASE)
                if active is None:
                    # A pending record with nothing scheduled: schedule it now (outside the guard).
                    try:
                        job_record = _schedule(job_runner, session_dir, existing, request_id, run_fn_factory, ready, revision, owner)
                        if job_record.get("note") == "superseded":
                            return job_record
                    except (RuntimeError, OSError) as exc:
                        _set_block(existing, "failed", "submit_failed",
                                   f"실행 예약 실패 — 반영 이어하기로 재예약: {public_error(exc)}")
                        existing["error"] = "실행 예약에 실패했습니다. 반영 이어하기로 다시 예약하세요."
                        state["records"][request_id] = existing
                        with _incarnation_lock(session_dir, revision, owner) as valid:
                            if not valid:
                                return _superseded(None)
                            _clear_refusal(state, existing.get("version", 0), session_dir=session_dir)
                            _save_state(session_dir, state)
                        return {"record": dict(existing), "is_new": False, "note": "submit_failed",
                                "error": existing["error"]}
                    with _incarnation_lock(session_dir, revision, owner) as valid:
                        if not valid:
                            return _superseded(None)
                        _clear_refusal(state, existing.get("version", 0), session_dir=session_dir)
                        _save_state(session_dir, state)
                    return {"record": dict(existing), "is_new": False, "note": "resumed",
                            "job_id": job_record.get("job_id")}
            return {"record": dict(existing), "is_new": False, "note": "resent"}
        done = find_done_by_content(session_dir, snapshot["session_id"], snapshot["sha256"],
                                    snapshot.get("kind", "record"))
        if done is not None:
            if not same_publication_metadata(done, snapshot):
                return _metadata_conflict(done)
            return {"record": done, "is_new": False, "note": "same_content"}
        # A repeated click for the same version and content joins the existing
        # request instead of recording a new one: a new pending record would
        # become the newest and hide the original hold's question form, and a
        # new request id per click would bypass resume_limit/paid-call caps.
        # ponytail: linear scan over one version's records; fine at this size.
        for prior in records_for_version(session_dir, snapshot.get("version", 0)):
            if prior.get("sha256") == snapshot.get("sha256") and \
                    prior.get("state") in ("pending", "running", "needs_review", "failed"):
                if not same_publication_metadata(prior, snapshot):
                    return _metadata_conflict(prior)
                return {"record": dict(prior), "is_new": False, "note": "resent"}

        if _wired(job_runner, job_store, run_fn_factory):
            with _job_submit_guard(job_store):
                try:
                    pre_active = job_store.find_active(snapshot["session_id"], INGEST_JOB_PHASE)
                except Exception:
                    pre_active = None
            if pre_active is not None:
                # Busy before storing: no new record, so the held/failed
                # request stays the newest one on screen. The refusal is
                # kept apart so it survives reload without hiding questions.
                with _incarnation_lock(session_dir, revision, owner) as valid:
                    if not valid:
                        return _superseded(None)
                    _note_refusal(state, snapshot.get("version", 0),
                                  "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 요청하세요.",
                                  "eligibility_busy", session_dir=session_dir)
                    _save_state(session_dir, state)
                busy_record = _new_record(request_id, snapshot)
                return {"record": dict(busy_record), "is_new": False, "note": "busy",
                        "error": "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 요청하세요."}

        record = _new_record(request_id, snapshot)
        ok, reasons, verdict = check_eligibility(session_dir, snapshot, minutes_busy)
        if not ok:
            if verdict == "fail":
                _set_block(record, "failed", "eligibility_failed", "; ".join(reasons))
            else:
                code = "eligibility_busy" if _busy_reasons(reasons) else "eligibility_blocked"
                _set_block(record, "needs_review", code, "; ".join(reasons))
            record["error"] = "; ".join(reasons)
        state["records"][request_id] = record
        with _incarnation_lock(session_dir, revision, owner) as valid:
            if not valid:
                return _superseded(None)
            _clear_refusal(state, snapshot.get("version", 0), session_dir=session_dir)
            _save_state(session_dir, state)
            atomic_write_json(ingest_requests_dir(session_dir) / f"{request_id}.json",
                              {"snapshot": snapshot, "request_id": request_id})
        if not ok:
            return {"record": dict(record), "is_new": True, "note": verdict}

        job_id = None
        if _wired(job_runner, job_store, run_fn_factory):
            with _job_submit_guard(job_store):
                active = job_store.find_active(snapshot["session_id"], INGEST_JOB_PHASE)
                if active is not None:
                    # Join only a run of this same request; another version's run is a refusal.
                    if (active.get("request") or {}).get("ingest_request_id") == request_id:
                        _touch(record, "pending", "이미 진행 중인 등재 작업이 있어 합류")
                        state["records"][request_id] = record
                        with _incarnation_lock(session_dir, revision, owner) as valid:
                            if not valid:
                                return _superseded(None)
                            _save_state(session_dir, state)
                        return {"record": dict(record), "is_new": True, "note": "joined_active",
                                "job_id": active.get("job_id")}
                    # Race with a run submitted after the pre-store check:
                    # drop the just-stored record so a busy click never hides
                    # the held/failed request on screen; keep the refusal apart.
                    state["records"].pop(request_id, None)
                    try:
                        with _incarnation_lock(session_dir, revision, owner) as valid:
                            if not valid:
                                return _superseded(None)
                            stale = ingest_requests_dir(session_dir) / f"{request_id}.json"
                            require_session_folders(stale)
                            stale.unlink(missing_ok=True)
                    except OSError:
                        pass
                    with _incarnation_lock(session_dir, revision, owner) as valid:
                        if not valid:
                            return _superseded(None)
                        _note_refusal(state, snapshot.get("version", 0),
                                      "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 요청하세요.",
                                      "eligibility_busy", session_dir=session_dir)
                        _save_state(session_dir, state)
                    return {"record": dict(record), "is_new": False, "note": "busy",
                            "error": "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 요청하세요."}
            try:
                job_record = _schedule(job_runner, session_dir, record, request_id, run_fn_factory, ready, revision, owner)
                if job_record.get("note") == "superseded":
                    return job_record
            except (RuntimeError, OSError) as exc:
                _set_block(record, "failed", "submit_failed", f"실행 예약 실패 — 반영 이어하기로 재예약: {public_error(exc)}")
                record["error"] = "실행 예약에 실패했습니다. 반영 이어하기로 다시 예약하세요."
                state["records"][request_id] = record
                with _incarnation_lock(session_dir, revision, owner) as valid:
                    if not valid:
                        return _superseded(None)
                    _save_state(session_dir, state)
                return {"record": dict(record), "is_new": True, "note": "submit_failed",
                        "error": record["error"]}
            job_id = job_record.get("job_id")
        result: Dict[str, Any] = {"record": dict(record), "is_new": True, "note": "accepted"}
        if job_id:
            result["job_id"] = job_id
        return result


def _minutes_busy(job_store: Any, session_id: str) -> bool:
    if job_store is None:
        return False
    try:
        return job_store.find_active(session_id, "minutes") is not None
    except Exception:
        return False


def approve_request(session_dir: Path, request_id: str, note: str = "", *, job_runner: Any = None,
                    job_store: Any = None, run_fn_factory: Optional[Callable[..., Callable[[], None]]] = None,
                    answers: Optional[List[Dict[str, Any]]] = None,
                    _owner_resolve: Any = None) -> Dict[str, Any]:
    """Let a held (needs_review) request go on, with the user's answers. Conditions are checked again first;
    approval alone does not lift a missing review, a structural error, a changed version or a running job."""
    session_dir = Path(session_dir)
    with _submission_lock(session_dir, resolve=_owner_resolve) as (ready, revision, owner):
        if revision is None:
            return _superseded(None)
        if ready is None:
            return {"ok": False, "error": "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요.", "note": "busy"}
        state = _load_state(session_dir)
        record = state["records"].get(request_id)
        if not isinstance(record, dict):
            return {"ok": False, "error": "등재 요청이 없습니다."}
        if record.get("state") != "needs_review":
            return {"ok": True, "record": dict(record), "note": "no_change"}
        resume_count = int(record.get("resume_count") or 0)
        if record.get("block") == "resume_limit" or resume_count >= INGEST_RESUME_MAX:
            _set_block(record, "needs_review", "resume_limit",
                       f"등재 이어하기 {resume_count}회 초과 — 운영 확인 필요")
            record["error"] = (f"같은 판본의 등재 재개를 {resume_count}회 시도했습니다. "
                               "원인과 식별자를 운영자에게 전달하세요.")
            state["records"][request_id] = record
            with _incarnation_lock(session_dir, revision, owner) as valid:
                if not valid:
                    return _superseded(None)
                _save_state(session_dir, state)
            return {"ok": False, "record": dict(record), "error": record["error"],
                    "note": "resume_limit", "block": "resume_limit"}
        ok, reasons, _verdict = check_eligibility(
            session_dir, _record_snapshot(record), _minutes_busy(job_store, record.get("session_id", "")))
        if not ok:
            record["error"] = "; ".join(reasons)
            code = "eligibility_busy" if _busy_reasons(reasons) else "eligibility_blocked"
            _set_block(record, "needs_review", code, "승인 재검사 — 남은 조건: " + "; ".join(reasons)[:400])
            state["records"][request_id] = record
            with _incarnation_lock(session_dir, revision, owner) as valid:
                if not valid:
                    return _superseded(None)
                _save_state(session_dir, state)
            return {"ok": True, "record": dict(record), "note": "still_blocked", "error": record["error"]}
        clean_answers = [dict(a) for a in (answers or []) if isinstance(a, dict)]
        wired = _wired(job_runner, job_store, run_fn_factory)
        dead_id: Optional[str] = None
        with _job_submit_guard(job_store if wired else None):
            if wired:
                record["resume_count"] = resume_count + 1
            _touch(record, "pending", f"확인 후 진행: {note}"[:500] if note else "확인 후 진행")
            record["block"] = None
            if clean_answers:
                record["resume_answers"] = clean_answers
            with _incarnation_lock(session_dir, revision, owner) as valid:
                if not valid:
                    return _superseded(None)
                _clear_refusal(state, record.get("version", 0), session_dir=session_dir)
                state["records"][request_id] = record
                _save_state(session_dir, state)
            if not wired:
                return {"ok": True, "record": dict(record), "note": "approved"}
            active = job_store.find_active(record["session_id"], INGEST_JOB_PHASE)
            same = active is not None and \
                str((active.get("request") or {}).get("ingest_request_id")) == request_id
            if same and str(active.get("stage") or "") in ("queued", "running"):
                return {"ok": True, "record": dict(record), "note": "approved_joined",
                        "job_id": active.get("job_id")}
            if same:
                # An awaiting_answer job outlives its worker; end it so a new run can be scheduled.
                dead_id = str(active.get("job_id") or "")
        if dead_id:
            try:
                with _incarnation_lock(session_dir, revision, owner) as valid:
                    if not valid:
                        return _superseded(None)
                    job_store.update(dead_id, stage="failed", error="승인 재개로 대체 — 워커 종료 뒤 남은 대기 잔류")
            except Exception:
                pass
        try:
            job_record = _schedule(job_runner, session_dir, record, request_id, run_fn_factory, ready, revision, owner)
            if job_record.get("note") == "superseded":
                return job_record
        except (RuntimeError, OSError) as exc:
            _set_block(record, "failed", "submit_failed", f"승인 뒤 실행 예약 실패 — 반영 이어하기로 재예약: {public_error(exc)}")
            record["error"] = "승인은 됐으나 실행 예약에 실패했습니다. 반영 이어하기로 다시 예약하세요."
            state["records"][request_id] = record
            with _incarnation_lock(session_dir, revision, owner) as valid:
                if not valid:
                    return _superseded(None)
                _save_state(session_dir, state)
            return {"ok": True, "record": dict(record), "note": "approved_submit_failed",
                    "error": record["error"]}
        return {"ok": True, "record": dict(record), "note": "approved", "job_id": job_record.get("job_id")}


def resume_request(session_dir: Path, request_id: str, *, job_runner: Any = None, job_store: Any = None,
                   run_fn_factory: Optional[Callable[..., Callable[[], None]]] = None,
                   note: str = "", _owner_resolve: Any = None) -> Dict[str, Any]:
    """Resume a failed, question-free held, or unscheduled pending request (bounded by INGEST_RESUME_MAX).
    Questions go through approval; conflicts and failed checks (REFUSED_BLOCKS) are refused."""
    session_dir = Path(session_dir)
    with _submission_lock(session_dir, resolve=_owner_resolve) as (ready, revision, owner):
        if revision is None:
            return _superseded(None)
        if ready is None:
            return {"ok": False, "error": "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요.", "note": "busy"}
        state = _load_state(session_dir)
        record = state["records"].get(request_id)
        if not isinstance(record, dict):
            return {"ok": False, "error": "등재 요청이 없습니다."}
        if record.get("state") == "done":
            return {"ok": True, "record": dict(record), "note": "already_done"}
        if record.get("state") not in ("pending", "failed", "needs_review"):
            return {"ok": True, "record": dict(record), "note": "no_change"}
        questions = record.get("questions")
        if isinstance(questions, list) and questions:
            record["block"] = "questions"
            state["records"][request_id] = record
            with _incarnation_lock(session_dir, revision, owner) as valid:
                if not valid:
                    return _superseded(None)
                _save_state(session_dir, state)
            return {"ok": False, "record": dict(record),
                    "error": "확인 질문에 답한 뒤 승인하세요 (답변 없는 재개 불가).", "note": "questions"}
        block = record.get("block")
        if isinstance(block, str) and block in REFUSED_BLOCKS:
            return {"ok": False, "record": dict(record),
                    "error": stored_error_for_reply(record) or
                    "이 요청은 이어하기로 풀 수 없습니다. 사유와 식별자를 운영자에게 전달하세요.",
                    "note": "refused_block", "block": block}
        resume_count = int(record.get("resume_count") or 0)
        if resume_count >= INGEST_RESUME_MAX:
            _set_block(record, "needs_review", "resume_limit", f"등재 이어하기 {resume_count}회 초과 — 운영 확인 필요")
            record["error"] = (f"같은 판본의 등재 재개를 {resume_count}회 시도했습니다. "
                               "원인과 식별자를 운영자에게 전달하세요.")
            state["records"][request_id] = record
            with _incarnation_lock(session_dir, revision, owner) as valid:
                if not valid:
                    return _superseded(None)
                _save_state(session_dir, state)
            return {"ok": False, "record": dict(record), "error": record["error"], "note": "resume_limit"}
        built = build_snapshot(session_dir, record.get("session_id", ""), record.get("version", 0),
                               record.get("kind", "record"), record.get("project", ""),
                               project_id=record.get("project_id", ""))
        if not built.get("ok"):
            return {"ok": False, "error": built.get("error", "판본을 읽을 수 없습니다.")}
        fresh_sha = built["snapshot"]["sha256"]
        if fresh_sha != record.get("sha256"):
            return {"ok": False, "error": "요청 뒤 판본이 바뀌었습니다. 최신 판본으로 새로 요청하세요.",
                    "note": "changed", "sha256": fresh_sha}
        ok, reasons, _verdict = check_eligibility(
            session_dir, _record_snapshot(record), _minutes_busy(job_store, record.get("session_id", "")))
        if not ok:
            record["error"] = "; ".join(reasons)
            # A lost or changed version is a failure; the rest (review, structure, busy) waits for a person.
            fatal = any("바뀌었습니다" in r or "읽을 수 없습니다" in r or "없습니다" in r for r in reasons)
            code = ("version_changed" if fatal else "eligibility_busy" if _busy_reasons(reasons)
                    else "eligibility_blocked")
            _set_block(record, "failed" if fatal else "needs_review", code,
                       "등재 이어하기 재검사 — 남은 조건: " + "; ".join(reasons)[:400])
            state["records"][request_id] = record
            with _incarnation_lock(session_dir, revision, owner) as valid:
                if not valid:
                    return _superseded(None)
                _save_state(session_dir, state)
            return {"ok": False, "record": dict(record), "error": record["error"], "note": "still_blocked"}
        if not _wired(job_runner, job_store, run_fn_factory):
            return {"ok": False, "error": "등재 실행 연결을 찾을 수 없습니다. 잠시 뒤 다시 시도하세요."}
        with _job_submit_guard(job_store):
            try:
                active = job_store.find_active(record.get("session_id", ""), INGEST_JOB_PHASE)
            except Exception:
                active = None
        if active is not None:
            if (active.get("request") or {}).get("ingest_request_id") == request_id:
                return {"ok": True, "record": dict(record), "note": "joined_active",
                        "job_id": active.get("job_id")}
            return {"ok": False, "error": "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 요청하세요.", "note": "busy"}
        record["resume_count"] = resume_count + 1
        record["block"] = None
        _touch(record, "pending", f"등재 이어하기 {resume_count + 1}회차" + (f": {note}"[:300] if note else ""))
        with _incarnation_lock(session_dir, revision, owner) as valid:
            if not valid:
                return _superseded(None)
            _clear_refusal(state, record.get("version", 0), session_dir=session_dir)
            state["records"][request_id] = record
            _save_state(session_dir, state)
        try:
            job_record = _schedule(job_runner, session_dir, record, request_id, run_fn_factory, ready, revision, owner)
            if job_record.get("note") == "superseded":
                return job_record
        except (RuntimeError, OSError) as exc:
            _set_block(record, "failed", "submit_failed", f"등재 이어하기 예약 실패 — 다시 시도: {public_error(exc)}")
            record["error"] = "등재 이어하기 예약에 실패했습니다. 다시 시도하세요."
            state["records"][request_id] = record
            with _incarnation_lock(session_dir, revision, owner) as valid:
                if not valid:
                    return _superseded(None)
                _save_state(session_dir, state)
            return {"ok": False, "record": dict(record), "error": record["error"], "note": "submit_failed"}
        return {"ok": True, "record": dict(record), "note": "resumed", "job_id": job_record.get("job_id")}


# ---------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------

def _stage_snapshot(session_dir: Path, request_id: str, data: bytes, digest: str) -> Tuple[Path, bool]:
    """Byte-identical copy inside the session folder. Same content is reused; different content gets a new
    file; nothing is overwritten."""
    staging = ingest_staging_dir(session_dir)
    staging.mkdir(parents=True, exist_ok=True)
    target = staging / f"{request_id}.md"
    try:
        if not target.resolve().is_relative_to(Path(session_dir).resolve()):
            raise safe_to_show(ValueError("스테이징 경로 이탈"))
    except OSError as exc:
        raise safe_to_show(ValueError(f"스테이징 경로 확인 실패: {public_error(exc)}")) from exc
    if target.is_file():
        try:
            if hashlib.sha256(read_session_bytes(target)).hexdigest() == digest:
                return target, True
        except OSError:
            pass
        n = 2
        while (staging / f"{target.stem}_{n}.md").exists():
            n += 1
        target = staging / f"{target.stem}_{n}.md"
    tmp = target.with_suffix(".md.tmp")
    write_session_bytes(tmp, data)
    tmp.replace(target)
    return target, False


def _memo(record: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in record.items() if k not in RECORD_KEYS}


def _finish_done(session_dir: Path, state: Dict[str, Any], record: Dict[str, Any], request_id: str,
                 result: Dict[str, Any]) -> Dict[str, Any]:
    at = datetime.datetime.now().isoformat()
    record.setdefault("steps", {})["ingest_ok"] = True
    record["result"] = {**result, "at": at}
    record["error"] = None
    _touch(record, "done", f"v{record['version']} 반영 완료")
    record["block"] = None
    record.pop("questions", None)
    state["records"][request_id] = record
    entry = {"request_id": request_id, "session_id": record["session_id"], "version": record["version"],
             "source_sha256": record["sha256"], "kind": record["kind"], "project": record["project"],
             "project_id": str(record.get("project_id") or ""),
             "requested_at": record["requested_at"], **result, "at": at}
    applied = [a for a in state["applied"] if not (
        isinstance(a, dict) and a.get("session_id") == record["session_id"]
        and a.get("version") == record["version"] and a.get("source_sha256") == record["sha256"])]
    applied.append(entry)
    state["applied"] = sorted(applied, key=lambda a: (int(a.get("version", 0)), str(a.get("at", ""))))
    _save_state(session_dir, state)
    return {"ok": True, "record": dict(record), "note": "done"}


def _is_our_run(fresh: Optional[Dict[str, Any]], started_attempts: int) -> bool:
    if not isinstance(fresh, dict):
        return False
    if fresh.get("state") != "running":
        return False
    try:
        return int(fresh.get("attempts") or 0) == int(started_attempts)
    except (TypeError, ValueError):
        return False


def _superseded(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    current = dict(record) if isinstance(record, dict) else {}
    return {"ok": False, "record": current, "note": "superseded",
            "error": stored_error_for_reply(current) or "취소되거나 다시 시작된 요청이라 늦은 결과를 버렸습니다."}


def _bind_state_helpers(session_dir: Path, state: Dict[str, Any], record: Dict[str, Any],
                        request_id: str, job_store: Any = None,
                        job_id: Optional[str] = None) -> Tuple[Callable[[], None], Callable[..., Dict[str, Any]]]:

    def save() -> None:
        state["records"][request_id] = record
        _save_state(session_dir, state)
        _finalize_job(record, job_store, job_id)

    def stop(state_name: str, code: Optional[str], error: str, note: str = "") -> Dict[str, Any]:
        _set_block(record, state_name, code, note or error)
        record.update(error=error, safe_error=True)
        save()
        return {"ok": False, "record": dict(record), "error": error}

    return save, stop


def _session_revision(session_dir: Path) -> str:
    try:
        meta = json.loads(read_session_text(session_dir / "metadata.json", encoding="utf-8"))
    except FileNotFoundError:
        return ""
    if not isinstance(meta, dict):
        raise safe_to_show(ValueError("세션 메타데이터 형식 오류"))
    return str(meta.get("note_revision") or "")


@contextmanager
def _mutation_lock(session_dir: Path, revision: Optional[str],
                   owner: _Owner) -> Iterator[bool]:
    from realminute.recording.inputs import _TRASH_LOCK
    lock = SessionLock(ingest_lock_path(session_dir))
    while True:
        with _TRASH_LOCK:
            if not session_dir.is_dir() or (revision is not None
                                            and _session_revision(session_dir) != revision):
                yield False
                return
            if owner is not None and not _owner_alive(owner):
                yield False
                return
            if lock.acquire():
                try:
                    yield True
                finally:
                    lock.release()
                return
        time.sleep(0.05)


def _owns_job(record: Dict[str, Any], job_store: Any, job_id: Optional[str]) -> bool:
    if job_id is None:
        return True
    job = job_store.load(job_id) or {}
    return (record.get("job_id") == job_id and job.get("stage") == "running"
            and (job.get("request") or {}).get("ingest_request_id") == record.get("request_id"))


def _finalize_job(record: Dict[str, Any], job_store: Any, job_id: Optional[str]) -> None:
    if job_id is not None and record.get("state") in ("done", "failed", "needs_review") \
            and _owns_job(record, job_store, job_id):
        job_store.update(job_id, stage=_JOB_STAGE_FOR[record["state"]],
                         error=stored_error_for_reply(record) or None,
                         result={"ingest_state": record["state"], "request_id": record["request_id"]})


def cancel_request(session_dir: Path, request_id: str, *,
                   on_cancel: Optional[Callable[[], None]] = None,
                   job_id: Optional[str] = None, job_store: Any = None,
                   session_revision: Optional[str] = None,
                   _owner_resolve: Any = None) -> Dict[str, Any]:
    """Cancel an open request and invoke the optional job callback under the mutation lock."""
    session_dir = Path(session_dir)
    revision = _session_revision(session_dir) if session_revision is None else session_revision
    owner = _capture_owner(_owner_resolve, session_dir.name, revision)
    with _mutation_lock(session_dir, revision, owner) as valid:
        if not valid:
            return {"ok": False, "error": "세션이 삭제되었습니다."}
        state = _load_state(session_dir)
        record = state["records"].get(request_id)
        if not isinstance(record, dict):
            return {"ok": False, "error": "등재 요청이 없습니다."}
        if job_id is not None:
            job = job_store.load(job_id) or {}
            if (record.get("job_id") != job_id
                    or job.get("stage") not in ("queued", "running")
                    or (job.get("request") or {}).get("ingest_request_id") != request_id):
                return _superseded(record)
        if record.get("state") == "done":
            return {"ok": True, "record": dict(record), "note": "already_done"}
        if on_cancel is not None:
            on_cancel()
        if record.get("state") not in ("pending", "running"):
            return {"ok": True, "record": dict(record), "note": "no_change"}
        save, _stop = _bind_state_helpers(session_dir, state, record, request_id)
        _touch(record, "failed", "사용자 취소 — 반영 이어하기로 다시 시도")
        record["block"] = None
        record["error"] = "사용자가 취소했습니다. 반영 이어하기로 다시 시도하세요."
        save()
        return {"ok": True, "record": dict(record), "note": "cancelled"}


def _wiki_lock_path(session_dir: Path) -> Path:
    return ingest_dir(session_dir) / ".wiki.lock"


@contextmanager
def wiki_lock(session_dir: Path) -> Iterator[bool]:
    """Yields False when the meeting folder is gone or its wiki lock is held."""
    from realminute.recording.inputs import _TRASH_LOCK
    session_dir = Path(session_dir)
    lock = SessionLock(_wiki_lock_path(session_dir))
    with _TRASH_LOCK:
        held = session_dir.is_dir() and lock.acquire()
    try:
        yield held
    finally:
        if held:
            lock.release()


class _WikiRuns:
    def __init__(self, lock: Any):
        self.lock = lock
        self.running = 0
        self.overlapped = False


_LockFileId = Tuple[int, int]
_WIKI_RUNS: Dict[_LockFileId, _WikiRuns] = {}
_WIKI_RUNS_GUARD = threading.Lock()


@contextmanager
def _wiki_lock_shared_by_runs(session_dir: Path) -> Iterator[Optional[_WikiRuns]]:
    from realminute.recording.inputs import _TRASH_LOCK
    path = _wiki_lock_path(session_dir)
    runs = None
    while runs is None:
        with _TRASH_LOCK, _WIKI_RUNS_GUARD:
            if not session_dir.is_dir():
                break
            lock = SessionLock(path)
            acquired = lock.acquire()
            info = os.stat(path)
            key = (info.st_dev, info.st_ino)
            if acquired:
                _WIKI_RUNS[key] = _WikiRuns(lock)
            runs = _WIKI_RUNS.get(key)
            if runs is not None:
                runs.running += 1
                runs.overlapped = runs.overlapped or runs.running > 1
        if runs is None:
            time.sleep(0.05)
    try:
        yield runs
    finally:
        if runs is not None:
            with _WIKI_RUNS_GUARD:
                runs.running -= 1
                if not runs.running:
                    del _WIKI_RUNS[key]
                    runs.lock.release()


def wiki_may_have(session_dir: Path) -> bool:
    if (ingest_dir(session_dir) / EXISTING_LINK_FILENAME).exists():
        return True
    try:
        data = json.loads(read_session_text(ingest_state_path(session_dir), encoding="utf-8"))
        if data.get("applied"):
            return True
        for record in data.get("records", {}).values():
            attempts = int(record.get("attempts") or 0)
            if record.get("sent") or attempts > 1 or (attempts == 1 and record.get("block") not in _NEVER_SENT):
                return True
    except FileNotFoundError:
        return False
    except Exception:
        return True
    return False


def was_withdrawn(session_dir: Path) -> bool:
    return bool(_load_state(session_dir).get("withdrawn"))


def leftover_documents(session_dir: Path) -> List[str]:
    return _known_relative_ids(_load_state(session_dir))


def can_withdraw(session_dir: Path, publisher: Any) -> bool:
    if (ingest_dir(session_dir) / EXISTING_LINK_FILENAME).exists():
        return False
    if isinstance(publisher, AdapterPublisher):
        return callable(getattr(publisher.adapter, "unpublish_minutes", None))
    return callable(getattr(publisher, "unpublish", None))


def _known_relative_ids(state: Dict[str, Any]) -> List[str]:
    found: Dict[str, None] = {}
    results = [(r.get("result") or {}, r.get("published_id"))
               for r in state["records"].values() if isinstance(r, dict)]
    results += [(a, None) for a in state["applied"] if isinstance(a, dict)]
    for result, memo in results:
        for value in (result.get("id"), result.get("wiki_path"), memo):
            if isinstance(value, str) and value:
                found[value] = None
    return _relative(found)


def _relative(ids: Any) -> List[str]:
    return [i for i in ids if not PurePosixPath(i).is_absolute() and not PureWindowsPath(i).anchor
            and ".." not in PurePosixPath(i.replace("\\", "/")).parts]


def _outcome(state: str, ids: Any = (), missing: Any = ()) -> Dict[str, Any]:
    return {"state": state, "ids": [str(i) for i in ids], "missing": _relative(str(i) for i in missing)}


def _unpublish(publisher: Any, session_dir: Path, known: List[str], keep: Path,
               only_known: bool = False) -> Dict[str, Any]:
    unpublish = getattr(publisher, "unpublish", None)
    if not callable(unpublish):
        return _outcome("manual", missing=known)
    try:
        require_session_folders(keep / "_", create=True)
        meta = json.loads(read_session_text(session_dir / "metadata.json", encoding="utf-8"))
        out = unpublish(str(meta.get("session_id") or session_dir.name), known, keep, only_known=only_known)
        state = out["state"]
        if state not in ("removed", "failed", "manual"):
            raise ValueError(f"unknown unpublish state: {state!r}")
        if state != "removed":
            _LOG.warning("wiki document not withdrawn: session=%s state=%s error=%s",
                         session_dir.name, state, out.get("error"))
        return _outcome(state, out.get("ids") or (), out.get("missing") or ())
    except Exception:
        _LOG.warning("wiki document not withdrawn: session=%s", session_dir.name, exc_info=True)
        return _outcome("failed")


def _note_withdrawn(state: Dict[str, Any], **entry: Any) -> None:
    state.setdefault("withdrawn", []).append({"at": utc_now_iso(), **entry})


def withdraw(session_dir: Path, publisher: Any, *, actor: str) -> Dict[str, Any]:
    """The caller holds `wiki_lock`. Returns {state, ids, missing}."""
    session_dir = Path(session_dir)
    state = _load_state(session_dir)
    if (ingest_dir(session_dir) / EXISTING_LINK_FILENAME).exists():
        return _outcome("manual", missing=_known_relative_ids(state))
    if not wiki_may_have(session_dir):
        return _outcome("removed")
    done = sum(1 for w in state.get("withdrawn") or [] if not w.get("request_id"))
    keep = ingest_dir(session_dir) / "withdrawn" / str(done)
    known = _known_relative_ids(state)
    out = _unpublish(publisher, session_dir, known, keep)
    if out["state"] != "removed" or out["missing"]:
        if not out["missing"]:
            out["missing"] = known
        return out
    with _mutation_lock(session_dir, None, None) as valid:
        if not valid:
            return _outcome("failed")
        path = ingest_state_path(session_dir)
        try:
            readable = isinstance(json.loads(read_session_text(path, encoding="utf-8")).get("records", {}), dict)
        except FileNotFoundError:
            readable = True
        except (ValueError, AttributeError):
            readable = False
        if not readable:
            write_session_bytes(keep / "state.broken.json", read_session_bytes(path))
        state = _load_state(session_dir)
        _note_withdrawn(state, by=actor, ids=out["ids"], records=list(state["records"].values()),
                        applied=state["applied"])
        state.update(records={}, applied=[], refusals={})
        _save_state(session_dir, state)
        if (ingest_dir(session_dir) / "refusals.json").exists():
            atomic_write_json(ingest_dir(session_dir) / "refusals.json", {})
    return out


def _take_back_from_private(session_dir: Path, request: Dict[str, Any], publisher: Any, outcome: Any, memo: Dict[str, Any],
               revision: str, owner: _Owner, job_store: Any, job_id: Optional[str],
               attempt: int, runs: _WikiRuns) -> Dict[str, Any]:
    request_id = request["request_id"]
    result = outcome.get("result") if isinstance(outcome, dict) and isinstance(outcome.get("result"), dict) else {}
    written = _relative(dict.fromkeys(
        str(v) for v in (result.get("id"), result.get("wiki_path"), memo.get("published_id"),
                         request["memo"].get("published_id")) if v))
    removed = False
    if written:
        out = _unpublish(publisher, session_dir, written,
                         ingest_dir(session_dir) / "withdrawn" / request_id, only_known=True)
        removed = out["state"] == "removed" and not out["missing"]
    with _mutation_lock(session_dir, revision, owner) as valid:
        if not valid:
            return _superseded(None)
        state = _load_state(session_dir)
        record = state["records"].get(request_id)
        if not isinstance(record, dict):
            return _superseded(None)
        if runs.overlapped and (record.get("attempts") != attempt
                                or (job_id is not None and record.get("job_id") != job_id)):
            return _superseded(record)
        _save, stop = _bind_state_helpers(session_dir, state, record, request_id, job_store, job_id)
        nothing_left = removed and not runs.overlapped
        if not nothing_left:
            if removed:
                record.pop("published_id", None)
            elif memo.get("published_id"):
                record["published_id"] = memo["published_id"]
            elif written:
                record["published_id"] = written[0]
            return stop("failed", "private_after_publish",
                        "비공개로 바뀐 회의인데 위키에 문서가 남아 있을 수 있습니다.")
        error = "올리는 동안 비공개가 되어 위키에 반영하지 않았습니다."
        out = stop("failed", "private_meeting", error, "비공개 회의")
        del state["records"][request_id]
        _note_withdrawn(state, request_id=request_id, by="", ids=written, records=[record], applied=[])
        _save_state(session_dir, state)
        _write_refusal(session_dir, str(record["version"]),
                       _note_refusal(state, record["version"], error, "private_meeting"))
        return out


def run_once(session_dir: Path, request_id: str, publisher: Any, *,
             job_store: Any = None, job_id: Optional[str] = None,
             session_revision: Optional[str] = None,
             _owner: Optional[_Owner] = None) -> Dict[str, Any]:
    """Publish one request and persist only outcomes owned by this attempt."""
    session_dir = Path(session_dir)
    with _wiki_lock_shared_by_runs(session_dir) as runs:
        if runs is None:
            return _superseded(None)
        return _run_once(session_dir, request_id, publisher, job_store, job_id, session_revision, _owner, runs)


def _run_once(session_dir: Path, request_id: str, publisher: Any, job_store: Any, job_id: Optional[str],
              session_revision: Optional[str], _owner: Optional[_Owner], runs: _WikiRuns) -> Dict[str, Any]:
    started_attempts: Optional[int] = None
    revision = _session_revision(session_dir) if session_revision is None else session_revision
    owner = _owner if _owner is not None else _capture_owner(None, session_dir.name, revision)
    try:
        with _mutation_lock(session_dir, revision, owner) as valid:
            if not valid:
                return _superseded(None)
            state = _load_state(session_dir)
            record = state["records"].get(request_id)
            if not isinstance(record, dict):
                job = (job_store.load(job_id) or {}) if job_id is not None else {}
                if job.get("stage") in ("queued", "running") \
                        and (job.get("request") or {}).get("ingest_request_id") == request_id:
                    job_store.update(job_id, stage="failed", error="위키에서 내려 취소한 요청입니다.")
                return {"ok": False, "error": "등재 요청이 없습니다."}
            if not _owns_job(record, job_store, job_id) or (
                    job_id is not None and (record.get("session_revision") != revision
                                            or record.get("state") != "pending")):
                return _superseded(record)
            if record.get("state") == "done":
                return {"ok": True, "record": dict(record), "note": "already_done"}
            if record.get("state") == "needs_review":
                return {"ok": False, "record": dict(record), "error": stored_error_for_reply(record) or "확인 필요 — 승인 후 진행하세요."}

            save, stop = _bind_state_helpers(session_dir, state, record, request_id, job_store, job_id)

            if record.get("state") != "running":
                _touch(record, "running", "등재 실행 시작" if record.get("attempts", 0) == 0
                       else "ingest 재시도 (생성물은 유지)")
                record["block"] = None
                record["attempts"] = int(record.get("attempts", 0)) + 1
                save()
            started_attempts = int(record.get("attempts", 0))
            steps = record.setdefault("steps", {})

            staged_path = record.get("staged_path")
            if not steps.get("snapshot_verified") or not steps.get("staged") or not staged_path:
                _path, data, error = _read_version_file(session_dir, record["version"], record["kind"])
                if error is not None or data is None or hashlib.sha256(data).hexdigest() != record["sha256"]:
                    return stop("failed", "version_changed",
                                error or "요청 뒤 판본이 바뀌었습니다. 최신 판본으로 다시 요청하세요.",
                                error or "판본이 바뀌었습니다")
                steps["snapshot_verified"] = True
                save()
            if not record.get("document_id"):
                record["document_id"] = document_id_for(session_title_hint(session_dir), record["session_id"])
            if not steps.get("staged") or not staged_path:
                try:
                    staged, reused = _stage_snapshot(session_dir, request_id, data, record["sha256"])
                except ValueError as exc:
                    return stop("failed", "staging_failed", public_error(exc))
                record["staged_path"] = staged_path = str(staged)
                record["staged_reused"] = reused
                steps["staged"] = True
                save()

            if access.private_meeting(session_dir):
                return stop("failed", "private_meeting", "비공개 회의록은 위키에 반영하지 않습니다.", "비공개 회의")
            if publisher is None or not callable(getattr(publisher, "publish", None)):
                return {**stop("failed", "runner_missing",
                               "위키 등록이 연결되지 않아 실행불가로 기록합니다. 생성물은 유지.",
                               "실행기 미연결 — 실행불가 (연결 후 재시도)"), "note": "runner_missing"}
            answers = [dict(a) for a in record.get("resume_answers") or [] if isinstance(a, dict)]
            request = {**_record_snapshot(record), "request_id": request_id,
                       "document_id": record["document_id"], "title": session_title_hint(session_dir),
                       "staged_path": staged_path, "answers": answers, "memo": _memo(record)}
            record["sent"] = True
            save()

        saved: Dict[str, Any] = {}

        def checkpoint(memo: Dict[str, Any]) -> None:
            if not isinstance(memo, dict):
                return
            saved.update(memo)
            try:
                with _mutation_lock(session_dir, revision, owner) as valid:
                    if not valid:
                        return
                    fresh_state = _load_state(session_dir)
                    fresh = fresh_state["records"].get(request_id)
                    if not _is_our_run(fresh, started_attempts) or not _owns_job(fresh, job_store, job_id):
                        return
                    fresh.update({k: v for k, v in memo.items() if k not in RECORD_KEYS})
                    fresh_state["records"][request_id] = fresh
                    _save_state(session_dir, fresh_state)
            except (OSError, ValueError):
                pass

        try:
            outcome, raised = publisher.publish(request, checkpoint), None
        except Exception as exc:
            outcome, raised = None, exc
        if access.private_meeting(session_dir):
            return _take_back_from_private(session_dir, request, publisher, outcome, saved, revision, owner, job_store, job_id,
                                           started_attempts, runs)
        if raised is not None:
            raise raised
        with _mutation_lock(session_dir, revision, owner) as valid:
            if not valid:
                return _superseded(None)
            fresh_state = _load_state(session_dir)
            fresh = fresh_state["records"].get(request_id)
            if not _is_our_run(fresh, started_attempts) or not _owns_job(fresh, job_store, job_id):
                return _superseded(fresh)
            assert isinstance(fresh, dict)
            record = fresh
            state = fresh_state
            save, stop = _bind_state_helpers(session_dir, state, record, request_id, job_store, job_id)
            if answers:
                record.pop("resume_answers", None)
                record.setdefault("notes", []).append(f"승인 답변 {len(answers)}건 전달 (원래 세션 재개)")
            if not isinstance(outcome, dict):
                return stop("failed", "receipt_invalid", "ingest 영수증 형식 오류 — 생성물은 유지, ingest만 재시도.",
                            "영수증 형식 오류")
            for note in outcome.get("notes") or []:
                record.setdefault("notes", []).append(str(note))
            if isinstance(outcome.get("evidence"), dict):
                record["evidence"] = outcome["evidence"]
            if outcome.get("state") == "done":
                result = outcome.get("result") if isinstance(outcome.get("result"), dict) else {}
                out = _finish_done(session_dir, state, record, request_id, result)
                _finalize_job(record, job_store, job_id)
                return out
            state_name = "needs_review" if outcome.get("state") == "needs_review" else "failed"
            questions = [dict(q) for q in outcome.get("questions") or []
                         if isinstance(q, dict) and str(q.get("question", "")).strip()]
            if questions:
                record["questions"] = questions
            else:
                record.pop("questions", None)
            if isinstance(publisher, AdapterPublisher):
                error = outcome["error"]
            else:
                error = "위키 등록 전에 확인이 필요합니다." if state_name == "needs_review" else "위키 등록에 실패했습니다."
                reason = external_failure_sentence(outcome.get("error"), "")
                if reason:
                    error += f" {reason}."
            return {**stop(state_name, outcome.get("block"), error),
                    "note": outcome.get("block")}
    except Exception as exc:
        if started_attempts is None:
            raise
        with _mutation_lock(session_dir, revision, owner) as valid:
            if not valid:
                return _superseded(None)
            fresh_state = _load_state(session_dir)
            fresh = fresh_state["records"].get(request_id)
            if not _is_our_run(fresh, started_attempts) or not _owns_job(fresh, job_store, job_id):
                return _superseded(fresh)
            assert isinstance(fresh, dict)
            _save, stop = _bind_state_helpers(session_dir, fresh_state, fresh, request_id, job_store, job_id)
            return stop("failed", "runner_error",
                        f"ingest 실행 오류 — 생성물은 유지, ingest만 재시도: {type(exc).__name__}: {public_error(exc)}",
                        f"ingest 실행 오류: {type(exc).__name__}")


def _job_cancelled(job_store: Any, job_id: Optional[str]) -> bool:
    if job_id is None or job_store is None:
        return False
    try:
        return (job_store.load(job_id) or {}).get("stage") == "cancelled"
    except Exception:
        return False


def run_fn_factory(publisher: Any, job_store: Any = None) -> Callable[..., Callable[[], None]]:
    """Run a publisher to completion, releasing ownership early only on user cancellation."""
    def factory(session_dir_s: str, request_id: str, job_id: Optional[str] = None,
                _owner: Optional[_Owner] = None) -> Callable[[], None]:
        scheduled = job_id is not None and callable(getattr(job_store, "load", None))
        revision = _session_revision(Path(session_dir_s))
        owner = _owner if _owner is not None else _capture_owner(None, Path(session_dir_s).name, revision)

        def update_job(record: Optional[Dict[str, Any]] = None, **fields: Any) -> None:
            if job_id is None or job_store is None:
                return
            if not scheduled:
                job_store.update(job_id, **fields)
                return
            base = Path(session_dir_s)
            with _mutation_lock(base, revision, owner) as valid:
                if not valid:
                    return
                fresh = _load_state(base)["records"].get(request_id)
                if not isinstance(fresh, dict) or not _owns_job(fresh, job_store, job_id):
                    return
                if fresh.get("session_revision") != revision:
                    return
                if record is not None and fresh.get("attempts") != record.get("attempts"):
                    return
                job_store.update(job_id, **fields)

        def _run() -> None:
            import threading as _threading
            box: Dict[str, Any] = {}

            def target() -> None:
                try:
                    ownership = {"job_store": job_store, "job_id": job_id} if scheduled else {}
                    ownership["session_revision"] = revision
                    ownership["_owner"] = owner
                    box["out"] = run_once(Path(session_dir_s), request_id, publisher, **ownership)
                except Exception as exc:
                    box["exc"] = exc

            try:
                worker = _threading.Thread(target=target, daemon=True)
                worker.start()
            except Exception as exc:
                update_job(stage="failed", error=f"{type(exc).__name__}: {public_error(exc)}")
                return
            while worker.is_alive():
                worker.join(timeout=0.2)
                if _job_cancelled(job_store, job_id):
                    return
            if "exc" in box:
                exc = box["exc"]
                update_job(stage="failed", error=f"{type(exc).__name__}: {public_error(exc)}")
                return
            out = box.get("out")
            if not isinstance(out, dict) or out.get("note") == "superseded":
                return
            rec = out.get("record") if isinstance(out.get("record"), dict) else {}
            update_job(rec, stage=_JOB_STAGE_FOR.get(rec.get("state"), "failed"),
                       error=stored_error_for_reply(rec) or None,
                       result={"ingest_state": rec.get("state"), "request_id": request_id})
        return _run
    return factory


def submit_kwargs(publisher: Any, job_runner: Any, job_store: Any,
                  _owner_resolve: Any = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """(kwargs for submit/approve/resume, "") or (None, reason) when the publisher cannot run now."""
    why = unavailable_reason(publisher)
    if why:
        return None, why
    return {"job_runner": job_runner, "job_store": job_store,
            "run_fn_factory": run_fn_factory(publisher, job_store),
            "_owner_resolve": _owner_resolve}, ""


# ---------------------------------------------------------------------------
# Confirmation: a person marks one version as the final minutes (once per meeting)
# ---------------------------------------------------------------------------

def confirmation_path(session_dir: Path) -> Path:
    return Path(session_dir) / "minutes" / "confirmed.json"


def read_confirmation(session_dir: Path) -> Optional[Dict[str, Any]]:
    """The confirmation, with `intact` telling whether the confirmed version is still on disk unchanged."""
    try:
        data = json.loads(read_session_text(confirmation_path(session_dir), encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("version"), int):
        return None
    _path, content, error = _read_version_file(session_dir, data["version"], "record")
    data["intact"] = error is None and content is not None and \
        hashlib.sha256(content).hexdigest() == data.get("sha256")
    return data


def write_confirmation(session_dir: Path, confirmation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Record the confirmation unless one exists. Returns the existing one (and writes nothing) if so."""
    path = confirmation_path(session_dir)
    tmp = path.with_name(f".confirmed.{os.getpid()}.{threading.get_ident()}.tmp")
    write_session_text(tmp, json.dumps(confirmation, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.link(tmp, path)  # fails if a confirmation already exists
    except FileExistsError:
        return read_confirmation(session_dir) or {}
    finally:
        tmp.unlink(missing_ok=True)
    return None


# ---------------------------------------------------------------------------
# What the screen shows
# ---------------------------------------------------------------------------

def present(record: Dict[str, Any], revision: int, publisher: Any = None) -> Dict[str, Any]:
    """One record → the `request` object of the status responses."""
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    raw_questions = record.get("questions")
    questions = [q for q in raw_questions if isinstance(q, dict)] if isinstance(raw_questions, list) else None
    return {
        "request_id": record.get("request_id"),
        "version": record.get("version"),
        "kind": record.get("kind"),
        "sha256": record.get("sha256"),
        "status": STATE_MAP.get(record.get("state"), record.get("state")),
        "revision": revision,
        "requested_at": record.get("requested_at"),
        "project": record.get("project"),
        "project_id": str(record.get("project_id") or ""),
        "error": stored_error_for_reply(record) or None,
        "block": record.get("block"),
        "resume_count": record.get("resume_count", 0),
        "questions": questions,
        "wiki_slug": result.get("wiki_path"),
        "wiki_url": _call_optional(publisher, "document_url", result) if result else None,
    }


def existing_for_version(publisher: Any, session_dir: Path, vnum: int) -> Optional[Dict[str, Any]]:
    return _call_optional(publisher, "existing", Path(session_dir), vnum)


def display_request(session_dir: Path, vnum: int, recs: List[Dict[str, Any]],
                    publisher: Any = None) -> Optional[Dict[str, Any]]:
    current = present(recs[-1], len(recs), publisher) if recs else None
    if current and current["status"] in ("done", "pending", "running"):
        return current
    return existing_for_version(publisher, session_dir, vnum) or current


def overview(session_dir: Path, index: Optional[Dict[str, Any]], publisher: Any = None) -> Dict[str, Any]:
    """Per-version summary ("v3 반영됨 · v4 미반영")."""
    entries: List[Dict[str, Any]] = []
    versions = index["versions"] if isinstance(index, dict) and isinstance(index.get("versions"), list) else []
    reflected: Optional[int] = None
    for v in versions:
        if not isinstance(v, dict) or not isinstance(v.get("version"), int):
            continue
        vnum = v["version"]
        shown = display_request(session_dir, vnum, records_for_version(session_dir, vnum), publisher)
        if shown:
            entries.append({"version": vnum, "status": shown["status"], "request_id": shown.get("request_id"),
                            "revision": shown.get("revision"), "wiki_url": shown.get("wiki_url")})
            if shown["status"] == "done":
                reflected = vnum if reflected is None else max(reflected, vnum)
        else:
            entries.append({"version": vnum, "status": "none", "request_id": None, "revision": None,
                            "wiki_url": None})
    entries.sort(key=lambda e: e["version"])
    return {"reflected_version": reflected, "entries": entries}


# ---------------------------------------------------------------------------
# A publisher over a realminute-connect adapter
# ---------------------------------------------------------------------------

class AdapterPublisher:
    """Publish through any object with the exchange spec's `publish_minutes` (for example
    `realminute_connect.adapters.markdown_folder.MarkdownFolderAdapter`). One call, no questions. The returned
    document id is saved before the request is closed, so a retry after the checkpoint reuses it.
    Deduplication of a write whose receipt was lost depends on the adapter: the reference
    Markdown adapter reuses the existing document with the same session/version/source
    fingerprint and raises on ambiguity; other adapters may publish again."""

    def __init__(self, adapter: Any):
        self.adapter = adapter

    def unavailable_reason(self) -> str:
        if not callable(getattr(self.adapter, "publish_minutes", None)):
            return "연결된 지식 저장소가 회의록 게시(publish_minutes)를 지원하지 않습니다."
        return ""

    def _resolve_label(self, label: str) -> str:
        """Map a free-text or legacy display label to one adapter project id.

        Returns the id only when the label uniquely identifies a single project
        (by id or by name); otherwise raises so the caller refuses before writing.
        Adapters without a project listing cannot establish a unique match, so
        they raise as well. Returned ids are preserved verbatim by the caller,
        even when the id text equals the general-meeting display label.
        """
        listing_fn = getattr(self.adapter, "list_projects", None)
        if not callable(listing_fn):
            raise safe_to_show(ValueError(f"unknown project: {label}"))
        listing = listing_fn()
        projects = listing.get("projects") if isinstance(listing, dict) else None
        if not isinstance(projects, list):
            raise safe_to_show(ValueError(f"unknown project: {label}"))
        matched = set()
        for item in projects:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "")
            if pid and (label == pid or label == str(item.get("name") or "")):
                matched.add(pid)
        if len(matched) == 1:
            return next(iter(matched))
        raise safe_to_show(ValueError(f"unknown project: {label}"))

    def unpublish(self, session_id: str, known_ids: List[str], keep_dir: Path,
                  only_known: bool = False) -> Dict[str, Any]:
        unpublish = getattr(self.adapter, "unpublish_minutes", None)
        if not callable(unpublish):
            return {"state": "manual", "ids": [], "missing": list(known_ids), "error": ""}
        return unpublish(session_id, known_ids, keep_dir, only_known=only_known)

    def publish(self, request: Dict[str, Any], checkpoint: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
        published = (request.get("memo") or {}).get("published_id")
        if published:
            return {"state": "done", "result": {"id": published}, "notes": ["게시 결과 재사용"]}
        content = read_session_text(Path(request["staged_path"]), encoding="utf-8")
        date = request.get("meeting_date") or str(request.get("requested_at") or "")[:10]
        project = str(request.get("project") or "").strip()
        stored_id = str(request.get("project_id") or "").strip()
        if stored_id:
            project_id: Optional[str] = stored_id
        elif project in ("", "일반 회의"):
            project_id = None
        else:
            try:
                project_id = self._resolve_label(project)
            except Exception as exc:
                return {"state": "failed", "block": "runner_error",
                        "error": f"지식 저장소가 게시를 거부했습니다: {public_error(exc)}"}
        try:
            out = self.adapter.publish_minutes(
                str(request.get("title") or request["document_id"]), content, date,
                project_id=project_id,
                metadata={"session_id": request["session_id"], "version": request["version"],
                          "source_sha256": request["sha256"]})
        except Exception as exc:
            return {"state": "failed", "block": "runner_error",
                    "error": f"지식 저장소가 게시를 거부했습니다: {public_error(exc)}"}
        doc_id = out.get("id") if isinstance(out, dict) else None
        if not doc_id:
            return {"state": "failed", "block": "receipt_invalid",
                    "error": "지식 저장소가 게시 결과 id를 돌려주지 않았습니다."}
        checkpoint({"published_id": doc_id})
        return {"state": "done", "result": {"id": doc_id}}
