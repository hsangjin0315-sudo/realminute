"""RealMinute web layer: the meeting API (`/api/meetings/*`) as an HTTP handler mixin.

A host server mixes `MeetingsHandlerMixin` into its `http.server.BaseHTTPRequestHandler` subclass and calls the
route methods from its own `do_GET`/`do_POST`/`do_DELETE`:

    class Handler(MeetingsHandlerMixin, BaseHTTPRequestHandler):
        def do_GET(self):
            ...
            if self._route_meetings_get(path, params, parsed):
                return

Binary downloads use the mixin response writer and the host HTTP primitives (plus optional
`_security_headers`). The host provides `_write_json(status, payload)`, `_write(status, body, content_type, ...)` and
`_write_html(status, html)` (security headers and authentication stay with the host), and registers its
optional parts with `configure()`: wiki publishing (`publisher`, see `realminute.publish`), meeting photos (`photos`), Markdown rendering and
HTML sanitising (`markdown_render`, `security`), the HWPX template root (`repo_root`), the recording backend
factory (`backend_factory`) and who is making the request (`identity`). Sessions, jobs and versions live in `realminute.recording` and `realminute.job`;
this layer validates, forwards and shows them and does not copy their rules.
"""
from __future__ import annotations

import atexit
import base64
import contextlib
import errno
import functools
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import struct
import subprocess
import sys
import threading
import time
import types
import uuid
import warnings
from collections import Counter
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal, NamedTuple
from urllib.parse import parse_qs, quote, urlparse

from realminute import access, approval, attendee_directory, glossary_layers, info_cas, live, meeting_info, memo_lines, publish, share_brief
from realminute.access import judged_fields as _judged_fields
from realminute.browser_origin import browser_origin_allowed
from realminute.caption_input import PCM_BODY_MAX as _CAPTION_PCM_MAX
from realminute.caption_results import CURSOR_MAX as _CAPTION_CURSOR_MAX
from realminute.caption_results import Refused as _CaptionRefused
from realminute.caption_results import Snapshot as _CaptionSnapshot
from realminute.caption_results import SnapshotQuery as _CaptionQuery
from realminute.caption_results import snapshot_payload as _caption_payload
from realminute.caption_results import viewer_revision as _caption_viewer_revision
from realminute.failure_cause import safe_to_show, failure_fields, public_error, stored_error_for_reply, user_facing_error, user_facing_progress
from realminute.fields import is_finite_number, is_whole_number
from realminute.minutes_artifacts import without_recording_status
from realminute.minutes_header import apply_info_header, minutes_issuer
from .fileio import (
    open_session_file, open_session_write, read_session_bytes, read_session_text, require_session_folders, session_output,
    write_session_text)

# Host parts, set by configure(). Names match the host modules the code was written against.
REPO_ROOT: Path | None = None
_PUBLISHER = None
if TYPE_CHECKING:
    from realminute.backup_service import BackupService
_LOG = logging.getLogger(__name__)
UPLOAD_KEYS_CAP = access.UPLOAD_KEYS_CAP
_AUTO_PUBLISH = False
_INACTIVE = None
_NAMES = None
_ACCOUNTS = None
_HAND_KEY = secrets.token_bytes(32)
meeting_photos = None
meet_markdown_render = None
meet_security = None
_BACKEND_FACTORY = None
_HOST_INIT = None
_LIST_PROJECTS = None
_IDENTITY = None
_DEVELOPER = False
_BACKUP = None
PRODUCT_FEATURES = ("app-header", "accounts", "upload-90mb")
_NOTE_EDIT_ALLOWED: Callable[[str, str], bool] | None = None
_ACCESS = False
_PEOPLE = None
_NAMELESS = "이름 없는 사용자"
_UNTITLED_ID = re.compile(r"\d{8}_\d{6}_(?:meeting|backup|unassigned)(?:-\d+)?|deleted_[0-9a-f]{12}")
_HIDDEN_PREFIX = "hidden_"
_HIDDEN_KEY = secrets.token_bytes(32)
_ACCESS_ADMINS: frozenset = frozenset()
_APPROVERS: frozenset = frozenset()
_HOST_READY = False
_HOST_LOCK = threading.Lock()
# 사진 목록 방송의 순서 보장용. ThreadingHTTPServer라 올리기/지우기가 겹칠 수 있어
# 목록 캡처→번호 부여→방송을 한 잠금 안에서 묶는다.
# ponytail: 전역 잠금, 사진 바뀌기가 잦아지면 회의별 잠금으로 나눈다.
_PHOTOS_LOCK = threading.Lock()
_PHOTO_VERSIONS: dict[str, int] = {}
_ATTACHMENTS_LOCK = threading.Lock()
_ATTACHMENT_VERSIONS: dict[str, int] = {}


def _hwpx_template_paths(template: str) -> tuple | None:
    if template not in _MEET_HWPX_TEMPLATES:
        return None
    if REPO_ROOT is None:
        return None
    skills = REPO_ROOT / ".agents" / "skills"
    bundled = REPO_ROOT / "templates" / "hwpx"
    skill_folders = [skills / n / "templates" for n in ("render-doc-hwpx-template", "hwpx-template-render")]
    base = next((b for b in (bundled, *skill_folders) if b.is_dir()), skill_folders[0])
    tpath = base / f"{template}.hwpx"
    ppath = base / f"{template}.profile.json"
    if not tpath.is_file() or not ppath.is_file():
        return None
    return tpath, ppath


def hwpx_available() -> bool:
    """Whether this host can render the bundled HWPX forms."""
    return (REPO_ROOT is not None
            and (REPO_ROOT / ".agents" / "tools" / "render_hwpx.py").is_file()
            and all(_hwpx_template_paths(template) is not None for template in _MEET_HWPX_TEMPLATES))


def configure(*, repo_root=None, publisher=None, auto_publish=None, photos=None, markdown_render=None,
              security=None, backend_factory=None, host_init=None, list_projects=None, identity=None,
              ingest=None) -> None:
    """Register host parts. Arguments left as None keep their current value.

    `host_init` runs once before the first meeting request or backend start. Host environment it sets is
    re-read into `realminute.job` / `realminute.recording.config` afterwards, so a late
    `host_init` is honored even when those modules were already imported.
    `list_projects` returns the project choices `[{id, label}]` for the new-meeting form.
    `publisher` writes confirmed minutes to the knowledge base (contract in `realminute.publish`). With
    `auto_publish`, confirming a meeting's minutes also asks the publisher to publish that version.
    `identity(handler)` returns who sent the request as `{"id": ..., "name": ...}` (or None). It is recorded as the
    person who recorded or uploaded a meeting and who ended a stalled recording. Without it nobody is recorded.
    `ingest` is the deprecated name of `publisher` (kept for one release): passing it emits a
    `DeprecationWarning` and is used only when `publisher` is not given.
    """
    global REPO_ROOT, _PUBLISHER, _AUTO_PUBLISH, meeting_photos, meet_markdown_render, meet_security, _BACKEND_FACTORY
    global _HOST_INIT, _LIST_PROJECTS, _IDENTITY
    if ingest is not None:
        warnings.warn("configure(ingest=...) is deprecated; use publisher= instead",
                      DeprecationWarning, stacklevel=2)
        if publisher is None:
            publisher = ingest
    if identity is not None:
        _IDENTITY = identity
    if host_init is not None:
        _HOST_INIT = host_init
    if list_projects is not None:
        _LIST_PROJECTS = list_projects
    if repo_root is not None:
        REPO_ROOT = Path(repo_root)
    if publisher is not None:
        _PUBLISHER = publisher
    if auto_publish is not None:
        _AUTO_PUBLISH = bool(auto_publish)
    if photos is not None:
        meeting_photos = photos
    if markdown_render is not None:
        meet_markdown_render = markdown_render
    if security is not None:
        meet_security = security
    if backend_factory is not None:
        _BACKEND_FACTORY = backend_factory


def configure_access(*, enabled: bool, admin_groups=(), approver_groups=(), inactive=None, names=None,
                     people=None, accounts=None) -> None:
    """Limit each meeting to the people `realminute.access` allows. Off by default.

    The host's `identity` must then return a stable id for every signed-in request, plus `groups`.
    Members of `admin_groups` change grants, read the audit log and handle the cloud-erase list. Naming `approver_groups` requires
    one of their members, who did not write the meeting, to approve a version before it is confirmed or
    published (`realminute.approval`).

    `inactive()` returns the ids of suspended and deleted accounts other than guests; the members of
    a project meeting manage it while its lead is one, and they get nothing themselves. A host that
    cannot tell leaves it out.

    `names()` returns account id to display name, so the access screens need not show ids.

    `people()` returns the accounts as `{"id", "name", "email", "groups", "status"}`, from which project
    members are chosen; its ids are shown to non-admins, so they must not be e-mail addresses. A host
    without its own accounts leaves it out, and only admins add members.

    `accounts()` returns `[{"id", "name"}]` of the active accounts other than guests. A guest picks one
    of them to manage what it recorded; without it, or until it picks, administrators manage that.
    """
    global _ACCESS, _ACCESS_ADMINS, _APPROVERS, _INACTIVE, _NAMES, _PEOPLE, _ACCOUNTS
    _INACTIVE, _NAMES, _PEOPLE, _ACCOUNTS = inactive, names, people, accounts
    _ACCESS = bool(enabled)
    _ACCESS_ADMINS = frozenset(admin_groups)
    _APPROVERS = frozenset(approver_groups)
    glossary_layers.configure(enabled=_ACCESS, admin_groups=_ACCESS_ADMINS, inactive=inactive, people=people)


def configure_backup(service: "BackupService | None") -> None:
    global _BACKUP
    _BACKUP = service


def backup_service():
    return _BACKUP


def configure_developer(*, enabled: bool) -> None:
    """Show server paths and commands to administrators, or to everyone when access is off. Off by default."""
    global _DEVELOPER
    _DEVELOPER = bool(enabled)


def _drops_spooled_upload(handle):
    @functools.wraps(handle)
    def wrapped(self, *args, **kwargs):
        try:
            return handle(self, *args, **kwargs)
        finally:
            spooled, self._meet_spooled = getattr(self, "_meet_spooled", None), None
            if spooled is not None:
                spooled.unlink(missing_ok=True)
    return wrapped


def _judged_meeting(session):
    from realminute.recording import SessionDamagedError
    try:
        return session.finish_meeting()
    except SessionDamagedError:
        return session


_TAKEN_IN = "unassigned"


def _device_key(principal: str, device_key: str) -> str:
    return hashlib.sha256(f"{principal}:{device_key}".encode()).hexdigest()


class _NotAllowed(Exception):
    pass


def _shown_name(account: dict) -> str:
    name = str(account.get("name") or "").strip()
    return _NAMELESS if not name or "@" in name or name == account.get("email") else name


def _shown_decision(decision: dict, names: dict) -> dict:
    uid = decision.get("approver")
    shown = {key: value for key, value in decision.items() if key != "name"}
    shown["approver"] = _shown_name({"name": names.get(uid) or decision.get("name"), "email": uid})
    return shown


def _hidden_ref(session_id: str) -> str:
    return _HIDDEN_PREFIX + hmac.new(_HIDDEN_KEY, session_id.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:20]


def _listed_id(session_id: str, viewable: set) -> str:
    return session_id if session_id in viewable or _UNTITLED_ID.fullmatch(session_id) else _hidden_ref(session_id)


def _member_choices(accounts: list) -> list:
    return [a for a in accounts if a.get("status") == "active" and access.GUEST_GROUP not in (a.get("groups") or ())]


def _pickable_ids(accounts: list) -> set:
    shown = [(a["id"], _shown_name(a)) for a in _member_choices(accounts)]
    counts = Counter(name for _, name in shown)
    return {uid for uid, name in shown if name != _NAMELESS and counts[name] == 1}


def _app_projects(listed: list, projects: dict) -> list:
    if access.COMMON_PROJECT_ID in projects.get("projects", {}):
        listed = [{"id": access.COMMON_PROJECT_ID, "label": access.COMMON_PROJECT_LABEL},
                  *(p for p in listed if p.get("id") != access.COMMON_PROJECT_ID)]
    known = {p["id"] for p in listed}
    return [*listed, *({"id": pid, "label": entry["label"]} for pid, entry in projects.get("projects", {}).items()
                       if entry.get("label") and pid not in known)]


def _inactive_accounts() -> frozenset:
    if _INACTIVE is None:
        return frozenset()
    try:
        return frozenset(_INACTIVE())
    except Exception:
        _LOG.warning("inactive accounts unknown; no shared management", exc_info=True)
        return frozenset()


def _account_names() -> dict:
    if _NAMES is None:
        return {}
    try:
        return dict(_NAMES())
    except Exception:
        _LOG.warning("account names unknown", exc_info=True)
        return {}


def _named_grants(grants: list) -> list:
    names = _account_names()
    return [{**{key: value for key, value in grant.items() if key not in ("title", "sha256")},
             **({"name": names[grant["user"]]} if names.get(grant.get("user")) else {})}
            if isinstance(grant, dict) else grant for grant in grants]


_SHARE_DAYS = (7, 14, 30)
_SHARE_GONE = "공유가 끝났거나 찾을 수 없습니다. 공유한 사람에게 문의해 주세요."


class Judged(NamedTuple):
    level: int
    shared: bool


def _in_admin_group(who: dict) -> bool:
    return not _ACCESS_ADMINS.isdisjoint(who.get("groups") or ())


def _pc_only_blocks(who: dict, *session_ids: str | None) -> bool:
    policy = who.get("kept_here", ())
    return policy is None or any(isinstance(sid, str) and sid in policy for sid in session_ids)


def _judge(who: dict, meeting: dict, grants, projects: dict | None, inactive: frozenset) -> Judged:
    if _pc_only_blocks(who, meeting.get("session_id")):
        return Judged(access.NONE, False)
    facts = access.judged_facts(meeting, grants, projects, inactive)
    lead = (meeting.get("owner"), meeting.get("prepared_by"))
    level = access.level(who, *lead, grants, admin=_in_admin_group(who), **facts)
    return Judged(level, level == access.MANAGE and access.lead_gone(*lead, **facts))


_REMOVED_NOTICE = "녹음을 저장했습니다. 이 프로젝트에서 빠져 있어 볼 수 없습니다."
_PRIVATE_NOTICE = "이 프로젝트에서 빠져 있어 개인 회의로 저장합니다."
_KEPT_OUT_NOTICES = {
    "guest": "",
    "removed": _PRIVATE_NOTICE,
    "outsider": "이 프로젝트의 구성원이 아니어서 비공개 회의로 저장합니다.",
    "unreadable": "프로젝트 구성원인지 확인하지 못해 비공개 회의로 저장합니다.",
}
_PRIVATE_WIKI_REFUSAL = {"ok": False, "block": "private",
                         "error": "비공개 회의록은 위키에 반영할 수 없습니다. 회의 정보에서 프로젝트를 고른 뒤 다시 요청해 주세요."}
_WIKI_SAVE_REFUSALS = {
    "wiki_busy": "위키에 올리는 중입니다. 아직 비공개가 아닙니다. 끝난 뒤 다시 눌러 주세요.",
    "wiki_published": "이 회의록은 위키에 올라가 있어 그냥 비공개로 바꿀 수 없습니다. 아직 비공개가 아닙니다.",
    "new_viewers": "이전 회의록을 참고해 쓴 회의록이라, 새로 보게 되는 사람이 있으면 먼저 확인해야 합니다. 아직 바꾸지 않았습니다.",
}
_BLIND_KEYS = ("ok", "block", "error", "retryable", "session_id", "status", "bytes_written", "chunks_received", "dedup",
               "expected_seq", "missing", "auto_stopped", "stop_reason", "paused", "attachment_id", "audio_sha256",
               "audio_damaged", "own_audio_unused", "warning", "warnings", "warning_fields", "info_warnings",
               "recording_finish_requested", "gap_handoff", "missing_ranges", "unassembled", "recording_stalled",
               "mic_kept", "mic_count", "can_discard")
_BLIND_SESSION_KEYS = ("session_id", "status", "duration_seconds", "audio_damaged", "chunks_received", "bytes_written",
                       "recording_finish_requested", "paused", "paused_since", "paused_total_sec", "recording_limits")


def _blind_reply(payload: dict) -> dict:
    reply = {key: payload[key] for key in _BLIND_KEYS if key in payload}
    if isinstance(payload.get("session"), dict):
        reply["session"] = {key: payload["session"][key] for key in _BLIND_SESSION_KEYS if key in payload["session"]}
    session = reply.get("session") or {}
    if reply.get("ok") and session.get("status") == "completed" and session.get("bytes_written"):
        reply["notice"] = _REMOVED_NOTICE
    if reply.get("ok") and session.get("status") == "completed" and payload.get("damaged_ranges"):
        reply["damaged_ranges"] = payload["damaged_ranges"]
    return reply


def _restore_accounts() -> list[tuple[dict, bool]] | None:
    if _PEOPLE is None:
        return None
    return [(who, _in_admin_group(who)) for who in _member_choices(_PEOPLE())]


access.follow_host(lambda: _ACCESS, lambda: frozenset(_INACTIVE()) if _INACTIVE is not None else frozenset(),
                   _restore_accounts)


def _ensure_host() -> None:
    global _HOST_READY
    if _HOST_READY:
        return
    with _HOST_LOCK:
        if not _HOST_READY:
            if _HOST_INIT is not None:
                _HOST_INIT()
            try:
                from realminute.recording import config as _recording_config
                _recording_config.refresh_host_settings()
            except Exception:
                pass
            try:
                from realminute import job as _job
                _job.refresh_host_settings()
            except Exception:
                pass
            _HOST_READY = True


def _host_list_projects():
    if _LIST_PROJECTS is not None:
        return _LIST_PROJECTS
    from realminute.recording import list_canonical_projects
    return list_canonical_projects


def _default_backend():
    from realminute.recording import RecordingServer, resolve_default_recordings_dir
    return RecordingServer("127.0.0.1", 0, resolve_default_recordings_dir(), bind=False)


# ------------------------------------------------------------------
# 회의록(/meetings) 내장 백엔드: 포털 동일 프로세스에서 recording 모듈의
# 세션·작업·판본 로직을 공유한다. 브라우저가 localhost의 다른 포트(8899)를
# 호출하지 않고, 포털 동일출처 /api/meetings/* 로만 연결된다.
# 문서 프로필(audience→3축)·진행단계 버킷·짧은 녹음 하한의 정본은
# `job.py`·`recording/`다. 이 파일과 화면은
# 그 값을 검증·전달·표시만 하고 규칙을 복제하지 않는다.
# 운영 기본 저장은 `recording.resolve_default_recordings_dir()`가 정하며, 해석 실패 시 503으로
# 끝낸다(워크트리 경로로 대체하지 않는다). 백엔드는 프로세스당 1회만 생성해
# 워커(SingleJobRunner) 중복 구동을 만들지 않는다.
# ------------------------------------------------------------------
_MEET_SESSION_RE = access.MEETING_ID_RE
_RELAY_ITEM_RE = re.compile(r"^[\w\-]{1,64}$")
_RELAY_RESUME_RE = re.compile(r"[0-9a-f]{32}")
_MEET_JOB_RE = re.compile(r"^[\w\-.]{1,128}$")
_MEET_VERSION_RE = re.compile(r"^v?(\d{1,6})$")
_MEET_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MEET_JSON_BODY_MAX = 64 * 1024
_CAPTION_BODY_TIMEOUT = 1.0
_CAPTION_STREAM_HEADER = struct.Struct("!II")
_CAPTION_SNAPSHOT_BODY_MAX = 4096
_CAPTION_SNAPSHOT_RESPONSE_MAX = 64 * 1024
_CAPTION_SNAPSHOT_WRITE_TIMEOUT = 1.0
_CAPTION_SNAPSHOT_GLOBAL = threading.Semaphore(2)
_CAPTION_VIEWER_GLOBAL = threading.Semaphore(2)
_CAPTION_VIEWER_WAIT = threading.Semaphore(4)
_CAPTION_RUN_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_CAPTION_VIEW_REVISION_RE = re.compile(r"(?:initial|none|[0-9a-f]{32})")
# Stop receipts must cover all 100,000 chunks (CHUNK_SEQ_HARD_MAX).
# With default JSON separators, a {seq, sha, len} receipt plus its delimiter
# takes at most 109 bytes: 6 seq digits, a 64-character hash and 8 length
# digits (up to _MEET_CHUNK_MAX, 16 MiB). Thus receipts use <11 MiB,
# leaving >5 MiB for the other stop fields within this stop-only budget.
_MEET_STOP_JSON_BODY_MAX = 16 * 1024 * 1024
# 사람 직접 수정 본문(편집·미리보기). 긴 회의록 한글 본문이 64KB를 넘는다.
_MEET_EDIT_BODY_MAX = 2 * 1024 * 1024
_MEET_CHUNK_MAX = 16 * 1024 * 1024
_MEET_UPLOAD_MAX = 512 * 1024 * 1024
# The JSON envelope holds the body and its decoded audio in memory, so it cannot take what a binary body can.
_MEET_ENVELOPE_MAX = 64 * 1024 * 1024
_UPLOAD_STAGING_DIR = "_upload_staging"
# 클릭 재생(#57): 한 번에 내려주는 시간대별 전사 구간 상한(개수·글자).
_MEET_SEGMENTS_MAX = 2000
_MEET_SEGMENT_TEXT_MAX = 2000
_MEET_WORD_TEXT_MAX = 120
_MEET_WORDS_MAX = 512
# 포털 HWPX 렌더(v1, 계획 2026-09-16): 기록형(main)만, 템플릿 3종 allowlist.
# 클라이언트는 id만 보내고 서버가 템플릿·프로필 실경로를 고정한다.
_MEET_HWPX_TEMPLATES = (
    "meeting_public_kr_v3",
    "meeting_agenda_kr_v1",
    "internal_report_kr_v1",
)
_MEET_HWPX_DEFAULT_TEMPLATE = "meeting_public_kr_v3"
_MEET_HWPX_TIMEOUT_SEC = 180
# 우발적 짧은 녹음 서버 하한(2차 개편 §7): 녹음 세션(길이가 알려진 세션)이
# 이 초 미만이면 /transcribe를 422로 거절한다. force_short:true만 통과한다.
# 업로드 세션(길이 미상)은 이 하한 대상이 아니다. 사용자 설정화는 하지 않는다.
# 정본은 meeting_minutes_job.RECORDING_MIN_AUDIO_SEC다 (2026-09-21 제품경계
# §3, §6). 포털 기동 시점에는 .agents/tools가 sys.path에 없을 수 있어
# _meetings_backend() 초기화 때 정본 값으로 덮어쓴다.
MIN_AUDIO_SEC = 15  # realminute.job.RECORDING_MIN_AUDIO_SEC, read when the backend starts

_MEET_BACKEND: object | None = None
_MEET_LOCK = threading.Lock()


def _meet_range_int(text: str):
    """Range 숫자 필드를 정수로 푼다. 파일 크기를 한참 넘는 자릿수는 None(호출부는
    파일 끝으로 취급)으로 돌려준다. 자릿수 제한이 있는 환경에서 긴 숫자열의
    int() 변환이 일으키는 ValueError를 막기 위한 경계이다."""
    digits = text.lstrip("0")
    if not digits:
        return 0
    if len(digits) > 20:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


_MEET_AUDIO_BLOCK = 256 * 1024


_MEET_FILENAME_BAD_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MEET_DOWNLOAD_TITLE_MAX = 80


def _meet_download_disposition(session, ascii_filename: str, suffix: str, ext: str) -> str:
    date = (getattr(session, "meeting_date", None) or "").strip()
    if not _MEET_DATE_RE.match(date):
        try:
            date = session.created_at.strftime("%Y-%m-%d")
        except Exception:
            date = ""
        if not _MEET_DATE_RE.match(date or ""):
            date = ""
    try:
        title = meeting_info.current_value(session, "title")
    except Exception:
        title = str(getattr(session, "title", "") or "")
    title = _MEET_FILENAME_BAD_RE.sub("", title).strip().rstrip(" .")
    if len(title) > _MEET_DOWNLOAD_TITLE_MAX:
        title = title[:_MEET_DOWNLOAD_TITLE_MAX].rstrip(" .")
    if not title:
        ascii_sid = re.sub(r"[^A-Za-z0-9\-]+", "_", session.session_id).strip("_")
        title = ascii_sid[:60] or "meeting"
    stem = f"{date}_{title}" if date else title
    display = f"{stem}{suffix}.{ext}"
    return f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quote(display, safe="")}'


def _meet_parse_range_header(value: str, size: int):
    """단일 `Range: bytes=start-end`를 (start, end) 포함 구간으로 푼다.

    클릭 재생(#57)으로 녹음 앞뒤를 오가는 브라우저는 구간 요청을 보내므로,
    여기서 구간을 정하고 호출부는 그 구간만 읽어 206으로 돌려준다.
    충족 불가(start가 파일 끝 너머)는 "unsatisfiable", 바이트 구간이
    아니면 None(호출부는 전체 200으로 답한다).
    """
    if not isinstance(value, str) or size <= 0:
        return None
    text = value.strip()
    if not text.lower().startswith("bytes="):
        return None
    spec = text[6:].strip().split(",")[0].strip()
    m = re.match(r"^(\d*)-(\d*)$", spec)
    if not m:
        return None
    first, last = m.groups()
    if not first and not last:
        return None
    if not first:
        length = _meet_range_int(last)
        if length is None or length <= 0:
            if length is None:
                return (0, size - 1)
            return None
        return (max(0, size - length), size - 1)
    start = _meet_range_int(first)
    if start is None or start >= size:
        return "unsatisfiable"
    end = _meet_range_int(last) if last else size - 1
    if end is None:
        end = size - 1
    if end < start:
        return None
    return (start, min(end, size - 1))

_MEET_STAGE_STAGE_TEXT = {
    "queued": "접수됨 — 순서대로 진행됩니다.",
    "running": "전사를 진행합니다.",
    "transcribed": "전사가 끝났습니다. 회의록을 씁니다.",
    "authoring": "회의록을 씁니다.",
    "awaiting_answer": "확인할 내용이 있습니다.",
    "review_pending": "회의록이 완성됐습니다.",
    "validation_failed": "회의록은 나왔으나 양식 확인이 필요합니다.",
    "failed": "문제가 발생했습니다.",
    "author_skipped": "작성 대기 중입니다.",
    "unclear_retry_needed": "중단 후 확인이 필요합니다.",
    "simulated": "미리보기가 끝났습니다.",
}


def _meet_derive_chat_messages(backend, session) -> list:
    """chat/messages.jsonl이 없는 기존 세션의 읽기 전용 파생(계획 §4.3).

    잡 기록(_jobs/*.json)의 stages[]·result.questions·result.report_text와
    metadata.json의 last_report_text만 원천으로 쓴다. 연결부가 문장을 새로
    짓지 않고, 서버에 없는 사실(예: 과거 다회차 질문·답변 원문)을 지어내지
    않는다 — 이 한계는 이 함수가 파일에 쓰지 않는 이유이기도 하다(대화 파일이
    생기면 그 시점부터는 작업자 R의 잡 실행기·포털 핸들러가 실제 기록을 남긴다).
    """
    jobs_dir = getattr(backend.job_store, "jobs_dir", None)
    records = []
    if jobs_dir is not None:
        for p in sorted(Path(jobs_dir).glob("*.json")):
            try:
                record = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if record.get("session_id") == session.session_id and record.get("phase") == "minutes":
                records.append(record)
    records.sort(key=lambda r: r.get("created_at") or "")

    messages: list = []
    seq = 0
    latest_report = next((
        record for record in reversed(records)
        if record.get("stage") == "review_pending" or (record.get("result") or {}).get("minutes_version")), None)

    def _next_id(job_id: str, suffix: str) -> str:
        nonlocal seq
        seq += 1
        return f"derived-{job_id}-{suffix}-{seq}"

    for record in records:
        job_id = str(record.get("job_id") or "")
        created = record.get("created_at") or ""
        updated = record.get("updated_at") or created
        stage = record.get("stage") or "queued"
        result = record.get("result") or {}
        messages.append({
            "id": _next_id(job_id, "stage-start"), "ts": created, "role": "system",
            "kind": "stage", "text": "접수됨 — 회의록 작성을 시작합니다.",
            "job_id": job_id, "version": None, "question_ids": [], "source": "derived",
        })
        if stage == "awaiting_answer":
            questions = result.get("questions") or []
            messages.append({
                "id": _next_id(job_id, "question"), "ts": updated, "role": "agent",
                "kind": "question", "text": "확인할 내용이 있습니다.",
                "job_id": job_id, "version": None,
                "question_ids": [str(q.get("id")) for q in questions if isinstance(q, dict)],
                "source": "derived", "questions": questions,
            })
        elif stage in ("failed", "validation_failed", "unclear_retry_needed"):
            err = stored_error_for_reply(record) or _MEET_STAGE_STAGE_TEXT.get(stage, "문제가 발생했습니다.")
            messages.append({
                "id": _next_id(job_id, "error"), "ts": updated, "role": "system",
                "kind": "error", "text": str(err),
                "job_id": job_id, "version": None, "question_ids": [], "source": "derived",
            })
        elif stage in ("review_pending",) or result.get("minutes_version"):
            report_text = result.get("report_text")
            if not report_text:
                report_text = (getattr(session, "last_report_text", "") if record is latest_report
                               else _MEET_STAGE_STAGE_TEXT["review_pending"])
            messages.append({
                "id": _next_id(job_id, "report"), "ts": updated, "role": "agent",
                "kind": "report", "text": report_text,
                "job_id": job_id, "version": result.get("minutes_version"),
                "question_ids": [], "source": "derived",
            })
    return messages


def _brief_html(brief: str) -> dict:
    """{"brief_html": ...} when the host gave a renderer; {} keeps the plain preview."""
    if not brief or meet_markdown_render is None or meet_security is None:
        return {}
    try:
        return {"brief_html": meet_security.sanitize_html(meet_markdown_render.render(share_brief_markdown(brief)).html)}
    except Exception:
        return {}


def share_brief_markdown(brief: str) -> str:
    """Rewrite the plain share brief so each line keeps its place when rendered as Markdown.

    The brief joins lines with single newlines (it is pasted into chats as is), which
    Markdown would merge into one paragraph. Headings become bold paragraphs and list
    items stay a list.
    """
    blocks: list[str] = []
    for line in (brief or "").splitlines():
        if line.startswith("- "):
            if blocks and blocks[-1].startswith("- "):
                blocks[-1] += "\n" + line
            else:
                blocks.append(line)
        elif line.strip():
            text = line.strip().replace("[", "\\[").replace("]", "\\]")
            if text.endswith(":"):
                text = f"**{text[:-1]}**"
            elif not blocks:
                text = f"**{text}**"
            blocks.append(text)
    return "\n\n".join(blocks)


def configure_note_edit_access(allowed: Callable[[str, str], bool] | None) -> None:
    """Configure editable note access by authenticated principal and session id.

    The shared meeting portal grants editable notes to every authenticated team account.
    """
    global _NOTE_EDIT_ALLOWED
    _NOTE_EDIT_ALLOWED = allowed


def _can_edit_meeting_note(principal: str, sid: str) -> bool:
    if not principal:
        return False
    if _NOTE_EDIT_ALLOWED is None:
        return True
    try:
        return _NOTE_EDIT_ALLOWED(principal, sid) is True
    except Exception:
        return False


def _note_record(backend, session_id: str, body: dict, repeat: bool = False) -> None:
    note = getattr(backend, "note_record_press", None)
    if note and not (repeat and "record_choice" not in body):
        note(session_id, body.get("record_choice"))


_AWAITING_REFERENCE_CONSENT = {
    "operation": "transcript_only", "first_transcript": True, "awaiting_reference_consent": True,
}


def _retranscribe_request(record: dict) -> bool:
    request = record.get("request") or {}
    return request.get("operation") == "transcript_only" and not request.get("first_transcript")


def _wire_live(backend) -> None:
    """realminute.live가 세션을 찾고 진행 중인 회의를 고를 수 있게 한다(한 번만)."""
    if live.HUB.resolve is not None:
        return
    manager = backend.session_manager

    def resolve(sid):
        # 공동 편집 기록을 세션 폴더에 쓰므로 쓰기 관문으로 찾는다(손상 세션은 편집하지 않는다).
        try:
            session = manager.get_session_for_write(str(sid or ""))
        except LookupError:
            return None
        if session is None:
            return None
        return (Path(session.session_dir), int(session.minutes_current_version or 0), live.summary_of(session))

    def live_sessions():
        return [s for s in manager.list_sessions() if live.is_live(s)]

    live.HUB.live_sessions = live_sessions
    live.HUB.can_edit_note = _can_edit_meeting_note
    live.HUB.resolve = resolve


def _meetings_backend():
    """내장 회의록 백엔드 싱글턴. 실패하면 예외(호출부가 503으로 응답)."""
    global _MEET_BACKEND, MIN_AUDIO_SEC
    if _MEET_BACKEND is not None:
        return _MEET_BACKEND
    _ensure_host()
    with _MEET_LOCK:
        if _MEET_BACKEND is None:
            _MEET_BACKEND = (_BACKEND_FACTORY or _default_backend)()
            _start_minutes_runner(_MEET_BACKEND)
        try:
            from realminute.job import RECORDING_MIN_AUDIO_SEC as _min_sec
            MIN_AUDIO_SEC = _min_sec
        except Exception:
            pass
        return _MEET_BACKEND


def _start_minutes_runner(backend) -> None:
    """상주형 작성 실행기(`opencode serve`)를 포털 프로세스의 자식으로 띄운다.

    계획 §4.6-1: 첫 회의록 API 요청 때 백엔드와 함께 백그라운드로 올리고 종료하면 함께 내린다.
    기동 실패는 포털 기동을 막지 않는다 — 실행기를 부르는 잡이 `failed`로 사유를 남긴다
    (`MINUTES_RUNNER=subprocess`면 상주 서버를 쓰지 않으므로 아무것도 하지 않는다).
    """
    runner = getattr(backend, "authoring_runner", None)
    if runner is None or not hasattr(runner, "ensure_server"):
        return

    def _boot() -> None:
        try:
            runner.ensure_server()
        except Exception:
            pass  # 사유는 잡 실행 시점에 기록된다 (여기서 포털 기동을 막지 않는다)

    threading.Thread(target=_boot, daemon=True, name="minutes-opencode-boot").start()
    atexit.register(_stop_minutes_runner)


def _stop_minutes_runner() -> None:
    """포털 종료 시 상주 실행기와 이벤트 구독을 함께 내린다."""
    backend = _MEET_BACKEND
    runner = getattr(backend, "authoring_runner", None) if backend is not None else None
    if runner is None or not hasattr(runner, "close"):
        return
    try:
        runner.close()
    except Exception:
        pass


# 변경 API: 경로 → (처리 메서드, 쿼리 문자열을 넘기는지). 모두 동일출처 검사를 거친다.
_MEET_POST_ROUTES = {
    "/api/meetings/start": ("_handle_meet_start", False),
    "/api/meetings/chunk": ("_handle_meet_chunk", True),
    "/api/meetings/authoring-choices": ("_handle_meet_save_choices", False),
    "/api/meetings/reference-consent": ("_handle_meet_reference_consent", False),
    "/api/meetings/stop": ("_handle_meet_stop", False),
    "/api/meetings/hand": ("_handle_meet_hand", False),
    "/api/meetings/stop-stalled": ("_handle_meet_stop_stalled", False),
    "/api/meetings/caption-input/open": ("_handle_caption_open", False),
    "/api/meetings/caption-input/frame": ("_handle_caption_frame", True),
    "/api/meetings/caption-input/close": ("_handle_caption_close", False),
    "/api/meetings/captions/snapshot": ("_handle_caption_snapshot", False),
    "/api/meetings/captions/translation": ("_handle_caption_translation", False),
    "/api/meetings/finalize-received": ("_handle_meet_finalize_received", False),
    "/api/meetings/recovery/analyze": ("_handle_meet_device_recovery_analyze", True),
    "/api/meetings/recovery/apply": ("_handle_meet_device_recovery_apply", False),
    "/api/meetings/relay-seen": ("_handle_meet_relay_seen", False),
    "/api/meetings/pause": ("_handle_meet_pause", False),
    "/api/meetings/transcribe": ("_handle_meet_transcribe", False),
    "/api/meetings/trim": ("_handle_meet_trim", False),
    "/api/meetings/trim/suggest": ("_handle_meet_trim_suggest", False),
    "/api/meetings/upload": ("_handle_meet_upload", True),
    "/api/meetings/attachment": ("_handle_meet_attachment", True),
    "/api/meetings/photo": ("_handle_meet_photo_upload", True),
    "/api/meetings/photo/delete": ("_handle_meet_photo_delete", False),
    "/api/meetings/answer": ("_handle_meet_answer", False),
    "/api/meetings/questions/dismiss": ("_handle_meet_questions_dismiss", False),
    "/api/meetings/revise": ("_handle_meet_revise", False),
    "/api/meetings/cancel": ("_handle_meet_cancel", False),
    "/api/meetings/memo": ("_handle_meet_memo", False),
    "/api/meetings/hwpx/render": ("_handle_meet_hwpx_render", False),
    "/api/meetings/wiki/request": ("_handle_meet_wiki_request", False),
    "/api/meetings/wiki/approve": ("_handle_meet_wiki_approve", False),
    "/api/meetings/wiki/resume": ("_handle_meet_wiki_resume", False),
    "/api/meetings/wiki/withdraw": ("_handle_meet_wiki_withdraw", False),
    "/api/meetings/review/resume": ("_handle_meet_review_resume", False),
    "/api/meetings/minutes/edit": ("_handle_meet_minutes_edit", False),
    "/api/meetings/minutes/share-brief": ("_handle_meet_minutes_share_brief_save", False),
    "/api/meetings/minutes/restore-shared": ("_handle_meet_minutes_restore_shared", False),
    "/api/meetings/info/undo": ("_handle_meet_info_undo", False),
    "/api/meetings/minutes/confirm": ("_handle_meet_minutes_confirm", False),
    "/api/meetings/minutes/preview": ("_handle_meet_minutes_preview", False),
    "/api/meetings/delete": ("_handle_meet_delete", False),
    "/api/meetings/restore": ("_handle_meet_restore", False),
    "/api/meetings/discard": ("_handle_meet_discard", False),
}
_MEET_DELETE_ROUTES = {
    "/api/meetings/attachment": ("_handle_meet_attachment_delete", False),
}

_ACCESS_GET = frozenset("/api/meetings/" + name for name in (
    "offline-worker.js", "device-profile", "intake-key", "attendee-directory", "sessions", "facets",
    "projects", "profile-options", "session", "job", "minutes", "minutes/download", "minutes/brief",
    "minutes/share-brief", "minutes/review-changes", "minutes/versions", "minutes/trace", "minutes/html", "hwpx/status",
    "hwpx/download", "photos", "photo", "attachments", "attachment", "wiki/status", "recovery/status",
    "recovery/audio", "inputs", "pending", "transcript", "transcript/segments", "transcript/download",
    "compare", "audio", "chat", "access", "access/audit", "approval", "live", "ws", "developer", "authoring-choices",
    "projects/manage", "unassigned", "shared"))
_ACCESS_WRITE = frozenset("/api/meetings/" + name for name in (
    "start", "chunk", "stop", "stop-stalled", "caption-input/open", "caption-input/frame",
    "caption-input/close", "captions/snapshot", "captions/translation", "finalize-received",
    "recovery/analyze", "recovery/apply", "relay-seen", "pause", "transcribe", "trim", "trim/suggest", "upload",
    "attachment",
    "photo", "photo/delete", "answer", "questions/dismiss", "revise", "cancel", "memo", "hwpx/render",
    "wiki/request", "wiki/approve", "wiki/resume", "wiki/withdraw", "review/resume", "minutes/edit",
    "minutes/share-brief", "minutes/restore-shared", "info/undo", "minutes/confirm", "minutes/preview",
    "delete", "restore", "discard", "access", "approval", "authoring-choices", "reference-consent", "projects", "projects/members",
    "projects/creators", "hand", "transcript/highlight"))
_ACCESS_POST_ROUTES = {
    "/api/meetings/transcript/highlight": ("_handle_meet_transcript_highlight", False),
    "/api/meetings/access": ("_handle_meet_access_change", False),
    "/api/meetings/approval": ("_handle_meet_approval_decide", False),
    "/api/meetings/projects": ("_handle_meet_project_create", False),
    "/api/meetings/projects/members": ("_handle_meet_project_member", False),
    "/api/meetings/projects/creators": ("_handle_meet_project_creator", False),
    "/api/meetings/unassigned/start": ("_handle_meet_unassigned_start", False),
    "/api/meetings/unassigned/chunk": ("_handle_meet_unassigned_chunk", True),
    "/api/meetings/unassigned/attachment": ("_handle_meet_unassigned_attachment", True),
    "/api/meetings/unassigned/stop": ("_handle_meet_unassigned_stop", False),
    "/api/meetings/unassigned/assign": ("_handle_meet_unassigned_assign", False),
}
_UNASSIGNED_WRITE = frozenset(path for path in _ACCESS_POST_ROUTES if path.startswith("/api/meetings/unassigned/"))
_UNASSIGNED_RECEIVE = _UNASSIGNED_WRITE - {"/api/meetings/unassigned/start", "/api/meetings/unassigned/assign"}
_ACCESS_WRITE |= _UNASSIGNED_WRITE
_ACCESS_AUTHORING = _ACCESS_WRITE - frozenset("/api/meetings/" + name for name in (
    "stop-stalled", "finalize-received", "relay-seen", "pause", "cancel", "hwpx/render", "wiki/request",
    "wiki/approve", "wiki/resume", "wiki/withdraw", "minutes/confirm", "minutes/preview", "delete", "restore",
    "discard", "access", "approval", "trim/suggest", "authoring-choices", "reference-consent", "projects",
    "projects/members", "projects/creators", "hand", "transcript/highlight")) - _UNASSIGNED_WRITE
_ACCESS_LOGGED_EVERY_TIME = frozenset("/api/meetings/" + name for name in (
    "minutes/download", "minutes/brief", "minutes/share-brief", "minutes/trace", "hwpx/download",
    "transcript/download", "recovery/audio", "attachment", "photo"))
_ACCESS_AUTOSAVE = frozenset("/api/meetings/" + name for name in (
    "chunk", "memo", "relay-seen", "pause", "caption-input/open", "caption-input/frame",
    "caption-input/close", "captions/snapshot", "captions/translation"))
_AUDIT_WINDOW_SEC = 600
_GUEST_REPLY_KEYS = frozenset((
    "hand",
    "ok", "block", "error", "retryable", "session_id", "session", "upload_key", "resume_session_id",
    "missing", "missing_ranges", "damaged_ranges", "gap_times", "gap_handoff", "paused", "mic_kept", "mic_count", "adopted", "adopt_block",
    "backup_of", "dedup", "recovered", "audio_received", "audio_sha256", "bytes_written", "chunks_received",
    "warnings", "warning_fields", "info_warnings", "info_epoch_refused", "audio_damaged", "own_audio_unused",
    "warning", "saved_at", "memo_rev", "results", "info_results", "info_rev", "info_rev_before",
    "minutes", "device_receipts", "already", "notice"))
_GUEST_SESSION_KEYS = frozenset((
    "session_id", "status", "stop_reason", "duration_seconds", "chunks_received", "bytes_written",
    "audio_damaged", "backup_of", "note_revision", "recording_finish_requested"))
_GUEST_NOTE_FIELDS = ("memo_text", "memo_blocks", "participants_text", "speaker_mapping", "audience", "profile",
                      "agenda", "meeting_purpose", "participants_status", "title", "project", "project_source",
                      "project_id", "venue", "author_model", "speech_language", "meeting_date", "meeting_time")
_GUEST_NOTE_LABELS = {"title": "제목", "venue": "장소", "agenda": "안건", "participants_text": "참석자",
                      "memo_text": "자유 메모", "speaker_mapping": "화자", "project": "프로젝트",
                      "meeting_purpose": "회의 목적", "speech_language": "음성 언어", "meeting_date": "날짜",
                      "meeting_time": "시간"}
_GUEST_NOTE_UNITS = {"project": ("project_source", "project_id"), "participants_text": ("participants_status",),
                     "audience": ("profile",)}
_GUEST_NOTE_DEFAULTS = {"title": "회의", "meeting_purpose": "auto", "speech_language": "ko"}


class _GuestLateNote(NamedTuple):
    body: dict
    left_out_labels: list
    memo_left_out: bool


def _guest_reply(payload):
    if not isinstance(payload, dict):
        return payload
    out = {key: value for key, value in payload.items() if key in _GUEST_REPLY_KEYS}
    if isinstance(out.get("session"), dict):
        out["session"] = {k: v for k, v in out["session"].items() if k in _GUEST_SESSION_KEYS}

    def without_stored_values(item: dict) -> dict:
        if item.get("status") == "ok":
            return item
        return {k: item[k] for k in ("id", "status", "rev") if k in item}

    if isinstance(out.get("results"), list):
        out["results"] = [without_stored_values(item) for item in out["results"]]
    if isinstance(out.get("info_results"), dict):
        out["info_results"] = {unit: without_stored_values(item) for unit, item in out["info_results"].items()}
    return out
_AUDIT_SEEN: dict = {}
_ACCESS_OWN_INTAKE = frozenset("/api/meetings/" + name for name in (
    "start", "chunk", "stop", "pause", "relay-seen", "upload", "attachment", "photo"))
_ACCESS_WHILE_RECORDING = frozenset(("/api/meetings/attachment", "/api/meetings/photo"))
_ACCESS_MANAGE = frozenset("/api/meetings/" + name for name in (
    "delete", "minutes/confirm", "wiki/request", "wiki/approve", "wiki/resume", "wiki/withdraw"))

# Internal bookkeeping that the past-meetings list never shows. `chunk_index` alone was ~94% of a
# 25-row page. Both the paged and the unparameterised full list drop these; only the
# single-session detail returns everything.
LIST_ROW_OMIT = (
    "chunk_index", "transcribe_cli", "transcribe_cli_dry_run",
    "last_transcript_receipt", "transcript_check", "recording_limits",
)
_LIST_ROW_PRIVATE = ("project_history",)


_KEYS_STRIPPED_FROM_REPLIES = frozenset((
    "requested_by", "referenced_meetings", "log_path", "bundle_path", "output_tail", "transcribe_cli", "transcribe_cli_dry_run",
    "audio_file", "effective_audio_file", "notes_file", "bundle_file", "cleaned_file", "canonical_raw_path", "canonical_wiki_path",
    "authoring_argv", "authoring_argv_display", "argv_display", "stderr_tail",
    "commands", "reads", "writes", "outside_writes", "md_path", "raw_path", "trace_export_error", "probe_error", "safe_error",
))


_STORED_ERROR_KEYS = frozenset(("error", "author_error", "abort_error", "errors"))
_DIAGNOSTIC_LISTS = frozenset(("skipped", "refined"))
_SERVER_WRITTEN_KEYS = frozenset((
    "error", "author_error", "validation_errors", "fail_detail",
    "message", "detail", "reason", "warnings", "needs_confirmation", "output", "report", "report_text", "last_report_text", "unfinished_notices",
    "trimmed_file", "path", "paths", "files", "output_files", "store_path",
    "bundle", "extra_inputs", "inputs", "stored",
))


_REVIEW_FAILED = "검토 실패, 작성본 유지: "
_NOTICE_WITH_DETAIL = re.compile(
    r"^(세션 폴더 밖 쓰기 감지|정본 경로 해석 실패\(표시만, 모의 계속\)): (?!\d+건$).*", re.S)


def _roots_to_redact_longest_first() -> list:
    from realminute import job as _job
    folders = [getattr(_MEET_BACKEND, "recordings_dir", None), _job.resolve_agent_workdir(), Path.home()]
    forms = {str(form) for folder in folders if folder
             for form in (Path(folder), Path(folder).resolve()) if len(form.parts) > 1}
    return sorted(forms, key=len, reverse=True)


def _without_roots(text: str, roots) -> str:
    for root in roots:
        text = re.sub(rf"(?<![A-Za-z0-9_.\-]){re.escape(root)}(?![A-Za-z0-9_\-]|\.[A-Za-z0-9_])", "…", text)
    return text


def _hide_bundle_header_paths(text):
    if not text:
        return text
    body_start = re.search(r"^## |\Z", text, re.M).start()
    header = re.sub(r"^- \*\*(?:오디오 파일|소리 정리)\*\*: .*",
                    lambda line: _without_roots(line[0], _roots_to_redact_longest_first()), text[:body_start], flags=re.M)
    return header + text[body_start:]


def _redact_server_written_values(value, roots, key=None):
    if isinstance(value, dict):
        return {name: _redact_server_written_values(item, roots, key if key in _SERVER_WRITTEN_KEYS else name)
                for name, item in value.items()
                if name not in _KEYS_STRIPPED_FROM_REPLIES and not (name == "error" and key in _DIAGNOSTIC_LISTS)}
    if isinstance(value, (list, tuple)):
        return [_redact_server_written_values(item, roots, key) for item in value]
    if isinstance(value, str) and key in _SERVER_WRITTEN_KEYS:
        if key == "needs_confirmation":
            value = _NOTICE_WITH_DETAIL.sub(r"\1", value)
        return _without_roots(value, roots)
    return value


def _hide_stored_errors(value, key=None):
    if isinstance(value, dict):
        return {name: _hide_stored_errors(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [_hide_stored_errors(item, key) for item in value]
    if isinstance(value, str) and key in _STORED_ERROR_KEYS:
        return stored_error_for_reply({"error": value})
    return value


def _public_replies(route):
    @functools.wraps(route)
    def wrapped(self, *args):
        if args[0] == "/api/meetings/developer" and self._meet_developer():
            return route(self, *args)
        write = self._write_json
        self._write_json = lambda status, payload, **kw: write(
            status, _redact_server_written_values(payload, _roots_to_redact_longest_first()), **kw)
        try:
            return route(self, *args)
        finally:
            self._write_json = write
    return wrapped


def slim_list_rows(items):
    """Return list rows without the heavy internal fields (rows are not mutated)."""
    return [
        {k: v for k, v in item.items() if k not in LIST_ROW_OMIT + _LIST_ROW_PRIVATE} if isinstance(item, dict) else item
        for item in items
    ]


class MeetingsHandlerMixin:
    """Meeting API handlers. See the module docstring for what the host must provide."""

    @_public_replies
    def _route_meetings_get(self, path: str, params: dict, parsed) -> bool:
        """Serve a GET under /api/meetings/. Returns True when the request was handled."""
        if not path.startswith("/api/meetings/"):
            return False
        _ensure_host()
        if self._meet_access_refused(path, _ACCESS_GET):
            return True
        if path == "/api/meetings/offline-worker.js":
            script = Path(__file__).with_name("offline-worker.js").read_bytes()
            self._meet_write_bytes(HTTPStatus.OK, "text/javascript; charset=utf-8", script,
                                   {"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})
            return True
        if path == "/api/meetings/device-profile":
            self._meet_write_bytes(HTTPStatus.OK, "application/json; charset=utf-8",
                                   json.dumps({"principal": self._meet_device_principal()}).encode(),
                                   {"Cache-Control": "private, no-store"})
            return True
        if path == "/api/meetings/ws":
            level = known = None
            if _ACCESS:
                backend = self._meet_backend_or_503()
                if backend is None:
                    return True
                find = backend.session_manager.get_session
                level = functools.partial(self._meet_live_level, self._meet_identity(), find,
                                          backend.session_manager.list_trash, backend.session_manager.base_dir)

                def known(sid: str) -> bool:
                    return (find(sid) is not None
                            or any(row.get("session_id") == sid for row in backend.session_manager.list_trash())
                            or bool(access.read_grants(backend.session_manager.base_dir, sid)))
            self._meet_live_socket(level, known)
            return True
        if path == "/api/meetings/live":
            # 지금 열린 화면 수·편집 중인 사람 수. 판올림처럼 서버를 재시작하는 쪽이 기다릴지 정한다.
            payload = {"ok": True, **live.HUB.counts()}
            if not _ACCESS and not self._meet_identity().get("kept_here"):
                payload["presence"] = live.HUB.presence()
            self._write_json(HTTPStatus.OK, payload)
            return True
        if path == "/api/meetings/intake-key":
            self._meet_intake_key()
            return True
        if path == "/api/meetings/attendee-directory":
            if self._meet_guest():
                self._write_json(HTTPStatus.OK, {"ok": True, "directory": None})
                return True
            try:
                directory = attendee_directory.read_directory()
            except (OSError, ValueError, RecursionError):
                self._err(HTTPStatus.SERVICE_UNAVAILABLE, "조직도를 불러오지 못했습니다. 운영자에게 문의해 주세요.")
                return True
            body = json.dumps({"ok": True, "directory": directory}, ensure_ascii=False).encode("utf-8")
            self._meet_write_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body,
                                   {"Cache-Control": "private, no-store"})
            return True
        if _ACCESS and path == "/api/meetings/access":
            self._handle_meet_access_view(params)
            return True
        if _ACCESS and path == "/api/meetings/approval":
            self._handle_meet_approval_view(params)
            return True
        if _ACCESS and path == "/api/meetings/shared":
            self._handle_meet_shared(params)
            return True
        if _ACCESS and path == "/api/meetings/access/audit":
            self._handle_meet_access_audit(params)
            return True
        if _ACCESS and path == "/api/meetings/unassigned":
            self._handle_meet_unassigned_list()
            return True
        if _ACCESS and path == "/api/meetings/projects/manage":
            self._handle_meet_project_manage()
            return True
        if path == "/api/meetings/sessions":
            backend = self._meet_backend_or_503()
            if backend is None:
                return True
            # 지난 회의 탐색(데스크톱 개편 §9): q(회의명·사업명)·status·since·
            # limit·offset이 하나라도 있으면 서버 조회 계약으로 동작한다.
            # 파라미터가 없으면 기존 전체 목록 동작(읽기 호환).
            if any(k in params for k in ("q", "query", "status", "since", "limit", "offset",
                                          "kind", "project", "participant", "sort")):
                from realminute.recording import SESSION_STATUS_BUCKETS
                q = (params.get("q") or params.get("query") or [""])[0]
                status = (params.get("status") or [""])[0]
                since = (params.get("since") or [""])[0]
                # 조회 확장(2차 개편 §9.2): 프로젝트(운영회의)·참석자·정렬.
                kind = (params.get("kind") or [""])[0]
                project = (params.get("project") or [""])[0]
                participant = (params.get("participant") or [""])[0]
                sort = (params.get("sort") or ["date_desc"])[0]
                try:
                    limit = int((params.get("limit") or ["30"])[0])
                except ValueError:
                    limit = 30
                try:
                    offset = int((params.get("offset") or ["0"])[0])
                except ValueError:
                    offset = 0
                if not isinstance(q, str) or len(q) > 200:
                    self._err(HTTPStatus.BAD_REQUEST, "검색어가 올바르지 않습니다.")
                    return True
                if status not in ("", "all") and status not in SESSION_STATUS_BUCKETS:
                    self._err(HTTPStatus.BAD_REQUEST, "상태 필터가 올바르지 않습니다.")
                    return True
                if since and (not isinstance(since, str) or not _MEET_DATE_RE.match(since.strip())):
                    self._err(HTTPStatus.BAD_REQUEST, "기간 형식이 올바르지 않습니다.")
                    return True
                if kind not in ("", "all", "project", "ops"):
                    self._err(HTTPStatus.BAD_REQUEST, "구분 필터가 올바르지 않습니다.")
                    return True
                if not isinstance(project, str) or len(project) > 200:
                    self._err(HTTPStatus.BAD_REQUEST, "사업 필터가 올바르지 않습니다.")
                    return True
                if not isinstance(participant, str) or len(participant) > 200:
                    self._err(HTTPStatus.BAD_REQUEST, "참석자 필터가 올바르지 않습니다.")
                    return True
                if sort not in ("date_desc", "date_asc", "created_desc"):
                    self._err(HTTPStatus.BAD_REQUEST, "정렬 방식이 올바르지 않습니다.")
                    return True
                wiki = (params.get("wiki") or ["all"])[0]
                if wiki not in ("", "all", "done", "working", "needs", "none"):
                    self._err(HTTPStatus.BAD_REQUEST, "위키 상태 필터가 올바르지 않습니다.")
                    return True
                wiki_filter = wiki if wiki not in ("", "all") else ""
                if wiki_filter and status != "deleted":
                    # 위키 필터는 전수 대조가 필요하므로 페이징 전에 잘라낸다.
                    _active_ids = self._meet_active_minutes_ids(backend)
                    _search_kw = dict(
                        query=q or None,
                        status=status if status not in ("", "all") else None,
                        since=since.strip() if since else None,
                        limit=200,
                        offset=0,
                        kind=kind if kind not in ("", "all") else None,
                        project=project or None,
                        participant=participant or None,
                        sort=sort,
                    )
                    if _active_ids:
                        _search_kw["active_session_ids"] = _active_ids
                    items_all, matched = self._meet_search_sessions(backend, **_search_kw)
                    while len(items_all) < matched:
                        page, matched = self._meet_search_sessions(
                            backend, **{**_search_kw, "offset": len(items_all)})
                        if not page:
                            break
                        items_all += page
                    kept = []
                    for item in items_all:
                        if not isinstance(item, dict):
                            continue
                        session = backend.session_manager.get_session(
                            str(item.get("session_id") or ""))
                        summary = self._meet_wiki_list_summary(
                            backend, session) if session is not None else None
                        bucket = (summary or {}).get("bucket", "none")
                        if bucket != wiki_filter:
                            continue
                        item["wiki"] = summary
                        kept.append(item)
                    limit = max(1, min(limit or 30, 200))
                    offset = max(0, offset)
                    total = len(kept)
                    items = kept[offset:offset + limit]
                    for item in items:
                        if isinstance(item, dict) and item.get("session_id"):
                            item["queue"] = self._meet_active_queue(
                                backend, str(item["session_id"]))
                    self._write_json(
                        HTTPStatus.OK,
                        {"ok": True, "sessions": slim_list_rows(items), "total": total,
                         "limit": limit, "offset": offset,
                         "has_more": offset + len(items) < total},
                    )
                    return True
                _active_ids = self._meet_active_minutes_ids(backend)
                _search_kw = dict(
                    query=q or None,
                    status=status if status not in ("", "all") else None,
                    since=since.strip() if since else None,
                    limit=limit,
                    offset=offset,
                    kind=kind if kind not in ("", "all") else None,
                    project=project or None,
                    participant=participant or None,
                    sort=sort,
                )
                if _active_ids:
                    _search_kw["active_session_ids"] = _active_ids
                items, total = self._meet_search_sessions(backend, **_search_kw)
                limit = max(1, min(limit or 30, 200))
                offset = max(0, offset)
                if status == "deleted":
                    # 휴지통 항목(list_trash 원본 메타)은 버킷이 "deleted"다.
                    for item in items:
                        if isinstance(item, dict):
                            item["status_bucket"] = "deleted"
                            item.setdefault("audience", "")
                else:
                    # 목록 행 위키 배지용 요약 (휴지통은 제외).
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        session = backend.session_manager.get_session(
                            str(item.get("session_id") or ""))
                        if session is None:
                            continue
                        summary = self._meet_wiki_list_summary(backend, session)
                        if summary is not None:
                            item["wiki"] = summary
                        item["queue"] = self._meet_active_queue(
                            backend, str(item.get("session_id") or ""))
                self._write_json(
                    HTTPStatus.OK,
                    {"ok": True, "sessions": slim_list_rows(items), "total": total,
                     "limit": limit, "offset": offset,
                     "has_more": offset + len(items) < total},
                )
                return True
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "sessions": slim_list_rows(self._meet_list_with_queue(
                    backend, self._meet_visible_rows(backend, backend.session_manager.list_sessions())))},
            )
            return True

        if path == "/api/meetings/facets":
            # 조회 필터 드롭다운 집계 (2차 개편 §9.2). 휴지통은 제외한다.
            backend = self._meet_backend_or_503()
            if backend is None:
                return True
            facets = ({"projects": [], "participants": [], "kinds": {"project": 0, "ops": 0}}
                      if _ACCESS or self._meet_identity().get("kept_here") else backend.session_manager.facets())
            self._write_json(HTTPStatus.OK, dict({"ok": True}, **facets))
            return True

        if path == "/api/meetings/authoring-choices":
            backend = self._meet_backend_or_503()
            if backend is not None and not getattr(backend, "takes_press", False):
                self._err(HTTPStatus.NOT_FOUND, "이 설치에는 작성 AI 목록이 없습니다.")
            elif backend is not None:
                from realminute import authoring_choices, reference_consent
                root = backend.session_manager.base_dir
                account_id = self._requester_id()
                if self._meet_guest():
                    self._write_json(HTTPStatus.OK, {"ok": True, **authoring_choices.guest_listing(root, account_id),
                        "record": getattr(backend, "record_places", list)(),
                        "require_press": bool(getattr(backend, "require_press", False))})
                    return True
                listing = authoring_choices.listing(root, account_id)
                consent_writers = [
                    item["id"] for item in listing["choices"]
                    if item["excerpts"] and reference_consent.supports_reference_consent(item["id"])
                ]
                if self._meet_may_set_choices():
                    listing["settings"] = authoring_choices.admin_view(root, account_id)
                self._write_json(HTTPStatus.OK, {"ok": True, **listing,
                    "record": getattr(backend, "record_places", list)(),
                    "require_press": bool(getattr(backend, "require_press", False)),
                    "mcp_writers": reference_consent.active_mcp_writers(),
                    "reference_consent_writers": consent_writers,
                    "reference_consent": reference_consent.account_preferences(root, self._meet_consent_account())})
            return True
        if path == "/api/meetings/projects":
            # 새 회의 폼의 사업 드롭다운: 정본 wiki/projects 기준 [{id, label}].
            if self._meet_guest():
                self._write_json(HTTPStatus.OK, {"ok": True, "projects": []})
                return True
            list_canonical_projects = _host_list_projects()
            try:
                projects = list_canonical_projects()
            except Exception as exc:
                reply = {"ok": False, "error": public_error(exc) or type(exc).__name__,
                         "error_code": "project-source-unavailable"}
                if _ACCESS:
                    backend = self._meet_backend_or_503()
                    if backend is None:
                        return True
                    data = access.read_projects(backend.session_manager.base_dir)
                    reply["can_manage"] = data is not None and self._meet_may_create_projects(data)
                self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, reply)
                return True
            reply = {"ok": True, "projects": projects}
            if _ACCESS:
                data = self._meet_read_projects()
                if data is None:
                    return True
                who = self._meet_identity()
                joined = {pid for pid, entry in data.get("projects", {}).items()
                          if who.get("id") in entry.get("members", [])
                          and who.get("id") not in entry.get("removed", {})}
                reply["projects"] = [p for p in _app_projects(projects, data) if p["id"] in joined]
                reply["can_manage"] = self._meet_may_create_projects(data)
                reply["access"] = True
            self._write_json(HTTPStatus.OK, reply)
            return True

        if path == "/api/meetings/profile-options":
            from realminute.job import profile_options
            from realminute.recording.config import manual_trash_purge_enabled
            options = profile_options()
            if manual_trash_purge_enabled():
                options["manual_trash_purge"] = True
            self._write_json(HTTPStatus.OK, options)
            return True

        if path == "/api/meetings/session":
            if params.get("part") == ["captions"]:
                self._handle_caption_view(params)
                return True
            backend = self._meet_backend_or_503()
            if backend is None:
                return True
            sid = (params.get("id") or params.get("session_id") or [""])[0]
            if "device_receipts" in params:
                if not isinstance(sid, str) or not _MEET_SESSION_RE.match(sid):
                    self._err(HTTPStatus.BAD_REQUEST, "세션 식별자가 올바르지 않습니다.")
                    return True
                session = backend.session_manager.get_session(sid)
                if session is None:
                    backups = getattr(backend, "backup_manager", None)
                    backup = backups.get_session(sid) if backups is not None else None
                    if backup is not None and backup.owner and backup.owner == self._meet_identity().get("id"):
                        session = backup
                if session is None or self._meet_access_level(backend, session) < access.VIEW:
                    self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
                    return True
                if "verify" in params:
                    receipts = session.device_receipts()
                else:
                    with session._lock:
                        receipts = {"receipts": dict(session.chunk_index), "status": session.status}
                self._meet_write_bytes(HTTPStatus.OK, "application/json; charset=utf-8",
                                       json.dumps(receipts).encode(), {"Cache-Control": "private, no-store"})
                return True
            if params.get("part") == ["access"]:
                self._meet_tell_access(backend, sid)
                return True
            session = self._meet_session(backend, sid)
            if session is None:
                return True
            if "finish_check" in params:
                with session._lock:
                    response = {"ok": True, "session": {
                        "session_id": session.session_id, "status": session.status,
                        "stop_reason": session.stop_reason,
                        "relay_sealed": (session.relay_progress or {}).get("sealed"),
                        "recording_finish_requested": session.recording_finish_requested or None,
                        **self._meet_discard_hint(backend, session),
                    }, "server_now": datetime.now(timezone.utc).isoformat()}
                self._meet_write_bytes(HTTPStatus.OK, "application/json; charset=utf-8",
                                       json.dumps(response).encode(), {"Cache-Control": "private, no-store"})
                return True
            with session._lock:
                sess = session.to_dict()
                sess["rebuild_recommendations"] = self._meet_rebuild_recommendations(backend, session)
                if sess.get("review_stage") == "review_pending" and sess.get("pending_questions"):
                    sess["pending_questions_version"] = backend.review_question_version(session)
            if sess.get("recording_finish_requested") and sess.get("status") == "completed":
                sess["recording_recovery_access"] = self._meet_device_recovery_access(backend, session, sess)
            latest_minutes = backend.job_store.latest(session.session_id, "minutes")
            if (isinstance(latest_minutes, dict)
                    and latest_minutes.get("stage") == "transcript_completed"
                    and (latest_minutes.get("request") or {}).get("awaiting_reference_consent") is True):
                sess["awaiting_reference_consent"] = True
            try:
                context_path = self._meet_within(backend, Path(session.session_dir) / "context-status.json")
                if context_path is not None and context_path.is_file() and context_path.stat().st_size <= 128 * 1024:
                    context = json.loads(read_session_text(context_path, encoding="utf-8"))
                    if isinstance(context, dict) and isinstance(context.get("sources"), dict):
                        sources = {key: value for key, value in context["sources"].items()
                                   if key in ("search", "projects", "vocabulary", "weekly_plan") and isinstance(value, dict)
                                   and value.get("status") in ("ok", "disabled", "error")}
                        sess["context_status"] = {"at": str(context.get("at") or ""),
                                                  "job_id": str(context.get("job_id") or ""), "sources": sources}
            except (OSError, ValueError):
                pass
            sess["queue"] = self._meet_active_queue(backend, session.session_id)
            sess["can_edit"] = self._meet_access_level(backend, session) >= access.EDIT
            self._write_json(HTTPStatus.OK, {"ok": True, "session": sess,
                                             "server_now": datetime.now(timezone.utc).isoformat()})
            return True

        if path == "/api/meetings/developer":
            if not self._meet_developer():
                self._err(HTTPStatus.NOT_FOUND, "찾을 수 없습니다.")
                return True
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            from realminute.recording.meeting_paths import format_bytes
            with session._lock:
                payload = {
                    "ok": True,
                    "paths": {
                        "audio": str(session.audio_path.resolve()),
                        "effective_audio": str(session.effective_audio_path(build=False).resolve()),
                        "notes": str(session.notes_path.resolve()),
                        "bundle": str(session.bundle_path.resolve()),
                        "canonical_raw": session.canonical_raw_path,
                        "canonical_wiki": session.canonical_wiki_path,
                    },
                    "commands": {"transcribe": session.get_transcribe_cli(dry_run=False),
                                 "transcribe_dry_run": session.get_transcribe_cli(dry_run=True)},
                    "chunks_received": session.chunks_received,
                    "bytes_written": session.bytes_written,
                    "bytes_formatted": format_bytes(session.bytes_written),
                }
            record = backend.job_store.latest(session.session_id, "minutes")
            payload["job"] = record and {key: record.get(key) for key in ("job_id", "stage", "error", "result")}
            self._write_json(HTTPStatus.OK, payload)
            return True

        if path == "/api/meetings/job":
            backend = self._meet_backend_or_503()
            if backend is None:
                return True
            job_id = (params.get("job_id") or params.get("id") or [""])[0]
            if not isinstance(job_id, str) or not _MEET_JOB_RE.match(job_id):
                self._err(HTTPStatus.BAD_REQUEST, "작업 식별자가 올바르지 않습니다.")
                return True
            record = backend.job_store.load(job_id)
            if self._meet_gated() and record is not None and self._meet_session(backend, record.get("session_id")) is None:
                return True
            payload = self._meet_job_payload(backend, record) if record is not None else None
            if payload is None:
                self._err(HTTPStatus.NOT_FOUND, "작업을 찾을 수 없습니다.")
                return True
            self._write_json(HTTPStatus.OK, payload)
            return True

        if path in ("/api/meetings/minutes", "/api/meetings/minutes/download"):
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            with session._lock:
                status, body, headers = self._meet_minutes_snapshot(backend, session, path, params)
            if headers is None:
                self._write_json(status, body)
            else:
                self._meet_write_bytes(status, "text/markdown; charset=utf-8", body, headers)
            return True

        if path in ("/api/meetings/minutes/share-brief", "/api/meetings/minutes/brief"):
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            with session._lock:
                vnum, target = self._meet_minutes_target(
                    backend, session, (params.get("version") or ["current"])[0]
                )
                if target is None:
                    self._err(
                        HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND,
                        "판본 번호가 올바르지 않습니다." if vnum == -1 else "작성된 회의록이 아직 없습니다.",
                    )
                    return True
                try:
                    text = read_session_text(target, encoding="utf-8")
                except OSError:
                    self._err(HTTPStatus.NOT_FOUND, "작성된 회의록이 아직 없습니다.")
                    return True
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                state = share_brief.read_share_brief_state(target.parent, vnum, digest)
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id, **state, **_brief_html(state["brief"])},
            )
            return True

        if path == "/api/meetings/minutes/review-changes":
            # 검토가 고친 곳: 검토 모델이 남긴 목록(trace.review.changes). 그 파일이 생기기 전
            # 판본은 검토 전 판본과 문단을 비교해 바뀐 곳만 돌려준다(유형 없음). 읽기 전용.
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            vnum, target = self._meet_minutes_target(
                backend, session, (params.get("version") or ["current"])[0])
            if target is None:
                self._err(HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND,
                          "판본 번호가 올바르지 않습니다." if vnum == -1 else "작성된 회의록이 아직 없습니다.")
                return True
            self._write_json(HTTPStatus.OK, {
                "ok": True, "session_id": session.session_id, "version": vnum,
                **self._meet_review_changes(backend, session, target)})
            return True

        if path == "/api/meetings/minutes/versions":
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            index_path = self._meet_within(
                backend, Path(session.session_dir) / "minutes" / "index.json"
            )
            index = None
            if index_path is not None and index_path.is_file():
                try:
                    index = json.loads(read_session_text(index_path, encoding="utf-8"))
                except (OSError, ValueError):
                    index = None
            if not isinstance(index, dict):
                self._err(HTTPStatus.NOT_FOUND, "작성된 회의록이 아직 없습니다.")
                return True
            self._write_json(HTTPStatus.OK, {
                "ok": True, "index": index,
                "confirmed": publish.read_confirmation(Path(session.session_dir)),
                "auto_publish": bool(_AUTO_PUBLISH and _PUBLISHER is not None
                                     and not access.private_meeting(session.session_dir)),
                "can_confirm": self._meet_may_confirm(self._meet_access_level(backend, session)),
            })
            return True

        if path == "/api/meetings/minutes/trace":
            # 판본별 실행 기록 내려받기. 기존 판본 파일 내려받기 API의 경로
            # 검증을 그대로 따른다 (판본 번호 정규식 + 세션 안 경로 확인).
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            kind = (params.get("kind") or [""])[0]
            if kind not in ("author", "review"):
                self._err(HTTPStatus.BAD_REQUEST, "실행 기록 종류가 올바르지 않습니다.")
                return True
            vnum, _target = self._meet_minutes_target(
                backend, session, (params.get("version") or ["current"])[0]
            )
            if vnum <= 0:
                self._err(HTTPStatus.NOT_FOUND, "작성된 회의록이 아직 없습니다.")
                return True
            candidate = self._meet_within(
                backend,
                Path(session.session_dir) / "minutes" / f"v{vnum}" / "trace" / f"{kind}.md",
            )
            if candidate is None or not candidate.is_file():
                self._err(HTTPStatus.NOT_FOUND, "실행 기록이 없습니다.")
                return True
            try:
                text = _without_roots(read_session_text(candidate, encoding="utf-8"), _roots_to_redact_longest_first())
            except OSError:
                self._err(HTTPStatus.NOT_FOUND, "실행 기록이 없습니다.")
                return True
            ascii_sid = re.sub(r"[^A-Za-z0-9\-]+", "_", session.session_id).strip("_")
            filename = f"meeting_{ascii_sid[:60]}_v{vnum}_trace_{kind}.md"
            self._meet_write_bytes(
                HTTPStatus.OK,
                "text/markdown; charset=utf-8",
                text.encode("utf-8"),
                {"Content-Disposition": _meet_download_disposition(
                    session, filename, f"_v{vnum}_trace_{kind}", "md")},
            )
            return True

        if path == "/api/meetings/hwpx/status":
            # 판본별 HWPX 렌더 캐시 목록(템플릿별 존재·크기·mtime·검증 상태).
            # 판본 드롭다운 변경 시 버튼 상태 복원에 쓴다. 캐시가 없어도 실패가 아니다.
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            vnum, target = self._meet_minutes_target(
                backend, session, (params.get("version") or ["current"])[0]
            )
            if target is None:
                status = HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND
                self._write_json(
                    status,
                    {"ok": False, "error": (
                        "판본 번호가 올바르지 않습니다."
                        if vnum == -1 else "작성된 회의록이 아직 없습니다."
                    )},
                )
                return True
            variant = self._meet_hwpx_variant((params.get("variant") or [""])[0])
            if variant is None:
                self._err(HTTPStatus.BAD_REQUEST, "variant는 main 또는 external입니다.")
                return True
            renders = []
            for template in _MEET_HWPX_TEMPLATES:
                targets = self._meet_hwpx_targets(backend, session, vnum, template, variant)
                if targets is None:
                    continue
                entry = self._meet_hwpx_entry(targets)
                entry["template"] = template
                entry["variant"] = variant
                renders.append(entry)
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id,
                 "version": vnum, "variant": variant, "renders": renders},
            )
            return True

        if path == "/api/meetings/photos":
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            self._write_json(HTTPStatus.OK, {
                "ok": True, "session_id": session.session_id,
                "photos": meeting_photos.list_photos(Path(session.session_dir))})
            return True

        if path == "/api/meetings/attachments":
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            attachments = session.list_attachments()
            self._write_json(HTTPStatus.OK, {
                "ok": True, "session_id": session.session_id,
                "attachments": attachments})
            return True

        if path == "/api/meetings/attachment":
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            name = self._meet_attachment_name((params.get("attachment_id") or [""])[0])
            if name is None:
                self._err(HTTPStatus.BAD_REQUEST, "첨부 식별자가 올바르지 않습니다.")
                return True
            candidate = self._meet_within(backend, session.attachments_dir / name)
            if candidate is None:
                self._err(HTTPStatus.BAD_REQUEST, "첨부 식별자가 올바르지 않습니다.")
                return True
            try:
                base = session.attachments_dir.resolve()
                cand = candidate.resolve()
            except OSError:
                cand, base = None, None
            if cand is None or base is None or cand.parent != base or not cand.is_file():
                self._err(HTTPStatus.NOT_FOUND, "첨부 파일을 찾을 수 없습니다.")
                return True
            try:
                size = cand.stat().st_size
            except OSError:
                self._err(HTTPStatus.NOT_FOUND, "첨부 파일을 읽지 못했습니다.")
                return True
            if size <= 0:
                self._meet_write_bytes(HTTPStatus.OK, "application/octet-stream", b"")
                return True
            self._meet_send_file_range(
                cand, "application/octet-stream", HTTPStatus.OK, 0, size - 1, {},
                missing="첨부 파일을 읽지 못했습니다.")
            return True

        if path == "/api/meetings/photo":
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            target = meeting_photos.photo_path(
                Path(session.session_dir), (params.get("photo") or [""])[0])
            if target is not None:
                target = self._meet_within(backend, target)
            if target is None:
                self._err(HTTPStatus.NOT_FOUND, "사진을 찾을 수 없습니다.")
                return True
            try:
                blob = read_session_bytes(target)
            except OSError:
                self._err(HTTPStatus.NOT_FOUND, "사진을 읽지 못했습니다.")
                return True
            self._meet_write_bytes(HTTPStatus.OK, "image/jpeg", blob,
                        {"Cache-Control": "private, max-age=86400"})
            return True

        if path == "/api/meetings/hwpx/download":
            # 검증된 HWPX 바이너리 전송. allowlist·_meet_within 재검증.
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            template = (params.get("template")
                        or [_MEET_HWPX_DEFAULT_TEMPLATE])[0]
            if template not in _MEET_HWPX_TEMPLATES:
                self._err(HTTPStatus.BAD_REQUEST, "HWPX 서식이 올바르지 않습니다.")
                return True
            vnum, target = self._meet_minutes_target(
                backend, session, (params.get("version") or ["current"])[0]
            )
            if target is None:
                status = HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND
                self._write_json(
                    status,
                    {"ok": False, "error": (
                        "판본 번호가 올바르지 않습니다."
                        if vnum == -1 else "작성된 회의록이 아직 없습니다."
                    )},
                )
                return True
            variant = self._meet_hwpx_variant((params.get("variant") or [""])[0])
            if variant is None:
                self._err(HTTPStatus.BAD_REQUEST, "variant는 main 또는 external입니다.")
                return True
            targets = self._meet_hwpx_targets(backend, session, vnum, template, variant)
            if targets is None or not targets["hwpx"].is_file():
                self._err(HTTPStatus.NOT_FOUND, "HWPX가 아직 없습니다. 먼저 만들기를 누르세요.")
                return True
            entry = self._meet_hwpx_entry(targets)
            if not entry.get("verified"):
                self._err(HTTPStatus.NOT_FOUND, "검증된 HWPX가 없습니다. 다시 만들기를 누르세요.")
                return True
            try:
                blob = read_session_bytes(targets["hwpx"])
            except OSError:
                self._err(HTTPStatus.NOT_FOUND, "HWPX를 읽지 못했습니다.")
                return True
            if blob[:2] != b"PK":
                self._err(HTTPStatus.NOT_FOUND, "HWPX 파일 형식이 올바르지 않습니다.")
                return True
            ascii_sid = re.sub(r"[^A-Za-z0-9\-]+", "_", session.session_id).strip("_")
            suffix = "" if variant == "main" else "_external"
            filename = f"meeting_{ascii_sid[:60]}_v{vnum}_{template}{suffix}.hwpx"
            self._meet_write_bytes(
                HTTPStatus.OK,
                "application/vnd.hancom.hwpx",
                blob,
                {"Content-Disposition": _meet_download_disposition(
                    session, filename, f"_v{vnum}_{template}{suffix}", "hwpx")},
            )
            return True

        if path == "/api/meetings/wiki/status":
            # 판본별 위키 반영 상태 조회 (계획 v1 구현순서 4, 워커C).
            # 저장된 요청 스냅샷만 읽는다. 없으면 status "none"이다.
            backend = self._meet_backend_or_503()
            if backend is None:
                return True
            self._handle_meet_wiki_status(params)
            return True

        if path == "/api/meetings/recovery/status":
            # 중단복구 상태 분류 (표 0~13): 서버 정본 기반 읽기 전용.
            backend = self._meet_backend_or_503()
            if backend is None:
                return True
            self._handle_meet_recovery_status(params)
            return True

        if path == "/api/meetings/recovery/audio":
            self._handle_meet_device_recovery_audio(params)
            return True

        if path == "/api/meetings/inputs":
            # 지난 회의 상세의 녹취·메모 보기: 저장된 메모 원문·시간 블록·화자 힌트.
            # 표시 전용 읽기다. 크기 상한을 넘으면 해당 항목만 뺀다.
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            if params.get("part", [""])[0] == "memo":
                try:
                    memo = memo_lines.read_lines(session)
                except OSError as exc:
                    self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {
                        "ok": False, "session_id": session.session_id, "error": f"메모를 읽지 못했습니다: {public_error(exc)}"})
                    return True
                self._write_json(HTTPStatus.OK, {"ok": True, "session_id": session.session_id, **memo})
                return True
            with session._lock:
                out: dict = {"ok": True, "session_id": session.session_id,
                             "info": info_cas.read_info(session), "info_rev": session.info_rev}
            if params.get("part", [""])[0] == "info":
                self._write_json(HTTPStatus.OK, out)
                return True
            try:
                if session.memo_raw_path.is_file() \
                        and session.memo_raw_path.stat().st_size <= 200 * 1024:
                    out["memo_text"] = read_session_text(session.memo_raw_path, encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                pass
            try:
                if session.memo_blocks_path.is_file() or (session.inputs_dir / memo_lines.LINES_FILE).is_file():
                    out["memo_blocks"] = memo_lines.read_blocks(session)
            except OSError:
                pass
            try:
                if session.memo_blocks_path.is_file() or (session.inputs_dir / memo_lines.LINES_FILE).is_file():
                    out["memo_lines"] = memo_lines.read_lines(session)["memo_lines"]
            except OSError:
                pass
            try:
                # 노트의 참석자 칸(#228). 저장 상한(clean_participants_text)보다 넉넉하게 읽는다.
                if session.participants_raw_path.is_file() \
                        and session.participants_raw_path.stat().st_size <= 64 * 1024:
                    out["participants_text"] = read_session_text(session.participants_raw_path, encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                pass
            try:
                if session.speaker_mapping_path.is_file() \
                        and session.speaker_mapping_path.stat().st_size <= 16 * 1024:
                    out["speaker_mapping"] = read_session_text(session.speaker_mapping_path, encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                pass
            self._write_json(HTTPStatus.OK, out)
            return True

        if path == "/api/meetings/pending":
            # 답변 대기 조회: 같은 세션의 대기 작업이 있으면 질문을 돌려준다.
            # 지난 회의 상세·새 회의 탭 모두 같은 답변 API로 이어쓴다.
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            try:
                record = backend.job_store.find_active(session.session_id, "minutes")
            except Exception:
                record = None
            if record is None or record.get("stage") != "awaiting_answer":
                self._err(HTTPStatus.NOT_FOUND, "대기 중인 질문이 없습니다.")
                return True
            questions = (record.get("result") or {}).get("questions") or []
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id,
                 "job_id": record.get("job_id"), "questions": questions},
            )
            return True

        if path == "/api/meetings/transcript":
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            text = _hide_bundle_header_paths(self._meet_session_text(backend, session, "meeting_input_bundle.md"))
            if not text:
                self._err(HTTPStatus.NOT_FOUND, "전체 녹취가 아직 없습니다.")
                return True
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id, "transcript": text},
            )
            return True

        if path == "/api/meetings/transcript/segments":
            # 클릭 재생(#57): 저장된 전사 묶음의 시간대별 구간만 골라 브라우저에
            # 준다. 화면은 각 구간을 시간 버튼으로 그려 녹음기로 바로 이동한다.
            backend = self._meet_backend_or_503()
            if backend is None:
                return True
            sid = (params.get("session_id") or [""])[0]
            session = self._meet_session(backend, sid)
            if session is None:
                return True
            offset_text = (params.get("offset") or ["0"])[0]
            if re.fullmatch(r"[0-9]{1,9}", offset_text) is None:
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "녹취 구간 위치가 올바르지 않습니다."},
                )
                return True
            offset = int(offset_text)
            segments = self._meet_transcript_segments(backend, session)
            if segments is None:
                self._write_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "시간 정보가 있는 녹취가 아직 없습니다."},
                )
                return True
            # Offsets count valid segments; malformed entries cannot hide a later page.
            total = len(segments)
            page = segments[offset:offset + _MEET_SEGMENTS_MAX]
            next_offset = offset + len(page) if offset + len(page) < total else None
            from realminute import transcript_highlights
            revision = transcript_highlights.revision(segments)
            speaker_names = {}
            try:
                from realminute.speaker_names import apply_speaker_names_to_segments, load_speaker_mapping
                speaker_names = load_speaker_mapping(session)
                page = apply_speaker_names_to_segments(page, speaker_names)
            except Exception:
                pass
            marks = transcript_highlights.path_for(session.session_dir, self._meet_highlight_owner(), revision)
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id,
                 "segments": page, "count": len(page), "total": total,
                 "next_offset": next_offset, "speaker_names": speaker_names,
                 "transcript_revision": revision, "highlights": transcript_highlights.load(marks, total)},
            )
            return True

        if path == "/api/meetings/transcript/download":
            backend = self._meet_backend_or_503()
            if backend is None:
                return True
            sid = (params.get("session_id") or [""])[0]
            session = self._meet_session(backend, sid)
            if session is None:
                return True
            fmt = (params.get("format") or ["txt"])[0]
            if fmt not in ("txt", "srt"):
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "형식이 올바르지 않습니다."},
                )
                return True
            segments = self._meet_read_transcript_segments(backend, session) or []
            from realminute.transcribe import format_transcript_srt, format_transcript_text
            try:
                from realminute.speaker_names import load_speaker_mapping
                speaker_names = load_speaker_mapping(session)
            except Exception:
                speaker_names = {}
            if fmt == "srt":
                body = format_transcript_srt(segments, speaker_names=speaker_names)
                content_type = "application/x-subrip; charset=utf-8"
                ext = "srt"
            else:
                body = format_transcript_text(segments, speaker_names=speaker_names)
                content_type = "text/plain; charset=utf-8"
                ext = "txt"
            if not body:
                self._write_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "전체 녹취가 아직 없습니다."},
                )
                return True
            ascii_sid = re.sub(r"[^A-Za-z0-9\-]+", "_", session.session_id).strip("_")
            filename = f"meeting_{ascii_sid[:60]}_transcript.{ext}"
            self._meet_write_bytes(
                HTTPStatus.OK,
                content_type,
                body.encode("utf-8"),
                {"Content-Disposition": _meet_download_disposition(
                    session, filename, "_transcript", ext)},
            )
            return True

        if path == "/api/meetings/compare":
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            vnum, target = self._meet_minutes_target(
                backend, session, (params.get("version") or ["current"])[0]
            )
            if target is None and vnum == -1:
                self._err(HTTPStatus.BAD_REQUEST, "판본 번호가 올바르지 않습니다.")
                return True
            if target is None and (params.get("version") or ["current"])[0] not in (
                    None, "", "current"):
                self._err(HTTPStatus.NOT_FOUND, "해당 판본이 없습니다.")
                return True
            minutes = None
            if target is not None:
                try:
                    minutes = read_session_text(target, encoding="utf-8")
                except OSError:
                    minutes = None
            # 결함 5: 복수 산출물(외부제출형)과 완료 보고를 함께 제공한다
            external = None
            if vnum:
                ext_target = self._meet_external_target(backend, session, vnum)
                if ext_target is not None:
                    try:
                        external = read_session_text(ext_target, encoding="utf-8")
                    except OSError:
                        external = None
            if params.get("view") == ["1"]:
                if minutes is not None:
                    minutes = without_recording_status(minutes)
                if external is not None:
                    external = without_recording_status(external)
            report = None
            try:
                meta = json.loads(read_session_text(Path(session.session_dir) / "metadata.json", encoding="utf-8"))
                report = meta.get("last_report_text") or None
            except (OSError, ValueError):
                report = None
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id, "version": vnum,
                 "minutes": minutes,
                 "external": external,
                 "external_issuer": minutes_issuer(external) if external else "",
                 "report": report,
                 "transcript": _hide_bundle_header_paths(self._meet_session_text(
                     backend, session, "meeting_input_bundle.md")),
                 "transcript_head": _hide_bundle_header_paths(self._meet_session_text(
                     backend, session, "transcript_head.md")),
                 "golden": self._meet_session_text(backend, session, "golden.md")},
            )
            return True

        if path == "/api/meetings/audio":
            from realminute.recording.session import playback_audio_path

            backend, session = self._meet_backend_session(params)
            if session is None or self._meet_refuse_unheard(backend, session):
                return True
            audio = self._meet_within(backend, playback_audio_path(session))
            ready = True
            if audio is not None and session.status not in ("recording", "preparing"):
                # Light AAC rendition. Never built here (it is a re-encode): serve it
                # if valid, otherwise the original and build it in the background.
                try:
                    if session.playback_wanted(audio):
                        copy = session.playback_copy(audio)
                        if copy is not None:
                            audio = self._meet_within(backend, copy) or audio
                        else:
                            ready = False
                            session.schedule_playback_copy(audio)
                            backend.session_manager.start_playback_backfill()
                except Exception:
                    pass
            if audio is None or not audio.is_file():
                self._err(HTTPStatus.NOT_FOUND, "음성 파일이 없습니다.")
                return True
            try:
                st = audio.stat()
                size = st.st_size
            except OSError:
                self._err(HTTPStatus.NOT_FOUND, "음성 파일이 없습니다.")
                return True
            if size <= 0:
                self._write_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "음성 파일이 없습니다."},
                )
                return True
            suffix = audio.suffix.lower()
            mime = {
                ".webm": "audio/webm", ".ogg": "audio/ogg", ".wav": "audio/wav",
                ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".mp3": "audio/mpeg",
            }.get(suffix, "audio/webm")
            # The served file can switch from the original to the playback copy;
            # an ETag plus If-Range keeps a resumed range from mixing the two.
            etag = f'"{size:x}-{st.st_mtime_ns:x}"'
            # 구간 재생: 녹음 앞뒤를 오가는 브라우저의 구간 요청에 206으로 답한다.
            # 클릭 재생(#57)으로 특정 대목을 누르면 이 구간 응답이 바로 재생된다.
            raw_range = None
            if_range = None
            try:
                headers = getattr(self, "headers", None)
                raw_range = headers.get("Range") if headers is not None else None
                if_range = headers.get("If-Range") if headers is not None else None
            except Exception:
                raw_range = None
            if raw_range and if_range and str(if_range).strip() != etag:
                raw_range = None
            if raw_range:
                try:
                    want = _meet_parse_range_header(str(raw_range), size)
                except (ValueError, OverflowError):
                    want = None
                if want == "unsatisfiable":
                    self._meet_write_bytes(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, mime, b"", {
                        "Content-Range": f"bytes */{size}",
                        "Accept-Ranges": "bytes",
                    })
                    return True
                if isinstance(want, tuple):
                    start, end = want
                    self._meet_audit(backend, session.session_id, "allowed", once=2 * (end - start + 1) < size)
                    self._meet_send_file_range(
                        audio, mime, HTTPStatus.PARTIAL_CONTENT, start, end,
                        {"Content-Range": f"bytes {start}-{end}/{size}",
                         "Accept-Ranges": "bytes", "ETag": etag,
                         "X-Playback-Ready": "1" if ready else "0"},
                        missing="음성 파일이 없습니다.")
                    return True
            self._meet_audit(backend, session.session_id, "allowed")
            self._meet_send_file_range(
                audio, mime, HTTPStatus.OK, 0, size - 1,
                {"Accept-Ranges": "bytes", "ETag": etag,
                 "X-Playback-Ready": "1" if ready else "0"},
                missing="음성 파일이 없습니다.")
            return True

        # ------------------------------------------------------------
        # 회의록 탭 2차 개편(2026-09-15) — 작업자 U가 추가한 별도 블록.
        # 기존 GET 핸들러 재정렬·리포맷 없이 여기 이어붙인다(R·D 작업자와
        # 같은 파일의 다른 블록을 동시에 고치므로 diff 충돌을 줄인다).
        # ------------------------------------------------------------
        if path == "/api/meetings/minutes/html":
            # 계획 §6: 서버가 위키 문서 렌더와 같은 경로(markdown_render.render →
            # security.sanitize_html)로 정제된 HTML을 만들어 돌려준다. 브라우저는
            # 이 결과만 innerHTML로 넣고, 원문 마크다운을 클라이언트에서 HTML로
            # 바꾸지 않는다(외부 마크다운 라이브러리 0건).
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            variant = (params.get("variant") or ["main"])[0]
            if variant not in ("main", "external"):
                self._err(HTTPStatus.BAD_REQUEST, "variant는 main 또는 external만 허용합니다.")
                return True
            vnum, target = self._meet_minutes_target(
                backend, session, (params.get("version") or ["current"])[0]
            )
            if variant == "external":
                if vnum <= 0:
                    self._err(HTTPStatus.NOT_FOUND, "판본을 찾을 수 없습니다.")
                    return True
                target = self._meet_external_target(backend, session, vnum)
                if target is None:
                    self._err(HTTPStatus.NOT_FOUND, "외부제출형 산출물이 없습니다.")
                    return True
            if target is None:
                status = HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND
                self._write_json(
                    status,
                    {"ok": False, "error": (
                        "판본 번호가 올바르지 않습니다."
                        if vnum == -1 else "작성된 회의록이 아직 없습니다."
                    )},
                )
                return True
            try:
                body_text = read_session_text(target, encoding="utf-8")
            except OSError:
                self._err(HTTPStatus.NOT_FOUND, "작성된 회의록이 아직 없습니다.")
                return True
            try:
                body_text = without_recording_status(body_text)
                rendered = meet_markdown_render.render(body_text)
                safe_html = meet_security.sanitize_html(rendered.html)
            except Exception:
                # 렌더 실패는 원문 표시로 자동 대체할 수 있게 ok:false와 원문을
                # 함께 돌려준다(§6: 렌더 실패는 <pre> 대체 + 한 줄 표시).
                self._write_json(
                    HTTPStatus.OK,
                    {"ok": False, "error": "회의록을 렌더하지 못했습니다.",
                     "version": vnum, "minutes": body_text},
                )
                return True
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id, "version": vnum,
                 "variant": variant, "html": safe_html, "toc": rendered.toc,
                 "issuer": minutes_issuer(body_text)},
            )
            return True

        if path == "/api/meetings/chat":
            backend, session = self._meet_backend_session(params)
            if session is None:
                return True
            chat_path = self._meet_within(
                backend, Path(session.session_dir) / "chat" / "messages.jsonl"
            )
            messages: list = []
            if chat_path is not None and chat_path.is_file():
                try:
                    raw = read_session_text(chat_path, encoding="utf-8")
                except OSError:
                    raw = ""
                for line in raw.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        messages.append(obj)
            if not messages or messages[0].get("source") == "review_question_dismissal":
                derived = _meet_derive_chat_messages(backend, session)
                if messages:
                    derived = [m for m in derived if m["ts"] < messages[0]["ts"]]
                messages = derived + messages
            roots = _roots_to_redact_longest_first()
            for message in messages:
                if isinstance(message.get("text"), str):
                    kind = message.get("kind")
                    safe = message.pop("safe_error", False)
                    old = not safe and message.get("source") != "derived"
                    if kind == "error" or (kind == "notice" and safe):
                        failure_kind = message.get("failure_kind")
                        text = message["text"]
                        if old:
                            text = stored_error_for_reply({"error": text}, failure_kind)
                        message["text"] = user_facing_error(text, failure_kind)
                    elif old and kind == "review" and message["text"].startswith(_REVIEW_FAILED):
                        message["text"] = _REVIEW_FAILED + stored_error_for_reply({"error": message["text"]})
                    elif kind == "notice":
                        message["text"] = user_facing_error(message["text"])
                    elif message.get("role") == "agent":
                        text = _without_roots(message["text"], roots)
                        if kind in ("report", "revision", "review"):
                            text = " ".join(re.sub(r"</?[a-zA-Z][^>]*>", " ", text).split())
                        message["text"] = text
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id, "messages": messages},
            )
            return True
        return False

    def _route_meetings_post(self, parsed) -> bool:
        """Serve a POST under /api/meetings/. Returns True when the request was handled."""
        if parsed.path == "/api/meetings/transcript/highlight":
            return self._route_meetings_write(parsed, _ACCESS_POST_ROUTES)
        return self._route_meetings_write(parsed, _MEET_POST_ROUTES)

    def _route_meetings_delete(self, parsed) -> bool:
        """Serve a DELETE under /api/meetings/. Returns True when the request was handled."""
        return self._route_meetings_write(parsed, _MEET_DELETE_ROUTES)

    @_public_replies
    def _route_meetings_write(self, parsed, routes: dict) -> bool:
        route = routes.get(parsed.path)
        if route is None and _ACCESS and routes is _MEET_POST_ROUTES:
            route = _ACCESS_POST_ROUTES.get(parsed.path)
        if route is None:
            return False
        if self._meet_access_refused(parsed.path, _ACCESS_WRITE):
            return True
        if self._meet_guest():
            send = self._write_json
            self._write_json = lambda status, payload, **kw: send(status, _guest_reply(payload), **kw)
        return self._meet_refusing_damaged(
            lambda p: self._dispatch_meetings_route(route, p), parsed)

    def _meet_refusing_damaged(self, dispatch, parsed) -> bool:
        """Turn a damaged-session refusal (#35) from any write lookup into 409.

        Every lookup that may change a session goes through
        `SessionManager.get_session_for_write`, which raises before any file is
        touched. Catching it here covers handlers that call backend methods
        directly (answer resume, question dismiss, discard) as well.

        Any other unexpected failure (#184, e.g. a full disk while saving a
        chunk) becomes a JSON 5xx with an error code instead of relying on
        the host: without a response the recorder sees "connection lost",
        retries forever, and its 5-minute server warning never fires.
        """
        from realminute.recording import SessionDamagedError
        try:
            return dispatch(parsed)
        except SessionDamagedError as exc:
            self._write_json(HTTPStatus.CONFLICT, exc.reply)
            return True
        except Exception as exc:
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "block": "internal-error", "retryable": True,
                 "error": "서버에 문제가 생겼습니다. 잠시 뒤 다시 시도하세요. "
                          f"({type(exc).__name__}: {public_error(exc)})"},
            )
            return True

    def _dispatch_meetings_route(self, route, parsed) -> bool:
        _ensure_host()
        if not self._meet_write_allowed():
            self._meet_reject_csrf()
            return True
        handler, takes_query = route
        with _BACKUP.gate.write() if _BACKUP else nullcontext(True) as open_for_writes:
            if not open_for_writes:
                self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {
                    "ok": False, "block": "backup-running", "retryable": True,
                    "error": "백업 중이라 잠시 저장할 수 없습니다. 끝난 뒤 다시 시도하세요."})
            elif takes_query:
                getattr(self, handler)(parse_qs(parsed.query or "", keep_blank_values=True))
            else:
                getattr(self, handler)()
        return True

    # ------------------------------------------------------------------
    # 회의록(/meetings) 내장 백엔드 헬퍼 — 동일출처·인증 승계·경로 제한
    # ------------------------------------------------------------------
    def _meet_write_bytes(self, status, content_type: str, body: bytes, headers=None) -> None:
        """Binary response independent of a host's positional _write convention."""
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        security = getattr(self, "_security_headers", None)
        if callable(security):
            security()
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _err(self, status, error) -> None:
        self._write_json(status, {"ok": False, "error": error})

    def _meet_backend_or_503(self):
        try:
            backend = _meetings_backend()
            if _ACCESS:
                backend.session_manager.id_label = "meeting"
                backend.backup_manager.id_label = "backup"
            return backend
        except Exception as e:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, f"회의록 저장 공간을 찾을 수 없습니다: {public_error(e)}")
            return None

    def _meet_write_allowed(self) -> bool:
        """변경 API 동일출처/CSRF 방어: 포털 페이지의 JS만 호출할 수 있다.

        X-Requested-With는 단순 <form>·img 태그로 위조할 수 없는 비-단순
        헤더라 CSRF를 막고, Origin이 있으면 Host와 일치(동일출처)해야 한다.
        """
        return self.headers.get("X-Requested-With") == "XMLHttpRequest" and browser_origin_allowed(self)

    def _meet_reject_csrf(self) -> None:
        self._err(HTTPStatus.FORBIDDEN, "회의록 페이지에서 다시 시도하세요.")

    def _meet_intake_key(self) -> None:
        """클라우드 접수 주소와 요청한 사람의 접수 열쇠(`realminute.intake`).

        접수를 설정하지 않았거나 누가 요청했는지 모르면 enabled=false다. 화면은 그때 이 서버로만 보낸다.
        """
        from realminute.intake import intake_config, mint_intake_key
        cfg = intake_config()
        who = str(self._meet_identity().get("id") or "").strip()
        if not cfg["url"] or not cfg["key_secret"] or not who or self._meet_guest():
            self._write_json(HTTPStatus.OK, {"ok": True, "enabled": False})
            return
        key, exp = mint_intake_key(cfg["key_secret"], who)
        self._write_json(HTTPStatus.OK, {"ok": True, "enabled": True, "url": cfg["url"],
                                         "key": key, "expires_at": exp})

    @staticmethod
    def _meet_live_level(who: dict, find, list_trash, recordings_root, sid) -> int:
        """What `who` gets on a meeting."""
        sid = str(sid or "")
        if not sid:
            return access.NONE
        session = find(sid)
        if session is not None:
            meeting = _judged_fields(session)
        else:
            meeting = next((row for row in list_trash() if row.get("session_id") == sid), None)
            if meeting is None:
                return access.NONE
        return _judge(who, meeting, access.read_grants(recordings_root, sid),
                      access.read_projects(recordings_root), _inactive_accounts()).level

    def _meet_live_socket(self, level=None, known=None) -> None:
        if not browser_origin_allowed(self):
            self._meet_reject_csrf()
            return
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        accept = live.handshake_response(self.headers)
        if accept is None:
            self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "WebSocket 연결 요청이 아닙니다."})
            return
        _wire_live(backend)
        # 상태 줄을 직접 쓴다: 표준 처리기의 기본은 HTTP/1.0인데 브라우저는 HTTP/1.1 101만 받는다.
        self.wfile.write((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode("ascii"))
        self.close_connection = True
        live.HUB.caption_stream = lambda conn, message: self._meet_caption_stream(backend, conn, message)
        try:
            if level is None:
                live.HUB.serve(self.rfile, self.wfile, self._meet_identity(), getattr(self, "connection", None),
                               **self._meet_live_scope())
            else:
                live.HUB.serve(self.rfile, self.wfile, self._meet_identity(), getattr(self, "connection", None),
                               level, *self._meet_live_records(backend), known, alone=self._meet_guest(),
                               can_record=self._meet_can_record(backend, level))
        finally:
            live.HUB.caption_stream = None

    def _meet_can_record(self, backend, level):
        uid = self._meet_identity().get("id")

        def can_record(sid: str) -> bool:
            if not uid or uid in _inactive_accounts():
                return False
            if level(sid) >= access.EDIT:
                return True
            tracks = [backend.session_manager.get_session(sid),
                      *(b for b in list(backend.backup_manager.sessions.values()) if b.backup_of == sid)]
            return any(t is not None and t.status == "recording" and t.owner == uid for t in tracks)
        return can_record

    def _meet_live_scope(self) -> dict:
        return {}

    def _meet_live_records(self, backend):
        """(authored, refused) for the live channel (see `realminute.approval`)."""
        uid = self._meet_identity()["id"]
        recorded: set = set()
        turned_away: set = set()
        root = backend.session_manager.base_dir

        def log(sid: str, result: str) -> None:
            try:
                access.audit(root, uid, "live/edit", sid, result)
            except OSError:
                _LOG.warning("access audit not saved", exc_info=True)

        def authored(sid: str) -> bool:
            if sid not in recorded:
                try:
                    approval.add_author(root, sid, uid)
                except (OSError, ValueError, RecursionError):
                    _LOG.warning("meeting author not saved", exc_info=True)
                    return not _APPROVERS
                recorded.add(sid)
                log(sid, "allowed")
            return True

        def refused(sid: str) -> None:
            if sid not in turned_away and _MEET_SESSION_RE.match(sid) and (root / sid).is_dir():
                turned_away.add(sid)
                log(sid, "denied")

        return authored, refused

    def _meet_caption_stream(self, backend, conn: live.Conn, message: dict) -> None:
        sid, token = message.get("sid"), message.get("run")
        principal = conn.user.get("id")
        receiver = self._meet_caption_receiver(backend)
        if receiver is None:
            conn.send({"t": "caption.bound", "block": "caption-disabled"})
            return
        if not principal or not isinstance(sid, str) or not _MEET_SESSION_RE.fullmatch(sid) \
                or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            conn.send({"t": "caption.bound", "block": "caption-forbidden"})
            return
        from realminute.recording import SessionDamagedError
        try:
            session = backend.session_manager.get_session_for_write(sid)
        except SessionDamagedError:
            session = None
        if session is None or session.owner != principal or (_ACCESS and conn.level is not None and conn.level(sid) < access.EDIT):
            conn.send({"t": "caption.bound", "block": "caption-forbidden"})
            return
        stream = object()
        binding = receiver.bind_stream(session, principal, token, stream)
        if not conn.send({"t": "caption.bound", **binding}) or "block" in binding:
            return
        from realminute import press as presses
        header = _CAPTION_STREAM_HEADER
        while not conn.closed:
            opcode, payload = live.read_message(self.rfile, lambda op, data: live.HUB._control(conn, op, data),
                                                _CAPTION_PCM_MAX + header.size)
            if opcode != 0x2 or len(payload) <= header.size:
                return
            seq, offset = header.unpack_from(payload)
            if _ACCESS and conn.level is not None and conn.level(sid) < access.EDIT:
                conn.send({"t": "caption.ack", "seq": seq, "ok": False, "block": "caption-forbidden"})
                return
            if not getattr(backend, "record_may_send", lambda *_: True)(sid, presses.CAPTIONS):
                conn.send({"t": "caption.ack", "seq": seq, "ok": False, "block": "caption-no-consent"})
                return
            ok, reply = receiver.accept(session, principal, token, seq, offset, binding["sample_rate"],
                                        payload[header.size:], stream=stream)
            if not conn.send({"t": "caption.ack", "seq": seq, **reply}) or not ok:
                return

    def _meet_identity(self) -> dict:
        """요청한 사람 {"id", "name"}. 호스트가 알려 주지 않으면 빈 값이다."""
        if _IDENTITY is None:
            return {}
        try:
            who = _IDENTITY(self)
        except Exception:
            return {}
        if not isinstance(who, dict):
            return {}
        uid = str(who.get("id") or "").strip()[:200]
        if not uid:
            return {}
        identity = {"id": uid, "name": str(who.get("name") or "").strip()[:100]}
        groups = who.get("groups")
        if isinstance(groups, (list, tuple)):
            names = [g for g in groups if isinstance(g, str) and g]
            if names:
                identity["groups"] = names
        return identity

    def _meet_access_refused(self, path: str, allowed: frozenset) -> bool:
        """Answer and return True when access control refuses the route itself."""
        if not _ACCESS:
            return False
        if not self._meet_identity():
            self._err(HTTPStatus.UNAUTHORIZED, "로그인한 뒤 다시 시도하세요.")
            return True
        if path not in allowed:
            self._err(HTTPStatus.FORBIDDEN, "접근 권한을 적용한 설치에서는 아직 쓸 수 없는 기능입니다.")
            return True
        return False

    def _meet_blocked_by_pc_policy(self, session) -> bool:
        who = self._meet_identity()
        return _pc_only_blocks(who, session.session_id) or (
            bool(who.get("kept_here")) and _pc_only_blocks(who, _judged_meeting(session).session_id)
        )

    def _meet_access_level(self, backend, session) -> int:
        return self._meet_judged(backend, session).level

    def _meet_judged(self, backend, session, grants: list | None = None) -> Judged:
        if not _ACCESS:
            hidden = access.unassigned_state(session.handed_to) or _pc_only_blocks(
                self._meet_identity(), session.session_id, getattr(session, "backup_of", None))
            return Judged(access.NONE if hidden else access.MANAGE, False)
        if urlparse(self.path).path in _UNASSIGNED_RECEIVE and self._meet_takes_in(session):
            return Judged(access.EDIT, False)
        meeting = _judged_meeting(session)
        root = backend.session_manager.base_dir
        if grants is None:
            grants = access.read_grants(root, meeting.session_id)
        return _judge(self._meet_identity(), _judged_fields(meeting), grants,
                      access.read_projects(root), _inactive_accounts())

    def _meet_guest_or_editor(self, backend, session) -> bool:
        return self._meet_guest() or self._meet_access_level(backend, session) >= access.EDIT

    def _meet_may_listen(self, backend, session) -> bool:
        if not _ACCESS:
            return True
        meeting = _judged_meeting(session)
        root = backend.session_manager.base_dir
        fields = _judged_fields(meeting)
        who = self._meet_identity()
        grants = access.read_grants(root, meeting.session_id)
        return access.may_listen(who, fields["owner"], fields["prepared_by"], grants, admin=_in_admin_group(who),
                                 **access.judged_facts(fields, grants, access.read_projects(root), _inactive_accounts()))

    def _meet_refuse_unheard(self, backend, session) -> bool:
        if self._meet_may_listen(backend, session):
            return False
        self._meet_audit(backend, session.session_id, "denied")
        self._err(HTTPStatus.FORBIDDEN, "이 녹음을 들을 권한이 없습니다. 회의 관리자에게 문의해 주세요.")
        return True

    def _meet_row_judged(self, backend, row: dict, projects: dict | None, inactive: frozenset) -> Judged:
        if _pc_only_blocks(self._meet_identity(), row.get("session_id")):
            return Judged(access.NONE, False)
        main = self._meet_main_row(backend, str(row.get("backup_of") or ""))
        if main is None:
            grants = access.read_grants(backend.session_manager.base_dir, str(row.get("session_id") or ""))
            return _judge(self._meet_identity(), row, grants, projects, inactive)
        judged = self._meet_row_judged(backend, main, projects, inactive)
        if row.get("owner") == self._meet_identity().get("id") and judged.level >= access.EDIT:
            return Judged(access.MANAGE, False)
        return judged

    def _meet_main_row(self, backend, sid: str) -> dict | None:
        if not sid:
            return None
        from realminute.recording import SessionDamagedError
        try:
            live_main = backend.session_manager.get_session_for_write(sid)
        except SessionDamagedError:
            return {"session_id": sid, "metadata_damaged": True}
        if live_main is not None:
            return {**_judged_fields(live_main), "session_id": sid}
        return next((row for row in backend.session_manager.list_trash() if row.get("session_id") == sid), None)

    def _meet_trash_judged(self, backend, rows: list, sid: str) -> Judged:
        projects = access.read_projects(backend.session_manager.base_dir)
        inactive = _inactive_accounts()
        return max((self._meet_row_judged(backend, row, projects, inactive)
                    for row in rows if row.get("session_id") == sid), default=Judged(access.NONE, False))

    def _meet_tell_access(self, backend, sid: str) -> None:
        manager = backend.session_manager
        gone = bool(_MEET_SESSION_RE.match(sid)) and not (Path(manager.base_dir) / sid).is_dir()
        rows = [row for row in manager.list_trash() if row.get("session_id") == sid] if gone else []
        if rows and (not _ACCESS or self._meet_trash_judged(backend, rows, sid).level >= access.VIEW):
            self._err(HTTPStatus.GONE, "회의가 휴지통으로 옮겨졌습니다.")
            return
        session = self._meet_session(backend, sid)
        if session is None:
            return
        level = self._meet_access_level(backend, session)
        self._meet_write_bytes(HTTPStatus.OK, "application/json; charset=utf-8", json.dumps(
            {"ok": True, "session": {"session_id": session.session_id, "can_edit": level >= access.EDIT}}
        ).encode(), {"Cache-Control": "private, no-store"})

    def _meet_visible_rows(self, backend, rows: list, *, trashed: bool = False) -> list:
        if not _ACCESS:
            who = self._meet_identity()
            return [row for row in rows if not _pc_only_blocks(who, row.get("session_id"), row.get("backup_of"))]
        need = access.MANAGE if trashed else access.VIEW
        projects = access.read_projects(backend.session_manager.base_dir)
        inactive = _inactive_accounts()
        return [row for row in rows if self._meet_row_judged(backend, row, projects, inactive).level >= need]

    def _meet_developer(self) -> bool:
        return _DEVELOPER and (not _ACCESS or self._meet_is_admin())

    def _meet_guest(self) -> bool:
        return _ACCESS and access.GUEST_GROUP in (self._meet_identity().get("groups") or ())

    def _meet_is_admin(self) -> bool:
        return not self._meet_guest() and _in_admin_group(self._meet_identity())

    def _meet_may_back_up(self) -> bool:
        if not _ACCESS:
            return True
        return self._meet_is_admin() and self._meet_identity().get("id") not in _inactive_accounts()

    def _meet_may_set_choices(self) -> bool:
        return self._meet_is_admin()

    def _meet_path_refusal(self) -> str:
        return "접근 권한을 적용한 설치에서는 서버의 파일 경로를 자료로 넣을 수 없습니다." if _ACCESS else ""

    def _meet_may_confirm(self, level: int) -> bool:
        return level >= access.MANAGE or (level >= access.VIEW and self._meet_is_admin())

    def _meet_guest_may(self, session, route: str) -> bool:
        return self._meet_guest() and not self._meet_blocked_by_pc_policy(session) and access.guest_may_write(
            self._meet_identity(), session.owner, "POST", route, self._meet_audio_pending(session), session.prepared_by)

    def _meet_guest_may_discard(self, backend, session) -> bool:
        return self._meet_guest_may(session, "discard") \
            and not self._meet_project_standing(backend, _judged_meeting(session))

    def _meet_guest_owns(self, row_owner) -> bool:
        return self._meet_guest() and bool(row_owner) and row_owner == self._meet_identity().get("id")

    @staticmethod
    def _meet_audio_pending(session) -> bool:
        return session.status in ("recording", "preparing") or session.late_chunk_recovery_open() \
            or any(session.can_fill_audio_gap(seq) for seq in (*session.audio_gap_ack.get("missing", []),
                                                               *session.audio_gap_ack.get("damaged", [])))

    def _meet_audit(self, backend, session_id: str, result: str, *, once: bool = False) -> None:
        """Log an access decision. A full disk must not stop the meeting work itself."""
        if not _ACCESS:
            return
        parsed = urlparse(self.path)
        action = parsed.path.removeprefix("/api/meetings/")
        query = parse_qs(parsed.query)
        detail = {}
        if action in ("attachment", "photo"):
            action += {"POST": "/upload", "DELETE": "/delete"}.get(self.command, "/download")
            name = next((query[key][0] for key in ("attachment_id", "photo", "filename") if key in query), "")
            if name:
                detail["file"] = hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:12]
        elif action == "minutes/share-brief" and self.command == "POST":
            action = "minutes/share-brief/save"
        version = (query.get("version") or [""])[0]
        if version:
            detail["version"] = version[:20]
        actor = self._meet_identity().get("id", "")
        key = (str(backend.session_manager.base_dir), actor, action, session_id, *detail.values())
        if once and time.monotonic() - _AUDIT_SEEN.get(key, float("-inf")) < _AUDIT_WINDOW_SEC:
            return
        try:
            access.audit(backend.session_manager.base_dir, actor, action, session_id, result, **detail)
            if once:
                if len(_AUDIT_SEEN) >= 10000:
                    _AUDIT_SEEN.clear()
                _AUDIT_SEEN[key] = time.monotonic()
        except OSError:
            _LOG.warning("access audit not saved", exc_info=True)

    def _meet_record_shared_or_refuse(self, backend, session_id: str, action: str) -> bool:
        try:
            access.audit(backend.session_manager.base_dir, self._meet_identity()["id"], action, session_id,
                         "allowed", via="shared")
        except OSError:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "기록을 남기지 못해 진행하지 않았습니다. 운영자에게 문의해 주세요.")
            return False
        return True

    def _meet_kept_out(self, backend, project_source, project_id, started_at) -> str:
        target = access.fixed_project(project_source, project_id)
        if not _ACCESS or not target:
            return ""
        return access.kept_out_of_project(self._meet_identity(), access.read_projects(backend.session_manager.base_dir),
                                          target, started_at)

    def _meet_deny_project_change(self, backend, session, info: dict) -> bool:
        if not _ACCESS:
            return False

        now = (getattr(session, "project_source", ""), getattr(session, "project_id", ""))
        target = access.fixed_project(info.get("project_source", now[0]), info.get("project_id", now[1]))
        if access.fixed_project(*now) == target:
            return False
        level, shared = self._meet_judged(backend, session)
        if level >= access.MANAGE and not shared and (not target or self._meet_member_of(backend, target)):
            return False
        self._meet_audit(backend, session.session_id, "denied")
        return True

    def _meet_member_of(self, backend, project_id: str) -> bool:
        project = access.project_of(access.read_projects(backend.session_manager.base_dir), "fixed", project_id)
        who = self._meet_identity()
        return project is not None and who.get("id") in project.members - project.removed \
            and access.GUEST_GROUP not in (who.get("groups") or ())

    @contextlib.contextmanager
    def _meet_wiki_refusal_hold(self, backend, session, info: dict, *, confirmed: bool = False):
        now = (getattr(session, "project_source", ""), getattr(session, "project_id", ""))
        source, project_id = info.get("project_source", now[0]), info.get("project_id", now[1])
        if not _ACCESS or (source, project_id) == now:
            yield ""
            return
        session_dir = Path(session.session_dir)
        with session._lock, publish.wiki_lock(session_dir) as held:
            refused = ""
            if not access.private_meeting(session_dir) and self._meet_private_after(session, source, project_id):
                refused = "wiki_busy" if not held else \
                    "wiki_published" if publish.wiki_may_have(session_dir) else ""
            if not refused and not confirmed and session.referenced_meetings:
                before = self._meet_audience(backend, session)
                try:
                    after = self._meet_moved_audience(session, before, source, project_id)
                    refused = "" if access.covers(before, after) else "new_viewers"
                except (OSError, ValueError, TypeError):
                    refused = "new_viewers"
            yield refused
            if not refused:
                session._save_metadata()

    @staticmethod
    def _meet_audience(backend, session) -> access.Audience:
        root = backend.session_manager.base_dir
        return access.Audience(_judged_fields(session), access.read_grants(root, session.session_id),
                               access.read_projects(root), access.inactive_accounts())

    @staticmethod
    def _meet_moved_audience(session, before: access.Audience, source: str, project_id: str) -> access.Audience:
        left = types.SimpleNamespace(project_history=list(session.project_history or []))
        project = access.fixed_project(session.project_source, session.project_id)
        if project != access.fixed_project(source, project_id):
            access.note_left_project(left, project, Path(session.session_dir).parent)
        return before._replace(meta={**before.meta, "project_source": source, "project_id": project_id,
                                     "project_history": left.project_history})

    @staticmethod
    def _meet_private_after(session, source: str, project_id: str) -> bool:
        session_dir = Path(session.session_dir)
        try:
            meta = json.loads(read_session_text(session_dir / "metadata.json", encoding="utf-8"))
            left = types.SimpleNamespace(project_history=list(session.project_history or []))
            before = access.fixed_project(session.project_source, session.project_id)
            if before != access.fixed_project(source, project_id):
                access.note_left_project(left, before, session_dir.parent)
            return access.private_meeting(session_dir, {
                **meta, "project_source": source, "project_id": project_id,
                "project_history": left.project_history})
        except (OSError, ValueError, TypeError):
            return True

    def _meet_strip_left_project(self, backend, session, info: dict) -> None:
        if not _ACCESS:
            return
        now = (getattr(session, "project_source", ""), getattr(session, "project_id", ""))
        target = access.fixed_project(info.get("project_source", now[0]), info.get("project_id", now[1]))
        project = access.project_of(access.read_projects(backend.session_manager.base_dir), "fixed", target)
        if target != access.fixed_project(*now) and project is not None \
                and self._meet_identity().get("id") in project.removed:
            for key in info_cas.PROJECT_KEYS:
                info.pop(key, None)

    def _meet_access_target(self, backend, asked, *, revoking: bool = False):
        """The meeting whose grants this request may read and change, or None once answered."""
        sid = self._meet_from_ref(backend, asked)
        session = self._meet_session(backend, sid, check_access=False, read_only=revoking, asked=asked)
        if session is None:
            return None
        if self._meet_is_admin() and access.unassigned_state(session.handed_to):
            self._meet_audit(backend, session.session_id, "denied")
            self._err(HTTPStatus.CONFLICT, "주인을 지정하지 않은 녹음에는 권한을 줄 수 없습니다. 주인을 먼저 지정해 주세요.")
            return None
        level = self._meet_access_level(backend, session)
        if not (self._meet_is_admin() or level >= access.MANAGE):
            manages_without_grants = self._meet_judged(backend, session, grants=[]).level >= access.MANAGE
            if manages_without_grants and access.read_grants(
                    backend.session_manager.base_dir, session.session_id) is None:
                self._err(HTTPStatus.SERVICE_UNAVAILABLE, "권한 파일을 읽지 못했습니다. 운영자에게 문의해 주세요.")
                return None
            self._meet_audit(backend, sid, "denied")
            if level < access.VIEW:
                self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
            else:
                self._err(HTTPStatus.FORBIDDEN, "이 회의에서 이 작업을 할 권한이 없습니다.")
            return None
        return session

    def _meet_from_ref(self, backend, sid):
        if not (isinstance(sid, str) and sid.startswith(_HIDDEN_PREFIX) and self._meet_is_admin()):
            return sid
        rows = backend.session_manager.list_sessions(include_chunk_index=False)
        return next((row["session_id"] for row in rows if _hidden_ref(row["session_id"]) == sid), sid)

    def _meet_viewable_ids(self, backend, rows: list) -> set:
        trash = backend.session_manager.list_trash()
        return {str(row.get("session_id")) for row in self._meet_visible_rows(backend, rows)
                + self._meet_visible_rows(backend, trash, trashed=True)}

    def _handle_meet_access_view(self, params: dict) -> None:
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        sid = (params.get("session_id") or [""])[0]
        def preparer(prepared_by) -> dict | None:
            if not (prepared_by or {}).get("id"):
                return None
            return {"id": prepared_by["id"], "name": prepared_by.get("name") or ""}

        if not sid and self._meet_is_admin():
            rows = backend.session_manager.list_sessions(include_chunk_index=False)
            viewable = self._meet_viewable_ids(backend, rows)
            self._write_json(HTTPStatus.OK, {"ok": True, "me": self._meet_identity()["id"], "meetings": [
                {**{key: row.get(key) for key in ("owner", "owner_name", "created_at")},
                 "session_id": _listed_id(row["session_id"], viewable),
                 "ref": _hidden_ref(row["session_id"]),
                 "prepared_by": preparer(row.get("handed_to")) or preparer(row.get("prepared_by"))}
                for row in rows]})
            return
        session = self._meet_access_target(backend, sid)
        if session is None:
            return
        root = backend.session_manager.base_dir
        meeting = _judged_meeting(session)
        grants = access.read_grants(root, meeting.session_id) or []
        projects = access.read_projects(root)
        facts = access.judged_facts(_judged_fields(meeting), grants, projects, _inactive_accounts())
        me = self._meet_identity()["id"]

        try:
            accounts = {a.get("id"): a for a in (_PEOPLE() if _PEOPLE is not None else ())}
        except Exception:
            _LOG.warning("accounts unknown; old grants not marked", exc_info=True)
            accounts = {}
        accounts[me] = self._meet_identity()

        def ineffective(grant) -> bool:
            if not isinstance(grant, dict) or grant.get("role") not in access.ROLES:
                return False
            if "group" in grant:
                return True
            user = grant.get("user")
            account = accounts.get(user)
            if account is None or _in_admin_group(account):
                return False
            return access.level({"id": user}, meeting.owner, meeting.prepared_by, grants, **facts) == access.NONE

        self._write_json(HTTPStatus.OK, {
            "ok": True, "me": me, "session_id": sid, "owner": session.owner,
            "owner_name": session.owner_name or _account_names().get(session.owner) or "",
            "prepared_by": preparer(session.handed_to) or preparer(session.prepared_by),
            "private": not access.in_project(meeting.project_source, meeting.project_id),
            "grants": [{**grant, "ineffective": True} if ineffective(grant) else grant
                       for grant in _named_grants(grants)]})

    def _handle_meet_access_change(self) -> None:
        """{session_id, user | group, role: "viewer" | "editor" | null, listen?: bool, confirm_viewers?: bool};
        null revokes. {session_id, user, role: "outside", version, days} shares with someone outside the
        project; days 0 stops sharing."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body and body.keys() - {"session_id", "user", "group", "role", "listen", "version", "days", "confirm_viewers"}:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        if body and body.get("role") == "outside":
            self._handle_meet_share_change(backend, body)
            return
        if body and body.keys() & {"version", "days"}:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        kinds = [kind for kind in ("user", "group") if body and kind in body]
        subject = body[kinds[0]] if len(kinds) == 1 else None
        role = body.get("role") if body else None
        listen = body.get("listen", False) if body else False
        if (not isinstance(subject, str) or not 0 < len(subject) <= 200 or "role" not in body
                or any("\ud800" <= ch <= "\udfff" for ch in subject)
                or not (role is None or isinstance(role, str) and role in access.ROLES)
                or not isinstance(listen, bool)):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        asked = body.get("session_id")
        session = self._meet_access_target(backend, asked, revoking=role is None)
        if session is None:
            return
        root = backend.session_manager.base_dir
        actor = self._meet_identity()["id"]
        event = {"subject": {kinds[0]: subject}, "role": role}
        if listen and role == "viewer":
            event["listen"] = True
        action = "access/revoke" if role is None else "access/grant"
        preparer = (session.prepared_by or {}).get("id")
        stored = role
        if role is None and kinds[0] == "user" and preparer and subject == session.owner != preparer:
            stored = "none"
        projects = access.read_projects(root)
        project = access.project_of(projects, session.project_source, session.project_id)
        if role is None and kinds[0] == "user" and project is not None and not project.readable:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE,
                      "프로젝트 구성원을 확인하지 못해 권한을 거두지 않았습니다. 운영자에게 문의해 주세요.")
            return
        member = kinds[0] == "user" and project is not None and subject in project.members
        held = [g.get("role") for g in access.read_grants(root, session.session_id) or []
                if isinstance(g, dict) and g.get(kinds[0]) == subject]
        if kinds[0] == "user":
            if role is not None and (project is not None and subject in project.removed
                                     or subject in (access.out_of_past(projects, session.project_history) or ())):
                self._meet_audit(backend, session.session_id, "denied")
                self._err(HTTPStatus.FORBIDDEN, "프로젝트에서 빠져 있는 사람에게는 권한을 줄 수 없습니다. 프로젝트에 다시 넣어 주세요.")
                return
            if role is None and held == ["outside"]:
                stored = None
            elif role is None and (member or session.metadata_damaged):
                stored = "none"
        if role is not None and not (kinds[0] == "user" and (
                subject == actor and self._meet_is_admin() or member or subject in (session.owner, preparer)
                or "none" in held)):
            self._meet_audit(backend, session.session_id, "denied")
            self._err(HTTPStatus.FORBIDDEN,
                      "프로젝트 밖 사람에게는 「회의록만 보기」로 공유해 주세요. 편집은 프로젝트 구성원이 할 수 있습니다.")
            return
        shared = self._meet_judged(backend, session).shared
        if stored == "none" and not self._meet_is_admin() and shared and member:
            self._meet_audit(backend, session.session_id, "denied")
            self._err(HTTPStatus.FORBIDDEN, "함께 관리하는 회의에서는 프로젝트 구성원을 막을 수 없습니다. 서버 관리자에게 요청해 주세요.")
            return
        if shared:
            event["via"] = "shared"
        with session._lock:
            if role is not None and body.get("confirm_viewers") is not True and session.referenced_meetings:
                before = self._meet_audience(backend, session)
                if before.grants is not None and not access.covers(before, before._replace(
                        grants=access.with_grant(before.grants, kinds[0], subject, role))):
                    self._write_json(HTTPStatus.CONFLICT, {
                        "ok": False, "block": "new_viewers", "session_id": asked,
                        "error": _WIKI_SAVE_REFUSALS["new_viewers"]})
                    return
            self._meet_save_grant(root, session, actor, action, event, asked, (kinds[0], subject, stored, listen))

    def _meet_save_grant(self, root, session, actor: str, action: str, event: dict, asked, grant: tuple) -> None:
        unsaved = "권한을 저장하지 못했습니다. 운영자에게 문의해 주세요."
        try:
            access.audit(root, actor, action, session.session_id, "allowed", **event)
        except OSError:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, unsaved)
            return
        try:
            grants = access.set_grant(root, session.session_id, *grant)
        except (OSError, ValueError, RecursionError):
            try:
                access.audit(root, actor, action, session.session_id, "failed", **event)
            except OSError:
                _LOG.warning("access audit not saved", exc_info=True)
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, unsaved)
            return
        self._write_json(HTTPStatus.OK, {"ok": True, "session_id": asked, "grants": _named_grants(grants)})

    def _handle_meet_share_change(self, backend, body: dict) -> None:
        subject, days, version = body.get("user"), body.get("days"), body.get("version")
        if (not isinstance(subject, str) or not 0 < len(subject) <= 200 or "group" in body or "listen" in body
                or any("\ud800" <= ch <= "\udfff" for ch in subject)
                or type(days) is not int or days not in (0, *_SHARE_DAYS)
                or (days and (type(version) is not int or version < 1))):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        asked = body.get("session_id")
        session = self._meet_access_target(backend, asked, revoking=not days)
        if session is None:
            return
        root = backend.session_manager.base_dir
        share, detail = None, {"subject": {"user": subject}, "role": "outside"}
        if days:
            share = self._meet_new_share(backend, session, subject, version, days)
            if share is None:
                return
            detail.update(version=str(version), sha256=share["sha256"])
        with session._lock:
            if days and body.get("confirm_viewers") is not True and session.referenced_meetings:
                self._write_json(HTTPStatus.CONFLICT, {
                    "ok": False, "block": "new_viewers", "session_id": asked,
                    "error": _WIKI_SAVE_REFUSALS["new_viewers"]})
                return
            action = "access/grant" if days else "access/revoke"
            actor = self._meet_identity()["id"]
            unsaved = "권한을 저장하지 못했습니다. 운영자에게 문의해 주세요."
            try:
                access.audit(root, actor, action, session.session_id, "allowed", **detail)
            except OSError:
                self._err(HTTPStatus.SERVICE_UNAVAILABLE, unsaved)
                return
            try:
                grants = access.set_share(root, session.session_id, subject, share)
            except (access.ShareRefused, OSError, ValueError, RecursionError) as exc:
                try:
                    access.audit(root, actor, action, session.session_id, "failed", **detail)
                except OSError:
                    _LOG.warning("access audit not saved", exc_info=True)
                if isinstance(exc, access.ShareRefused):
                    self._meet_refuse_share_over(public_error(exc))
                else:
                    self._err(HTTPStatus.SERVICE_UNAVAILABLE, unsaved)
                return
            self._write_json(HTTPStatus.OK, {"ok": True, "session_id": asked, "grants": _named_grants(grants)})

    def _meet_refuse_share_over(self, held: str) -> None:
        self._err(HTTPStatus.CONFLICT,
                  "차단한 사람입니다. 차단을 푼 뒤 다시 시도해 주세요." if held == "none" else
                  "이 사람에게 다른 권한이 있습니다. 그 권한을 삭제한 뒤 공유해 주세요.")

    def _meet_new_share(self, backend, session, subject: str, version: int, days: int) -> dict | None:
        root = backend.session_manager.base_dir
        if not self._meet_may_confirm(self._meet_access_level(backend, session)):
            self._meet_audit(backend, session.session_id, "denied")
            self._err(HTTPStatus.FORBIDDEN, "이 회의에서 이 작업을 할 권한이 없습니다.")
            return None
        meeting = _judged_meeting(session)
        grants = access.read_grants(root, meeting.session_id)
        projects = access.read_projects(root)
        if grants is None or projects is None:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "권한 파일을 읽지 못했습니다. 운영자에게 문의해 주세요.")
            return None
        if any(isinstance(g, dict) and g.get("user") == subject and g.get("role") == "none" for g in grants):
            self._meet_refuse_share_over("none")
            return None
        if not access.in_project(meeting.project_source, meeting.project_id):
            self._err(HTTPStatus.CONFLICT, "비공개 회의는 공유할 수 없습니다. 회의 정보에서 프로젝트를 고른 뒤 공유해 주세요.")
            return None
        facts = access.judged_facts(_judged_fields(meeting), grants, projects, _inactive_accounts())
        project = facts["project"]
        if project is None:
            self._err(HTTPStatus.CONFLICT, "프로젝트에 구성원을 넣은 뒤 공유해 주세요.")
            return None
        if subject in project.removed or subject in (facts["past_out"] or ()):
            self._meet_audit(backend, session.session_id, "denied")
            self._err(HTTPStatus.FORBIDDEN, "프로젝트에서 빠져 있는 사람에게는 권한을 줄 수 없습니다. 프로젝트에 다시 넣어 주세요.")
            return None
        if access.level({"id": subject}, meeting.owner, meeting.prepared_by, grants, **facts) > access.NONE:
            self._err(HTTPStatus.BAD_REQUEST, "이미 볼 수 있는 사람입니다.")
            return None
        account = next((a for a in (_PEOPLE() if _PEOPLE is not None else ()) if a.get("id") == subject), None)
        if subject in _inactive_accounts() or account is not None and (
                account.get("status") != "active" or access.GUEST_GROUP in (account.get("groups") or ())):
            self._err(HTTPStatus.BAD_REQUEST, "게스트나 정지·삭제한 계정에는 공유할 수 없습니다.")
            return None
        current, target = self._meet_minutes_target(backend, session, "current")
        if target is None or current != version:
            self._err(HTTPStatus.CONFLICT, "회의록이 바뀌었습니다. 최신 판본을 확인한 뒤 다시 공유해 주세요.")
            return None
        try:
            body = read_session_bytes(target)
        except OSError:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "회의록을 읽지 못했습니다. 잠시 뒤 다시 시도해 주세요.")
            return None
        return {"version": version, "sha256": hashlib.sha256(body).hexdigest(), "title": session.display_title(),
                "until": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")}

    def _meet_open_shares(self, backend):
        who = self._meet_identity()
        root = backend.session_manager.base_dir
        projects = access.read_projects(root)
        inactive = _inactive_accounts()
        for row in backend.session_manager.list_sessions(include_chunk_index=False):
            sid = str(row.get("session_id") or "")
            grants = access.read_grants(root, sid)
            if not any(isinstance(g, dict) and g.get("user") == who["id"] and g.get("role") == "outside"
                       for g in grants or []) or row.get("backup_of") or _pc_only_blocks(who, sid):
                continue
            facts = access.judged_facts(row, grants, projects, inactive)
            share = access.outside_share(who, grants, project=facts["project"], past_out=facts["past_out"],
                                         inactive=inactive, handed_to=facts["handed_to"],
                                         now=datetime.now(timezone.utc))
            if share is not None:
                yield sid, share

    def _handle_meet_shared(self, params: dict) -> None:
        """Without `ref`, what is shared with the caller; with it, that one pinned version's text."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        ref = (params.get("ref") or [""])[0]

        def reply(payload: dict) -> None:
            payload = _redact_server_written_values(payload, _roots_to_redact_longest_first())
            self._meet_write_bytes(HTTPStatus.OK, "application/json; charset=utf-8",
                                   json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                   {"Cache-Control": "private, no-store"})

        if not ref:
            shares = [{"ref": _hidden_ref(sid), "title": str(share.get("title") or ""), "until": share["until"]}
                      for sid, share in self._meet_open_shares(backend)]
            reply({"ok": True, "shares": shares})
            return
        for sid, share in self._meet_open_shares(backend):
            if _hidden_ref(sid) != ref:
                continue
            session = backend.session_manager.get_session(sid)
            if session is None or self._meet_blocked_by_pc_policy(session):
                break
            _, target = self._meet_minutes_target(backend, session, str(share["version"]))
            try:
                body = read_session_bytes(target) if target is not None else None
                if body is None or hashlib.sha256(body).hexdigest() != share["sha256"]:
                    break
                text = without_recording_status(body.decode("utf-8"))
                safe_html = meet_security.sanitize_html(meet_markdown_render.render(text).html)
            except Exception:
                _LOG.warning("shared minutes not shown: %s", sid, exc_info=True)
                break
            self._meet_audit(backend, sid, "allowed")
            reply({"ok": True, "title": str(share.get("title") or ""), "until": share["until"], "html": safe_html})
            return
        self._err(HTTPStatus.NOT_FOUND, _SHARE_GONE)

    def _handle_meet_access_audit(self, params: dict) -> None:
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        if not self._meet_is_admin():
            self._err(HTTPStatus.FORBIDDEN, "권한 사용 기록은 관리자만 볼 수 있습니다.")
            return
        month = (params.get("month") or [f"{datetime.now(timezone.utc):%Y-%m}"])[0]
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        events, truncated = access.read_audit(backend.session_manager.base_dir, month)
        names = _account_names()
        viewable = self._meet_viewable_ids(backend, backend.session_manager.list_sessions(include_chunk_index=False))
        for event in events:
            sid = event.get("session_id")
            if sid and not str(event.get("action")).startswith("auth/"):
                event["session_id"] = _listed_id(str(sid), viewable)
            if names.get(event.get("actor")):
                event["actor_name"] = names[event["actor"]]
            subject = event.get("subject")
            if isinstance(subject, dict) and names.get(subject.get("user")):
                subject["name"] = names[subject["user"]]
        self._write_json(HTTPStatus.OK, {"ok": True, "month": month, "events": events, "truncated": truncated})

    def _meet_read_projects(self) -> dict | None:
        """The projects file, or None once answered."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return None
        data = access.read_projects(backend.session_manager.base_dir)
        if data is None:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "프로젝트 파일을 읽지 못했습니다. 운영자에게 문의해 주세요.")
        return data

    def _meet_listed_projects(self) -> list | None:
        try:
            return _host_list_projects()()
        except Exception:
            _LOG.warning("project list unavailable", exc_info=True)
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "사업 목록을 불러오지 못했습니다. 운영자에게 문의해 주세요.")
            return None

    def _meet_may_create_projects(self, data: dict) -> bool:
        who = self._meet_identity()
        if who.get("id") in _inactive_accounts() or access.GUEST_GROUP in (who.get("groups") or ()):
            return False
        return self._meet_is_admin() or who.get("id") in data.get("creators", [])

    def _meet_may_manage_project(self, data: dict, project_id: str) -> bool:
        return access.can_manage_project(
            self._meet_identity(), data.get("projects", {}).get(project_id, {}), data.get("creators", []),
            admin=self._meet_is_admin(), inactive=_inactive_accounts())

    def _meet_refuse_projects(self) -> None:
        self._err(HTTPStatus.FORBIDDEN, "프로젝트를 관리할 권한이 없습니다.")

    def _handle_meet_project_manage(self) -> None:
        data = self._meet_read_projects()
        if data is None:
            return
        if not self._meet_may_create_projects(data):
            self._meet_refuse_projects()
            return
        try:
            listed = _host_list_projects()()
        except Exception:
            _LOG.warning("project list unavailable", exc_info=True)
            listed = []
        admin = self._meet_is_admin()
        accounts = None if _PEOPLE is None else list(_PEOPLE())
        names = {a["id"]: _shown_name(a) for a in accounts or ()}
        if admin:
            names = {a["id"]: " · ".join(filter(None, (a.get("name"), a.get("email")))) for a in accounts or ()}
        choices = None if accounts is None else [
            {"id": a["id"], "name": names[a["id"]]} for a in _member_choices(accounts)]
        counts: Counter = Counter()
        leads: Counter = Counter()
        orphan = str(data.get("orphan_owner") or "")
        who = self._meet_identity()
        for folder, meta in access.meetings(self._meet_backend_or_503().session_manager.base_dir):
            if meta is None:
                continue
            sid = folder.name.rsplit("__", 1)[0] if folder.parent.name == "_trash" else folder.name
            if _pc_only_blocks(who, sid, meta.get("session_id"), meta.get("backup_of")):
                continue
            pid = access.fixed_project(meta.get("project_source"), meta.get("project_id"))
            if pid:
                counts[pid] += 1
                leads[pid, access.lead_of(meta, orphan)] += 1
        labels = {pid: entry.get("label") or pid for pid, entry in data.get("projects", {}).items()}
        labels.update((ref["id"], ref["label"]) for ref in _app_projects(listed, data))
        projects = []
        for pid, label in labels.items():
            if not self._meet_may_manage_project(data, pid):
                continue
            members = data.get("projects", {}).get(pid, {}).get("members", [])
            # Without an account list an id may be an e-mail address.
            shown = [uid for uid in members if admin or accounts is not None or "@" not in uid]
            projects.append({
                "id": pid, "label": label, "meetings": counts[pid], "hidden": len(members) - len(shown),
                "members": [{"id": uid, "name": names.get(uid) or (uid if admin else _NAMELESS),
                             "meetings": leads[pid, uid]} for uid in shown]})
        creators = None
        if admin:
            creators = [{"id": uid, "name": names.get(uid) or uid} for uid in data.get("creators", [])]
        self._write_json(HTTPStatus.OK, {"ok": True, "me": self._meet_identity()["id"], "admin": admin,
                                         "projects": projects, "people": choices, "creators": creators})

    def _meet_text(self, body, key: str, limit: int = 200) -> str | None:
        value = (body or {}).get(key)
        if not isinstance(value, str) or not 0 < len(value.strip()) <= limit \
                or any("\ud800" <= ch <= "\udfff" for ch in value):
            return None
        return value.strip()

    def _meet_save_projects(self, action: str, change, **detail) -> bool:
        """Audit, then apply `change` to the projects file. False once answered. `change` raises
        _NotAllowed when the right to make it was lost while waiting."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return False
        root = backend.session_manager.base_dir
        actor = self._meet_identity()["id"]
        unsaved = "프로젝트를 저장하지 못했습니다. 운영자에게 문의해 주세요."
        try:
            access.audit(root, actor, action, "", "allowed", **detail)
        except OSError:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, unsaved)
            return False
        try:
            access.change_projects(root, change)
            return True
        except _NotAllowed:
            result, refuse = "denied", self._meet_refuse_projects
        except (OSError, ValueError, RecursionError):
            result, refuse = "failed", lambda: self._err(HTTPStatus.SERVICE_UNAVAILABLE, unsaved)
        try:
            access.audit(root, actor, action, "", result, **detail)
        except OSError:
            _LOG.warning("access audit not saved", exc_info=True)
        refuse()
        return False

    def _handle_meet_project_create(self) -> None:
        """{label}: a new project with no members."""
        body = self._meet_read_json()
        label = self._meet_text(body, "label", 80)
        data = self._meet_read_projects()
        if data is None:
            return
        if not self._meet_may_create_projects(data):
            self._meet_refuse_projects()
            return
        if label is None:
            self._err(HTTPStatus.BAD_REQUEST, "프로젝트 이름을 80자 안으로 적어 주세요.")
            return
        pid = f"app-{uuid.uuid4().hex[:12]}"

        def change(data: dict) -> None:
            if not self._meet_may_create_projects(data):
                raise _NotAllowed
            access.project_entry(data, pid).update(label=label, created_by=self._meet_identity()["id"])

        if self._meet_save_projects("project/create", change, project=pid):
            self._write_json(HTTPStatus.OK, {"ok": True, "id": pid})

    def _handle_meet_project_member(self) -> None:
        """{project_id, user, member: bool}."""
        body = self._meet_read_json()
        pid, uid = self._meet_text(body, "project_id"), self._meet_text(body, "user")
        member = (body or {}).get("member")
        data = self._meet_read_projects()
        if data is None:
            return
        if not (self._meet_may_create_projects(data) and self._meet_may_manage_project(data, pid)):
            self._meet_refuse_projects()
            return
        if pid is None or uid is None or not isinstance(member, bool):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        if member or pid not in data.get("projects", {}):
            listed = self._meet_listed_projects()
            if listed is None:
                return
            if pid not in {p["id"] for p in _app_projects(listed, data)}:
                self._err(HTTPStatus.NOT_FOUND, "프로젝트를 찾을 수 없습니다.")
                return
        if member and not self._meet_may_add(uid):
            return
        root = self._meet_backend_or_503().session_manager.base_dir

        def change(data: dict) -> None:
            if not self._meet_may_manage_project(data, pid):
                raise _NotAllowed
            entry = access.project_entry(data, pid)
            if member:
                access.add_member(entry, uid)
            else:
                access.remove_member(root, pid, entry, uid)

        action = "project/member/add" if member else "project/member/remove"
        if self._meet_save_projects(action, change, project=pid, subject={"user": uid}):
            self._write_json(HTTPStatus.OK, {"ok": True})

    def _meet_may_add(self, uid: str) -> bool:
        admin = self._meet_is_admin()
        if _PEOPLE is None:
            if admin:
                return True
        else:
            accounts = list(_PEOPLE())
            if admin:
                if any(a["id"] == uid and a.get("status") != "deleted"
                       and access.GUEST_GROUP not in (a.get("groups") or ()) for a in accounts):
                    return True
                self._err(HTTPStatus.BAD_REQUEST, "게스트, 삭제한 계정, 없는 계정은 넣을 수 없습니다.")
                return False
            if uid in _pickable_ids(accounts):
                return True
        self._err(HTTPStatus.BAD_REQUEST, "이 사람은 서버 관리자에게 넣어 달라고 하세요.")
        return False

    def _handle_meet_project_creator(self) -> None:
        """{user, creator: bool}: who besides admins may create projects."""
        body = self._meet_read_json()
        uid = self._meet_text(body, "user")
        creator = (body or {}).get("creator")
        if not self._meet_is_admin():
            self._meet_refuse_projects()
            return
        if uid is None or not isinstance(creator, bool):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        if creator and not self._meet_may_add(uid):
            return

        def change(data: dict) -> None:
            data["creators"] = [other for other in data["creators"] if other != uid] + ([uid] if creator else [])

        action = "project/creator/add" if creator else "project/creator/remove"
        if self._meet_save_projects(action, change, subject={"user": uid}):
            self._write_json(HTTPStatus.OK, {"ok": True})

    def _meet_needs_approval(self, backend, session, version: int, sha256: str) -> dict | None:
        """The refusal for a version that may not be confirmed or published yet, or None."""
        if not (_ACCESS and _APPROVERS):
            return None
        found = approval.state(backend.session_manager.base_dir, session.session_id, version, sha256)
        if found == "approved":
            return None
        return {"ok": False, "block": "approval-required", "approval": found, "version": version,
                "sha256": sha256, "error": (
                    "이 판본은 반려됐습니다. 고친 뒤 승인을 받으세요." if found == "rejected"
                    else "승인 담당자의 승인을 받은 뒤 진행하세요.")}

    def _meet_may_decide(self, backend, session) -> bool:
        """An approver who neither recorded, prepared nor wrote into the meeting."""
        who = self._meet_identity()
        if _APPROVERS.isdisjoint(who.get("groups") or ()):
            return False
        if who["id"] in (session.owner, (session.prepared_by or {}).get("id")):
            return False
        try:
            return who["id"] not in approval.load(backend.session_manager.base_dir, session.session_id)["authors"]
        except (OSError, ValueError, RecursionError):
            return False

    def _meet_approval_target(self, backend, sid, version):
        """(session, version number, sha256 of its minutes), or None once answered."""
        session = self._meet_session(backend, sid, check_access=False)
        if session is None:
            return None
        if self._meet_access_level(backend, session) < access.VIEW:
            self._meet_audit(backend, sid, "denied")
            self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
            return None
        vnum, target = self._meet_minutes_target(backend, session, version)
        if target is None:
            self._err(HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND,
                      "판본 번호가 올바르지 않습니다." if vnum == -1 else "작성된 회의록이 아직 없습니다.")
            return None
        try:
            return session, vnum, hashlib.sha256(read_session_bytes(target)).hexdigest()
        except OSError:
            self._err(HTTPStatus.NOT_FOUND, "작성된 회의록이 아직 없습니다.")
            return None

    def _handle_meet_approval_view(self, params: dict) -> None:
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        found = self._meet_approval_target(backend, (params.get("session_id") or [""])[0],
                                           (params.get("version") or ["current"])[0])
        if found is None:
            return
        session, vnum, sha256 = found
        try:
            decisions = approval.load(backend.session_manager.base_dir, session.session_id)["decisions"]
        except (OSError, ValueError, RecursionError):
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "승인 기록을 읽지 못했습니다. 운영자에게 문의해 주세요.")
            return
        names = _account_names()
        self._write_json(HTTPStatus.OK, {
            "ok": True, "session_id": session.session_id, "version": vnum, "sha256": sha256,
            "required": bool(_APPROVERS),
            "state": approval.state(backend.session_manager.base_dir, session.session_id, vnum, sha256),
            "can_decide": self._meet_may_decide(backend, session),
            "decisions": [_shown_decision(d, names) for d in decisions
                          if isinstance(d, dict) and d.get("version") == vnum]})

    def _handle_meet_approval_decide(self) -> None:
        """{session_id, version, sha256, decision: "approved" | "rejected", reason?}."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        decision = body.get("decision") if body else None
        reason = body.get("reason", "") if body else None
        if (not isinstance(decision, str) or decision not in approval.DECISIONS
                or not isinstance(reason, str) or len(reason) > 500
                or (decision == "rejected" and not reason.strip())):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다. 반려할 때는 사유를 적어 주세요.")
            return
        found = self._meet_approval_target(backend, body.get("session_id"), body.get("version"))
        if found is None:
            return
        session, vnum, sha256 = found
        if not self._meet_may_decide(backend, session):
            self._meet_audit(backend, session.session_id, "denied")
            self._err(HTTPStatus.FORBIDDEN, "작성에 참여하지 않은 승인 담당자만 승인할 수 있습니다.")
            return
        if body.get("sha256") != sha256:
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": "changed", "sha256": sha256,
                "error": "요청한 판본이 바뀌었습니다. 판본을 다시 확인한 뒤 승인하세요."})
            return
        root = backend.session_manager.base_dir
        who = self._meet_identity()
        actor = who["id"]
        action = "approval/" + decision
        unsaved = "승인을 저장하지 못했습니다. 운영자에게 문의해 주세요."
        try:
            access.audit(root, actor, action, session.session_id, "allowed", version=vnum, sha256=sha256)
        except OSError:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, unsaved)
            return
        try:
            approval.decide(root, session.session_id, vnum, sha256, actor, decision, reason.strip(),
                            _shown_name(who))
        except (OSError, ValueError, RecursionError):
            try:
                access.audit(root, actor, action, session.session_id, "failed", version=vnum, sha256=sha256)
            except OSError:
                _LOG.warning("access audit not saved", exc_info=True)
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, unsaved)
            return
        self._write_json(HTTPStatus.OK, {"ok": True, "session_id": session.session_id, "version": vnum,
                                         "state": decision})

    def _meet_gated(self) -> bool:
        return _ACCESS or bool(self._meet_identity().get("kept_here"))

    def _meet_may_adopt(self, backend, sid: str) -> bool:
        if not _ACCESS:
            return not _pc_only_blocks(self._meet_identity(), sid)
        session = backend.session_manager.get_session_for_write(sid)
        if session is None:
            return False
        allowed = self._meet_access_level(backend, session) >= access.EDIT or (
            session.status == "preparing" and self._meet_guest_may(session, "start"))
        if not allowed:
            self._meet_audit(backend, sid, "denied")
        return allowed

    def _meet_search_sessions(self, backend, **query):
        """`search_sessions` over the meetings this request may see, so totals and pages hide the rest."""
        search = backend.session_manager.search_sessions
        who = self._meet_identity()
        if not _ACCESS and not who.get("kept_here"):
            return search(**query)
        if query.get("status") != "deleted" and not _ACCESS:
            return search(**query, visible=lambda session: not _pc_only_blocks(
                who, session.session_id, session.backup_of))
        if query.get("status") != "deleted":
            projects = access.read_projects(backend.session_manager.base_dir)
            inactive = _inactive_accounts()
            return search(**query, visible=lambda session: self._meet_row_judged(
                backend, {**_judged_fields(session), "backup_of": session.backup_of},
                projects, inactive).level >= access.VIEW)
        limit, offset = query["limit"], max(0, query["offset"])
        rows: list = []
        scanned = 0
        while True:
            page, total = search(**{**query, "limit": 200, "offset": scanned})
            rows += page
            scanned += len(page)
            if not page or scanned >= total:
                break
        visible = self._meet_visible_rows(backend, rows, trashed=True)
        return visible[offset:offset + max(1, min(limit or 30, 200))], len(visible)

    def _meet_device_principal(self) -> str:
        return hashlib.sha256(str(self._meet_identity().get("id") or "").encode()).hexdigest()

    def _meet_read_body(self, limit: int):
        self._meet_body_cut = False
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            return None
        if length < 0 or length > limit:
            return None
        try:
            data = self.rfile.read(length) if length else b""
        except OSError:
            self._meet_body_cut = True
            return None
        if len(data) < length:
            # 보내는 쪽 연결이 도중에 끊겨 본문이 덜 왔다. 받은 만큼을 완성본으로 저장하면
            # 녹음 뒷부분이 소리 없이 사라지고, 같은 표시로 다시 보내도 409로 막힌다
            self._meet_body_cut = True
            return None
        return data

    def _meet_spool_body(self, folder: Path, limit: int) -> tuple[Path, str] | None:
        """`_meet_read_body` into a file under `folder`: (path, sha256), or None as it would answer.

        The `.tmp` suffix lets the orphan sweep remove what a killed process left.
        """
        self._meet_body_cut = False
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            return None
        if length < 0 or length > limit:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid.uuid4().hex}.tmp"
        digest = hashlib.sha256()
        remaining = length
        try:
            with open_session_write(path, "wb") as target:
                while remaining:
                    try:
                        piece = self.rfile.read(min(remaining, 1024 * 1024))
                    except OSError:
                        piece = b""
                    if not piece:
                        self._meet_body_cut = True
                        break
                    target.write(piece)
                    digest.update(piece)
                    remaining -= len(piece)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        if remaining:
            path.unlink(missing_ok=True)
            return None
        return path, digest.hexdigest()

    def _meet_write_body_unread(self, too_large_error: str) -> None:
        """`_meet_read_body`가 None을 돌려준 이유대로 답한다: 도중에 끊김이면 408, 아니면 413.

        408은 화면이 「연결 문제」로 보고 같은 요청을 다시 보내는 번호다(`retryable`). 400이면
        거절로 보고 녹음 작업을 멈춘다."""
        if getattr(self, "_meet_body_cut", False):
            self._write_json(
                HTTPStatus.REQUEST_TIMEOUT,
                {"ok": False, "block": "body-incomplete", "retryable": True,
                 "error": "보내는 도중 연결이 끊겨 파일이 다 오지 않았습니다. 다시 올려 주세요."},
            )
            return
        self._write_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": too_large_error})

    def _meet_read_json(self, limit: int | None = None):
        if limit is None:
            # Keep the no-argument hook for non-HTTP hosts (gap-stop wire),
            # and choose per request without leaving a limit on the handler.
            is_stop = getattr(self, "command", None) == "POST" and \
                urlparse(getattr(self, "path", "")).path == "/api/meetings/stop"
            limit = _MEET_STOP_JSON_BODY_MAX if is_stop else _MEET_JSON_BODY_MAX
        raw = self._meet_read_body(limit)
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _meet_backend_session(self, params: dict):
        """(backend, session) for a GET by session_id; session is None once an error is written."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return None, None
        return backend, self._meet_session(backend, (params.get("session_id") or [""])[0])

    def _meet_own_standing(self, backend, session, *, own: bool = True) -> str:
        who = self._meet_identity()
        uid = who.get("id")
        if not _ACCESS or not uid or (own and session.owner != uid) or uid in _inactive_accounts() \
                or access.GUEST_GROUP in (who.get("groups") or ()):
            return ""
        meeting = _judged_meeting(session)
        if access.read_grants(backend.session_manager.base_dir, meeting.session_id) is None:
            return "unknown"
        return self._meet_project_standing(backend, meeting)

    def _meet_project_standing(self, backend, meeting) -> str:
        uid = self._meet_identity().get("id")
        projects = access.read_projects(backend.session_manager.base_dir)
        project = access.project_of(projects, meeting.project_source, meeting.project_id)
        past = access.out_of_past(projects, meeting.project_history)
        if past is None or (project is not None and not project.readable):
            return "unknown"
        return "removed" if uid in past or (project is not None and uid in project.removed) else ""

    def _meet_backup_standing(self, backend, body: dict) -> str:
        sid = body.get("backup_of")
        if body.get("relay") != "cloud" or not isinstance(sid, str) or not _MEET_SESSION_RE.match(sid):
            return ""
        from realminute.recording import SessionDamagedError
        try:
            meeting = backend.session_manager.get_session_for_write(sid)
        except SessionDamagedError:
            return ""
        if meeting is None or self._meet_access_level(backend, meeting) >= access.VIEW:
            return ""
        return self._meet_own_standing(backend, meeting, own=False)

    def _meet_refuse_own(self, standing: str) -> None:
        if standing == "unknown":
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False, "block": "access-unknown", "retryable": True,
                "error": "권한을 확인하지 못했습니다. 녹음은 기기에 두고 잠시 뒤 다시 보냅니다."})
            return
        self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "block": "project-removed", "error": _REMOVED_NOTICE})

    def _meet_answer_blind(self) -> None:
        write = self._write_json
        self._write_json = lambda status, payload, **kw: write(status, _blind_reply(payload), **kw)

    def _meet_session(self, backend, sid: str, *, check_access: bool = True, read_only: bool = False,
                      asked: str | None = None):
        if not isinstance(sid, str) or not _MEET_SESSION_RE.match(sid):
            self._err(HTTPStatus.BAD_REQUEST, "세션 식별자가 올바르지 않습니다.")
            return None
        if _pc_only_blocks(self._meet_identity(), sid):
            self._meet_audit(backend, sid, "denied")
            self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
            return None
        from realminute.recording import SessionDamagedError
        mgr = backend.session_manager
        try:
            if read_only or self.command in ("GET", "HEAD"):
                session = mgr.get_session(sid)
            else:
                session = mgr.get_session_for_write(sid)
            from realminute.recording import backups
            if session is None and self.command == "POST" and urlparse(self.path).path in backups.ROUTES:
                session = backups.find(backend, sid)  # 예비 녹음(#314)은 녹음 경로에서만 찾는다
        except SessionDamagedError as exc:
            self._write_json(HTTPStatus.CONFLICT, {**exc.reply, "session_id": asked or sid})
            return None
        if session is not None and self._meet_blocked_by_pc_policy(session):
            self._meet_audit(backend, sid, "denied")
            self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
            return None
        if not check_access:
            if session is None:
                self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
            return session
        level, shared = Judged(access.NONE, False) if session is None else self._meet_judged(backend, session)
        if session is not None and self._meet_guest():
            who = self._meet_identity()
            route = urlparse(self.path).path.removeprefix("/api/meetings/")
            if route == "/mobile/recording/stop":
                route = "stop"
            if access.guest_may_write(who, session.owner, self.command, route, self._meet_audio_pending(session),
                                      session.prepared_by) \
                    or (route == "hand" and self.command == "POST" and who.get("id") == session.owner):
                level = access.EDIT
            elif self.command == "POST" and route in access.GUEST_OPEN_ROUTES and who.get("id") == session.owner:
                self._meet_audit(backend, sid, "denied")
                self._meet_upload_stopped(session)
                return None
        if level < access.VIEW:
            writing = self.command not in ("GET", "HEAD")
            standing = self._meet_own_standing(backend, session) if session is not None and writing else ""
            route = urlparse(self.path).path
            if standing != "removed" or self.command != "POST" or route not in _ACCESS_OWN_INTAKE \
                    or (route in _ACCESS_WHILE_RECORDING and session.status != "recording"):
                if session is not None:
                    self._meet_audit(backend, sid, "denied")
                if standing:
                    self._meet_refuse_own(standing)
                else:
                    self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
                return None
            self._meet_answer_blind()
            level = access.EDIT
        if _ACCESS and self.command not in ("GET", "HEAD"):
            path = urlparse(self.path).path
            need = access.MANAGE if path in _ACCESS_MANAGE else access.EDIT
            as_admin = path in ("/api/meetings/minutes/confirm", "/api/meetings/wiki/withdraw")
            if level < need and not (as_admin and self._meet_may_confirm(level)):
                self._meet_audit(backend, sid, "denied")
                self._err(HTTPStatus.FORBIDDEN, "이 회의에서 이 작업을 할 권한이 없습니다.")
                return None
        if _ACCESS and self.command not in ("GET", "HEAD") and urlparse(self.path).path in _ACCESS_AUTHORING:
            try:
                approval.add_author(backend.session_manager.base_dir, session.finish_meeting().session_id,
                                    self._meet_identity()["id"])
            except (OSError, ValueError, RecursionError):
                if _APPROVERS:
                    self._err(HTTPStatus.SERVICE_UNAVAILABLE, "작성자를 기록하지 못했습니다. 운영자에게 문의해 주세요.")
                    return None
                _LOG.warning("meeting author not saved", exc_info=True)
        if _ACCESS:
            route = urlparse(self.path).path
            once = (route not in _ACCESS_LOGGED_EVERY_TIME if self.command in ("GET", "HEAD")
                    else route in _ACCESS_AUTOSAVE)
            if shared and self.command not in ("GET", "HEAD") and route in _ACCESS_MANAGE:
                if not self._meet_record_shared_or_refuse(backend, sid, route.removeprefix("/api/meetings/")):
                    return None
            elif route not in ("/api/meetings/audio", "/api/meetings/hand") and route not in _UNASSIGNED_RECEIVE:
                self._meet_audit(backend, sid, "allowed", once=once)
        return session

    @staticmethod
    def _meet_transcription_free(backend, session, *, reuse_transcript: bool,
                                 memo_only: bool, dry_run: bool, account_id: str | None = None) -> bool:
        """전사 subprocess를 타지 않는 회의록 요청인지 접수 시점에 판정한다 (#187).

        live + (메모만 작성 조건 충족 | 검증된 전사 재사용)이면 True → 작성
        차선. 판정이 흔들리면 False(전사 차선)로 둔다 — 실행 본체가 전사
        여부를 다시 확인하므로 결과는 같고 차선만 보수적이다.
        """
        if dry_run:
            return False
        try:
            if memo_only:
                from realminute.recording import session_has_memo_inputs
                audio_check = getattr(session, "audio_check", {}) or {}
                if audio_check.get("silent") and session_has_memo_inputs(session):
                    return True
            if reuse_transcript:
                checker = getattr(backend, "_verified_transcript_available", None)
                if callable(checker) and bool(checker(session, account_id=account_id)):
                    return True
        except Exception:
            return False
        return False

    @staticmethod
    def _meet_active_queue(backend, session_id: str) -> dict | None:
        """진행 중 작업의 대기 위치(목록 행·머리글 표시용). 없으면 None."""
        try:
            runner = getattr(backend, "job_runner", None)
            store = getattr(backend, "job_store", None)
            if runner is None or store is None or not hasattr(runner, "queue_info"):
                return None
            for phase in ("minutes", "ingest"):
                try:
                    rec = store.find_active(session_id, phase)
                except Exception:
                    rec = None
                if not isinstance(rec, dict):
                    continue
                try:
                    info = runner.queue_info(str(rec.get("job_id") or ""))
                except Exception:
                    info = None
                if info is None:
                    info = {"lane": "publish" if phase == "ingest" else "transcribe",
                            "position": 0, "depth": 0, "running": True}
                info = dict(info)
                info["job_id"] = rec.get("job_id")
                info["stage"] = rec.get("stage")
                info["phase"] = rec.get("phase")
                return info
        except Exception:
            return None
        return None

    def _meet_list_with_queue(self, backend, items: list) -> list:
        """목록 행에 진행 중 작업의 대기 위치를 붙인다. 없으면 None."""
        for item in items or []:
            if isinstance(item, dict) and item.get("session_id"):
                try:
                    item["queue"] = self._meet_active_queue(
                        backend, str(item["session_id"]))
                except Exception:
                    item["queue"] = None
                if (item.get("queue") or {}).get("phase") == "minutes" \
                        and item.get("status_bucket") == "failed":
                    if item.get("transcribe_status") == "unclear_retry_needed" \
                            or item.get("review_stage") == "unclear_retry_needed":
                        item["status_bucket"] = "active"
        return items

    @staticmethod
    def _meet_active_minutes_ids(backend) -> set:
        ids: set = set()
        try:
            sessions = getattr(getattr(backend, "session_manager", None), "sessions", {}) or {}
            store = getattr(backend, "job_store", None)
            if store is None:
                return ids
            for sid in list(sessions.keys()):
                try:
                    if store.find_active(str(sid), "minutes") is not None:
                        ids.add(str(sid))
                except Exception:
                    continue
        except Exception:
            return set()
        return ids

    def _meet_continue_download(self) -> bool:
        return True

    def _meet_send_file_range(self, path: Path, mime: str, status, start: int,
                              end: int, headers: dict, *, missing: str) -> None:
        length = end - start + 1
        try:
            f = open_session_file(path)
        except OSError:
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": missing})
            return
        with f:
            f.seek(start)
            if length <= _MEET_AUDIO_BLOCK:
                try:
                    data = f.read(length)
                except OSError:
                    self._write_json(HTTPStatus.NOT_FOUND,
                                     {"ok": False, "error": missing})
                    return
                self._meet_write_bytes(status, mime, data, headers)
                return
            try:
                self.send_response(int(status))
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(length))
                security = getattr(self, "_security_headers", None)
                if callable(security):  # the host's _write adds these; keep them on streamed replies too
                    security()
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command == "HEAD":
                    return
                remaining = length
                while remaining > 0:
                    block = f.read(min(_MEET_AUDIO_BLOCK, remaining))
                    if not block:
                        break
                    if not self._meet_continue_download():
                        self.close_connection = True
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True

    def _meet_within(self, backend, path: Path) -> Path | None:
        """허용 세션/판본 경로 안에 있는지 확인(벗어나면 None)."""
        try:
            base = Path(backend.recordings_dir).resolve()
            cand = Path(path).resolve()
        except OSError:
            return None
        named = Path(os.path.abspath(path))
        root = Path(os.path.abspath(backend.recordings_dir))
        if not cand.is_relative_to(base) or (
                named.is_relative_to(root) and cand.relative_to(base) != named.relative_to(root)):
            return None
        return cand

    def _meet_stored_input_mismatches(
        self, session, memo_text=None, speaker_mapping=None,
        memo_blocks=None, participants_text=None, after_store=False,
    ) -> list:
        """요청 내용 vs 서버 보관본 대조 (P1-4). 어긋난 필드명 목록.

        내용이 있는 요청인데 보관본이 존재하면서 다를 때만 어긋남으로 본다.
        보관본이 없으면 전사 접수가 저장하는 정상 경로이므로 막지 않는다.
        요청이 비웠거나 보내지 않은 필드는 건드리지 않는다.
        """
        mismatched: list = []

        def _read_text(path) -> Optional[str]:
            try:
                if path is not None and Path(path).is_file():
                    return read_session_text(Path(path), encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
            return None

        pairs = [
            ("자유 메모", memo_text, session.memo_raw_path),
            ("화자 매핑", speaker_mapping, session.speaker_mapping_path),
            ("참석자", participants_text, session.participants_raw_path),
        ]
        for label, wanted, path in pairs:
            if not wanted:
                continue
            try:
                exists = path is not None and Path(path).is_file()
            except (OSError, TypeError):
                exists = False
            if not exists:
                continue
            stored = _read_text(path)
            if stored is None or stored != wanted:
                mismatched.append(label)
        if memo_blocks:
            try:
                on_server = {line["id"]: line["token"] for line in memo_lines.read_lines(session)["memo_lines"]}
            except OSError:
                on_server = None

            def differs(block) -> bool:
                if block["id"] not in on_server:
                    return after_store
                return on_server[block["id"]] != memo_lines.token(block)

            if on_server is None or any(differs(block) for block in memo_blocks):
                mismatched.append("시간 메모")
        return mismatched

    def _meet_create_upload_session(self, backend, qs: dict, params: dict, upload_key: str = ""):
        """검증된 파라미터로 업로드 세션을 만든다 (예약·일반 공통).

        prepared_session_id가 준비 중 회의면 그 회의로 받는다(#228 C). 제목·정보·메모는 서버 것을 둔다."""
        title = params["title_snapshot"] or params["title"]
        who = self._meet_identity()
        prepared_sid = params["first"]("prepared_session_id")
        if prepared_sid and self._meet_may_adopt(backend, prepared_sid):
            adopted, _why = backend.session_manager.adopt_prepared(
                prepared_sid, recording_source="upload", mime_type=params["mime"],
                meeting_date=params["meeting_date"], time_zone=params["time_zone"],
                source_file_modified_at=params["file_modified_at"],
                speech_language=params["speech_language"], audience=params["audience"],
                profile=params["profile"], owner=who.get("id") or None, owner_name=who.get("name") or None)
            if adopted is not None:
                self._meet_audit(backend, adopted.session_id, "allowed")
                return adopted, ""
        project_source, project_id, notice = params["project_source"], params["project_id"], ""
        if kept_out := self._meet_kept_out(backend, project_source, project_id, None):
            project_source, project_id, notice = "etc", "", _KEPT_OUT_NOTICES[kept_out]
        session = self._meet_create_input(
            backend, upload_key=upload_key,
            title=title, project=params["project"], mime_type=params["mime"],
            title_source=("explicit" if title not in ("", "회의") else
                          "default" if title == "회의" else
                          "blank" if "title" in qs else "missing"),
            title_input=params["first"]("title"),
            title_ui_snapshot=params["first"]("title_ui_snapshot"),
            meeting_date=params["meeting_date"],
            profile=params["profile"], audience=params["audience"],
            project_source=project_source, project_id=project_id,
            venue=params["venue"],
            agenda=params["agenda"], meeting_purpose=params["meeting_purpose"],
            author_model=params["author_model"],
            speech_language=params["speech_language"],
            recording_source="upload",
            owner=who.get("id") or None,
            owner_name=who.get("name") or None,
            source_file_modified_at=params["file_modified_at"],
            time_zone=params["time_zone"],
        )
        return session, notice

    def _meet_upload_key_valid(self, value) -> Optional[str]:
        """클라이언트 업로드 키 검증. 접수 시도별 불투명 문자열이다."""
        if not isinstance(value, str):
            return None
        v = value.strip()
        if not (1 <= len(v) <= 200):
            return None
        if any(c in v for c in ("/", "\\", "\x00")):
            return None
        return v

    def _meet_upload_new_params(self, qs: dict):
        """새 업로드 세션 파라미터 검증. (params dict, None) 또는 (None, 응답)."""
        first = lambda k: (qs.get(k) or [""])[0]  # noqa: E731
        title = self._meet_clean_text(first("title"), 200)
        title_snapshot = self._meet_clean_text(first("title_ui_snapshot"), 200)
        project = self._meet_clean_text(first("project"), 200)
        project_source = self._meet_clean_project_source(first("project_source"))
        project_id = self._meet_clean_project_id(first("project_id"))
        from realminute.meeting_purpose import clean_agenda, clean_purpose
        agenda = clean_agenda(first("agenda"))
        meeting_purpose = clean_purpose(first("meeting_purpose"))
        venue = self._meet_clean_text(first("venue"), 200)
        author_model = self._meet_clean_author_model(first("author_model"))
        speech_language = self._meet_clean_speech_language(first("speech_language"))
        mime = self._meet_clean_mime(first("mime_type") or first("mimeType"))
        meeting_date, date_ok = self._meet_clean_date(first("meeting_date"))
        time_zone, tz_ok = self._meet_clean_time_zone(first("time_zone"))
        audience_raw = first("audience")
        profile_raw = first("profile")
        profile_param = None
        if profile_raw:
            try:
                profile_param = json.loads(profile_raw)
            except ValueError:
                profile_param = profile_raw
        profile, audience, audience_err = self._meet_audience_profile(
            audience_raw or None, profile_param)
        if audience_err is not None:
            return None, (HTTPStatus.BAD_REQUEST, {"ok": False, **audience_err})
        if title is None or title_snapshot is None or project is None or project_source is None \
                or project_id is None or venue is None or author_model is None \
                or speech_language is None or mime is None or agenda is None or meeting_purpose is None or not date_ok or not tz_ok:
            return None, (HTTPStatus.BAD_REQUEST,
                           {"ok": False, "error": "입력값이 올바르지 않습니다."})
        from realminute.recording import parse_file_modified_at
        file_modified_at = parse_file_modified_at(first("file_modified_at"), time_zone)
        if not meeting_date:
            meeting_date = (file_modified_at or self._meet_today(time_zone))[:10]
        return {
            "title": title, "title_snapshot": title_snapshot, "project": project,
            "project_source": project_source, "project_id": project_id,
            "venue": venue, "author_model": author_model, "speech_language": speech_language,
            "agenda": agenda, "meeting_purpose": meeting_purpose,
            "mime": mime,
            "meeting_date": meeting_date, "time_zone": time_zone,
            "profile": profile, "audience": audience,
            "file_modified_at": file_modified_at, "first": first,
        }, None

    def _meet_upload_keys_or_fail(self, backend) -> dict:
        """원장 읽기. 없음은 빈 원장, 그 외 실패는 예외 (4차-D3)."""
        path = Path(backend.recordings_dir) / "upload_keys.json"
        try:
            raw = read_session_text(path, encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise safe_to_show(OSError(f"업로드 원장을 읽지 못했습니다: {public_error(exc)}"))
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise safe_to_show(OSError(f"업로드 원장이 깨졌습니다: {public_error(exc)}"))
        if not isinstance(data, dict):
            raise safe_to_show(OSError("업로드 원장이 깨졌습니다."))
        return data

    def _meet_upload_key_save_or_fail(self, backend, keys: dict) -> None:
        """원장 원자 저장. 실패는 예외 (4차-D3)."""
        base = Path(backend.recordings_dir)
        base.mkdir(parents=True, exist_ok=True)
        items = [(k, v) for k, v in keys.items() if isinstance(v, dict)]
        if len(items) > UPLOAD_KEYS_CAP:
            _LOG.warning("upload_keys ledger evicted %d oldest keys (cap %d)",
                         len(items) - UPLOAD_KEYS_CAP, UPLOAD_KEYS_CAP)
            items = items[-UPLOAD_KEYS_CAP:]
        tmp = base / "upload_keys.json.tmp"
        tmp.write_text(json.dumps(dict(items), ensure_ascii=False), encoding="utf-8")
        tmp.replace(base / "upload_keys.json")

    def _meet_upload_key_record_or_fail(self, backend, upload_key: str, entry: dict,
                                        wait_sec: float = 5.0) -> None:
        """원장 한 항목 기록. 예약과 같은 잠금 안에서 읽고 쓴다.

        완료 기록을 잠금 밖에서 쓰면 동시에 끝난 두 올리기가 같은 임시 파일에
        섞여 써 원장이 깨지거나("Extra data") 한쪽 기록이 사라졌다(2026-10-04
        부하 시험). 잠금은 기다리지 않는 방식이라 짧게 다시 시도한다.
        """
        from realminute.recording import SessionLock
        lock = SessionLock(Path(backend.recordings_dir) / "upload_keys.lock")
        deadline = time.monotonic() + wait_sec
        while not lock.acquire():
            if time.monotonic() >= deadline:
                raise safe_to_show(OSError("다른 올리기를 기록 중이라 잠금을 얻지 못했습니다"))
            time.sleep(0.05)
        try:
            keys = self._meet_upload_keys_or_fail(backend)
            keys[upload_key] = entry
            self._meet_upload_key_save_or_fail(backend, keys)
        finally:
            lock.release()

    def _meet_upload_key_hit(self, backend, upload_key: str, incoming_sha: str):
        """원장 적중 처리 (4차-D3). (응답 보냄, 이어받을 sid|None)를 반환.

        동일본이면 회수 응답, 다른 파일이면 409, 음성이 빈 예약이면 sid를
        돌려 이어받는다. 세션이 사라졌으면 (False, None)으로 새 예약을 잇는다.
        """
        keys = self._meet_upload_keys_or_fail(backend)
        hit = keys.get(upload_key)
        if not isinstance(hit, dict):
            return False, None
        hs = backend.session_manager.get_session(str(hit.get("session_id") or ""))
        if hs is None:
            return False, None
        # (6차-2) 원장·메타 불일치: 세션의 시도 키가 다르면 낡은 매핑으로 보고
        # 새로 예약한다. 다른 회의로 합치는 일을 막는다.
        try:
            meta_key = getattr(hs, "upload_key", "") or ""
        except Exception:
            meta_key = ""
        if meta_key and meta_key != upload_key:
            return False, None
        if self._meet_blocked_by_pc_policy(hs):
            self._meet_audit(backend, hs.session_id, "denied")
            self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
            return True, None
        if not access.guest_may_write(self._meet_identity(), hs.owner, self.command, "upload", audio_pending=True) \
                and self._meet_access_level(backend, hs) < access.EDIT:
            standing = self._meet_own_standing(backend, hs)
            if standing == "removed":
                self._meet_answer_blind()
            else:
                self._meet_audit(backend, hs.session_id, "denied")
                if standing:
                    self._meet_refuse_own(standing)
                else:
                    self._err(HTTPStatus.FORBIDDEN, "이 회의에서 이 작업을 할 권한이 없습니다.")
                return True, None
        try:
            received = hs.audio_path.stat().st_size
        except (Exception, OSError):
            received = 0
        if not received:
            # 비어 있는 예약이면(중단된 올리기) 무엇이 와도 이어받는다.
            # 빈 파일의 sha256은 truthy라 아래 해시 대조가 409를 내므로,
            # 크기 기준으로 먼저 가려낸다.
            return False, hs.session_id
        try:
            hs_sha = hs.audio_sha256()
        except Exception:
            hs_sha = ""
        if hs_sha and hs_sha == incoming_sha:
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": hs.session_id,
                 "session": hs.to_dict(),
                 "bytes_written": hs.bytes_written,
                 "chunks_received": hs.chunks_received,
                 "dedup": True, "recovered": True,
                 "audio_received": MeetingsHandlerMixin._meet_audio_received(hs)},
            )
            return True, None
        if hs_sha and hs_sha != incoming_sha:
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "upload-mismatch",
                 "error": "같은 올리기 표시로 다른 파일이 왔습니다. "
                          "파일을 확인하거나 새 회의로 접수하세요.",
                 "session_id": hs.session_id,
                 "audio_sha256": hs_sha},
            )
            return True, None
        return False, hs.session_id

    def _meet_review_changes(self, backend, session, target: Path) -> dict:
        """{"of_version", "source": "reviewer"|"diff"|"none", "changes"} for one version's minutes.md."""
        from realminute.review_changes import clean_changes, diff_changes
        none = {"of_version": None, "source": "none", "changes": []}
        meta_path = self._meet_within(backend, target.parent / "meta.json")
        try:
            meta = json.loads(read_session_text(meta_path, encoding="utf-8")) if meta_path is not None else None
        except (OSError, ValueError):
            meta = None
        review = ((meta or {}).get("trace") or {}).get("review") if isinstance(meta, dict) else None
        of = review.get("of_version") if isinstance(review, dict) else None
        if not is_whole_number(of, low=1):
            return none
        if isinstance(review.get("changes"), list):
            return {"of_version": of, "source": "reviewer", "changes": clean_changes(review["changes"]) or []}
        _vnum, source = self._meet_minutes_target(backend, session, str(of))
        try:
            old_text = read_session_text(source, encoding="utf-8") if source is not None else None
            new_text = read_session_text(target, encoding="utf-8")
        except OSError:
            old_text = None
        if old_text is None:
            return dict(none, of_version=of)
        return {"of_version": of, "source": "diff", "changes": diff_changes(old_text, new_text)}

    def _meet_minutes_snapshot(self, backend, session, path, params):
        download = path.endswith("/download")
        external = download and (params.get("variant") or ["main"])[0] == "external"
        vnum, target = self._meet_minutes_target(
            backend, session, (params.get("version") or ["current"])[0]
        )
        if vnum == -1:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "판본 번호가 올바르지 않습니다."}, None
        if target is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": "작성된 회의록이 아직 없습니다."}, None
        try:
            text = read_session_text(target, encoding="utf-8")
        except OSError:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": "작성된 회의록이 아직 없습니다."}, None
        if external:
            target = self._meet_external_target(backend, session, vnum)
            try:
                text = read_session_text(target, encoding="utf-8") if target is not None else None
            except OSError:
                text = None
            if text is None:
                return HTTPStatus.NOT_FOUND, {"ok": False, "error": "외부제출형 산출물이 없습니다."}, None
        if download:
            ascii_sid = re.sub(r"[^A-Za-z0-9\-]+", "_", session.session_id).strip("_")
            suffix = f"_v{vnum}_external" if external else f"_v{vnum}"
            filename = f"meeting_{ascii_sid[:60]}{suffix}.md"
            headers = {"Content-Disposition": _meet_download_disposition(session, filename, suffix, "md")}
            return HTTPStatus.OK, text.encode("utf-8"), headers
        info = {field: meeting_info.current_value(session, field) for field in meeting_info.INFO_FIELDS}
        if (params.get("version") or ["current"])[0] != "current":
            from .recording.inputs import saved_roster

            rows = saved_roster(session.session_dir, text, vnum)
            if rows is not None:
                info["participants_text"] = "\n".join(
                    row["raw"] for row in rows)
        return HTTPStatus.OK, {
            "ok": True, "session_id": session.session_id, "version": vnum,
            "minutes": without_recording_status(text) if params.get("view") == ["1"] else text,
            "issuer": minutes_issuer(text),
            "info": info,
        }, None

    def _meet_minutes_target(self, backend, session, version):
        """판본 식별자 → (판본번호, minutes.md 경로). 없으면 (0, None)."""
        minutes_dir = Path(session.session_dir) / "minutes"
        if version in (None, "", "current"):
            try:
                index = json.loads(read_session_text(minutes_dir / "index.json", encoding="utf-8"))
                vnum = int(index.get("current_version") or 0)
            except (OSError, ValueError, TypeError):
                vnum = 0
            if not vnum:
                return 0, None
        else:
            m = _MEET_VERSION_RE.match(str(version).strip())
            if not m:
                return -1, None
            vnum = int(m.group(1))
            if not vnum:
                return -1, None
        candidate = self._meet_within(backend, minutes_dir / f"v{vnum}" / "minutes.md")
        if candidate is None or not candidate.is_file():
            return 0, None
        return vnum, candidate

    def _meet_external_target(self, backend, session, vnum: int) -> Path | None:
        """판본의 외부제출형(*-e.md) 파일 경로. 없으면 None (결함 5)."""
        minutes_dir = Path(session.session_dir) / "minutes"
        index_path = self._meet_within(backend, minutes_dir / "index.json")
        if index_path is None or not index_path.is_file():
            return None
        try:
            index = json.loads(read_session_text(index_path, encoding="utf-8"))
        except (OSError, ValueError):
            return None
        versions = index.get("versions") if isinstance(index, dict) else None
        if not isinstance(versions, list):
            return None
        record = publish.find_version_record(index, vnum)
        if not isinstance(record, dict):
            return None
        for finfo in record.get("files") or []:
            if isinstance(finfo, dict) and finfo.get("kind") == "external":
                candidate = self._meet_within(
                    backend, minutes_dir / f"v{vnum}" / str(finfo.get("name", "")))
                if candidate is not None and candidate.is_file():
                    return candidate
        return None

    def _meet_hwpx_template_paths(self, template: str) -> tuple | None:
        return _hwpx_template_paths(template)

    @staticmethod
    def _meet_hwpx_variant(value) -> str | None:
        """기록용 `main`(기본) 또는 제출용 `external`. 그 밖의 값은 None."""
        if value in (None, ""):
            return "main"
        return value if value in ("main", "external") else None

    def _meet_hwpx_targets(self, backend, session, vnum: int, template: str,
                           variant: str = "main") -> dict | None:
        """판본 HWPX 캐시 3종 경로(hwpx·plan·verify). 세션 밖이면 None.

        제출용(external)은 파일 이름에 `.external`이 붙어 기록용 캐시와 섞이지 않는다.
        """
        if self._meet_hwpx_template_paths(template) is None:
            return None
        vdir = Path(session.session_dir) / "minutes" / f"v{vnum}" / "hwpx"
        stem = template if variant == "main" else f"{template}.external"
        hwpx = self._meet_within(backend, vdir / f"{stem}.hwpx")
        plan = self._meet_within(backend, vdir / f"{stem}.plan.json")
        verify = self._meet_within(backend, vdir / f"{stem}.verify.json")
        if hwpx is None or plan is None or verify is None:
            return None
        return {"hwpx": hwpx, "plan": plan, "verify": verify,
                "source": vdir / f"{stem}.source.md"}

    def _meet_hwpx_external_source(self, backend, session, vnum: int, targets: dict):
        """제출용 렌더 입력: 판본의 `-e.md`에 회의 정보 머리글을 맞춘 사본 경로. 없으면 None.

        머리글 모양이 맞지 않으면 `apply_info_header`가 원문을 그대로 돌려준다. 사본은 내용이 달라질
        때만 다시 쓴다(수정 시각이 캐시 신선도 기준이다).
        """
        original = self._meet_external_target(backend, session, vnum)
        if original is None:
            return None
        try:
            text = read_session_text(original, encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        out = apply_info_header(text, meeting_info.session_header_info(session))
        src = targets["source"]
        try:
            src.parent.mkdir(parents=True, exist_ok=True)
            if not src.is_file() or read_session_text(src, encoding="utf-8") != out \
                    or src.stat().st_mtime < original.stat().st_mtime:
                write_session_text(src, out, encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        return src

    def _meet_hwpx_entry(self, targets: dict) -> dict:
        hwpx, plan, verify = targets["hwpx"], targets["plan"], targets["verify"]
        entry: dict = {"exists": False, "size": 0, "mtime": None,
                       "verified": False, "plan_status": None,
                       "error": None, "log": ""}
        if hwpx.is_file():
            try:
                st = hwpx.stat()
                entry.update({"exists": True, "size": st.st_size, "mtime": st.st_mtime})
            except OSError:
                return entry
        if plan.is_file():
            try:
                entry["plan_status"] = json.loads(
                    read_session_text(plan, encoding="utf-8")).get("status")
            except (OSError, ValueError):
                pass
        if verify.is_file():
            try:
                data = json.loads(read_session_text(verify, encoding="utf-8"))
                entry["verified"] = bool(data.get("verified"))
                if entry["plan_status"] is None and isinstance(data.get("plan_status"), str):
                    entry["plan_status"] = data.get("plan_status")
                raw_log = data.get("log")
                if isinstance(raw_log, str) and raw_log:
                    entry["log"] = raw_log[-2000:]
                if not entry["verified"]:
                    if entry["plan_status"] == "blocked":
                        entry["error"] = "HWPX 렌더 계획을 세우지 못했습니다."
                    else:
                        entry["error"] = "HWPX 검증에 실패했습니다."
            except (OSError, ValueError):
                pass
        return entry

    def _meet_hwpx_render(self, backend, session, vnum: int,
                          minutes_path, template: str, variant: str = "main") -> tuple[int, dict]:
        """HWPX 렌더 실행 → (HTTP 상태, 응답 JSON).

        멱등: 검증된 캐시가 입력 md보다 새것이면 재실행 없이 반환한다.
        플랜 blocked·verify 실패는 500이 아니라 {ok:false, 사유}로 반환하고
        HWPX 파일은 남기지 않는다(검증 통과분만 저장).
        """
        # 원인을 이름으로 밝힌다 (#189): 등록되지 않은 서식·없는 템플릿 파일·
        # 없는 렌더러를 뭉뚱그려 "서식이 올바르지 않다"고 하지 않는다.
        if template not in _MEET_HWPX_TEMPLATES:
            return (HTTPStatus.BAD_REQUEST,
                    {"ok": False,
                     "error": f"지원하지 않는 HWPX 서식입니다: {template}."})
        tpaths = self._meet_hwpx_template_paths(template)
        if tpaths is None:
            return (HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False,
                     "error": f"HWPX 템플릿 파일이 없습니다(서식: {template}). 운영자에게 알려 주세요."})
        targets = self._meet_hwpx_targets(backend, session, vnum, template, variant)
        if targets is None:
            return (HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": "HWPX 저장 경로가 올바르지 않습니다."})
        if variant == "external":
            minutes_path = self._meet_hwpx_external_source(backend, session, vnum, targets)
            if minutes_path is None:
                return (HTTPStatus.NOT_FOUND,
                        {"ok": False, "variant": variant,
                         "error": "이 판본에는 제출용 회의록이 없습니다."})
        hwpx_path, plan_path, verify_path = (
            targets["hwpx"], targets["plan"], targets["verify"])
        try:
            minutes_mtime = minutes_path.stat().st_mtime
        except OSError:
            return (HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "작성된 회의록이 아직 없습니다."})
        try:
            cached = json.loads(read_session_text(verify_path, encoding="utf-8"))
            if (cached.get("verified") is True and hwpx_path.is_file()
                    and hwpx_path.stat().st_mtime >= minutes_mtime):
                entry = self._meet_hwpx_entry(targets)
                return (HTTPStatus.OK,
                        {"ok": True, "session_id": session.session_id,
                         "version": vnum, "template": template,
                         "file": hwpx_path.name, "verified": True,
                         "plan_status": entry.get("plan_status"), "cached": True})
        except (OSError, ValueError):
            pass
        try:
            require_session_folders(hwpx_path, create=True)
        except OSError:
            return (HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": "HWPX 저장 공간을 준비하지 못했습니다."})
        renderer = REPO_ROOT / ".agents" / "tools" / "render_hwpx.py"
        if not renderer.is_file():
            return (HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False,
                     "error": "HWPX 렌더러가 없습니다. 운영자에게 알려 주세요."})
        try:
            with session_output(hwpx_path) as made_hwpx, session_output(plan_path) as made_plan:
                cmd = [sys.executable, str(renderer), str(minutes_path),
                       "--template", str(tpaths[0]), "--profile", str(tpaths[1]),
                       "--output", str(made_hwpx), "--plan-out", str(made_plan),
                       "--verify"]
                for photo in meeting_photos.photo_paths(Path(session.session_dir)):
                    cmd += ["--photo", str(photo)]
                proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                      timeout=_MEET_HWPX_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            return (HTTPStatus.OK,
                    {"ok": False,
                     "error": f"HWPX 렌더 시간이 초과되었습니다(서식: {template}, "
                              f"상한 {_MEET_HWPX_TIMEOUT_SEC}초). 내려받기에서 다시 만들어 주세요.",
                     "session_id": session.session_id, "version": vnum,
                     "template": template})
        except (OSError, subprocess.SubprocessError) as e:
            return (HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": f"HWPX 렌더를 실행하지 못했습니다: {public_error(e)}"})
        log = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        plan_status = None
        if plan_path.is_file():
            try:
                plan_status = json.loads(
                    read_session_text(plan_path, encoding="utf-8")).get("status")
            except (OSError, ValueError):
                plan_status = None
        if proc.returncode != 0:
            try:
                if hwpx_path.is_file():
                    hwpx_path.unlink()
            except OSError:
                pass
            try:
                write_session_text(verify_path, json.dumps({
                    "verified": False, "plan_status": plan_status,
                    "log": log[-2000:]}, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
            reason = "HWPX 렌더 계획을 세우지 못했습니다." \
                if plan_status == "blocked" else "HWPX 검증에 실패했습니다."
            return (HTTPStatus.OK,
                    {"ok": False, "error": reason,
                     "session_id": session.session_id, "version": vnum,
                     "template": template, "plan_status": plan_status,
                     "log": log[-2000:]})
        ok_magic = False
        try:
            with open(hwpx_path, "rb") as f:
                ok_magic = f.read(2) == b"PK"
        except OSError:
            ok_magic = False
        if not ok_magic:
            try:
                if hwpx_path.is_file():
                    hwpx_path.unlink()
            except OSError:
                pass
            return (HTTPStatus.OK,
                    {"ok": False, "error": "HWPX 검증에 실패했습니다.",
                     "session_id": session.session_id, "version": vnum,
                     "template": template, "plan_status": plan_status,
                     "log": log[-2000:] or "HWPX 파일 형식이 올바르지 않습니다."})
        try:
            write_session_text(verify_path, json.dumps({
                "verified": True, "plan_status": plan_status,
                "log": log[-500:]}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        return (HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id,
                 "version": vnum, "template": template,
                 "file": hwpx_path.name, "verified": True,
                 "plan_status": plan_status, "cached": False})

    def _meet_session_text(self, backend, session, filename: str) -> str | None:
        """세션 디렉터리 안의 텍스트 파일(전체 녹취·골든) 읽기. 없으면 None.

        표시 전용이다. 생성 파이프라인(meeting_minutes_job·recording_server)은
        이 파일을 읽지 않으므로 골든이 작성 입력으로 유출되지 않는다.
        """
        with session._lock:
            candidate = self._meet_within(backend, Path(session.session_dir) / filename)
            if candidate is None or not candidate.is_file():
                return None
            try:
                if candidate.stat().st_size > 4 * 1024 * 1024:
                    return None
                return read_session_text(candidate, encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None

    @staticmethod
    def _meet_clean_words(raw, text, start, end):
        if not isinstance(raw, list) or not raw or len(raw) > _MEET_WORDS_MAX:
            return None
        words = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            word = entry.get("word", entry.get("text", ""))
            word = word.strip() if isinstance(word, str) else ""
            if not word or len(word) > _MEET_WORD_TEXT_MAX or word not in text:
                continue
            try:
                wstart = float(entry.get("start_sec", float("nan")))
                wend = float(entry.get("end_sec", wstart))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(wstart) and math.isfinite(wend)):
                continue
            wstart = min(max(wstart, start), end)
            wend = min(max(wend, wstart), end)
            words.append({"word": word, "start_sec": wstart, "end_sec": wend})
        return words or None

    def _meet_read_transcript_segments(self, backend, session) -> list | None:
        with session._lock:
            candidate = self._meet_within(
                backend, Path(session.session_dir) / "transcription_bundle.json")
            if candidate is None or not candidate.is_file():
                return None
            try:
                if candidate.stat().st_size > 16 * 1024 * 1024:
                    return None
                bundle = json.loads(read_session_text(candidate, encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                return None
            data = bundle.get("segments") if isinstance(bundle, dict) else None
            return data if isinstance(data, list) else None

    def _meet_transcript_segments(self, backend, session) -> list | None:
        raw = self._meet_read_transcript_segments(backend, session)
        if raw is None:
            return None
        cleaned: list = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if not isinstance(text, str):
                continue
            text = text.strip()
            if not text:
                continue
            try:
                start = float(item.get("start_sec", 0.0))
                end = float(item.get("end_sec", start))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(start) and math.isfinite(end)):
                continue
            start = max(0.0, start)
            end = max(start, end)
            speaker = item.get("speaker")
            speaker = speaker.strip() if isinstance(speaker, str) else ""
            capped = text[:_MEET_SEGMENT_TEXT_MAX]
            entry = {
                "speaker": speaker,
                "start_sec": start,
                "end_sec": end,
                "text": capped,
            }
            timed = self._meet_clean_words(item.get("words"), capped, start, end)
            if timed is not None:
                entry["words"] = timed
            cleaned.append(entry)
        cleaned.sort(key=lambda segment: segment["start_sec"])
        return cleaned

    def _meet_job_payload(self, backend, record: dict) -> dict | None:
        snapshot = {}
        session = backend.session_manager.get_session(record.get("session_id", ""))
        if session is not None:
            with session._lock:
                record = backend.job_store.load(record["job_id"])
                if record is None:
                    return None
                snapshot["session"] = session.to_dict()
                minutes_index = Path(session.session_dir) / "minutes" / "index.json"
                allowed = self._meet_within(backend, minutes_index)
                if allowed is not None and allowed.is_file():
                    try:
                        snapshot["minutes_index"] = json.loads(read_session_text(allowed, encoding="utf-8"))
                    except (OSError, ValueError):
                        pass
        # now: 잡 기록의 시각(서버 현지 시각)과 같은 기준의 현재 시각. 화면은 기기 시계·시간대와
        # 상관없이 경과 시간을 이 차이로 센다.
        job = dict(record)
        queue_info = None
        try:
            runner = getattr(backend, "job_runner", None)
            if runner is not None and hasattr(runner, "queue_info"):
                queue_info = runner.queue_info(str(record.get("job_id") or ""))
        except Exception:
            queue_info = None
        if queue_info is not None:
            job["queue_lane"] = queue_info.get("lane")
            job["queue_position"] = queue_info.get("position")
            job["queue_depth"] = queue_info.get("depth")
            job["queue_ahead"] = queue_info.get("ahead")
            job["queue_running"] = queue_info.get("running")
        res = job.get("result")
        kind = res.get("failure_kind") if isinstance(res, dict) else None
        shown = user_facing_error(stored_error_for_reply(job, kind), kind)
        if job.get("stage") in ("failed", "unclear_retry_needed", "cancelled"):
            job.update(failure_fields(job.get("error"), kind, shown))
        if isinstance(res, dict):
            res = dict(res)
            if isinstance(res.get("progress_text"), str):
                res["progress_text"] = user_facing_progress(res["progress_text"])
            for key in ("unfinished_notices", "attachment_notices"):
                if isinstance(res.get(key), list):
                    res[key] = [user_facing_error(item) if isinstance(item, str) else item
                                for item in res[key]]
        job.update(error=shown or None, result=_hide_stored_errors(res))
        payload: dict = {"ok": True, "job": job, "now": datetime.now().isoformat()}
        if queue_info is not None:
            payload["queue"] = queue_info
        return {**payload, **snapshot}

    # ------------------------------------------------------------------
    # 회의록 변경 API (녹음 접수·종료·전사/작성 접수·음성 올리기)
    # ------------------------------------------------------------------
    def _meet_clean_text(self, value, max_len: int) -> str | None:
        if value is None:
            return ""
        if not isinstance(value, str) or len(value) > max_len:
            return None
        return value.strip()

    def _meet_today(self, time_zone=None):
        """회의 시간대 기준 지금 시각(ISO, 오프셋 포함). 시간대가 없으면 서버 현지."""
        if time_zone:
            try:
                from zoneinfo import ZoneInfo
                return datetime.now(ZoneInfo(time_zone)).isoformat(timespec="seconds")
            except Exception:
                pass
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def _meet_clean_date(self, value):
        if value in (None, ""):
            return None, True
        if not isinstance(value, str) or not _MEET_DATE_RE.match(value.strip()):
            return None, False
        try:
            date.fromisoformat(value.strip())
        except ValueError:
            return None, False
        return value.strip(), True

    def _meet_clean_time_zone(self, value):
        """IANA 시간대 이름. 비면 (None, True), 틀리면 (None, False)."""
        if value in (None, ""):
            return None, True
        from realminute.recording import normalize_time_zone
        tz_name = normalize_time_zone(value)
        return (tz_name, True) if tz_name else (None, False)

    def _meet_audience_profile(self, audience_value, profile_value):
        """요청 본문의 audience·profile을 (profile|None, audience, err)로 푼다.

        audience가 있으면 meeting_minutes_job.profile_for_audience로 3축을
        만들고 audience가 이긴다. 모르는 audience 값이면 400용 err 딕셔너리
        {"error": "audience 값이 규격 밖입니다: <값>", "allowed": [...]},
        profile이 규격 밖이면 {"error": "profile 값이 규격 밖입니다",
        "detail": "<DocProfileError 메시지>"}를 돌려준다. 둘 다 없으면
        (None, "", None) — 프로필 없음(기존 동작)이다.
        """
        from realminute.job import (
            AUDIENCE_VALUES,
            DocProfileError,
            profile_for_audience,
            validate_doc_profile,
        )
        if audience_value is not None and audience_value != "":
            if not isinstance(audience_value, str):
                return None, "", {
                    "error": f"audience 값이 규격 밖입니다: {audience_value}",
                    "allowed": list(AUDIENCE_VALUES),
                }
            text = audience_value.strip()
            try:
                resolved = profile_for_audience(text)
            except DocProfileError:
                return None, "", {
                    "error": f"audience 값이 규격 밖입니다: {text}",
                    "allowed": list(AUDIENCE_VALUES),
                }
            return dict(resolved), text, None
        if profile_value is None or profile_value == "":
            return None, "", None
        try:
            return dict(validate_doc_profile(profile_value)), "", None
        except DocProfileError as exc:
            return None, "", {
                "error": "profile 값이 규격 밖입니다", "detail": public_error(exc),
            }

    def _meet_clean_mime(self, value) -> str | None:
        if value in (None, ""):
            return "audio/webm"
        if not isinstance(value, str) or len(value) > 80:
            return None
        v = value.strip().lower()
        if not v.startswith("audio/") or any(c.isspace() or ord(c) < 32 for c in v):
            return None
        return v

    def _meet_clean_project_source(self, value) -> str | None:
        """프로젝트 힌트 출처. 없으면 "", 잘못되면 None."""
        if value in (None, ""):
            return ""
        if not isinstance(value, str) or value.strip() not in ("fixed", "etc"):
            return None
        return value.strip()

    def _meet_clean_project_id(self, value) -> str | None:
        """드롭다운 확정값의 정본 폴더명. 없으면 "", 경로 탈출이면 None."""
        if value in (None, ""):
            return ""
        if not isinstance(value, str) or len(value) > 200:
            return None
        v = value.strip()
        if not v:
            return ""
        if "/" in v or "\\" in v or ".." in v:
            return None
        return v

    def _meet_clean_speech_language(self, value) -> str | None:
        """Validate one or more spoken languages using the transcription catalog."""
        from realminute.speech_languages import clean_meeting_language
        return clean_meeting_language(value)

    def _meet_clean_author_model(self, value) -> str | None:
        """작성 모델 선택값. 없으면 spark(기본), 허용값 밖이면 None."""
        if value in (None, "") or self._meet_guest():
            return "spark"
        from realminute import authoring_choices
        if not isinstance(value, str) or not authoring_choices.accepts(value.strip().lower()):
            return None
        return value.strip().lower()

    def _meet_clean_info(self, body: dict) -> tuple[dict, list]:
        from realminute.meeting_purpose import clean_agenda, clean_purpose
        cleaners = {
            "agenda": clean_agenda,
            "meeting_purpose": clean_purpose,
            "participants_status": meeting_info.clean_participants_status,
            "title": lambda v: self._meet_clean_text(v, 200),
            "project": lambda v: self._meet_clean_text(v, 200),
            "project_source": self._meet_clean_project_source,
            "project_id": self._meet_clean_project_id,
            "venue": lambda v: self._meet_clean_text(v, 200),
            "author_model": self._meet_clean_author_model,
            "speech_language": self._meet_clean_speech_language,
            # 빈 값은 「비움」이다(잘못된 값만 None).
            "meeting_date": meeting_info.clean_date,
            "meeting_time": meeting_info.clean_time,
        }
        info, bad = {}, []
        for key, clean in cleaners.items():
            if key not in body:
                continue
            value = clean(body.get(key))
            if value is None:
                bad.append(key)
            else:
                info[key] = value
        return info, bad

    @staticmethod
    def _meet_apply_info(session, info: dict) -> None:
        """검증한 회의 정보(_meet_clean_info)를 세션에 넣는다. 저장은 부르는 쪽이 한다."""
        if "speech_language" in info and info["speech_language"] != session.speech_language:
            session.transcript_ack = {}
        before = access.fixed_project(getattr(session, "project_source", ""), getattr(session, "project_id", ""))
        if before and before != access.fixed_project(info.get("project_source", session.project_source),
                                                     info.get("project_id", session.project_id)):
            access.note_left_project(session, before, session.session_dir.parent)
        for key, value in info.items():
            if key not in ("meeting_date", "meeting_time"):
                setattr(session, key, value)
        if "meeting_date" in info:
            session.meeting_date = info["meeting_date"] or None
        if "meeting_time" in info:
            session.meeting_time = info["meeting_time"]
            session.meeting_time_source = "user"
        if "title" in info:
            title = info["title"]
            session.title_input = title
            session.title_ui_snapshot = title
            session.title_source = "explicit" if title not in ("", "회의") else "default" if title == "회의" else "blank"
            session.sync_inferred_title()

    def _handle_meet_start(self) -> None:
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        device_key = body.get("device_recording_key")
        if device_key is None:
            self._meet_start_recording(backend, body)
            return
        if (not isinstance(device_key, str) or not re.fullmatch(r"[0-9a-f]{32}", device_key)
                or any(k in body for k in ("prepare", "relay", "relay_item"))):
            self._err(HTTPStatus.BAD_REQUEST, "녹음 식별자가 올바르지 않습니다.")
            return
        if "claimed_account" in body:
            who = _IDENTITY(self) if _IDENTITY is not None else None
            mine = {str(who.get(key) or "").strip().casefold() for key in ("id", "email")} - {""} if who else set()
            if str(body["claimed_account"]).strip().casefold() not in mine:
                self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "block": "device-claim",
                                 "error": "녹음할 때 입력한 아이디의 계정만 가져갈 수 있습니다."})
                return
        principal = self._meet_device_principal()
        if body.get("device_principal") != principal:
            self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "block": "device-account",
                             "error": "녹음을 시작한 계정으로 로그인하세요."})
            return
        scoped_key = _device_key(principal, device_key)
        manager = backend.session_manager
        with manager.device_start_lock:
            from realminute.recording import backups
            backup_store = getattr(backend, "backup_manager", None)
            stores = [store for store in (manager, backup_store) if store is not None]
            made = {s.device_recording_key: s.session_id
                    for store in reversed(stores) for s in store.sessions.copy().values()}
            taken_in = _device_key(_TAKEN_IN, device_key)
            if "claimed_account" in body and (self._meet_device_binding(manager, taken_in) or taken_in in made):
                self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "device-received",
                                 "error": "관리자가 접수한 녹음입니다. 관리자에게 내 녹음이라고 알려 주세요."})
                return
            bound = self._meet_device_binding(manager, scoped_key)
            sid = bound if bound is not None else made.get(scoped_key)
            if sid is not None:
                existing = manager.get_session_for_write(sid) or backups.find(backend, sid)
                if existing is None:
                    if any(self._meet_device_trashed(store, sid) for store in stores):
                        self._err(HTTPStatus.GONE, "연결한 회의가 휴지통으로 이동했습니다.")
                        return
                    try:
                        manager.device_binding_path(scoped_key).unlink(missing_ok=True)
                    except OSError:
                        pass
                    self._meet_start_recording(backend, body, scoped_key)
                    return
                if self._meet_gated() and self._meet_session(backend, existing.session_id) is None:
                    return
                if bound is None:
                    manager.bind_device_key(existing)
                _note_record(backend, existing.session_id, body, repeat=True)
                self._write_json(HTTPStatus.OK, {"ok": True, "session_id": existing.session_id,
                                                 "session": existing.to_dict(),
                                                 **({"backup_of": existing.backup_of} if existing.backup_of else {}),
                                                 **self._meet_discard_hint(backend, existing)})
                return
            self._meet_start_recording(backend, body, scoped_key)

    @staticmethod
    def _meet_device_binding(manager, *keys: str) -> str | None:
        for key in keys:
            try:
                return manager.device_binding_path(key).read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
        return None

    @staticmethod
    def _meet_device_trashed(manager, sid: str) -> bool:
        from realminute.recording.inputs import _trash_candidates_for
        try:
            return bool(_trash_candidates_for(manager.base_dir / "_trash", sid))
        except OSError:
            return False

    def _meet_takes_in(self, session) -> bool:
        return self._meet_is_admin() and self._meet_identity().get("id") not in _inactive_accounts() \
            and access.unassigned_state(session.handed_to) == "receiving"

    def _meet_unassigned_backend_or_403(self):
        if not self._meet_is_admin() or self._meet_identity().get("id") in _inactive_accounts():
            self._err(HTTPStatus.FORBIDDEN, "녹음의 접수와 주인 지정은 관리자만 할 수 있습니다.")
            return None
        return self._meet_backend_or_503()

    def _meet_unassigned_people_or_503(self) -> list | None:
        try:
            return list(_PEOPLE())
        except Exception:
            _LOG.warning("account list unknown; no recording is taken in or assigned", exc_info=True)
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "계정 목록을 확인하지 못했습니다. 잠시 뒤 다시 시도해 주세요.")
            return None

    def _meet_unassigned_audit_or_503(self, backend, action: str, sid: str, result: str = "allowed", **detail) -> bool:
        try:
            access.audit(backend.session_manager.base_dir, self._meet_identity()["id"], action, sid, result, **detail)
            return True
        except OSError:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "기록을 남기지 못해 진행하지 않았습니다. 운영자에게 문의해 주세요.")
            return False

    @staticmethod
    def _meet_guest_handovers(manager):
        from realminute.recording import SessionDamagedError

        for sid in manager.list_sessions(ids_only=True):
            try:
                session = manager.get_session_for_write(sid)
            except SessionDamagedError:
                continue
            if session is not None and (access.guest_unassigned(session.handed_to)
                                        or session.handed_to.get("assignment_ref")):
                yield session

    def _handle_meet_unassigned_list(self) -> None:
        backend = self._meet_unassigned_backend_or_403()
        if backend is None:
            return
        people = self._meet_unassigned_people_or_503()
        if people is None:
            return
        who = self._meet_identity()
        manager = backend.session_manager
        root = manager.base_dir
        projects, inactive = access.read_projects(root), _inactive_accounts()
        recordings = [{"session_id": row["session_id"], "state": row["unassigned"],
                       "recorded_at": row.get("recording_started_at") or row.get("created_at")}
                      for row in manager.list_sessions(include_chunk_index=False, only_unassigned=True)]
        for session in sorted(self._meet_guest_handovers(manager), key=lambda s: s.created_at, reverse=True):
            with session._lock:
                if not access.guest_unassigned(session.handed_to) or not self._meet_guest_handover_ready(session):
                    continue
                audience = access.Audience(_judged_fields(session), access.read_grants(root, session.session_id),
                                           projects, inactive)
                if not self._meet_blocked_by_pc_policy(session) and audience.allows_guest_assignment(who):
                    recordings.append({"session_id": _hidden_ref(session.session_id), "state": "guest",
                                       "recorded_at": session.recording_started_at or session.created_at.isoformat()})
        self._write_json(HTTPStatus.OK, {
            "ok": True,
            "recordings": recordings,
            "accounts": [{"id": a["id"], "name": " · ".join(filter(None, (a.get("name"), a.get("email"))))}
                         for a in _member_choices(people) if a["id"] != who["id"]]})

    def _meet_refuse_claimed(self) -> None:
        self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "device-claimed",
                         "error": "녹음한 사람이 이미 확인한 녹음입니다. 그 계정으로 로그인하면 이어서 보냅니다."})

    def _handle_meet_unassigned_start(self) -> None:
        """{device_recording_key, mime_type, recording_started_at, time_zone}. The same key always answers with the
        same recording and what has arrived of it."""
        backend = self._meet_unassigned_backend_or_403()
        if backend is None:
            return
        body = self._meet_read_json() or {}
        device_key = body.get("device_recording_key")
        mime = self._meet_clean_mime(body.get("mime_type"))
        time_zone, zone_ok = self._meet_clean_time_zone(body.get("time_zone"))
        if not isinstance(device_key, str) or not re.fullmatch(r"[0-9a-f]{32}", device_key) or mime is None or not zone_ok:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        people = self._meet_unassigned_people_or_503()
        if people is None:
            return
        from realminute.recording import backups, parse_file_modified_at
        manager = backend.session_manager
        backup_store = getattr(backend, "backup_manager", None)
        stores = [store for store in (manager, backup_store) if store is not None]
        with manager.device_start_lock:
            claims = tuple(_device_key(hashlib.sha256(a["id"].encode()).hexdigest(), device_key) for a in people)
            claimed = self._meet_device_binding(manager, *claims) or next(
                (s.session_id for store in stores for s in store.sessions.copy().values()
                 if s.device_recording_key in claims), None)
            if claimed and (manager.get_session_for_write(claimed) or backups.find(backend, claimed)
                            or any(self._meet_device_trashed(store, claimed) for store in stores)):
                self._meet_refuse_claimed()
                return
            key = _device_key(_TAKEN_IN, device_key)
            sid = self._meet_device_binding(manager, key)
            session = manager.get_session_for_write(sid) if sid else None
            if session is None and sid and self._meet_device_trashed(manager, sid):
                self._err(HTTPStatus.GONE, "접수한 녹음이 휴지통으로 이동했습니다.")
                return
            if session is None:
                started_at = parse_file_modified_at(body.get("recording_started_at"), time_zone)
                session = manager.create_session(
                    mime_type=mime, title_source="blank", recording_source="portal_recording",
                    meeting_date=(started_at or self._meet_today(time_zone))[:10], recording_started_at=started_at,
                    time_zone=time_zone, device_recording_key=key, handed_to={"id": "", "intake": "receiving"},
                    reuse_session_of_device_keys=(key, *claims))
                if session.device_recording_key != key:
                    self._meet_refuse_claimed()
                    return
                manager.bind_device_key(session)
        state, owner = access.unassigned_state(session.handed_to), session.handed_to.get("id")
        if state not in ("receiving", "received") and not (isinstance(owner, str) and owner):
            self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "intake-damaged",
                             "error": "서버의 접수 상태를 읽지 못했습니다. 녹음은 이 기기에 있습니다. 운영자에게 문의해 주세요."})
            return
        if not self._meet_unassigned_audit_or_503(backend, "unassigned/start", session.session_id):
            return
        self._write_json(HTTPStatus.OK, {
            "ok": True, "session_id": session.session_id, "receipts": session.device_receipts()["receipts"],
            "complete": state != "receiving",
            "attachments": self._meet_attachment_digests(session)})

    @staticmethod
    def _meet_attachment_digests(session) -> list:
        digests = []
        for rel in session.list_attachments():
            with open(session.session_dir / rel, "rb") as stored:
                digests.append(hashlib.file_digest(stored, "sha256").hexdigest())
        return digests

    def _meet_receiving_session_or_404(self, sid):
        backend = self._meet_unassigned_backend_or_403()
        if backend is None:
            return None
        session = backend.session_manager.get_session_for_write(sid) if isinstance(sid, str) else None
        if session is None or not self._meet_takes_in(session):
            self._err(HTTPStatus.NOT_FOUND, "접수 중인 녹음을 찾을 수 없습니다.")
            return None
        return backend, session

    def _handle_meet_unassigned_chunk(self, qs: dict) -> None:
        if self._meet_receiving_session_or_404((qs.get("session_id") or [""])[0]):
            self._meet_answer_blind()
            self._handle_meet_chunk(qs)

    def _handle_meet_unassigned_attachment(self, qs: dict) -> None:
        if self._meet_receiving_session_or_404((qs.get("session_id") or [""])[0]):
            write = self._write_json
            self._write_json = lambda status, payload, **kw: write(
                status, {key: payload[key] for key in ("ok", "error") if key in payload}, **kw)
            self._handle_meet_attachment(qs)

    def _handle_meet_unassigned_stop(self) -> None:
        """The body of /stop and `attachments`, the sha256 of every file that goes with the recording."""
        body = self._meet_read_json() or {}
        found = self._meet_receiving_session_or_404(body.get("session_id"))
        if found is None:
            return
        backend, session = found
        expected = body.get("attachments")
        if not isinstance(expected, list) or not all(isinstance(item, str) for item in expected):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return

        def refuse(block: str, error: str) -> None:
            self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": block, "error": error})

        if set(expected) - set(self._meet_attachment_digests(session)):
            refuse("attachments-missing", "첨부 파일을 모두 받지 못했습니다. 다시 접수해 주세요.")
            return
        body = {key: value for key, value in body.items()
                if key not in ("author_model", "confirmed_damaged_ranges")}
        if "project" in body or "project_id" in body:
            body |= {"project_source": "etc" if body.get("project") else "", "project_id": ""}
        write, replies = self._write_json, []
        self._write_json = lambda status, payload, **kw: replies.append((status, payload))
        try:
            self._handle_meet_stop(body=body)
        finally:
            self._write_json = write
        status, payload = replies[-1]
        if status != HTTPStatus.OK:
            self._write_json(status, _blind_reply(payload))
            return
        if payload.get("warnings") or payload.get("info_warnings"):
            refuse("inputs-unsaved", "녹음과 함께 적은 내용을 모두 저장하지 못했습니다. 다시 접수해 주세요.")
            return
        proof = session.device_receipts()
        if not proof["complete"]:
            refuse("audio-unconfirmed", "받은 녹음을 모두 확인하지 못했습니다. 다시 접수해 주세요.")
            return
        with session._lock:
            if not self._meet_takes_in(session):
                refuse("handed", "이미 접수를 마친 녹음입니다.")
                return
            if not self._meet_audit_and_save_handover_or_503(
                    backend, session, {"id": "", "intake": "received"}, "unassigned/stop"):
                return
        self._write_json(HTTPStatus.OK, {"ok": True, "session_id": session.session_id, "complete": True,
                                         "receipts": proof["receipts"]})

    def _meet_audit_and_save_handover_or_503(self, backend, session, handed_to: dict, action: str, **detail) -> bool:
        with session._lock:
            if not self._meet_unassigned_audit_or_503(backend, action, session.session_id, **detail):
                return False
            try:
                session.save_handover(handed_to)
                return True
            except OSError:
                _LOG.warning("handover not saved", exc_info=True)
        try:
            access.audit(backend.session_manager.base_dir, self._meet_identity()["id"], action, session.session_id,
                         "failed", **detail)
        except OSError:
            _LOG.warning("access audit not saved", exc_info=True)
        self._err(HTTPStatus.SERVICE_UNAVAILABLE, "저장하지 못했습니다. 잠시 뒤 다시 시도해 주세요.")
        return False

    def _handle_meet_unassigned_assign(self) -> None:
        """{session_id, account}."""
        backend = self._meet_unassigned_backend_or_403()
        if backend is None:
            return
        body = self._meet_read_json() or {}
        asked, account = body.get("session_id"), body.get("account")
        manager = backend.session_manager
        guest = isinstance(asked, str) and asked.startswith(_HIDDEN_PREFIX)
        session = None
        if guest:
            session = next((s for s in self._meet_guest_handovers(manager)
                            if asked in (s.handed_to.get("assignment_ref"), _hidden_ref(s.session_id))), None)
        elif isinstance(asked, str) and access.UNASSIGNED_ID.fullmatch(asked):
            session = manager.get_session_for_write(asked)
        if session is None:
            self._err(HTTPStatus.NOT_FOUND, "접수한 녹음을 찾을 수 없습니다.")
            return
        people = self._meet_unassigned_people_or_503()
        if people is None:
            return
        who = self._meet_identity()
        with session._lock:
            if guest:
                audience = self._meet_audience(backend, session)
                if (not self._meet_guest_handover_ready(session)
                        or not (access.guest_unassigned(session.handed_to) or session.handed_to.get("assignment_ref"))
                        or self._meet_blocked_by_pc_policy(session) or not audience.allows_guest_assignment(who)):
                    self._err(HTTPStatus.NOT_FOUND, "주인을 지정할 녹음을 찾을 수 없습니다.")
                    return
                if manager.get_session_for_write(session.session_id) is not session:
                    self._err(HTTPStatus.NOT_FOUND, "주인을 지정할 녹음을 찾을 수 없습니다.")
                    return
            if session.handed_to.get("id"):
                if session.handed_to["id"] == account:
                    self._write_json(HTTPStatus.OK, {"ok": True, "session_id": asked})
                else:
                    self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "handed",
                                                           "error": "이미 주인을 지정한 녹음입니다."})
                return
            ready = access.guest_unassigned(session.handed_to) if guest else \
                access.unassigned_state(session.handed_to) == "received"
            if not ready:
                self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "intake-unfinished",
                                 "error": "접수를 마치지 않은 녹음에는 주인을 지정할 수 없습니다."})
                return
            picked = next((a for a in _member_choices(people) if a["id"] == account), None)
            if picked is None or account == who["id"] or (guest and not audience.allows_guest_assignment(picked)):
                self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "account-unavailable",
                                 "error": "주인으로 지정할 수 없는 계정입니다. 사용 중인 다른 계정을 골라 주세요."})
                return
            event = {"subject": {"user": account}}
            handed_to = {"id": account, "name": picked.get("name") or ""}
            if guest:
                handed_to["assignment_ref"] = asked
            if not self._meet_audit_and_save_handover_or_503(
                    backend, session, handed_to, "unassigned/assign", **event):
                return
        self._write_json(HTTPStatus.OK, {"ok": True, "session_id": asked})

    def _meet_title_too_long(self) -> None:
        self._write_json(
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "block": "title-too-long", "retryable": False,
             "error": "제목이 너무 깁니다. 제목을 짧게 바꿔 다시 시도해 주세요."},
        )

    def _meet_start_recording(self, backend, body: dict, device_key: str = "") -> None:
        intent, bad_intent = self._meet_clean_info({k: body[k] for k in ("agenda", "meeting_purpose", "participants_status") if k in body})
        if bad_intent:
            self._err(HTTPStatus.BAD_REQUEST, "입력값이 올바르지 않습니다: " + ", ".join(bad_intent))
            return
        title = self._meet_clean_text(body.get("title"), 200)
        title_snapshot = self._meet_clean_text(body.get("title_ui_snapshot"), 200)
        project = self._meet_clean_text(body.get("project"), 200)
        project_source = self._meet_clean_project_source(body.get("project_source"))
        project_id = self._meet_clean_project_id(body.get("project_id"))
        venue = self._meet_clean_text(body.get("venue"), 200)
        author_model = self._meet_clean_author_model(body.get("author_model"))
        speech_language = self._meet_clean_speech_language(body.get("speech_language"))
        owner = self._meet_clean_text(body.get("owner"), 100)
        mime = self._meet_clean_mime(body.get("mime_type"))
        meeting_date, date_ok = self._meet_clean_date(body.get("meeting_date"))
        profile, audience, audience_err = self._meet_audience_profile(
            body.get("audience"), body.get("profile"))
        if audience_err is not None:
            self._write_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, **audience_err}
            )
            return
        time_zone, tz_ok = self._meet_clean_time_zone(body.get("time_zone"))
        bad_fields = []
        if title is None:
            bad_fields.append("title")
        if title_snapshot is None:
            bad_fields.append("title_ui_snapshot")
        if project is None:
            bad_fields.append("project")
        if project_source is None:
            bad_fields.append("project_source")
        if project_id is None:
            bad_fields.append("project_id")
        if venue is None:
            bad_fields.append("venue")
        if author_model is None:
            bad_fields.append("author_model")
        if speech_language is None:
            bad_fields.append("speech_language")
        if owner is None:
            bad_fields.append("owner")
        if mime is None:
            bad_fields.append("mime_type")
        if not date_ok:
            bad_fields.append("meeting_date")
        if not tz_ok:
            bad_fields.append("time_zone")
        if bad_fields:
            self._write_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False,
                 "error": f"입력값이 올바르지 않습니다: {', '.join(bad_fields)}"},
            )
            return
        # 회의일은 손으로 넣지 않는다(2026-09-21): 화면이 보낸 녹음 시작 시각
        # (회의 시간대 오프셋 포함)에서 날짜를 정한다. 둘 다 없으면 서버 현지 오늘.
        from realminute.recording import parse_file_modified_at
        started_at = parse_file_modified_at(body.get("recording_started_at"), time_zone)
        if not meeting_date:
            meeting_date = (started_at or self._meet_today(time_zone))[:10]
        # 중단복구(표 1·2c): 선택 입력 형식은 세션 생성 전에 전부 검사한다.
        # 생성 뒤 400이면 화면이 ID를 몰라 숨은 세션이 생긴다.
        from realminute.recording import (
            clean_memo_blocks,
            clean_participants_text,
            clean_speaker_mapping,
        )
        mapping_body = body.get("speaker_mapping")
        speaker_mapping = None
        if mapping_body:
            speaker_mapping, mapping_ok = clean_speaker_mapping(mapping_body)
            if not mapping_ok:
                self._err(HTTPStatus.BAD_REQUEST, "화자 매핑 형식이 올바르지 않습니다.")
                return
        blocks_body = body.get("memo_blocks")
        memo_blocks = None
        if blocks_body:
            memo_blocks, blocks_ok = clean_memo_blocks(blocks_body)
            if not blocks_ok:
                self._err(HTTPStatus.BAD_REQUEST, "메모 블록 형식이 올바르지 않습니다.")
                return
        participants_body = body.get("participants_text")
        participants_text = None
        if participants_body:
            participants_text, participants_ok = clean_participants_text(participants_body)
            if not participants_ok:
                self._err(HTTPStatus.BAD_REQUEST, "참석자 형식이 올바르지 않습니다.")
                return
        who = self._meet_identity()
        # 준비 중 회의(#228 C): prepare면 녹음 없이 「준비 중」으로 만든다. prepared_session_id면 그 회의를
        # 녹음으로 넘겨받는다. 넘겨받을 때 제목·정보·메모·참석자는 서버 것을 둔다(동료가 쓴 것을 덮지 않게).
        # 넘겨받지 못하면(이미 다른 기기가 시작함·정리됨) 예전처럼 새 회의를 만들고 그 사유를 알린다.
        prepare = body.get("prepare") is True
        prepared_sid = body.get("prepared_session_id")
        from realminute.recording import clean_mic_info
        mic_info = {} if prepare else clean_mic_info(body.get("mic_info"))
        adopt_block = ""
        from realminute.recording import backups
        private_notice = ""
        backup_standing = self._meet_backup_standing(backend, body)
        if backup_standing == "unknown":
            self._meet_refuse_own(backup_standing)
            return
        if backup_standing == "removed":
            project_source, project_id, private_notice = "etc", "", _PRIVATE_NOTICE
        elif not prepare and "backup_of" in body:
            backup_of = body.get("backup_of")
            if self._meet_gated() and self._meet_session(backend, backup_of) is None:
                return
            if not isinstance(backup_of, str) or not _MEET_SESSION_RE.match(backup_of):
                self._write_json(HTTPStatus.BAD_REQUEST, {
                    "ok": False, "block": "invalid-backup",
                    "error": "함께 녹음 요청이 올바르지 않습니다. 회의 목록에서 그 회의를 열어 다시 시도하세요."})
                return
            try:
                backup, adopt_block = backups.start(
                    backend.session_manager, backend.backup_manager, backup_of, cloud=body.get("relay") == "cloud",
                    mime_type=mime, meeting_date=meeting_date, profile=profile, audience=audience,
                    owner=who.get("id") or owner, owner_name=who.get("name") or None,
                    speech_language=speech_language, recording_started_at=started_at, time_zone=time_zone,
                    device_recording_key=device_key)
            except OSError as exc:
                if getattr(exc, "errno", None) == errno.ENAMETOOLONG:
                    self._meet_title_too_long()
                    return
                raise
            if adopt_block == "backup-taken":
                self._write_json(HTTPStatus.CONFLICT, {
                    "ok": False, "block": adopt_block,
                    "error": "다른 기기가 이미 이 회의를 함께 녹음하고 있습니다. 메모로 참여하거나 별도 녹음을 시작하세요."})
                return
            if backup is None:
                if adopt_block == "no-meeting":
                    self._write_json(HTTPStatus.NOT_FOUND, {
                        "ok": False, "block": adopt_block,
                        "error": "함께 녹음할 회의를 찾을 수 없습니다. 별도 녹음을 시작하거나 목록에서 그 회의를 열어 메모로 참여하세요."})
                elif adopt_block == "not-portal":
                    self._write_json(HTTPStatus.CONFLICT, {
                        "ok": False, "block": adopt_block,
                        "error": "이 회의는 함께 녹음을 지원하지 않는 방식으로 녹음 중입니다. 메모로 참여하거나 별도 녹음을 시작하세요."})
                elif adopt_block == "ended":
                    self._write_json(HTTPStatus.GONE, {
                        "ok": False, "block": adopt_block,
                        "error": "이미 마친 회의에는 함께 녹음할 수 없습니다. 메모는 그 회의 노트에 쓰세요."})
                else:
                    self._write_json(HTTPStatus.CONFLICT, {
                        "ok": False, "block": adopt_block or "sealed",
                        "error": "이 회의는 마침 처리 중이라 함께 녹음할 수 없습니다. 메모는 그 회의 노트에 쓰세요."})
                return
            if backup is not None:
                if device_key:
                    backend.session_manager.bind_device_key(backup)
                if mic_info:
                    backup.mic_info = mic_info
                    backup._save_metadata()
                _note_record(backend, backup.session_id, body)
                self._write_json(HTTPStatus.OK, {"ok": True, "session_id": backup.session_id,
                                                 "session": backup.to_dict(), "backup_of": backup.backup_of})
                return
        relay_item = body.get("relay_item")
        relay_item = relay_item if isinstance(relay_item, str) and _RELAY_ITEM_RE.match(relay_item) else ""
        adopt_only = body.get("adopt_only") is True
        if adopt_only and (prepare or not isinstance(prepared_sid, str) or not prepared_sid):
            self._err(HTTPStatus.BAD_REQUEST, "넘겨받을 준비 중 회의가 없습니다.")
            return
        if not prepare and isinstance(prepared_sid, str) and prepared_sid \
                and not self._meet_may_adopt(backend, prepared_sid):
            prepared_sid = None
            if adopt_only:
                self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
                return
        if not prepare and isinstance(prepared_sid, str) and prepared_sid:
            adopted, adopt_block = backend.session_manager.adopt_prepared(
                prepared_sid, recording_source="portal_recording", mime_type=mime,
                meeting_date=meeting_date, time_zone=time_zone, recording_started_at=started_at,
                speech_language=speech_language, audience=audience, profile=profile,
                owner=who.get("id") or owner, owner_name=who.get("name") or None,
                relay_item=relay_item, device_recording_key=device_key)
            if adopt_block == "finish-cutoff":
                existing = backend.session_manager.get_session_for_write(prepared_sid)
                if existing is not None:
                    self._meet_recording_finish_cutoff(existing)
                    return
            if adopted is None and adopt_only:
                self._write_json(HTTPStatus.CONFLICT, {
                    "ok": False, "adopted": False, "block": adopt_block,
                    "error": "이 회의는 이미 녹음으로 넘어갔습니다."})
                return
            if adopted is not None:
                self._meet_audit(backend, adopted.session_id, "allowed")
                if device_key:
                    backend.session_manager.bind_device_key(adopted)
                if mic_info:
                    adopted.mic_info = mic_info
                    adopted._save_metadata()
                if body.get("relay") == "cloud":
                    adopted.recording_relay = "cloud"
                    adopted._save_metadata()
                if speaker_mapping:
                    from realminute.recording import store_optional_inputs as _store_mapping
                    try:
                        with adopted._lock:
                            if not getattr(adopted, "_relay_reused", False) \
                                    or not adopted.has_saved_optional_input("speaker_mapping"):
                                _store_mapping(adopted, None, None, None, "", speaker_mapping)
                    except OSError:
                        pass  # 화자 매핑은 마칠 때 다시 보낼 수 있다. 녹음 시작을 막지 않는다.
                _note_record(backend, adopted.session_id, body,
                             repeat=bool(relay_item and getattr(adopted, "_relay_reused", False)))
                self._write_json(
                    HTTPStatus.OK,
                    {"ok": True, "session_id": adopted.session_id, "session": adopted.to_dict(),
                     "adopted": True, **self._meet_discard_hint(backend, adopted)},
                )
                return
        device_time = body.get("recording_started_at") if device_key or body.get("relay") == "cloud" else None
        if kept_out := self._meet_kept_out(backend, project_source, project_id,
                                           device_time or datetime.now(timezone.utc).isoformat()):
            project_source, project_id, private_notice = "etc", "", _KEPT_OUT_NOTICES[kept_out]
        try:
            session = self._meet_create_input(
                backend, status="preparing" if prepare else "recording",
                title=title_snapshot or title,
                title_source=("explicit" if (title_snapshot or title) not in ("", "회의") else
                              "default" if (title_snapshot or title) == "회의" else
                              "blank" if "title" in body else "missing"),
                title_input=body.get("title") if isinstance(body.get("title"), str) else "",
                title_ui_snapshot=body.get("title_ui_snapshot") if isinstance(body.get("title_ui_snapshot"), str) else "",
                project=project,
                mime_type=mime,
                meeting_date=meeting_date,
                meeting_date_source="user" if body.get("meeting_date") else "",
                profile=profile,
                audience=audience,
                # 호스트가 알려 준 사람이 정본이다. 화면이 보낸 owner는 호스트가 없을 때만 쓴다.
                owner=who.get("id") or owner,
                owner_name=who.get("name") or None,
                project_source=project_source,
                project_id=project_id,
                venue=venue,
                **intent,
                author_model=author_model,
                speech_language=speech_language,
                recording_source="" if prepare else "portal_recording",
                recording_started_at=None if prepare else started_at,
                time_zone=time_zone,
                device_recording_key=device_key,
                relay_item=relay_item if body.get("relay") == "cloud" and not prepare else "",
            )
        except OSError as exc:
            if getattr(exc, "errno", None) == errno.ENAMETOOLONG:
                self._meet_title_too_long()
                return
            raise
        relay_reused = bool(getattr(session, "_relay_reused", False))
        if relay_reused and self._meet_gated() and self._meet_session(backend, session.session_id) is None:
            return
        if not relay_reused and self._meet_own_standing(backend, session) == "removed":
            self._meet_answer_blind()
        if device_key:
            backend.session_manager.bind_device_key(session)
        if mic_info:
            session.mic_info = mic_info
            session._save_metadata()
        if body.get("relay") == "cloud" and not prepare:
            # 클라우드 접수 가져오기가 연 녹음: 조각이 늦게 와도 끊김으로 보지 않는다.
            session.recording_relay = "cloud"
            session._save_metadata()
        if relay_reused and not self._meet_guest_or_editor(backend, session):
            speaker_mapping = memo_blocks = participants_text = None
        from realminute.recording import store_optional_inputs as _store_start_inputs
        # 0·1 부분: 생성 뒤 저장 중 예외가 나도 세션 ID를 돌려줘 화면이
        # 기존 세션을 회수하게 한다 (숨은 세션 방지).
        try:
            with session._lock:
                if speaker_mapping and (not relay_reused
                                        or not session.has_saved_optional_input("speaker_mapping")):
                    _store_start_inputs(session, None, None, None, "", speaker_mapping)
                if memo_blocks:
                    memo_lines.merge_outside(session, memo_blocks)
                if participants_text and (not relay_reused
                                          or not session.has_saved_optional_input("participants_text")):
                    _store_start_inputs(session, participants_text=participants_text)
                start_session = session.to_dict()
        except OSError as exc:
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False,
                 "error": f"세션은 만들었으나 선택 입력 저장에 실패했습니다: {public_error(exc)}. "
                          "같은 세션에서 입력만 다시 저장하세요.",
                 "session_id": session.session_id},
            )
            return
        _note_record(backend, session.session_id, body, repeat=bool(relay_item and relay_reused))
        reply: dict = {"ok": True, "session_id": session.session_id, "session": start_session}
        if adopt_block:
            reply.update(adopted=False, adopt_block=adopt_block)
        if private_notice and not relay_reused:
            reply["notice"] = private_notice
        self._write_json(HTTPStatus.OK, reply)

    def _handle_meet_chunk(self, qs: dict) -> None:
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        sid = (qs.get("session_id") or [""])[0]
        session = self._meet_session(backend, sid)
        if session is None:
            return
        seq_vals = qs.get("seq")
        if not seq_vals:
            self._err(HTTPStatus.BAD_REQUEST, "잘못된 seq입니다.")
            return
        seq_raw = seq_vals[0]
        if not (isinstance(seq_raw, str) and seq_raw.isascii() and seq_raw.isdigit()):
            self._err(HTTPStatus.BAD_REQUEST, "잘못된 seq입니다.")
            return
        try:
            seq = int(seq_raw)
        except ValueError:
            self._err(HTTPStatus.BAD_REQUEST, "잘못된 seq입니다.")
            return
        data = self._meet_read_body(_MEET_CHUNK_MAX)
        if data is None:
            self._meet_write_body_unread("한 번에 올릴 수 있는 크기를 넘었습니다.")
            return
        if not data:
            self._err(HTTPStatus.BAD_REQUEST, "데이터가 비어있습니다.")
            return
        self._meet_receive_chunk(backend, session, qs, seq, data)

    def _meet_receive_chunk(self, backend, session, qs: dict, seq: int, data: bytes) -> None:
        # (8차-1) 종료 뒤 도착분: 자동 종료 세션은 기존 seq/hash 대조를 먼저 한다.
        # 동일 해시면 중복 저장 없이 200 dedup, 다른 해시면 409 충돌, 미수신만
        # 안전 수신한다. 수동 종료 뒤 조각은 범위를 벗어나므로 409다.
        if session.status != "recording" and not session.finish_meeting().recording_finish_requested:
            if not session.late_chunk_recovery_open() and not session.can_fill_audio_gap(seq):
                self._write_json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "block": "session-completed",
                     "error": "이미 종료된 녹음에는 올릴 수 없습니다."},
                )
                return
            import hashlib as _ck_hashlib
            digest = _ck_hashlib.sha256(data).hexdigest()
            try:
                seen = (session.chunk_index or {}).get(str(seq))
            except Exception:
                seen = None
            if isinstance(seen, dict) and seen.get("sha") == digest \
                    and seen.get("len") == len(data):
                # 조립이 확정 실패로 멈춘 조각이면 재전송을 계기로 다시 붙인다(#33).
                # 오디오가 손상됐으면(#96) 붙지 않은 조각이므로 200 중복
                # 성공으로 알리지 않고 audio-damaged 409로 알린다.
                session.restore_chunk_part(seq, data)
                try:
                    session.retry_pending_assembly()
                except Exception:
                    pass
                try:
                    gate = session.chunk_gate()
                except Exception:
                    gate = {}
                damaged_msg = ""
                try:
                    if isinstance(gate, dict) and gate.get("damaged"):
                        damaged_msg = str(gate.get("damage_error") or "")
                    if not damaged_msg:
                        damaged_msg = str(getattr(session, "audio_damaged", "") or "")
                except Exception:
                    pass
                if damaged_msg:
                    self._write_json(
                        HTTPStatus.CONFLICT,
                        {"ok": False, "block": "audio-damaged",
                         "error": damaged_msg,
                         "session_id": session.session_id,
                         "bytes_written": session.bytes_written,
                         "chunks_received": session.chunks_received,
                         "expected_seq": session._expected_chunk_seq(),
                         "missing": session._missing_chunk_seqs()},
                    )
                    return
                if session.audio_gap_ack and not session.verify_effective_audio().get("ok"):
                    self._write_json(HTTPStatus.CONFLICT, {
                        "ok": False, "block": "gap-unverified",
                        "error": "빠진 구간을 제외한 음성 사본을 확인하지 못했습니다.",
                        "session_id": session.session_id})
                    return
                self._write_json(
                    HTTPStatus.OK,
                    {"ok": True, "bytes_written": session.bytes_written,
                     "chunks_received": session.chunks_received,
                     "dedup": True,
                     "expected_seq": session._expected_chunk_seq(),
                     "missing": session._missing_chunk_seqs()},
                )
                return
            if isinstance(seen, dict):
                self._write_json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "block": "chunk-conflict",
                     "error": "같은 번호에 다른 음성이 왔습니다. 새로고침 뒤 상태를 확인하고, "
                              "해결되지 않으면 회의 제목과 날짜를 운영자에게 알려 주세요.",
                     "session_id": session.session_id,
                     "bytes_written": session.bytes_written,
                     "chunks_received": session.chunks_received,
                     "expected_seq": session._expected_chunk_seq(),
                     "missing": session._missing_chunk_seqs()},
                )
                return
            # 미수신 번호는 아래 append로 안전 수신·조립한다.
        # 중단복구(표 2): 번호·해시로 검증한 뒤에만 이어 붙인다.
        # stopped는 해시 충돌과 다르다. 자동 종료 뒤 미수신 번호는 복구
        # 수신돼 200으로 돌려주고(recovered), 그 밖의 종료-뒤-도착(수동
        # 종료·단건)은 session-completed 409로 알린다. chunk-conflict(영구
        # 실패)로 알리면 화면이 조각을 버리고 마침이 영원히 막힌다.
        finish_at = (qs.get("recording_finish_at") or [""])[0]
        captured_before = (qs.get("captured_before") or [""])[0]
        if finish_at and (not session.owner or self._meet_identity().get("id") != session.owner):
            finish_at = None
        res = session.append_chunk_checked(data, seq=seq, recover_auto_stop=True,
                                           finish_at=finish_at, captured_before=captured_before)
        if res.get("finish_cutoff"):
            self._meet_recording_finish_cutoff(session)
            return
        if res.get("damaged"):
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "audio-damaged",
                 "error": res.get("error") or "녹음 파일 일부가 손상되었습니다.",
                 "session_id": session.session_id,
                 "bytes_written": res.get("bytes_written"),
                 "chunks_received": res.get("chunks_received"),
                 "expected_seq": res.get("expected_seq"),
                 "missing": res.get("missing")},
            )
            return
        if res.get("rejected"):
            self._write_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "block": "chunk-seq-out-of-range",
                 "error": res.get("error") or "거절: 조각 번호가 범위를 벗어났습니다.",
                 "session_id": session.session_id,
                 "bytes_written": res.get("bytes_written"),
                 "chunks_received": res.get("chunks_received"),
                 "expected_seq": res.get("expected_seq"),
                 "missing": res.get("missing")},
            )
            return
        if res.get("conflict") and not res.get("stopped"):
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "chunk-conflict",
                 "error": "같은 번호에 다른 음성이 왔습니다. 새로고침 뒤 상태를 확인하고, "
                          "해결되지 않으면 회의 제목과 날짜를 운영자에게 알려 주세요.",
                 "session_id": session.session_id,
                 "bytes_written": res.get("bytes_written"),
                 "chunks_received": res.get("chunks_received"),
                 "expected_seq": res.get("expected_seq"),
                 "missing": res.get("missing")},
            )
            return
        if res.get("stopped") and not res.get("dedup") \
                and not res.get("recovered"):
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "session-completed",
                 "error": "이미 종료된 녹음에는 올릴 수 없습니다."},
            )
            return
        try:
            sent_while_recording = session.recording_relay != "cloud" and not access.unassigned_state(session.handed_to)
            auto_stopped = sent_while_recording and not session.awaits_held_audio() \
                and session.auto_stop_if_overdue()
        except Exception:
            auto_stopped = False
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "bytes_written": res.get("bytes_written"),
             "chunks_received": res.get("chunks_received"),
             "dedup": bool(res.get("dedup")),
             "expected_seq": res.get("expected_seq"),
             "missing": res.get("missing"),
             "auto_stopped": auto_stopped,
             "stop_reason": getattr(session, "stop_reason", "")},
        )
        # (7차-1) 자동 종료 뒤 늦은 수신 정리: 기대 수·길이를 이어받는다.
        # 수동 종료 세션은 위에서 409이므로 여기 오지 않는다.
        if session.status == "completed" and session.stop_reason == "auto" and not session.audio_gap_ack:
            try:
                session.absorb_late_chunks()
            except Exception:
                pass

    @staticmethod
    def _meet_log_stop_refused(session, block: str, missing) -> None:
        _LOG.warning("stop refused: session=%s block=%s missing=%s",
                     session.session_id, block, list(missing or [])[:20])

    @staticmethod
    def _meet_damaged_parts_text(gate: dict) -> str:
        from realminute.recording import missing_time_ranges
        seqs = [seq for first, end in gate.get("damaged_ranges") or [] for seq in range(first, end)]
        if not seqs:
            return ""
        times = ", ".join(f"{first}–{end}" for first, end in missing_time_ranges(seqs)[:10])
        return (f"받은 조각 {', '.join(map(str, seqs[:10]))}번({times})의 음성이 손상됐습니다. "
                "녹음한 기기에서 이 회의를 열어 다시 보내 주세요.")

    @staticmethod
    def _meet_gap_fields(gate: dict) -> dict:
        return {"missing_ranges": gate.get("missing_ranges", []),
                "damaged_ranges": gate.get("damaged_ranges", []),
                "gap_times": gate.get("gap_times", []),
                "gap_handoff": not gate.get("unassembled") and not gate.get("damaged_ranges")}

    def _meet_stop_chunk_blocked(self, session, gate: dict) -> bool:
        if gate.get("ok"):
            return False
        if gate.get("block") in ("finish-cutoff", "finish-pending", "recording-recovered"):
            self._write_json(HTTPStatus.CONFLICT, {**gate, "session": session.to_dict()})
            return True
        unassembled = gate.get("unassembled") or []
        missing = gate.get("missing") or []
        block = gate.get("block") if gate.get("block") in ("gap-unusable", "gap-unverified") \
            else "chunk-unassembled" if not missing and unassembled else "chunk-gap"
        self._meet_log_stop_refused(session, block, missing or unassembled)
        if block in ("gap-unusable", "gap-unverified"):
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": block, "error": gate["error"],
                "session_id": session.session_id})
            return True
        if block == "chunk-unassembled":
            shown = ", ".join(str(n) for n in unassembled[:10])
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "chunk-unassembled",
                 "error": self._meet_damaged_parts_text(gate) or (
                     f"받은 조각 {shown}번을 음성 파일에 붙이지 못했습니다. "
                     "저장 공간을 확인한 뒤 다시 시도하세요."),
                 "session_id": session.session_id,
                 "unassembled": unassembled,
                 "damaged_ranges": gate.get("damaged_ranges", []),
                 "gap_times": gate.get("gap_times", []),
                 "expected_seq": gate.get("assembled_seq")},
            )
        else:
            shown = ", ".join(str(n) for n in missing[:10])
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "chunk-gap",
                 "error": f"조각 {shown}번이 오지 않아 녹음을 마칠 수 없습니다. "
                          "이어보내기가 끝나면 다시 시도하세요."
                          + (f" {damaged}" if (damaged := self._meet_damaged_parts_text(gate)) else ""),
                 "session_id": session.session_id,
                 "missing": missing,
                 **self._meet_gap_fields(gate),
                 "expected_seq": gate.get("assembled_seq")},
            )
        return True

    def _meet_recording_finish_hold(self, session, finish_at) -> bool:
        if not session.acknowledge_recording_finish_hold(finish_at):
            return False
        self._write_json(HTTPStatus.OK, {"ok": True, "session": session.to_dict()})
        return True

    def _handle_meet_stop(self, *, body: dict | None = None) -> None:
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        if body is None:
            body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        guest = self._meet_guest()
        if not guest and session.recording_upload_complete() \
                and self._meet_access_level(backend, session) < access.EDIT:
            self._write_json(HTTPStatus.OK, {"ok": True, "session": session.to_dict(),
                                             "damaged_ranges": session.accepted_damaged_ranges()})
            return
        # Repeat stops (#83) take the same path as the first one: the checks,
        # confirmation and input saves below are re-run so a retry can finish
        # what a failed request left undone, and RecordingSession.stop keeps
        # the first stop's time, length and reason (and retries its save).
        if session.status == "preparing":
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "not-started", "session_id": session.session_id,
                 "error": "아직 녹음하거나 파일을 올리지 않은 회의입니다."},
            )
            return
        memo_came_late = False
        left_out_labels: list = []
        audio_pending = self._meet_audio_pending(session)
        if not guest and isinstance(body.get("guest_only_fields"), list):
            body = {key: value for key, value in body.items() if key not in body["guest_only_fields"]}
        finish_at = body.get("recording_finish_at")
        if not session.owner or self._meet_identity().get("id") != session.owner:
            finish_at = None
        if block := session.finish_stop_block(finish_at):
            self._meet_stop_chunk_blocked(session, block)
            return
        finish_unverified = bool(finish_at and body.get("recording_finish_unverified") is True)
        from realminute.recording import (
            StopMetadataSaveError, clean_mic_events, clean_gap_evidence,
            clean_stopper_chunks, confirmed_damaged_seqs, unrecoverable_chunk_seqs,
        )
        try:
            gap_ack = unrecoverable_chunk_seqs(body)
        except ValueError:
            self._err(HTTPStatus.BAD_REQUEST, "복구할 수 없는 조각 번호가 올바르지 않습니다.")
            return
        try:
            confirmed_damaged = confirmed_damaged_seqs(body)
        except ValueError:
            self._err(HTTPStatus.BAD_REQUEST, "확인한 빠진 구간이 올바르지 않습니다.")
            return
        if confirmed_damaged and not guest and self._meet_access_level(backend, session) < access.EDIT:
            self._meet_audit(backend, session.session_id, "denied")
            self._write_json(HTTPStatus.FORBIDDEN, {
                "ok": False, "block": "gap-confirm-denied",
                "error": "빠진 구간을 두고 이 녹음을 마칠 권한이 없습니다. 회의 관리자에게 문의해 주세요.",
                "session_id": session.session_id})
            return
        try:
            stopper_chunks = clean_stopper_chunks(body)
        except ValueError:
            self._err(HTTPStatus.BAD_REQUEST, "거절: 멈춘 기기의 조각 근거가 올바르지 않습니다.")
            return
        if finish_at and (gap_ack or confirmed_damaged or body.get("chunk_total") is None):
            self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "finish-pending",
                             "error": "종료 전에 확인한 조각 수로 보관을 확인해 주세요."})
            return
        gap_evidence = clean_gap_evidence(body)
        # 녹음 중에 이미 받은 목록이 더 길면 둔다: 창이 닫힌 뒤 열린 기기 등
        # 짧은 목록을 가진 마침이 기록을 지우지 않게 한다. 비교·교체·저장을 같은
        # 세션 잠금 안에서 한다(겹친 주기 보고와 마침이 짧은 목록을 남기지 않게, #552).
        session.keep_longer_mic_events(clean_mic_events(body.get("mic_events")))
        dur = body.get("duration_seconds")
        if dur is not None and (
            not is_finite_number(dur) or dur < 0 or dur > 86400
        ):
            self._err(HTTPStatus.BAD_REQUEST, "녹음 길이가 올바르지 않습니다.")
            return
        # P0-1·(4차-D1): 조각 게이트. chunked 녹음의 마침에는 최종 생성 수
        # (chunk_total)가 필수다. 생략·과소값으로는 마지막 누락을 우회하지
        # 못한다. 중간 누락의 임의 수용(allow_gaps)은 안전 거절한다.
        if body.get("allow_gaps") not in (None, False) and not gap_ack:
            self._write_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "block": "gaps-not-accepted",
                 "error": "거절: 빠진 조각을 수용하고 마칠 수 없습니다. "
                          "이어보내기가 끝나면 다시 시도하고, 해결되지 않으면 "
                          "회의 제목과 날짜를 운영자에게 알려 주세요.",
                 "session_id": session.session_id},
            )
            return
        try:
            chunked_stop = session.chunk_mode == "chunked" or bool(session.chunk_index)
        except Exception:
            chunked_stop = False
        if chunked_stop and ("chunk_total" not in body or body["chunk_total"] is None):
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "chunk-total-missing",
                 "error": "조각 녹음의 마침에는 최종 생성 수가 필요하나 요청에 없습니다. "
                          "이전 형식의 녹음이라 이 화면에서는 마칠 수 없습니다. "
                          f"받은 조각은 보존돼 있으니 세션 {session.session_id}와 함께: "
                          "기존 회의를 삭제하고 다시 녹음하거나, 운영자에게 전달하세요.",
                 "session_id": session.session_id},
            )
            return
        if "chunk_total" in body and body["chunk_total"] is not None:
            total_raw = body["chunk_total"]
            if not is_whole_number(total_raw, high=100000):
                self._err(HTTPStatus.BAD_REQUEST, "거절: chunk_total은 0 이상의 정수로만 지정하세요.")
                return
            # 과소값 거절: 받은 최대 번호보다 작은 수는 정확하지 않다.
            try:
                received = {int(k) for k in (session.chunk_index or {}).keys()}
            except (TypeError, ValueError):
                received = set()
            if (received and total_raw < max(received) + 1) or (finish_unverified and total_raw == 0):
                if finish_unverified and self._meet_recording_finish_hold(session, finish_at):
                    return
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "block": "chunk-total-short",
                     "error": f"거절: 최종 수({total_raw})가 받은 조각보다 작습니다. "
                              "화면을 새로고침하고 이어보내기부터 다시 하세요.",
                     "session_id": session.session_id},
                )
                return
            produced_raw = body.get("chunk_produced")
            produced_val = None
            if produced_raw is not None:
                if not is_whole_number(produced_raw, high=100000):
                    self._err(HTTPStatus.BAD_REQUEST, "거절: chunk_produced는 0 이상의 정수로만 지정하세요.")
                    return
                if produced_raw < total_raw:
                    self._write_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "block": "chunk-total-short",
                         "error": "거절: 생성 총수가 최종 수보다 작습니다.",
                         "session_id": session.session_id},
                    )
                    return
                produced_val = produced_raw
            # (7차-1) 명시 수용 없는 제외분은 정상 완료 게이트를 열지 않는다.
            # 늦은 조각은 자동 종료 뒤 같은 세션에 받아지므로, produced가 total을
            # 넘는 마침은 받지 않은 조각을 숨기는 것으로 보고 409다.
            if produced_val is not None and produced_val > total_raw \
                    and session.status != "completed":
                dropped = produced_val - total_raw
                self._meet_log_stop_refused(session, "excluded-unaccepted",
                                            range(total_raw, produced_val))
                self._write_json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "block": "excluded-unaccepted",
                     "error": f"조각 {dropped}건이 서버에 오지 않아 마침을 확정할 수 없습니다.",
                     "session_id": session.session_id},
                )
                return
            # (6차-1) auto 덮어쓰기는 주장 범위 완성이 증명될 때만 된다.
            try:
                finalize_ok = session.set_expected_chunks(
                    total_raw, produced_val, "client", unrecoverable=gap_ack,
                    finish_at=finish_at, finish_unverified=finish_unverified)
            except Exception:
                finalize_ok = False
            if not finalize_ok:
                if finish_unverified and self._meet_recording_finish_hold(session, finish_at):
                    return
                if block := session.finish_stop_block(finish_at):
                    self._meet_stop_chunk_blocked(session, block)
                    return
                gate = session.gap_stop_gate()
                missing_claim = sorted(set(range(total_raw)) - received)[:10]
                self._meet_log_stop_refused(session, "chunk-gap", missing_claim)
                shown = ", ".join(str(n) for n in missing_claim)
                self._write_json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "block": "chunk-gap",
                     "error": f"조각 {shown}번이 오지 않아 마침을 확정할 수 없습니다. "
                              "이어보내기가 끝나면 다시 시도하세요.",
                     "session_id": session.session_id,
                     "missing": sorted(set(range(total_raw)) - received)[:200],
                     **self._meet_gap_fields(gate)},
                )
                return
        try:
            gate = session.gap_stop_gate(gap_ack, confirmed_damaged)
        except Exception:
            gate = {"ok": True, "missing": [], "mode": "none"}
        if not gate.get("ok") and finish_unverified and self._meet_recording_finish_hold(session, finish_at):
            return
        if self._meet_stop_chunk_blocked(session, gate):
            return
        # 2026-09-14 F6: 중지 시점의 설정·메모를 즉시 서버에 저장한다.
        # 전사 요청까지 도달하지 못해도(전송 멈춤·탭 종료 등) 탭 안의 값이
        # 소실되지 않는다. 검증 실패 시 중지 자체는 막지 않고 경고만 남긴다.
        # 데스크톱 개편: 시간 메모 블록도 함께 저장한다.
        # 2026-09-21: 프로필이 규격 밖이면 중지는 진행하고 프로필은 저장하지
        # 않으며 응답 warnings에 사유를 남긴다(조용히 건너뛰지 않는다).
        warnings: list = []
        if gate.get("damaged") or getattr(session, "audio_damaged", ""):
            warnings.append(str(gate.get("damage_error")
                                or getattr(session, "audio_damaged", "")
                                or "녹음 파일 일부가 손상되었습니다."))
        warned_fields: list = []
        # 녹음 중에 서버에 닿지 못해 저장하지 못한 회의 정보(PC가 꺼진 채 녹음 등)는 마침에 함께 온다.
        # 형식이 틀린 칸은 저장하지 않고 info_warnings로만 알린다. warnings는 화면이 회의록 만들기를 멈추는
        # 신호이므로 넣지 않는다(정보는 노트에서 언제든 고칠 수 있다).
        info, bad_info = self._meet_clean_info(body)
        project_refused = ""
        with session._lock:
            if guest and session.status != "recording":
                body, left_out_labels, memo_came_late = self._meet_guest_late_note(session, body, audio_pending)
                info, bad_info = self._meet_clean_info(body)
            if not self._meet_guest_or_editor(backend, session):
                info, bad_info, body = {}, [], {}
            if memo_came_late:
                warnings.append("녹음이 끝난 뒤에 온 메모는 저장하지 않았습니다.")
                warned_fields.append("memo_blocks")
            self._meet_strip_left_project(backend, session, info)
            if self._meet_deny_project_change(backend, session, info):
                for key in info_cas.PROJECT_KEYS:
                    info.pop(key, None)
                bad_info = [*bad_info, "project"]
            if info:
                with self._meet_wiki_refusal_hold(backend, session, info) as project_refused:
                    if project_refused:
                        for key in info_cas.PROJECT_KEYS:
                            info.pop(key, None)
                    self._meet_apply_info(session, info)
            if "audience" in body or "profile" in body or "memo_text" in body \
                    or "speaker_mapping" in body or "memo_blocks" in body \
                    or "participants_text" in body:
                from realminute.recording import (
                    clean_memo_blocks,
                    clean_optional_memo,
                    clean_participants_text,
                    clean_speaker_mapping,
                    store_optional_inputs,
                )
                profile, audience, audience_err = self._meet_audience_profile(
                    body.get("audience"), body.get("profile"))
                if audience_err is not None:
                    detail = audience_err.get("detail") or audience_err.get("error", "")
                    warnings.append(f"profile 값이 규격 밖이라 저장하지 않았습니다: {detail}")
                else:
                    if profile is not None:
                        session.doc_profile = profile
                    if audience:
                        session.audience = audience
                memo_text, memo_ok = clean_optional_memo(body.get("memo_text"))
                speaker_mapping, mapping_ok = clean_speaker_mapping(body.get("speaker_mapping"))
                memo_blocks, blocks_ok = clean_memo_blocks(body.get("memo_blocks"))
                participants_text, participants_ok = clean_participants_text(
                    body.get("participants_text"))
                unsaved = None
                memo_merge_failed = None
                try:
                    if memo_blocks:
                        memo_lines.merge_outside(session, memo_blocks)
                except OSError as exc:
                    memo_merge_failed = exc
                    reason = (f"시간 메모 안전망을 저장하지 못했습니다: {public_error(exc)}. "
                              "메모 입력에서 다시 저장하세요.")
                    warnings.append(reason)
                    warned_fields.append("memo_blocks")
                    try:
                        session.note_input_warning("memo_blocks", reason)
                    except Exception:
                        pass
                try:
                    if memo_ok and mapping_ok and blocks_ok and participants_ok \
                            and (memo_text or speaker_mapping or participants_text):
                        store_optional_inputs(
                            session, memo_text, speaker_mapping=speaker_mapping,
                            participants_text=participants_text)
                except OSError as exc:
                    unsaved = exc
                field_warn = [
                    ("memo_text", memo_ok, "자유 메모", "메모 입력"),
                    ("speaker_mapping", mapping_ok, "화자 매핑", "화자 입력"),
                    ("memo_blocks", blocks_ok, "시간 메모", "메모 입력"),
                    ("participants_text", participants_ok, "참석자", "참석자 입력"),
                ]
                for field, ok, label, where in field_warn:
                    if not ok:
                        reason = f"{label} 형식이 올바르지 않아 저장하지 않았습니다. {where}에서 다시 저장하세요."
                        warnings.append(reason)
                        warned_fields.append(field)
                        try:
                            session.note_input_warning(field, reason)
                        except Exception:
                            pass
                    elif field in body and not (field == "memo_blocks" and memo_merge_failed):
                        try:
                            session.clear_input_warnings([field])
                        except Exception:
                            pass
                if unsaved is not None:
                    self._write_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"ok": False, "block": "input-unsaved",
                         "error": f"입력을 저장하지 못했습니다: {unsaved}. "
                                  "옛 보관본이 그대로 있으니 고친 뒤 다시 저장하세요.",
                         "session_id": session.session_id},
                    )
                    return
                if memo_ok and mapping_ok and blocks_ok and participants_ok:
                    session._save_metadata()
        # An in-flight receipt or larger declaration can invalidate the first
        # gate while inputs are saved. Only the shared checked stop may complete.
        try:
            gate = session.stop(duration_seconds=dur, gap_ack=gap_ack, check_chunks=True,
                                gap_evidence=gap_evidence,
                                stopper_chunks=stopper_chunks or None,
                                confirmed_damaged=confirmed_damaged,
                                finish_at=finish_at, finish_unverified=finish_unverified)
        except StopMetadataSaveError as exc:
            self._meet_stop_unsaved(session, exc)
            return
        if not gate.get("ok") and finish_unverified and self._meet_recording_finish_hold(session, finish_at):
            return
        if self._meet_stop_chunk_blocked(session, gate):
            return
        # 중단복구(표 2b): stop 성공을 전부 저장됨으로 표시하지 않기 위해
        # 서버 보관 세션을 응답에 함께 담아 화면이 전사 접수 전에 대조한다.
        stop_payload: dict = {"ok": True, "session": session.to_dict()}
        if bad_info:
            stop_payload["info_warnings"] = [
                f"회의 정보({key}) 형식이 올바르지 않아 저장하지 않았습니다. 회의 노트에서 고치세요." for key in bad_info]
        if project_refused:
            stop_payload["project_refused"] = project_refused
            stop_payload["info_warnings"] = [*stop_payload.get("info_warnings", []),
                                             _WIKI_SAVE_REFUSALS[project_refused]]
        if left_out_labels:
            stop_payload["notice"] = f"녹음이 이미 끝난 회의라 새로 적은 {', '.join(left_out_labels)} 내용은 저장하지 않았습니다."
        if warnings:
            stop_payload["warnings"] = warnings
            # 화면은 이 칸만 다시 저장한다. 저장된 칸(방에서 함께 고친 메모 등)을 기기 값으로 덮지 않게.
            stop_payload["warning_fields"] = warned_fields
        # 오디오 손상(#96)은 입력 미저장 경고와 다르다: 화면이 마침을
        # 멈추지 말고 있는 음성 그대로 진행했다는 안내로 보여주게 따로 담는다.
        try:
            damage_msg = str(gate.get("damage_error") or "")
            if not damage_msg:
                damage_msg = str(getattr(session, "audio_damaged", "") or "")
        except Exception:
            damage_msg = ""
        if damage_msg:
            stop_payload["audio_damaged"] = damage_msg
        if damaged_ranges := session.accepted_damaged_ranges():
            stop_payload["damaged_ranges"] = damaged_ranges
        if gate.get("own_audio_unused"):
            stop_payload["own_audio_unused"] = True
            stop_payload["warning"] = str(gate.get("warning") or "")
        try:  # seekable playback copy, built in the background outside any session lock
            session.schedule_playback_copy()
        except Exception:
            pass
        if guest and not session.backup_of:
            stop_payload["minutes"] = self._meet_guest_minutes(backend, session, body, finish_at)
            if access.guest_unassigned(session.handed_to) and self._meet_guest_handover_ready(session) \
                    and (choices := self._meet_hand_choices(session.session_id)):
                stop_payload["hand"] = [{"id": choice, "name": label} for choice, _, _, label in choices]
            stop_payload["device_receipts"] = session.device_receipts()
        self._write_json(HTTPStatus.OK, stop_payload)

    def _meet_guest_late_note(self, session, body: dict, audio_pending: bool) -> _GuestLateNote:
        from realminute.recording import clean_optional_memo, clean_participants_text, clean_speaker_mapping

        def stored_file(path) -> str | None:
            try:
                return read_session_text(path, encoding="utf-8")
            except FileNotFoundError:
                return ""
            except (OSError, UnicodeDecodeError):
                return None

        def chosen(field: str, text: str | None) -> str:
            text = " ".join((text or "").split())
            return "" if text == _GUEST_NOTE_DEFAULTS.get(field) else text

        stored = {field: getattr(session, field) or "" for field in (
            "venue", "agenda", "meeting_purpose", "speech_language", "meeting_time", "audience")}
        stored |= {"title": "" if session.title_source == "blank" else session.title,
                   "project": session.project or session.project_id,
                   "meeting_date": session.meeting_date if session.meeting_date_source else "",
                   "participants_text": stored_file(session.participants_raw_path),
                   "memo_text": stored_file(session.memo_raw_path),
                   "speaker_mapping": stored_file(session.speaker_mapping_path)}
        keep = {warning.get("field") for warning in session.pending_input_warnings()}
        if audio_pending:
            keep |= {"memo_blocks", *(field for field, text in stored.items()
                                      if text is not None and not chosen(field, text))}
            keep |= {part for field, parts in _GUEST_NOTE_UNITS.items() if field in keep for part in parts}
        sent = {**self._meet_clean_info(body)[0], "memo_text": clean_optional_memo(body.get("memo_text"))[0],
                "participants_text": clean_participants_text(body.get("participants_text"))[0],
                "speaker_mapping": clean_speaker_mapping(body.get("speaker_mapping"))[0]}
        left_out = [label for field, label in _GUEST_NOTE_LABELS.items()
                    if field not in keep and chosen(field, sent.get(field)) not in ("", chosen(field, stored[field]))]
        memo_left_out = "memo_blocks" not in keep and self._meet_memo_missing(session, body)
        kept = {key: value for key, value in body.items() if key not in _GUEST_NOTE_FIELDS or key in keep}
        return _GuestLateNote(kept, left_out, memo_left_out)

    @staticmethod
    def _meet_memo_missing(session, body: dict) -> bool:
        from realminute.recording import clean_memo_blocks
        blocks, readable = clean_memo_blocks(body.get("memo_blocks"))
        if not readable:
            return True
        stored = memo_lines.read_blocks(session) if blocks else []
        held = {block["id"] for block in stored} | {memo_lines.norm(block["text"]) for block in stored}
        return any(block["id"] not in held and memo_lines.norm(block["text"]) not in held for block in blocks or [])

    @staticmethod
    def _awaiting_damaged_original(session, body: dict) -> bool:
        from realminute.recording import confirmed_damaged_seqs
        if body.get("damaged_resent") is True:
            return False
        left_out = {seq for first, end in session.accepted_damaged_ranges() for seq in range(first, end)}
        return any(session.can_fill_audio_gap(seq) for seq in left_out - set(confirmed_damaged_seqs(body)))

    def _meet_guest_minutes(self, backend, session, body: dict, finish_at) -> Literal["requested", "skipped", "failed"]:
        from realminute import authoring_choices, press as presses, reference_consent

        job = backend.job_store.latest(session.session_id, "minutes")
        if job is not None:
            return "failed" if job.get("stage") in ("failed", "cancelled") else "requested"
        short = session.status == "completed" and session.duration_seconds < MIN_AUDIO_SEC \
            and body.get("duration_seconds") is not None
        if body.get("interrupted") is True or short or self._meet_transcribe_blocked(session) is not None:
            return "skipped"
        if self._awaiting_damaged_original(session, body):
            return "skipped"
        press_kw = self._press_kw(backend, body)
        account_id = self._requester_id()
        if backend.finish_refusal(session, press_kw.get("press"), account_id):
            return "skipped"
        root = backend.session_manager.base_dir
        choice = authoring_choices.writer_for(root, session.author_model, account_id)
        request_info: dict = {
            "dry_run": False, "mode": "live", "profile": None, "meeting_date": None,
            "reuse_transcript": True, "memo_only": False, "accept_low_transcript": False,
            "speech_language": getattr(session, "speech_language", "ko"),
            "stored_inputs": {}, "transcription_free": False,
        }
        reference_kw: dict = {}
        if (getattr(backend, "takes_press", True) and choice is not None
                and reference_consent.supports_reference_consent(choice.id)):
            if not choice.excerpts:
                reference_kw = {"allow_excerpts": False, "reference_proof": None}
            else:
                places = sorted(presses.writer_places(choice.id) if choice.places is None else choice.places)
                owner_id = access._lead(session.owner, session.prepared_by, "", session.handed_to)
                if owner_id == self._meet_identity().get("id"):
                    owner_id = ""
                answer, _ = reference_consent.parse_request_answer(
                    root, owner_id, places, body.get("reference_consent"), is_guest=True,
                )
                _, action = reference_consent.decide_start(
                    press="guest_stop", ai="tools", admin_excerpts=True, tools_locked=True, answer=answer,
                )
                editor = access.ReferenceEditor(session.session_id, lead_only=True) if _ACCESS else None
                if action == "with" and owner_id and (
                        editor is None or access.may_send_reference(root, owner_id, editor)):
                    proof = reference_consent.make_proof(owner_id, places, "always", editor=editor)
                    reference_kw = {"allow_excerpts": True, "reference_proof": proof}
                else:
                    request_info.update(_AWAITING_REFERENCE_CONSENT)
                    # A transcript-only job sends to the voice places alone and refuses a wider press.
                    press_kw = {"press": {"sends_to": sorted(authoring_choices.voice_places(root, account_id))}}
        replies: list = []
        send = self._write_json
        self._write_json = lambda status, payload, **kw: replies.append(status)
        try:
            self._meet_queue_transcription(backend, session, request_info, [], finish_at=finish_at,
                                           press_kw=press_kw, reference_kw=reference_kw)
        finally:
            self._write_json = send
        return "requested" if replies == [HTTPStatus.ACCEPTED] else "failed"

    def _meet_stop_unsaved(self, session, exc: OSError) -> None:
        """The stop or its confirmation is held in memory but not on disk; a
        repeat stop retries the write, so say so instead of reporting success."""
        self._write_json(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"ok": False, "block": "stop-unsaved",
             "error": f"마침 기록을 저장하지 못했습니다: {public_error(exc)}. "
                      "저장 공간을 확인한 뒤 마침을 다시 누르세요.",
             "session_id": session.session_id},
        )

    def _meet_create_input(self, backend, **params):
        if self._meet_guest():
            params["handed_to"] = {"id": ""}
        return backend.session_manager.create_session(**params)

    @staticmethod
    def _meet_guest_handover_ready(session) -> bool:
        preparer = (session.prepared_by or {}).get("id")
        return (not session.metadata_damaged and not session._retired and not session.backup_of
                and preparer in (None, "", session.owner) and session.status == "completed"
                and session.stopped_at is not None and not session.client_stop_unconfirmed())

    def _meet_hand_choices(self, session_id: str) -> list:
        if _ACCOUNTS is None:
            return []
        try:
            accounts = [(str(a["id"]), str(a.get("name") or "")) for a in _ACCOUNTS()]
        except Exception:
            _LOG.warning("account list unknown; guest recordings stay with administrators", exc_info=True)
            return []
        ids = {uid for uid, _ in accounts}
        shown = [name if name and "@" not in name and name not in ids else "이름 없는 계정" for _, name in accounts]
        total, seen, choices = Counter(shown), Counter(), []
        for (uid, name), label in zip(accounts, shown):
            seen[label] += 1
            if total[label] > 1:
                label = f"{label} ({seen[label]})"
            choice = hmac.new(_HAND_KEY, f"{session_id}\0{uid}".encode(), "sha256").hexdigest()[:32]
            choices.append((choice, uid, name, label))
        return choices

    def _handle_meet_hand(self) -> None:
        """{session_id, account}."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        if self._meet_is_admin():
            self._err(HTTPStatus.BAD_REQUEST, "녹음을 맡길 계정은 녹음한 게스트만 고를 수 있습니다.")
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        picked = next(({"id": uid, "name": name}
                       for choice, uid, name, _ in self._meet_hand_choices(session.session_id)
                       if choice == body.get("account")), None)
        with session._lock:
            if not self._meet_guest() or picked is None or not self._meet_guest_handover_ready(session) \
                    or not session.handed_to or access.unassigned_state(session.handed_to):
                self._err(HTTPStatus.BAD_REQUEST, "맡길 수 없는 계정입니다. 관리자가 이 녹음을 관리합니다.")
                return
            if not session.handed_to.get("id"):
                if not access.guest_unassigned(session.handed_to) or not self._meet_audience(
                        backend, session).allows_guest_assignment(picked):
                    self._err(HTTPStatus.BAD_REQUEST, "맡길 수 없는 계정입니다. 다른 계정을 골라 주세요.")
                    return
                handed_to = {**picked, "assignment_ref": _hidden_ref(session.session_id)}
                if not self._meet_audit_and_save_handover_or_503(
                        backend, session, handed_to, "hand", subject={"user": picked["id"]}):
                    return
            elif session.handed_to["id"] != picked["id"]:
                self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "handed",
                                                       "error": "이미 맡길 계정을 정한 녹음입니다."})
                return
        self._write_json(HTTPStatus.OK, {"ok": True, "session_id": session.session_id})

    def _meet_recording_finish_cutoff(self, session) -> None:
        self._write_json(HTTPStatus.CONFLICT, {
            "ok": False, "block": "finish-cutoff", "session_id": session.session_id,
            "recording_finish_requested": session.finish_meeting().recording_finish_requested,
            "error": "전체 녹음 종료 요청이 있어 끝나기 전에 확인된 음성만 이어받습니다."})

    def _meet_device_recovery_access(self, backend, meeting, detail) -> dict:
        who = self._meet_identity().get("id")
        can_edit = _can_edit_meeting_note(who, meeting.session_id)
        can_apply = can_edit and who == meeting.owner
        track_ownership = {}
        if can_edit and not meeting.metadata_damaged:
            if can_apply:
                track_ownership[meeting.session_id] = True
            for source in detail.get("backup_sources") or []:
                if source.get("status") != "completed":
                    continue
                track = backend.backup_manager.get_session(source.get("session_id"))
                if (track is not None and not track.metadata_damaged and track.finish_meeting() is meeting
                        and (can_apply or who == track.owner)):
                    track_ownership[track.session_id] = who == track.owner
        return {"can_apply": can_apply, "track_ownership": track_ownership}

    def _meet_device_recovery_target(self, session_id, track_id, *, apply=False):
        backend = self._meet_backend_or_503()
        if backend is None:
            return None
        if not isinstance(track_id, str) or not _MEET_SESSION_RE.fullmatch(track_id):
            self._err(HTTPStatus.BAD_REQUEST, "녹음 식별자가 올바르지 않습니다.")
            return None
        meeting = self._meet_session(backend, session_id)
        if meeting is None:
            return None
        track = meeting if track_id == meeting.session_id else backend.backup_manager.get_session_for_write(track_id)
        who = self._meet_identity().get("id")
        if (track is None or track.finish_meeting() is not meeting
                or not _can_edit_meeting_note(who, meeting.session_id)
                or (who != meeting.owner and (apply or who != track.owner))):
            self._meet_audit(backend, meeting.session_id, "denied")
            self._err(HTTPStatus.FORBIDDEN, "이 회의에서 복구할 수 있는 녹음인지 확인해 주세요.")
            return None
        return backend, meeting, track, who

    def _meet_device_recovery_conflict(self, block: str) -> None:
        messages = {
            "recording-open": "녹음이 진행 중입니다. 모두 마친 뒤 다시 시도하세요.",
            "finish-required": "전체 녹음 종료를 확인한 뒤 다시 시도하세요.",
            "unconfirmed": "종료 전에 담긴 음성 범위를 확인하지 못했습니다. 올린 파일은 내려받을 수 있습니다.",
            "receipt-mismatch": "서버에 이미 저장된 음성과 파일의 일부가 달라 반영할 수 없습니다.",
            "active-job": "진행 중인 회의록 작업이 끝난 뒤 다시 시도하세요.",
            "body-incomplete": "파일이 다 오지 않았습니다. 다시 보내 주세요.",
        }
        status = HTTPStatus.REQUEST_TIMEOUT if block == "body-incomplete" else HTTPStatus.CONFLICT
        self._write_json(status, {
            "ok": False, "block": block,
            "error": messages.get(block, "복구를 적용할 수 없습니다. 회의를 새로 열고 확인해 주세요."),
        })

    def _handle_meet_device_recovery_analyze(self, qs: dict) -> None:
        from realminute.recording import device_recovery as recovery

        session_id = (qs.get("session_id") or [""])[0]
        track_id = (qs.get("track_id") or [""])[0]
        target = self._meet_device_recovery_target(session_id, track_id)
        if target is None:
            return
        backend, meeting, track, who = target
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = 0
        if not is_whole_number(length, 1, _MEET_UPLOAD_MAX):
            self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "파일 크기를 확인한 뒤 다시 보내 주세요.")
            return
        evidence = {key: (qs.get(key) or [""])[0] for key in (
            "finish_at", "captured_before", "export_sha256",
        )} if who == track.owner else {}
        try:
            report = recovery.stage_candidate(recovery.recovery_root(backend.recordings_dir, create=True), meeting, track,
                                              self.rfile, length, **evidence)
        except recovery.RecoveryConflict as exc:
            self._meet_device_recovery_conflict(exc.block)
            return
        except OSError:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "복구 파일을 확인할 수 없습니다. 잠시 뒤 다시 시도하세요.")
            return
        self._write_json(HTTPStatus.OK, {"ok": True, **report})

    def _handle_meet_device_recovery_apply(self) -> None:
        from realminute.job import _SubmitFileLock
        from realminute.recording import _TRASH_LOCK, device_recovery as recovery

        body = self._meet_read_json()
        if (body is None or body.get("confirm") is not True or not isinstance(body.get("candidate_id"), str)
                or not re.fullmatch(r"[0-9a-f]{32}", body["candidate_id"])):
            self._err(HTTPStatus.BAD_REQUEST, "검증한 복구 파일과 적용 확인을 보내 주세요.")
            return
        target = self._meet_device_recovery_target(body.get("session_id"), body.get("track_id"), apply=True)
        if target is None:
            return
        backend, meeting, track, who = target
        if not live.HUB.note_editor_admitted(meeting.session_id, meeting.note_revision, who, body.get("admission")):
            self._err(HTTPStatus.FORBIDDEN, "이 회의의 편집 화면에서 연결을 확인한 뒤 다시 시도하세요.")
            return
        try:
            with _SubmitFileLock(backend.job_store.jobs_dir), _TRASH_LOCK:
                if any(backend.job_store.find_active(meeting.session_id, kind) is not None
                       for kind in ("minutes", "ingest")) and not track.device_recovery:
                    raise recovery.RecoveryConflict("active-job")
                result = recovery.apply_candidate(recovery.recovery_root(backend.recordings_dir), meeting, track, body)
                track._announce()
        except recovery.RecoveryConflict as exc:
            self._meet_device_recovery_conflict(exc.block)
            return
        except OSError:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, "복구 저장 상태를 다시 확인해 주세요.")
            return
        self._write_json(HTTPStatus.OK, {"ok": True, **result})

    def _handle_meet_device_recovery_audio(self, qs: dict) -> None:
        from realminute.recording import SessionDamagedError, device_recovery as recovery

        try:
            target = self._meet_device_recovery_target(
                (qs.get("session_id") or [""])[0], (qs.get("track_id") or [""])[0],
            )
        except SessionDamagedError as exc:
            self._write_json(HTTPStatus.CONFLICT, exc.reply)
            return
        if target is None:
            return
        backend, meeting, track, _ = target
        if self._meet_refuse_unheard(backend, meeting):
            return
        candidate_id = (qs.get("candidate_id") or [""])[0]
        kind = (qs.get("kind") or ["candidate"])[0]
        headers = {"Cache-Control": "no-store", "Accept-Ranges": "bytes"}
        try:
            if candidate_id and re.fullmatch(r"[0-9a-f]{32}", candidate_id) and kind in ("candidate", "export"):
                root = recovery.recovery_root(backend.recordings_dir)
                recovery.read_candidate(root, candidate_id, meeting, track)
                name = "export.webm" if kind == "export" else "audio.webm"
                audio = root / candidate_id / name
                if kind == "export":
                    headers["Content-Disposition"] = 'attachment; filename="export.webm"'
            elif not candidate_id and kind == "saved":
                with track._lock:
                    if not track.device_recovery:
                        raise FileNotFoundError
                    audio = track.audio_path
            else:
                raise FileNotFoundError
            if audio.is_symlink() or not audio.is_file():
                raise FileNotFoundError
            size = audio.stat().st_size
        except (OSError, recovery.RecoveryConflict):
            self._err(HTTPStatus.NOT_FOUND, "복구 음성 파일을 찾을 수 없습니다.")
            return
        wanted = _meet_parse_range_header(self.headers.get("Range", ""), size)
        if wanted == "unsatisfiable":
            self._meet_write_bytes(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "audio/webm", b"",
                                   {**headers, "Content-Range": f"bytes */{size}"})
        elif isinstance(wanted, tuple):
            start, end = wanted
            self._meet_send_file_range(audio, "audio/webm", HTTPStatus.PARTIAL_CONTENT, start, end,
                                       {**headers, "Content-Range": f"bytes {start}-{end}/{size}"},
                                       missing="복구 음성 파일을 찾을 수 없습니다.")
        else:
            self._meet_send_file_range(audio, "audio/webm", HTTPStatus.OK, 0, size - 1, headers,
                                       missing="복구 음성 파일을 찾을 수 없습니다.")

    def _handle_meet_stop_stalled(self) -> None:
        """끊긴 녹음을 녹음한 사람이 아니어도 끝낸다. 끊기지 않은 녹음은 409."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._write_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, "error": "요청 형식이 올바르지 않습니다."}
            )
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        if body.get("intent") == "finish_all":
            from realminute.job import _SubmitFileLock
            from realminute.recording import _TRASH_LOCK
            who = self._meet_identity().get("id")
            sources = body.get("expected_sources")
            expected_sources = set(sources) if isinstance(sources, list) and all(
                isinstance(source, str) and _MEET_SESSION_RE.fullmatch(source) for source in sources
            ) else None
            with _SubmitFileLock(backend.job_store.jobs_dir), _TRASH_LOCK, session._lock:
                owner = bool(who and session.owner == who and not session.backup_of)
                admitted = owner and live.HUB.note_editor_admitted(
                    session.session_id, session.note_revision, who, body.get("admission")
                ) and _can_edit_meeting_note(who, session.session_id)
                if admitted:
                    block = session.request_recording_finish(who, expected_sources)
            if not owner:
                self._meet_audit(backend, session.session_id, "denied")
                self._write_json(HTTPStatus.FORBIDDEN, {
                    "ok": False, "block": "not-meeting-owner",
                    "error": "회의를 연 사람만 전체 녹음을 마칠 수 있습니다."})
                return
            if not admitted:
                self._write_json(HTTPStatus.FORBIDDEN, {
                    "ok": False, "block": "not-meeting-editor",
                    "error": "이 회의의 편집 화면에서 연결을 확인한 뒤 다시 시도하세요."})
                return
            if block:
                error = ("녹음 기기가 바뀌었습니다. 현재 기기를 확인한 뒤 다시 시도하세요."
                         if block == "finish-sources-changed" else "종료할 녹음이 없습니다.")
                self._write_json(HTTPStatus.CONFLICT, {
                    "ok": False, "block": block, "error": error, "session": session.to_dict()})
                return
            self._write_json(HTTPStatus.OK, {"ok": True, "session": session.to_dict()})
            return
        if "intent" in body:
            self._err(HTTPStatus.BAD_REQUEST, "지원하지 않는 녹음 종료 요청입니다.")
            return
        if session.finish_meeting().recording_finish_requested \
                and session.recording_finish_request_active():
            self._meet_recording_finish_cutoff(session)
            return
        if not session.stop_stalled(self._meet_identity()):
            if session.status != "recording":
                error = "이미 끝난 녹음입니다."
            elif session.paused_since:
                error = ("이 녹음은 일시정지 중이고 아직 예비 녹음이 저장되지 않았거나 서버로 옮기는 중입니다. "
                         "녹음한 사람에게 종료를 요청하세요.")
            elif session.recording_relay == "cloud" and session.cloud_quiet_sec() is None:
                error = ("클라우드 녹음을 서버로 가져오는 일이 늦어지고 있어 녹음 기기 상태를 알 수 없습니다. "
                         "녹음한 사람에게 종료를 요청하세요.")
            else:
                error = ("녹음 기기에서 음성이 계속 들어오고 있어 끝낼 수 없습니다. "
                         "녹음한 사람에게 종료를 요청하세요.")
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "not-stalled",
                 "error": error,
                 "session": session.to_dict()},
            )
            return
        self._write_json(HTTPStatus.OK, {"ok": True, "session": session.to_dict()})

    def _handle_meet_finalize_received(self) -> None:
        """끊겨 자동 종료된 녹음을, 녹음 기기 없이 지금까지 받은 음성으로 확정한다. 빠진 조각이 있거나 음성이 들어오는 중이면 409."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        from realminute.recording import confirmed_damaged_seqs
        try:
            confirmed_damaged = confirmed_damaged_seqs(body)
        except ValueError:
            self._err(HTTPStatus.BAD_REQUEST, "확인한 빠진 구간이 올바르지 않습니다.")
            return
        res = session.finalize_received(self._meet_identity(), confirmed_damaged)
        if not res.get("ok"):
            self._write_json(HTTPStatus.CONFLICT, {**res, "session": session.to_dict()})
            return
        self._write_json(HTTPStatus.OK, {"ok": True, "session": session.to_dict()})

    def _handle_meet_relay_seen(self) -> None:
        """클라우드 접수 가져오기가 본 클라우드 상태를 받는다(끊김 판정용). 팀원 요청은 게이트웨이가 막는다."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if isinstance(body, dict) and body.get("intake_accounts") is True:
            self._meet_blocked_accounts()
            return
        if isinstance(body, dict) and body.get("cloud_erase") is True:
            if _ACCESS and not self._meet_is_admin():
                self._err(HTTPStatus.FORBIDDEN, "이 작업은 관리자만 할 수 있습니다.")
                return
            try:
                backend.cloud_erase_ack([s for s in (body.get("erased") or []) if isinstance(s, str)])
                pending = backend.cloud_erase_pending()
            except (OSError, ValueError) as exc:
                self._err(HTTPStatus.SERVICE_UNAVAILABLE, f"삭제 대기 목록을 읽지 못했습니다: {public_error(exc)}")
                return
            self._write_json(HTTPStatus.OK, {"ok": True, "erase": pending})
            return
        quiet = body.get("quiet_sec") if isinstance(body, dict) else None
        if not is_finite_number(quiet) or not 0 <= quiet < 10 ** 7:
            self._write_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, "error": "요청 형식이 올바르지 않습니다."}
            )
            return
        behind, sealed = body.get("behind_parts"), body.get("sealed")  # 둘 다 선택(옛 가져오기는 보내지 않는다)
        paused = body.get("paused")  # 선택: 클라우드 접수에 기기가 남긴 일시정지 표시(옛 가져오기는 보내지 않는다)
        if paused is not None and not isinstance(paused, bool):
            self._write_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, "error": "요청 형식이 올바르지 않습니다."}
            )
            return
        resume_id = body.get("relay_resume_id")
        if resume_id is not None and (paused is not False or not isinstance(resume_id, str)
                                      or not _RELAY_RESUME_RE.fullmatch(resume_id)):
            self._err(HTTPStatus.BAD_REQUEST, "재개 식별자 형식이 올바르지 않습니다.")
            return
        from realminute.recording import clean_mic_events
        # 선택: 기기가 Worker에 주기적으로 남긴 마이크 사건 목록(#552). 형식이 틀리면 버리고
        # 없으면 건드리지 않는다(옛 가져오기는 보내지 않는다). 가장 긴 목록만 둔다.
        relay_events = clean_mic_events(body.get("mic_events")) if "mic_events" in body else []
        if (behind is not None and not is_whole_number(behind, high=10 ** 7 - 1)) \
                or (sealed is not None and not isinstance(sealed, bool)):
            self._write_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, "error": "요청 형식이 올바르지 않습니다."}
            )
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        if session.recording_relay != "cloud":
            self._write_json(
                HTTPStatus.CONFLICT, {"ok": False, "block": "not-relayed", "error": "클라우드 녹음이 아닙니다."}
            )
            return
        with session._lock:
            if paused is not None:
                session.set_paused(paused, relay_resume_id=resume_id)
            if relay_events:
                session.note_mic_events(relay_events)
            session.note_relay(float(quiet), behind, sealed)
            if behind == 0 and sealed is False:
                session.auto_stop_if_overdue()
        self._write_json(HTTPStatus.OK, {"ok": True, "recording_stalled": session.recording_stalled(),
                                         "paused": session.paused_now(),
                                         "recording_finish_requested":
                                             session.finish_meeting().recording_finish_requested or None})

    def _meet_blocked_accounts(self) -> None:
        """Accounts whose intake keys the Worker must refuse; no `blocked` key when this host has no accounts.

        `version` is taken before the read, so a later version never carries an older state. A failed
        read answers 503: an empty list would lift every block.
        """
        if _ACCESS and not self._meet_is_admin():
            self._err(HTTPStatus.FORBIDDEN, "이 작업은 관리자만 할 수 있습니다.")
            return
        if not _ACCESS or _PEOPLE is None:
            self._write_json(HTTPStatus.OK, {"ok": True})
            return
        version = time.time_ns() // 1000
        try:
            blocked = sorted(person["id"] for person in _PEOPLE() if person["status"] != "active")
        except Exception as exc:  # noqa: BLE001
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, f"계정 목록을 읽지 못했습니다: {public_error(exc)}")
            return
        self._write_json(HTTPStatus.OK, {"ok": True, "version": version, "blocked": blocked})

    def _handle_meet_pause(self) -> None:
        """녹음 기기의 일시정지/다시 시작: {session_id, paused: bool}. 멱등이다.

        일시정지 중에는 조각이 없어도 끊김으로 보지 않는다(RECORDING_PAUSE_MAX_SEC까지). 녹음한 사람만 바꾼다:
        세션의 녹음자와 요청한 사람이 둘 다 알려져 있는데 다르면 403. 클라우드 녹음은 기기가 클라우드 접수에
        알리고 가져오기가 relay-seen으로 전하므로 여기서는 409다.

        녹음 중 마이크 사건 목록(mic_events)도 함께 받는다(#552): 새 경로를 두는 대신 이미
        회원 요청이 드나드는 이 경로를 쓴다(게이트웨이 허용 목록을 새로 열 필요가 없다). paused 없이
        mic_events만 오면 일시정지는 건드리지 않고 기록만 남긴다(best effort). 서버는 가장 긴 목록만 둔다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if not isinstance(body, dict):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        from realminute.recording import clean_mic_events
        has_paused = isinstance(body.get("paused"), bool)
        if body.get("paused") is not None and not has_paused:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        events = clean_mic_events(body.get("mic_events")) if "mic_events" in body else None
        if not has_paused and events is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        who = str(self._meet_identity().get("id") or "").strip()
        if session.owner and who and who != session.owner:
            self._meet_audit(backend, session.session_id, "denied")
            self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "block": "not-recorder",
                                                     "error": "녹음한 사람만 일시정지할 수 있습니다."})
            return
        if session.recording_relay == "cloud":
            self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "relayed",
                                                    "error": "클라우드 녹음은 클라우드 접수로 일시정지를 알립니다."})
            return
        paused_now = session.paused_now()
        if has_paused:
            res = session.set_paused(body["paused"])
            if not res.get("ok"):
                self._write_json(HTTPStatus.CONFLICT, {**res, "error": "녹음 중인 회의가 아닙니다.",
                                                        "session": session.to_dict()})
                return
            paused_now = res["paused"]
        mic = {}
        if events is not None:
            res = session.note_mic_events(events)
            if not res.get("ok") and not has_paused:
                self._write_json(HTTPStatus.CONFLICT, {**res, "error": "녹음 중인 회의가 아닙니다.",
                                                        "session": session.to_dict()})
                return
            mic = {"mic_kept": bool(res.get("kept")), "mic_count": res.get("count")}
        self._write_json(HTTPStatus.OK, {"ok": True, "paused": paused_now,
                                         "session": session.to_dict(), **mic})

    def _meet_caption_access(self, backend, sid):
        session = self._meet_session(backend, sid)
        if session is None:
            return None, None
        principal = str(self._meet_identity().get("id") or "").strip()
        if not principal or not session.owner or session.owner != principal:
            self._meet_audit(backend, session.session_id, "denied")
            self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "block": "caption-forbidden",
                                                     "error": "자막 입력은 녹음한 사람만 쓸 수 있습니다."})
            return None, None
        return session, principal

    @staticmethod
    def _meet_caption_receiver(backend):
        if getattr(backend, "_closing", False):
            return None
        return getattr(backend, "caption_input", None)

    def _meet_caption_read(self, limit, *, json_body=False):
        self.close_connection = True
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return None
        if not is_whole_number(length, high=limit):
            status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE if length > limit else HTTPStatus.BAD_REQUEST
            self._err(status, "자막 입력 크기가 올바르지 않습니다.")
            return None
        previous = self.connection.gettimeout()
        deadline = time.monotonic() + _CAPTION_BODY_TIMEOUT
        body = bytearray()
        try:
            while len(body) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining if previous is None else min(previous, remaining))
                part = self.rfile.read1(length - len(body))
                if not part or time.monotonic() > deadline:
                    raise TimeoutError
                body.extend(part)
        except OSError:
            self._write_json(HTTPStatus.REQUEST_TIMEOUT, {"ok": False, "block": "caption-body-refused",
                                                        "error": "자막 입력을 읽지 못했습니다."})
            return None
        finally:
            self.connection.settimeout(previous)
        raw = bytes(body)
        if not json_body:
            return raw
        try:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
        except (ValueError, UnicodeDecodeError):
            pass
        self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
        return None

    def _meet_caption_refused(self, reply) -> None:
        block = str(reply.get("block") or "caption-refused")
        status = {
            "caption-forbidden": HTTPStatus.FORBIDDEN,
            "caption-unknown-owner": HTTPStatus.FORBIDDEN,
            "caption-bad-rate": HTTPStatus.BAD_REQUEST,
            "caption-bad-relay-resume": HTTPStatus.BAD_REQUEST,
            "caption-bad-seq": HTTPStatus.BAD_REQUEST,
            "caption-bad-offset": HTTPStatus.BAD_REQUEST,
            "caption-empty-pcm": HTTPStatus.BAD_REQUEST,
            "caption-odd-pcm": HTTPStatus.BAD_REQUEST,
            "caption-oversize": HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        }.get(block, HTTPStatus.CONFLICT)
        self._write_json(status, {"ok": False, "block": block,
                                  "error": "자막 입력을 받지 못했습니다."})

    def _handle_caption_open(self) -> None:
        self.close_connection = True
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_caption_read(4096, json_body=True)
        if body is None:
            return
        session, principal = self._meet_caption_access(backend, body.get("session_id"))
        if session is None:
            return
        from realminute import press as presses
        if not getattr(backend, "record_may_send", lambda *_: True)(session.session_id, presses.CAPTIONS):
            self._meet_caption_refused({"block": "caption-no-consent", "retryable": False,
                                        "error": "녹음 시작 때 외부 전송을 확인하지 않아 자막을 켜지 않았습니다."})
            return
        resume_id = body.get("relay_resume_id")
        if resume_id is not None and (not isinstance(resume_id, str) or not _RELAY_RESUME_RE.fullmatch(resume_id)):
            self._meet_caption_refused({"block": "caption-bad-relay-resume"})
            return
        receiver = self._meet_caption_receiver(backend)
        if receiver is None:
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE,
                              {"ok": False, "block": "caption-disabled", "retryable": False,
                               "error": "자막 입력을 받지 않습니다."})
            return
        note_revision = body.get("note_revision")
        if note_revision is not None and not isinstance(note_revision, str):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        rate = body.get("sample_rate")
        if note_revision is not None:
            ok, reply = receiver.open(session, principal, rate, relay_resume_id=resume_id, note_revision=note_revision)
        elif resume_id is not None:
            ok, reply = receiver.open(session, principal, rate, relay_resume_id=resume_id)
        else:
            ok, reply = receiver.open(session, principal, rate)
        if not ok:
            self._meet_caption_refused(reply)
            return
        self._write_json(HTTPStatus.OK, {**reply, "pcm_stream": True})

    @staticmethod
    def _meet_caption_int(qs: dict, name: str):
        vals = qs.get(name)
        if not vals:
            return None
        raw = vals[0]
        if not isinstance(raw, str) or len(raw) > 10 or not raw.isascii() or not raw.isdigit():
            return False
        return int(raw)

    def _handle_caption_frame(self, qs: dict) -> None:
        self.close_connection = True
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        sid_vals = qs.get("session_id") or []
        sid = sid_vals[0] if sid_vals and isinstance(sid_vals[0], str) else ""
        run_vals = qs.get("run") or []
        run = run_vals[0] if run_vals and isinstance(run_vals[0], str) else ""
        seq = self._meet_caption_int(qs, "seq")
        offset = self._meet_caption_int(qs, "sample_offset")
        rate = self._meet_caption_int(qs, "sample_rate")
        if not sid or not run or seq is False or offset is False or rate is False \
                or seq is None or offset is None or rate is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session, principal = self._meet_caption_access(backend, sid)
        if session is None:
            return
        from realminute import press as presses
        if not getattr(backend, "record_may_send", lambda *_: True)(session.session_id, presses.CAPTIONS):
            self._meet_caption_refused({"block": "caption-no-consent"})
            return
        receiver = self._meet_caption_receiver(backend)
        if receiver is None:
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE,
                              {"ok": False, "block": "caption-disabled", "retryable": False,
                               "error": "자막 입력을 받지 않습니다."})
            return
        pcm = self._meet_caption_read(_CAPTION_PCM_MAX)
        if pcm is None:
            return
        ok, reply = receiver.accept(session, principal, run, seq, offset, rate, pcm)
        if not ok:
            self._meet_caption_refused(reply)
            return
        self._write_json(HTTPStatus.OK, reply)

    def _handle_caption_close(self) -> None:
        self.close_connection = True
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_caption_read(4096, json_body=True)
        if body is None:
            return
        run = body.get("run")
        if not isinstance(run, str) or not run:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session, principal = self._meet_caption_access(backend, body.get("session_id"))
        if session is None:
            return
        receiver = self._meet_caption_receiver(backend)
        if receiver is None:
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE,
                              {"ok": False, "block": "caption-disabled", "retryable": False,
                               "error": "자막 입력을 받지 않습니다."})
            return
        closed = receiver.close(run, principal, session.session_id)
        self._write_json(HTTPStatus.OK, {"ok": True, "closed": closed})

    def _snapshot_write(self, status, payload) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        deadline = time.monotonic() + _CAPTION_SNAPSHOT_WRITE_TIMEOUT
        try:
            previous = self.connection.gettimeout()
        except OSError:
            previous = None
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close_connection = True
                return
            try:
                self.connection.settimeout(
                    min(previous, remaining) if previous is not None else remaining
                )
            except OSError:
                pass
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            security = getattr(self, "_security_headers", None)
            if callable(security):
                security()
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close_connection = True
                return
            try:
                self.connection.settimeout(
                    min(previous, remaining) if previous is not None else remaining
                )
            except OSError:
                pass
            if self.command != "HEAD":
                self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
        finally:
            try:
                self.connection.settimeout(previous)
            except OSError:
                pass

    def _handle_caption_view(self, params: dict) -> None:
        if not self._meet_identity():
            self._snapshot_write(HTTPStatus.UNAUTHORIZED, {"ok": False})
            return
        after = (params.get("after") or [None])[0]
        if after is not None and not _CAPTION_VIEW_REVISION_RE.fullmatch(after):
            self._snapshot_write(HTTPStatus.BAD_REQUEST, {"ok": False})
            return
        waiting = after is not None and _CAPTION_VIEWER_WAIT.acquire(blocking=False)
        limit = _CAPTION_VIEWER_WAIT if waiting else _CAPTION_VIEWER_GLOBAL
        if not waiting and not limit.acquire(blocking=False):
            self._snapshot_write(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False})
            return
        try:
            backend = self._meet_backend_or_503()
            if backend is None:
                return
            receiver = self._meet_caption_receiver(backend)
            if receiver is None or receiver.provider is None:
                self._snapshot_write(HTTPStatus.GONE, {"ok": False})
                return
            sid = (params.get("id") or params.get("session_id") or [""])[0]
            session = self._meet_session(backend, sid)
            if session is None:
                return
            def viewable() -> bool:
                return session.status == "recording" and not session.metadata_damaged and not session.backup_of

            if not viewable():
                self._snapshot_write(HTTPStatus.GONE, {"ok": False})
                return
            revision = "none" if after == "initial" else after
            snapshot = receiver.viewer_snapshot(session, after=revision if waiting else None)
            if waiting:
                if not self._meet_identity():
                    self._snapshot_write(HTTPStatus.UNAUTHORIZED, {"ok": False})
                    return
                if not viewable():
                    self._snapshot_write(HTTPStatus.GONE, {"ok": False})
                    return
                receiver = self._meet_caption_receiver(backend)
                if receiver is None or receiver.provider is None:
                    self._snapshot_write(HTTPStatus.GONE, {"ok": False})
                    return
                snapshot = receiver.viewer_snapshot(session)
            captions = None
            if snapshot is not None:
                def line(segment):
                    return {"id": segment.id, "revision": segment.revision, "text": segment.text}

                captions = {"finals": [line(segment) for segment in snapshot.finals],
                            "partial": line(snapshot.partial) if snapshot.partial else None,
                            "input_gaps": snapshot.state.input_gaps}
                tstate = getattr(snapshot, "translation", None)
                if tstate is not None and getattr(tstate, "status", "off") != "off":
                    entries = {}
                    for item in getattr(snapshot, "translations", ()):
                        try:
                            seg_id, seg_rev, entry = item
                        except (TypeError, ValueError):
                            continue
                        entries[(seg_id, seg_rev)] = entry
                    for index, segment in enumerate(snapshot.finals):
                        entry = entries.get((segment.id, segment.revision))
                        if entry is None:
                            continue
                        captions["finals"][index]["translation"] = {
                            "status": entry.status,
                            "text": entry.text,
                            "reason": entry.reason,
                        }
                    captions["translation"] = {
                        "status": tstate.status,
                        "target_language": tstate.target_language,
                        "reason": tstate.reason,
                    }
            payload = {"ok": True, "captions": captions}
            if after is not None:
                payload.update(revision=_caption_viewer_revision(snapshot), waited=waiting)
            if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > _CAPTION_SNAPSHOT_RESPONSE_MAX:
                stripped = False
                if isinstance(payload.get("captions"), dict):
                    finals = payload["captions"].get("finals")
                    if isinstance(finals, list):
                        for encoded in finals:
                            if isinstance(encoded, dict) and isinstance(encoded.get("translation"), dict):
                                encoded["translation"] = {
                                    "status": encoded["translation"].get("status"),
                                    "text": None,
                                    "reason": encoded["translation"].get("reason"),
                                }
                                stripped = True
                if stripped and len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) <= _CAPTION_SNAPSHOT_RESPONSE_MAX:
                    pass
                else:
                    payload["captions"] = None
            self._snapshot_write(HTTPStatus.OK, payload)
        finally:
            limit.release()

    def _handle_caption_translation(self) -> None:
        self.close_connection = True
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_caption_read(_CAPTION_SNAPSHOT_BODY_MAX, json_body=True)
        if body is None:
            return
        run = body.get("run")
        if not isinstance(run, str) or not _CAPTION_RUN_RE.fullmatch(run):
            self._write_json(HTTPStatus.BAD_REQUEST,
                             {"ok": False, "block": "caption-bad-run",
                              "error": "요청 형식이 올바르지 않습니다."})
            return
        sid = body.get("session_id")
        if not isinstance(sid, str) or not sid:
            self._write_json(HTTPStatus.BAD_REQUEST,
                             {"ok": False, "block": "caption-bad-session",
                              "error": "요청 형식이 올바르지 않습니다."})
            return
        session, principal = self._meet_caption_access(backend, sid)
        if session is None:
            return
        receiver = self._meet_caption_receiver(backend)
        if receiver is None:
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE,
                             {"ok": False, "block": "caption-disabled", "retryable": False,
                              "error": "자막을 가져오지 못했습니다."})
            return
        target = body.get("target_language")
        from realminute import press as presses
        if not getattr(backend, "record_may_send", lambda *_: True)(session.session_id, presses.TRANSLATION):
            target = None
        if target is not None and not isinstance(target, str):
            self._write_json(HTTPStatus.BAD_REQUEST,
                             {"ok": False, "block": "caption-bad-language",
                              "error": "요청 형식이 올바르지 않습니다."})
            return
        ok, reply = receiver.set_translation(session, principal, run, target)
        if ok:
            self._write_json(HTTPStatus.OK, reply)
            return
        block = str(reply.get("block") or "caption-refused")
        if block == "caption-bad-language":
            self._write_json(HTTPStatus.BAD_REQUEST,
                             {"ok": False, "block": block,
                              "error": "자막 입력을 받지 못했습니다."})
        elif block in ("caption-forbidden", "caption-unknown-owner"):
            self._meet_audit(backend, session.session_id, "denied")
            self._write_json(HTTPStatus.FORBIDDEN,
                             {"ok": False, "block": "caption-forbidden",
                              "error": "자막 입력은 녹음한 사람만 쓸 수 있습니다."})
        elif block == "caption-translation-disabled":
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE,
                             {"ok": False, "block": block, "retryable": False,
                              "error": "자막 번역을 받지 않습니다."})
        elif block == "caption-disabled":
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE,
                             {"ok": False, "block": block, "retryable": False,
                              "error": "자막을 가져오지 못했습니다."})
        else:
            self._write_json(HTTPStatus.CONFLICT,
                             {"ok": False, "block": "caption-stale-run", "reset": True,
                              "retryable": True,
                              "error": "자막을 처음부터 다시 받아오세요."})

    def _handle_caption_snapshot(self) -> None:
        self.close_connection = True
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        if not _CAPTION_SNAPSHOT_GLOBAL.acquire(blocking=False):
            self._snapshot_write(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "block": "caption-busy", "retryable": True,
                 "error": "자막 요청이 많습니다. 잠시 뒤 다시 시도하세요."},
            )
            return
        try:
            body = self._meet_caption_read(_CAPTION_SNAPSHOT_BODY_MAX, json_body=True)
            if body is None:
                return
            run = body.get("run")
            cursor = body.get("cursor")
            if not isinstance(run, str) or not _CAPTION_RUN_RE.fullmatch(run):
                self._snapshot_write(HTTPStatus.BAD_REQUEST,
                                     {"ok": False, "block": "caption-bad-run",
                                      "error": "요청 형식이 올바르지 않습니다."})
                return
            if cursor is not None and not is_whole_number(cursor, 0, _CAPTION_CURSOR_MAX):
                self._snapshot_write(HTTPStatus.BAD_REQUEST,
                                     {"ok": False, "block": "caption-bad-cursor",
                                      "error": "요청 형식이 올바르지 않습니다."})
                return
            sid = body.get("session_id")
            if not isinstance(sid, str) or not sid:
                self._snapshot_write(HTTPStatus.BAD_REQUEST,
                                     {"ok": False, "block": "caption-bad-session",
                                      "error": "요청 형식이 올바르지 않습니다."})
                return
            session = self._meet_session(backend, sid)
            if session is None:
                return
            who = self._meet_identity()
            principal = str(who.get("id") or "").strip() if isinstance(who, dict) else ""
            if not principal or not session.owner or session.owner != principal:
                self._meet_audit(backend, session.session_id, "denied")
                self._snapshot_write(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "block": "caption-forbidden",
                     "error": "자막은 녹음한 사람만 볼 수 있습니다."},
                )
                return
            receiver = self._meet_caption_receiver(backend)
            if receiver is None:
                self._snapshot_write(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "block": "caption-disabled", "retryable": False,
                     "error": "자막을 가져오지 못했습니다."},
                )
                return
            if not receiver.snapshot_slot_acquire(run):
                self._snapshot_write(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "block": "caption-busy", "retryable": True,
                     "error": "자막 요청이 많습니다. 잠시 뒤 다시 시도하세요."},
                )
                return
            try:
                waiting = body.get("wait") is True
                query = _CaptionQuery(run=run, cursor=cursor)
                reply = receiver.snapshot(session, principal, query, wait=waiting)
                if waiting:
                    active_receiver = self._meet_caption_receiver(backend)
                    if self._meet_identity().get("id") != principal:
                        reply = _CaptionRefused(reason="forbidden")
                    elif active_receiver is None:
                        reply = _CaptionRefused(reason="disabled")
                    elif active_receiver is not receiver:
                        reply = _CaptionRefused(reason="stale-run", retryable=True)
                    elif isinstance(reply, _CaptionSnapshot):
                        reply = receiver.snapshot(session, principal, query)
                if isinstance(reply, _CaptionRefused):
                    if reply.reason == "forbidden":
                        self._meet_audit(backend, session.session_id, "denied")
                        self._snapshot_write(
                            HTTPStatus.FORBIDDEN,
                            {"ok": False, "block": "caption-forbidden",
                             "error": "자막은 녹음한 사람만 볼 수 있습니다."},
                        )
                    elif reply.reason == "disabled":
                        self._snapshot_write(
                            HTTPStatus.SERVICE_UNAVAILABLE,
                            {"ok": False, "block": "caption-disabled", "retryable": False,
                             "error": "자막을 가져오지 못했습니다."},
                        )
                    else:
                        self._snapshot_write(
                            HTTPStatus.CONFLICT,
                            {"ok": False, "block": "caption-stale-run", "reset": True, "retryable": reply.retryable,
                             "error": "자막을 처음부터 다시 받아오세요."},
                        )
                    return
                payload = {"ok": True, "snapshot": _caption_payload(reply)}
                if waiting:
                    payload["waited"] = True
                if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) \
                        > _CAPTION_SNAPSHOT_RESPONSE_MAX:
                    stripped = False
                    snap = payload.get("snapshot")
                    if isinstance(snap, dict):
                        finals = snap.get("finals")
                        if isinstance(finals, list):
                            for encoded in finals:
                                if isinstance(encoded, dict) and isinstance(encoded.get("translation"), dict):
                                    encoded["translation"] = {
                                        "status": encoded["translation"].get("status"),
                                        "text": None,
                                        "reason": encoded["translation"].get("reason"),
                                    }
                                    stripped = True
                    if stripped and len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) <= _CAPTION_SNAPSHOT_RESPONSE_MAX:
                        pass
                    else:
                        gaps = 0
                        state = getattr(reply, "state", None)
                        raw_gaps = getattr(state, "input_gaps", 0)
                        if isinstance(raw_gaps, int):
                            gaps = raw_gaps
                        payload = {
                            "ok": True,
                            "snapshot": {
                                "session_id": reply.key.session_id,
                                "run": reply.key.run,
                                "sample_rate": reply.sample_rate,
                                "cursor": reply.cursor,
                                "reset": True,
                                "evicted_through": reply.evicted_through,
                                "state": {"status": "failed", "reason": "result-limit",
                                          "input_gaps": gaps},
                                "finals": [],
                                "partial": None,
                            },
                        }
                self._snapshot_write(HTTPStatus.OK, payload)
            finally:
                receiver.snapshot_slot_release(run)
        finally:
            _CAPTION_SNAPSHOT_GLOBAL.release()

    def _meet_upload_stopped(self, session) -> None:
        self._write_json(
            HTTPStatus.CONFLICT,
            {"ok": False, "block": "session-completed",
             "error": "이미 종료된 녹음에는 올릴 수 없습니다.",
             "session_id": session.session_id},
        )

    @staticmethod
    def _meet_audio_received(session) -> dict:
        """수신 상태 사실 기록 (6차-2). 보관 주장을 대신하지 않는다."""
        try:
            audio_bytes = session.audio_path.stat().st_size
        except (Exception, OSError):
            audio_bytes = 0
        try:
            chunks = int(getattr(session, "chunks_received", 0) or 0)
        except (TypeError, ValueError):
            chunks = 0
        return {"bytes": audio_bytes, "chunks": chunks}

    def _meet_transcribe_blocked(self, session) -> Optional[dict]:
        """전사 접수 차단 판정의 단일 원천 (6차-3).

        None이면 통과, 아니면 {"block", "error", "missing"}을 돌려준다.
        접수 핸들러와 복구 조회가 같은 함수를 쓰므로 권고와 실제 게이트가
        어긋나지 않는다.
        """
        if session.recording_finish_pending():
            return {"block": "finish-pending", "missing": [],
                    "error": "녹음한 기기의 음성 보관을 확인한 뒤 회의록을 만들 수 있습니다."}
        # (#180) 포털 녹음이 아직 끝나지 않았으면 전사를 접수하지 않는다.
        # 커지는 음성 파일에 잡을 걸면 불완전한 전사가 된다. 올린 파일 세션은
        # 마침을 거치지 않으므로 막지 않는다.
        try:
            still_recording = (
                getattr(session, "status", "") == "recording"
                and getattr(session, "recording_source", "") == "portal_recording"
            )
        except Exception:
            still_recording = False
        if getattr(session, "status", "") == "preparing":
            return {"block": "not-recorded",
                    "error": "아직 녹음하거나 파일을 올리지 않은 회의입니다. "
                             "녹음하거나 음성 파일을 올린 뒤 회의록을 만들 수 있습니다.",
                    "missing": []}
        if still_recording:
            return {"block": "recording-open",
                    "error": "녹음이 진행 중입니다. "
                             "녹음 종료 후 전사를 실행할 수 있습니다.",
                    "missing": []}
        # P0-2·P1-4 작성 전 차단: 빠진 조각·미저장 선택 입력이 있으면 전사·
        # 작성을 접수하지 않는다. 입력 수정 후 재저장하면 해제된다.
        # (4차-D1) chunked 녹음인데 기대 수가 없으면(구 탭·직접 호출) 거절한다.
        # (4차-D8) 승인된 잘라내기 사본이 깨졌으면 원본 폴백 없이 차단한다.
        gate_errors: list = []
        gate_block = "precondition"
        try:
            chunked_tr = session.chunk_mode == "chunked" or bool(session.chunk_index)
        except Exception:
            chunked_tr = False
        if chunked_tr and getattr(session, "expected_chunks", None) is None:
            gate_errors.append(
                "조각 녹음의 최종 수 확인 없이 전사할 수 없습니다. "
                "구형식 요청이라 포털에서 마무리할 수 없으니 "
                f"세션 {session.session_id}와 함께: 기존 회의를 삭제하고 다시 녹음하거나, "
                "운영자에게 전달하세요.")
            gate_block = "chunk-total-missing"
        # (5차-R3) 자동 종료 확정은 검증 완료가 아니다. 사용자 마침으로
        # 확정된 경로만 전사한다.
        if chunked_tr and session.client_stop_unconfirmed():
            gate_errors.append(session.unconfirmed_recording_notice())
            gate_block = "auto-stop-unconfirmed"
        try:
            trim_check = session.verify_effective_audio()
        except Exception:
            trim_check = {"ok": True}
        if not trim_check.get("ok"):
            gate_errors.append(
                str(trim_check.get("error") or "사용할 음성을 확인하지 못했습니다.") +
                " 전사 대상을 다시 정한 뒤 요청하세요.")
            gate_block = str(trim_check.get("mode") or "trim-missing")
        try:
            pending_warns = session.pending_input_warnings()
        except Exception:
            pending_warns = []
        if pending_warns:
            fields = ", ".join(str(w.get("field") or "?") for w in pending_warns)
            gate_errors.append(
                f"입력 {fields}이 서버에 저장되지 않았습니다. "
                "해당 입력에서 다시 저장한 뒤 요청하세요.")
        try:
            tgate = session.chunk_gate()
        except Exception:
            tgate = {"ok": True, "missing": []}
        tmissing = tgate.get("missing") or []
        tunassembled = tgate.get("unassembled") or []
        if tunassembled:
            shown = ", ".join(str(n) for n in tunassembled[:10])
            gate_errors.append(
                f"받은 조각 {shown}번을 음성 파일에 붙이지 못했습니다. "
                "저장 공간을 확인한 뒤 다시 시도하세요.")
            gate_block = "chunk-unassembled"
        if tmissing:
            try:
                acked = set((getattr(session, "audio_gap_ack", {}) or {}).get("missing", []))
            except Exception:
                acked = set()
            uncovered = [n for n in tmissing if n not in acked]
            if uncovered:
                if not gate_errors:
                    gate_block = "chunk-gap"
                shown = ", ".join(str(n) for n in uncovered[:10])
                gate_errors.append(
                    f"조각 {shown}번이 오지 않아 불완전한 음성입니다. "
                    "녹음 마무리(이어보내기)부터 다시 하세요.")
        if gate_errors:
            return {"block": gate_block, "error": " ".join(gate_errors),
                    "missing": tmissing}
        return None

    @staticmethod
    def _meet_blocked_phase(blocked: dict, session, vnum) -> dict:
        """게이트 차단을 복구 분류로 옮긴다 (6차-3). 단일 게이트의 reason·
        action을 그대로 쓰므로 권고와 실제 차단이 어긋나지 않는다."""
        block = str(blocked.get("block") or "precondition")
        mapping = {
            "chunk-total-missing": ("chunk-total-missing", "ops", "ops"),
            "auto-stop-unconfirmed": ("auto-stop-uncertain", "restore", "user"),
            "recording-open": ("recording-open", "user", "user"),
            "not-recorded": ("not-recorded", "user", "user"),
            "trim-missing": ("trim-broken", "ops", "ops"),
            "trim-changed": ("trim-broken", "ops", "ops"),
            "precondition": ("input-unsaved", "user", "user"),
            "chunk-gap": ("chunk-gap", "restore", "user"),
            "excluded-unaccepted": ("chunk-gap", "restore", "user"),
        }
        phase, action, rec = mapping.get(block, ("blocked", "ops", "ops"))
        return {
            "phase": phase, "reason_code": block,
            "recoverability": rec, "action": action,
            "action_detail": str(blocked.get("error") or ""),
            "target_version": vnum or None,
            "request_id": None,
        }

    def _meet_trim_target(self):
        backend = self._meet_backend_or_503()
        if backend is None:
            return None
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return None
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return None
        if session.status != "completed" or session.recording_finish_request_active():
            self._err(HTTPStatus.CONFLICT, "녹음이 끝난 회의만 자를 수 있습니다.")
            return None
        return backend, session, body

    def _handle_meet_trim_suggest(self) -> None:
        """{session_id} -> where the trailing silence starts, if it is long enough to suggest a cut."""
        target = self._meet_trim_target()
        if target is None:
            return
        result = target[1].suggest_trim_end()
        if not result.get("ok"):
            self._err(HTTPStatus.CONFLICT, result["error"])
            return
        self._write_json(HTTPStatus.OK, {key: result[key] for key in (
            "ok", "duration_sec", "trailing_silence_sec", "suggested_end_sec", "message")})

    def _handle_meet_trim(self) -> None:
        """{session_id, end_sec}: keep audio up to end_sec in a copy; the original stays."""
        target = self._meet_trim_target()
        if target is None:
            return
        backend, session, body = target
        end_sec = body.get("end_sec")
        if not is_finite_number(end_sec):
            self._err(HTTPStatus.BAD_REQUEST, "입력값이 올바르지 않습니다: end_sec")
            return
        from realminute.job import _SubmitFileLock
        # The job check and the cut are one critical section with job submission.
        with _SubmitFileLock(backend.job_store.jobs_dir):
            if any(backend.job_store.find_active(session.session_id, kind) is not None
                   for kind in ("minutes", "ingest")):
                self._err(HTTPStatus.CONFLICT, "진행 중인 작업이 끝난 뒤 다시 요청하세요.")
                return
            if publish.read_confirmation(session.session_dir):
                self._err(HTTPStatus.CONFLICT, "확정한 회의는 자를 수 없습니다.")
                return
            result = session.apply_trim(end_sec)
        if not result.get("ok"):
            self._err(HTTPStatus.BAD_REQUEST, result["error"])
            return
        self._write_json(HTTPStatus.OK, {"ok": True, "trim": {key: result["trim"][key] for key in (
            "end_sec", "end_formatted", "original_duration_formatted")}})

    @staticmethod
    def _press_kw(backend, body: dict) -> dict:
        shown = body.get("author_choice")
        if not isinstance(shown, dict) or not getattr(backend, "takes_press", False):
            return {}
        return {"press": {key: shown[key] for key in ("choice", "sends_to", "excerpts", "excerpts_for", "key_source", "voice_key_source")
                          if key in shown and (key not in ("key_source", "voice_key_source")
                                               or shown[key] in ("own", "shared"))}}

    def _meet_consent_account(self) -> str:
        from realminute import reference_consent
        uid = self._meet_identity().get("id") or ""
        return uid if uid or _ACCESS else reference_consent.LOCAL_ACCOUNT_ID

    def _meet_reference_consent_gate(
        self, backend, session, body: dict, *, review_only: bool = False, tools_locked: bool = True,
        base_version: int | None = None,
    ) -> tuple[dict | None, dict | None]:
        if not getattr(backend, "takes_press", True):
            return {}, None
        from realminute import authoring_choices, job, press as presses, reference_consent
        root = backend.session_manager.base_dir
        choice = authoring_choices.writer_for(root, session.author_model, self._requester_id())
        if choice is None:
            return {}, None
        if not reference_consent.supports_reference_consent(choice.id):
            if choice.places is not None or not base_version or not job.version_reference_sources(
                    Path(session.session_dir) / "minutes", base_version):
                return {}, None
        places = sorted(
            choice.places if choice.places is not None
            else presses.review_places(choice.id) if review_only else presses.writer_places(choice.id)
        )
        if not places:
            return {"allow_excerpts": False, "reference_proof": None}, None
        account_id = self._meet_consent_account()
        answer, explicit = reference_consent.parse_request_answer(
            root, account_id, places, body.get("reference_consent"), is_guest=self._meet_guest(),
        )
        _, action = reference_consent.decide_start(
            press="guest_stop" if self._meet_guest() else "editor",
            ai="tools",
            admin_excerpts=choice.admin_allows_sources,
            tools_locked=tools_locked,
            answer=answer,
        )
        if action == "with":
            if explicit == "always" and account_id:
                reference_consent.set_preferences(root, account_id, places, "always")
            who = self._meet_identity()
            editor = access.ReferenceEditor(session.session_id, tuple(who.get("groups") or ()),
                                            _in_admin_group(who)) if _ACCESS else None
            proof = reference_consent.make_proof(account_id, places, "always" if answer == "always" else "once",
                                                 editor=editor)
            return {"allow_excerpts": True, "reference_proof": proof}, None
        if action == "without":
            return {"allow_excerpts": False, "reference_proof": None}, None
        if action == "hold":
            missing = reference_consent.missing_places(root, account_id, places)
            return None, {
                "ok": False,
                "block": "reference-consent-required",
                "choice": choice.id,
                "places": places,
                "missing_places": missing,
                "error": "사내 자료를 AI에 보낼지 확인해 주세요.",
            }
        return None, {
            "ok": False,
            "block": "tools-not-locked",
            "error": "허용된 검색 도구만 켜졌는지 확인되지 않아 작성할 수 없습니다.",
        }

    def _handle_meet_reference_consent(self) -> None:
        if self._meet_guest():
            self._err(HTTPStatus.FORBIDDEN, "게스트는 사내 자료 권한을 바꿀 수 없습니다.")
            return
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        account_id = self._meet_consent_account()
        if not account_id:
            self._err(HTTPStatus.UNAUTHORIZED, "로그인한 뒤 다시 시도하세요.")
            return
        body = self._meet_read_json()
        if not isinstance(body, dict):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        places = body.get("places")
        mode = body.get("mode")
        if (not isinstance(places, list) or not places
                or not all(isinstance(p, str) and p.strip() for p in places)
                or mode not in ("ask", "always")):
            self._err(HTTPStatus.BAD_REQUEST, "사내 자료 권한 설정이 올바르지 않습니다.")
            return
        from realminute import reference_consent
        try:
            prefs = reference_consent.set_preferences(
                backend.session_manager.base_dir, account_id, places, mode,
            )
        except ValueError:
            self._err(HTTPStatus.BAD_REQUEST, "사내 자료 권한 설정이 올바르지 않습니다.")
            return
        self._write_json(HTTPStatus.OK, {"ok": True, "reference_consent": prefs})

    def _requester_id(self) -> str | None:
        return self._meet_identity().get("id") if _ACCESS else None

    def _requester_kw(self) -> dict:
        who = self._meet_identity() if _ACCESS else {}
        return {"requester": {"id": who["id"], "groups": list(who.get("groups") or ())}} if who.get("id") else {}

    def _handle_meet_save_choices(self) -> None:
        if not self._meet_may_set_choices():
            self._err(HTTPStatus.FORBIDDEN, "관리자만 작성 AI 목록을 바꿀 수 있습니다.")
            return
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        from realminute import authoring_choices, press as presses, reference_consent
        raw = self._meet_read_json()
        try:
            authoring_choices.save(backend.session_manager.base_dir, raw)
        except authoring_choices.SettingsRefused as exc:
            self._err(HTTPStatus.BAD_REQUEST, public_error(exc))
            return
        except ValueError:
            self._err(HTTPStatus.BAD_REQUEST, "작성 AI 설정이 올바르지 않습니다.")
            return
        if isinstance(raw, dict):
            disabled_places: set[str] = set()
            for item in raw.get("items") or ():
                if isinstance(item, dict) and item.get("excerpts") is False and isinstance(item.get("id"), str):
                    disabled_places.update(presses.writer_places(item["id"]))
            if disabled_places:
                reference_consent.revoke_places_tickets(backend.session_manager.base_dir, disabled_places)
        root = backend.session_manager.base_dir
        account_id = self._requester_id()
        self._write_json(HTTPStatus.OK, {"ok": True, **authoring_choices.listing(root, account_id),
                                         "settings": authoring_choices.admin_view(root, account_id)})

    def _handle_meet_transcribe(self, *, body: dict | None = None) -> None:
        """전사+작성 접수: 즉시 접수 기록만 돌려주고(202) 단일 워커가 순서대로
        실행한다. 정본 쓰기·실제 알림 요청은 발행 단계 우회로 거절한다."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        if body is None:
            body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        operation = body.get("operation")
        if "operation" in body and operation not in ("transcript_only", "author_only"):
            self._err(HTTPStatus.BAD_REQUEST, "입력값이 올바르지 않습니다: operation")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        marker = session.finish_meeting().recording_finish_requested
        finish_at = body.get("recording_finish_at") if self._meet_identity().get("id") else None
        if marker and session.recording_finish_request_active() and finish_at != marker["at"]:
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": "finish-pending", "session_id": session.session_id,
                "recording_finish_requested": marker,
                "error": "보관된 녹음을 확인한 뒤 회의록 만들기를 직접 시작하세요."})
            return
        if operation and session.backup_of:
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": "backup-recording", "error": "주 녹음에서 다시 만들 수 있습니다.",
            })
            return
        if session.backup_of:
            # 예비 녹음은 회의록을 만들지 않는다(회의록은 회의의 녹음으로). 클라우드 봉인의 요청도 여기서 끝낸다.
            self._write_json(HTTPStatus.OK, {"ok": True, "session_id": session.session_id, "backup_of": session.backup_of})
            return
        try:
            blocked = self._meet_transcribe_blocked(session)
        except Exception:
            blocked = None
        if blocked is not None:
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": blocked.get("block"),
                 "error": blocked.get("error"),
                 "session_id": session.session_id,
                 "missing": blocked.get("missing") or []},
            )
            return
        transcribe_warnings: list = []
        try:
            tmissing = (session.chunk_gate().get("missing") or [])
        except Exception:
            tmissing = []
        if tmissing:
            shown = ", ".join(str(n) for n in tmissing[:10])
            transcribe_warnings.append(
                f"조각 {shown}번 누락을 수용 확정한 음성으로 진행합니다.")
        # (6차-1) 정책 제외 조각이 있으면 접수 응답·기록에 남긴다.
        try:
            excluded = list(getattr(session, "audio_excluded", []) or [])
        except Exception:
            excluded = []
        if excluded:
            shown = ", ".join(str(n) for n in excluded[:10])
            transcribe_warnings.append(
                f"자동 종료 뒤 늦은 조각 {len(excluded)}건({shown}번)은 전사 범위 밖입니다.")
        try:
            audio_damaged = str(getattr(session, "audio_damaged", "") or "")
        except Exception:
            audio_damaged = ""
        if audio_damaged:
            transcribe_warnings.append(audio_damaged)
        # 우발적 짧은 녹음 서버 하한 (2차 개편 §7): 녹음 세션(status가
        # "completed"인 세션만 stop()을 거쳐 실제 길이를 갖는다. 업로드
        # 세션은 stop()을 거치지 않으므로 길이 미상으로 두고 강제하지 않는다)
        # 이 MIN_AUDIO_SEC 미만이면 화면 게이트를 우회한 직접 호출도 막는다.
        if "force_short" in body and not isinstance(body["force_short"], bool):
            self._err(HTTPStatus.BAD_REQUEST, "거절: force_short는 true/false로만 지정하세요.")
            return
        force_short = body.get("force_short", False)
        if (
            operation != "author_only"
            and session.status == "completed"
            and session.duration_seconds < MIN_AUDIO_SEC
            and not force_short
        ):
            self._write_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {
                    "ok": False,
                    "block": "recording-too-short",
                    "error": f"녹음이 {MIN_AUDIO_SEC}초보다 짧습니다. 내용이 부족할 수 있습니다. 그래도 회의록을 만들까요?",
                    "duration_seconds": session.duration_seconds,
                },
            )
            return
        if body.get("write_canonical"):
            self._err(HTTPStatus.BAD_REQUEST, "거절: 정본 쓰기는 검토·발행 단계에서만 가능합니다.")
            return
        if body.get("notify_telegram"):
            self._err(HTTPStatus.BAD_REQUEST, "거절: 알림 발송은 이 접수에서 처리하지 않습니다.")
            return
        if "dry_run" in body and not isinstance(body["dry_run"], bool):
            self._err(HTTPStatus.BAD_REQUEST, "거절: dry_run은 true/false로만 지정하세요.")
            return
        if "reuse_transcript" in body and not isinstance(body["reuse_transcript"], bool):
            self._err(HTTPStatus.BAD_REQUEST, "거절: reuse_transcript는 true/false로만 지정하세요.")
            return
        if "accept_low_transcript" in body and not isinstance(body["accept_low_transcript"], bool):
            self._err(HTTPStatus.BAD_REQUEST, "거절: accept_low_transcript는 true/false로만 지정하세요.")
            return
        new_speech_language = None
        if "speech_language" in body:
            new_speech_language = self._meet_clean_speech_language(body.get("speech_language"))
            if new_speech_language is None:
                self._err(HTTPStatus.BAD_REQUEST, "입력값이 올바르지 않습니다: speech_language")
                return
        if operation:
            if body.get("dry_run") or body.get("memo_only") or body.get("accept_low_transcript"):
                self._err(HTTPStatus.BAD_REQUEST, "선택한 작업에는 모의 실행이나 별도 승인 옵션을 사용할 수 없습니다.")
                return
            if publish.read_confirmation(session.session_dir):
                self._write_json(HTTPStatus.CONFLICT, {"ok": False, "block": "confirmed",
                    "error": "확정한 회의는 다시 만들 수 없습니다."})
                return
            from realminute.speech_languages import normalize_meeting_language
            requested_language = normalize_meeting_language(new_speech_language or session.speech_language)
            request_info = {
                "operation": operation,
                "dry_run": False,
                "mode": "live",
                "speech_language": requested_language,
                "reuse_transcript": operation == "author_only",
                "transcription_free": operation == "author_only",
            }
            reference_kw: dict = {}
            if operation == "author_only":
                reference_kw_or_none, consent_conflict = self._meet_reference_consent_gate(backend, session, body)
                if consent_conflict is not None:
                    self._write_json(HTTPStatus.CONFLICT, consent_conflict)
                    return
                reference_kw = reference_kw_or_none or {}
            self._meet_queue_transcription(backend, session, request_info, transcribe_warnings, finish_at=finish_at,
                                           press_kw=self._press_kw(backend, body), reference_kw=reference_kw)
            return
        accept_low = body.get("accept_low_transcript", False)
        is_dry_run = body.get("dry_run", True)
        reuse_transcript = body.get("reuse_transcript", True)
        # 소리 없는 녹음을 메모만으로 쓰기(2026-10-14). 서버가 무음 판정을 다시 확인한다.
        memo_only = body.get("memo_only") is True
        profile, audience, audience_err = self._meet_audience_profile(
            body.get("audience"), body.get("profile"))
        if audience_err is not None:
            self._write_json(
                HTTPStatus.BAD_REQUEST, {"ok": False, **audience_err}
            )
            return
        meeting_date, date_ok = self._meet_clean_date(body.get("meeting_date"))
        if not date_ok:
            self._err(HTTPStatus.BAD_REQUEST, "입력값이 올바르지 않습니다: meeting_date")
            return
        if audience:
            session.audience = audience
            session._save_metadata()
        # 선택 자료 3종 (결함 1): 모두 선택 — 없음이 실패 사유가 되지 않는다
        # 데스크톱 개편: 시간 메모 블록·전달 위치도 선택 입력으로 함께 받는다.
        from realminute.recording import (
            clean_attachment_ids,
            missing_attachment_conflict,
            clean_extra_paths,
            clean_memo_blocks,
            clean_optional_memo,
            clean_participants_text,
            clean_speaker_mapping,
            session_has_memo_inputs,
            store_optional_inputs,
        )
        memo_text, memo_ok = clean_optional_memo(body.get("memo_text"))
        attachment_ids, attach_ok = clean_attachment_ids(body.get("attachment_ids"))
        extra_paths, paths_ok = clean_extra_paths(body.get("extra_paths"))
        speaker_mapping, mapping_ok = clean_speaker_mapping(body.get("speaker_mapping"))
        memo_blocks, blocks_ok = clean_memo_blocks(body.get("memo_blocks"))
        participants_text, participants_ok = clean_participants_text(
            body.get("participants_text"))
        extra_note = body.get("extra_paths_note") if isinstance(
            body.get("extra_paths_note"), str) else ""
        extra_note = extra_note.strip()[:2000]
        if extra_paths and self._meet_path_refusal():
            self._err(HTTPStatus.BAD_REQUEST, self._meet_path_refusal())
            return
        if not memo_ok or not attach_ok or not paths_ok or not mapping_ok \
                or not blocks_ok or not participants_ok:
            self._err(HTTPStatus.BAD_REQUEST, "선택 자료 형식이 올바르지 않습니다.")
            return
        conflict = missing_attachment_conflict(
            session, attachment_ids, body.get("acknowledged_missing_attachment_ids"))
        if conflict:
            self._write_json(HTTPStatus(conflict.pop("status")), conflict)
            return
        stored_inputs = None
        # P1-4: 요청 내용과 서버 보관본을 대조한다. 내용이 있으면 보관본도
        # 같아야 한다. 저장을 먼저 하면 요청으로 덮어씌워져 대조가 항상
        # 통과하므로 순서가 중요하다.
        pre_mismatch = self._meet_stored_input_mismatches(
            session,
            memo_text=memo_text if "memo_text" in body else None,
            speaker_mapping=speaker_mapping if "speaker_mapping" in body else None,
            memo_blocks=memo_blocks if "memo_blocks" in body else None,
            participants_text=participants_text if "participants_text" in body else None,
        )
        if pre_mismatch:
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "input-mismatch",
                 "error": "서버 보관 입력과 보낸 내용이 다릅니다"
                          f"({', '.join(pre_mismatch)}). 입력에서 다시 저장한 뒤 요청하세요.",
                 "session_id": session.session_id,
                 "fields": pre_mismatch},
            )
            return
        # (4차-D8) 저장 실패는 조용히 넘기지 않는다.
        try:
            memo_lines.merge_outside(session, memo_blocks or [])
            stored_inputs = store_optional_inputs(
                session, memo_text, attachment_ids, extra_paths, extra_note,
                speaker_mapping=speaker_mapping, participants_text=participants_text)
        except OSError as exc:
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "block": "input-unsaved",
                 "error": f"입력을 저장하지 못했습니다: {public_error(exc)}. "
                          "옛 보관본이 그대로 있으니 고친 뒤 다시 저장하세요.",
                 "session_id": session.session_id},
            )
            return
        conflict = missing_attachment_conflict(
            session, attachment_ids, body.get("acknowledged_missing_attachment_ids"))
        if conflict:
            self._write_json(HTTPStatus(conflict.pop("status")), conflict)
            return
        stored_inputs["omitted_attachment_ids"] = body.get("acknowledged_missing_attachment_ids") or []
        # 저장 직후 같은 내용을 다시 읽어 유실 없이 들어갔는지 확인한다.
        post_mismatch = self._meet_stored_input_mismatches(
            session,
            memo_text=memo_text if "memo_text" in body else None,
            speaker_mapping=speaker_mapping if "speaker_mapping" in body else None,
            memo_blocks=memo_blocks if "memo_blocks" in body else None,
            participants_text=participants_text if "participants_text" in body else None,
            after_store=True,
        )
        if post_mismatch:
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "block": "input-unsaved",
                 "error": "입력을 저장하지 못했습니다"
                          f"({', '.join(post_mismatch)}). 다시 저장한 뒤 요청하세요.",
                 "session_id": session.session_id,
                 "fields": post_mismatch},
            )
            return
        sid = session.session_id
        language_changed = (new_speech_language is not None and new_speech_language
                            != getattr(session, "speech_language", "ko"))
        supersedes_hold = None
        if (language_changed or accept_low or memo_only) and not is_dry_run:
            active = backend.job_store.find_active(sid, "minutes", include_transcript_hold=True)
            if active and active["stage"] == "transcript_low":
                supersedes_hold = active["job_id"]
            elif active is not None and (language_changed or accept_low):
                self._write_json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "block": "job-active",
                     "error": "진행 중인 작업이 끝난 뒤 다시 요청하세요.",
                     "session_id": sid, "job_id": active.get("job_id")},
                )
                return
        reference_kw: dict = {}
        awaiting_consent = False
        if not is_dry_run:
            reference_kw_or_none, consent_conflict = self._meet_reference_consent_gate(backend, session, body)
            if consent_conflict is not None:
                awaiting_consent = (body.get("consent_later") is True and not memo_only and not accept_low
                                    and consent_conflict["block"] == "reference-consent-required")
                if not awaiting_consent:
                    self._write_json(HTTPStatus.CONFLICT, consent_conflict)
                    return
            reference_kw = reference_kw_or_none or {}
        if (language_changed or accept_low) and not is_dry_run:
            if language_changed:
                session.speech_language = new_speech_language
                session.transcript_ack = {}
            if accept_low:
                receipt = getattr(session, "last_transcript_receipt", None) or {}
                ack: dict = {
                    "audio_sha256": receipt.get("audio_sha256"),
                    "engine": receipt.get("engine", "transcribe"),
                }
                try:
                    import hashlib as _hashlib

                    _bundle = read_session_bytes(session.session_dir / "transcription_bundle.json")
                    json.loads(_bundle.decode("utf-8"))
                    ack["bundle_sha256"] = _hashlib.sha256(_bundle).hexdigest()
                except Exception:
                    pass
                session.transcript_ack = ack
            session._save_metadata()
        request_info = {
            **({"supersedes_hold": supersedes_hold} if supersedes_hold else {}),
            "dry_run": is_dry_run,
            "profile": profile,
            "meeting_date": meeting_date,
            "reuse_transcript": reuse_transcript,
            "memo_only": memo_only,
            "speech_language": getattr(session, "speech_language", "ko"),
            "accept_low_transcript": bool(accept_low),
            "mode": "dry-run" if is_dry_run else "live",
            "stored_inputs": stored_inputs,
            # 전사가 필요 없는 회의록 요청은 작성 차선으로 (#187):
            # 검증된 전사 재사용·메모만 작성은 전사 subprocess를 타지 않는다.
            "transcription_free": self._meet_transcription_free(
                backend, session, reuse_transcript=reuse_transcript,
                memo_only=memo_only, dry_run=is_dry_run, account_id=self._requester_id()),
        }

        if awaiting_consent:
            request_info.update(_AWAITING_REFERENCE_CONSENT)

        self._meet_queue_transcription(backend, session, request_info, transcribe_warnings, finish_at=finish_at,
                                       press_kw=self._press_kw(backend, body), reference_kw=reference_kw)

    def _meet_read_minutes_index(self, backend, session) -> dict | None:
        path = self._meet_within(backend, session.session_dir / "minutes" / "index.json")
        if path is not None:
            try:
                index = json.loads(read_session_text(path, encoding="utf-8"))
                if isinstance(index, dict):
                    return index
            except (OSError, ValueError):
                pass
        return None

    def _meet_rebuild_recommendations(self, backend, session) -> dict:
        from realminute.recording.rebuild import recommendations

        return recommendations(session, self._meet_read_minutes_index(backend, session),
                               confirmed=bool(publish.read_confirmation(session.session_dir)))

    def _meet_queue_transcription(self, backend, session, request_info: dict, warnings: list,
                                  *, finish_at=None, press_kw: dict | None = None,
                                  reference_kw: dict | None = None) -> None:
        from realminute.job import blocks_transcribe

        if requester := self._requester_kw().get("requester"):
            request_info = {**request_info, "requested_by": requester}
            if getattr(backend, "isolated_keys", False):
                from realminute import authoring_choices, press as presses
                shown = presses.shown_places((press_kw or {}).get("press")) or ()
                host = authoring_choices.host_for(backend.session_manager.base_dir)
                request_info["own_voice_at_press"] = (
                    presses.VOICE in shown and host is not None and host.voice_key_source(requester["id"]) == "own")
        sid = session.session_id
        request_info = {**request_info, **(press_kw or {})}
        operation = request_info.get("operation", "")
        speech_language = request_info.get("speech_language", "")
        is_dry_run = request_info["dry_run"]

        def _conflict(record: dict) -> None:
            self._write_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "block": "job-active",
                 "error": "진행 중인 작업이 끝난 뒤 다시 요청하세요.",
                 "session_id": sid, "job_id": record.get("job_id")},
            )

        active = backend.job_store.find_active(sid, "minutes")
        if blocks_transcribe(active, operation, speech_language):
            _conflict(active)
            return
        # 위키 반영 중에는 회의록 작업을 겹치지 않는다.
        ingest = backend.job_store.find_active(sid, "ingest")
        if ingest is not None:
            _conflict(ingest)
            return

        def _factory(job_id: str):
            def _run() -> None:
                explicit = {"operation": operation, "speech_language": speech_language} if operation else {}
                backend.run_minutes_job(
                    job_id=job_id,
                    session_id=sid,
                    dry_run=is_dry_run,
                    profile=request_info.get("profile"),
                    meeting_date=request_info.get("meeting_date"),
                    reuse_transcript=request_info["reuse_transcript"],
                    memo_only=request_info.get("memo_only", False),
                    **explicit,
                    **(press_kw or {}),
                    **(reference_kw or {}),
                )
            return _run

        class FinishPending(Exception):
            pass

        def on_accept() -> None:
            marker = session.recording_finish_requested
            if marker and session.recording_finish_request_active() \
                    and (finish_at != marker["at"] or session.recording_finish_pending()):
                raise FinishPending
            if not (is_dry_run or operation):
                backend._reset_stage_for_new_minutes_job(session)

        try:
            # 취소·실패 뒤 재접수면 워커가 돌기 전부터 행이 대기·진행 중으로 보이도록
            # 끝난 단계를 접수 임계구역 안에서 바로 되돌린다(#571). 워커·취소가
            # 새 결과를 쓰기 전에 끝나므로 새 실패·취소를 idle로 덮지 않는다.
            # 이미 돌고 있는 작업(중복 접수)과 dry-run은 건드리지 않는다.
            record, is_new = backend.job_runner.submit(
                sid, "minutes", request_info, _factory, on_accept=on_accept)
        except FinishPending:
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": "finish-pending", "session_id": sid,
                "error": "보관된 녹음을 확인한 뒤 회의록 만들기를 직접 시작하세요."})
            return
        except (RuntimeError, OSError) as exc:
            # (4차-D5) 접수 실패를 구조화 503+세션 ID로 돌려준다. 잡이 없으므로
            # 재요청이 재개 경로다.
            self._write_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "block": "submit-failed",
                 "error": f"작업 접수에 실패했습니다: {public_error(exc)}. 잠시 뒤 다시 요청하세요. "
                          "같은 입력은 보관돼 있어 다시 보내도 됩니다.",
                  "session_id": sid, "retryable": True},
            )
            return
        if not is_new and blocks_transcribe(record, operation, speech_language):
            _conflict(record)
            return
        try:
            self._write_json(
                HTTPStatus.ACCEPTED,
                {
                    "ok": True,
                    "accepted": True,
                    "job_id": record["job_id"],
                    "is_new": is_new,
                    "status": record["stage"],
                    "session_id": sid,
                    "mode": "dry-run" if is_dry_run else "live",
                    "warnings": warnings,
                    **({"operation": operation} if operation else {}),
                    "job_url": f"/api/meetings/job?job_id={record['job_id']}",
                },
            )
        finally:
            if is_new:
                live.HUB.broadcast({"t": "minutes.accepted", "session_id": sid})

    @_drops_spooled_upload
    def _handle_meet_upload(self, qs: dict, *, audio_bytes: bytes | None = None) -> None:
        """기존 음성 파일 올리기(바이너리 본문). 세션 지정이 없으면 만든다.

        결함 1: Content-Type이 application/json이면 봉투(envelope) 형식도 받는다:
        {audio_b64, memo_text?, attachment_ids[]?, extra_paths[]?,
        extra_paths_note?} + 쿼리의 title/project/mime_type/meeting_date.
        바이너리 본문은 기존 그대로 동작한다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        maker = (qs.get("device_principal") or [""])[0]
        if maker and maker != self._meet_device_principal():
            self._write_json(HTTPStatus.FORBIDDEN, {"ok": False, "block": "device-account",
                             "error": "파일을 올리기 시작한 계정으로 로그인하세요."})
            return
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        memo_text = None
        attachment_ids = None
        extra_paths = None
        extra_note = ""
        speaker_mapping = None
        memo_blocks = None
        upload_notice = ""
        envelope_upload_key = None
        if content_type == "application/json":
            from realminute.recording import (
                clean_attachment_ids,
                clean_extra_paths,
                clean_memo_blocks,
                clean_optional_memo,
                clean_speaker_mapping,
                store_optional_inputs,
            )
            import base64
            body = self._meet_read_json(limit=_MEET_ENVELOPE_MAX)
            if body is None:
                self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
                return
            memo_text, memo_ok = clean_optional_memo(body.get("memo_text"))
            attachment_ids, attach_ok = clean_attachment_ids(body.get("attachment_ids"))
            extra_paths, paths_ok = clean_extra_paths(body.get("extra_paths"))
            speaker_mapping, mapping_ok = clean_speaker_mapping(body.get("speaker_mapping"))
            memo_blocks, blocks_ok = clean_memo_blocks(body.get("memo_blocks"))
            envelope_upload_key = self._meet_upload_key_valid(body.get("upload_key"))
            if isinstance(body.get("extra_paths_note"), str):
                extra_note = body["extra_paths_note"].strip()[:2000]
            if extra_paths and self._meet_path_refusal():
                self._err(HTTPStatus.BAD_REQUEST, self._meet_path_refusal())
                return
            if not memo_ok or not attach_ok or not paths_ok or not mapping_ok or not blocks_ok:
                self._err(HTTPStatus.BAD_REQUEST, "선택 자료 형식이 올바르지 않습니다.")
                return
            try:
                data = base64.b64decode(body.get("audio_b64", ""), validate=True)
            except Exception:
                data = b""
        elif audio_bytes is not None:
            data = audio_bytes
        else:
            try:
                spooled = self._meet_spool_body(Path(backend.recordings_dir) / _UPLOAD_STAGING_DIR, _MEET_UPLOAD_MAX)
            except OSError as exc:
                self._err(HTTPStatus.INTERNAL_SERVER_ERROR, f"저장에 실패했습니다: {public_error(exc)}")
                return
            data, spooled_sha = spooled if spooled else (None, "")
            if data is not None:
                self._meet_spooled = data
        if data is None:
            self._meet_write_body_unread("올릴 수 있는 파일 크기를 넘었습니다(최대 512MB).")
            return
        if not (data.stat().st_size if isinstance(data, Path) else data):
            self._err(HTTPStatus.BAD_REQUEST, "데이터가 비어있습니다.")
            return
        # (4차-D2/D3/D4) 업로드 멱등키: 접수 시도별 랜덤 ID다. 같은 시도(키)의
        # 재전송은 기존 세션으로 회수하고, 다른 시도(다른 키)는 다른 회의다.
        # 키 파라미터가 있으나 형식이 틀리면 조용히 강등하지 않고 400이다.
        incoming_sha = spooled_sha if isinstance(data, Path) else hashlib.sha256(data).hexdigest()
        raw_key_qs = (qs.get("upload_key") or [""])[0]
        upload_key = self._meet_upload_key_valid(raw_key_qs)
        if upload_key is None:
            upload_key = envelope_upload_key
        if (isinstance(raw_key_qs, str) and raw_key_qs.strip()
                or (content_type == "application/json" and body.get("upload_key"))):
            if upload_key is None:
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "block": "upload-key-invalid",
                     "error": "거절: 올리기 표시(upload_key) 형식이 올바르지 않습니다. "
                              "화면을 새로고침하고 다시 선택하세요."},
                )
                return
        sid = (qs.get("session_id") or [""])[0]
        reserved_params = None
        created_here = False
        if upload_key and not sid:
            # 원장 조회 실패는 새 세션으로 강행하지 않고 503이다 (중복 금지).
            try:
                responded, adopt_sid = self._meet_upload_key_hit(
                    backend, upload_key, incoming_sha)
            except OSError as exc:
                self._write_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "block": "upload-ledger-unavailable",
                     "error": f"올리기 기록을 읽지 못했습니다: {public_error(exc)}. "
                              "잠시 뒤 다시 시도하세요. 같은 표시로 다시 보내면 회수됩니다.",
                     "upload_key": upload_key, "retryable": True},
                )
                return
            if responded:
                return
            if adopt_sid:
                sid = adopt_sid
            else:
                # (6차-2) 원장이 비었어도 세션 메타의 시도 키로 회수한다.
                # 원장 유실 뒤 같은 키 재전송이 추가 세션을 만들지 않게 한다.
                try:
                    for cand in backend.session_manager.sessions.values():
                        if getattr(cand, "upload_key", "") == upload_key:
                            sid = cand.session_id
                            break
                except Exception:
                    pass
            if not sid:
                # 새 예약: 파라미터 검증 뒤 전역 잠금 안에서 재조회→생성→기록을
                # 원자 처리한다. 잠금 경합·기록 실패는 5xx+식별자다.
                reserved_params, err_resp = self._meet_upload_new_params(qs)
                if err_resp is not None:
                    self._write_json(*err_resp)
                    return
                from realminute.recording import SessionLock
                ledger_lock = SessionLock(
                    Path(backend.recordings_dir) / "upload_keys.lock")
                if not ledger_lock.acquire():
                    self._write_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"ok": False, "block": "upload-ledger-busy",
                         "error": "다른 올리기를 기록 중입니다. 잠시 뒤 같은 표시로 다시 보내세요.",
                         "upload_key": upload_key, "retryable": True},
                    )
                    return
                try:
                    responded2, adopt_sid2 = self._meet_upload_key_hit(
                        backend, upload_key, incoming_sha)
                    if responded2:
                        return
                    if adopt_sid2:
                        sid = adopt_sid2
                    else:
                        session, upload_notice = self._meet_create_upload_session(
                            backend, qs, reserved_params, upload_key)
                        created_here = True
                        if session.upload_key != upload_key:
                            session.upload_key = upload_key
                            session._save_metadata()
                        try:
                            keys = self._meet_upload_keys_or_fail(backend)
                            keys[upload_key] = {
                                "session_id": session.session_id,
                                "audio_sha": None,
                                "reserved": True,
                            }
                            self._meet_upload_key_save_or_fail(backend, keys)
                        except OSError as exc:
                            if audio_bytes is not None:
                                raise
                            # (5차-R2) 예약 기록 실패: 만든 세션을 휴지통으로
                            # 되돌려 숨은 세션을 남기지 않는다. 롤백까지 실패하면
                            # 세션 ID를 응답에 남겨 재시도가 그 세션으로 잇는다.
                            rollback_ok = False
                            try:
                                res = backend.session_manager.delete_session(
                                    session.session_id)
                                rollback_ok = bool(
                                    isinstance(res, dict) and res.get("ok"))
                            except Exception:
                                rollback_ok = False
                            if rollback_ok:
                                self._write_json(
                                    HTTPStatus.SERVICE_UNAVAILABLE,
                                    {"ok": False, "block": "upload-ledger-unavailable",
                                     "error": f"올리기 기록에 실패했습니다: {public_error(exc)}. "
                                              "예약은 취소됐으니 다시 보내세요.",
                                     "upload_key": upload_key, "retryable": True},
                                )
                            else:
                                self._write_json(
                                    HTTPStatus.SERVICE_UNAVAILABLE,
                                    {"ok": False, "block": "upload-ledger-unavailable",
                                     "error": f"올리기 기록과 예약 취소에 모두 실패했습니다: {public_error(exc)}. "
                                              "음성은 이 세션에 저장되지 않았습니다. 같은 표시로 다시 보내면 "
                                              "새로 접수되니, 먼저 아래 세션 ID로 지난 회의에서 확인하고 "
                                              "없으면 같은 표시로 다시 보내세요.",
                                     "upload_key": upload_key,
                                     "session_id": session.session_id,
                                     "resume_session_id": session.session_id,
                                     "audio_received": MeetingsHandlerMixin._meet_audio_received(session),
                                     "retryable": False},
                                )
                            return
                        sid = session.session_id
                finally:
                    ledger_lock.release()
        # 중단복구(표 2c): 바이너리 업로드의 화자 매핑은 세션 생성·append
        # 전에 미리 검사한다. 형식이 틀리면 세션을 만들지 않고 400으로
        # 돌려줘 숨은 세션이 생기지 않게 한다.
        pre_mapping = None
        if content_type != "application/json" and not sid:
            from realminute.recording import clean_speaker_mapping as _pre_clean_mapping
            pre_mapping, pre_ok = _pre_clean_mapping(
                (qs.get("speaker_mapping") or [""])[0])
            if not pre_ok:
                self._err(HTTPStatus.BAD_REQUEST, "화자 매핑 형식이 올바르지 않습니다.")
                return
        if sid:
            session = self._meet_session(backend, sid)
            if session is None:
                return
            if session.finish_meeting().recording_finish_requested \
                    and session.recording_finish_request_active():
                self._meet_recording_finish_cutoff(session)
                return
            if session.status != "recording":
                self._err(HTTPStatus.CONFLICT, "이미 종료된 녹음에는 올릴 수 없습니다.")
                return
            # (4차-D3) 같은 세션의 동시 올리기는 세션 잠금으로 직렬화한다.
            # 대조→append 사이 끼어들기가 중복 저장을 만들지 못한다.
            from realminute.recording import SessionLock
            append_lock = SessionLock(
                Path(session.session_dir) / "upload.append.lock")
            if not append_lock.acquire():
                self._write_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "block": "upload-busy",
                     "error": "같은 녹음에 올리기가 진행 중입니다. 잠시 뒤 다시 보내세요.",
                     "session_id": session.session_id, "retryable": True},
                )
                return
            try:
                # P1-3: 기존 세션에는 같은 파일 재전송만 받는다. 수신본이 비어
                # 있으면 첫 수신으로 받고, 동일본이면 중복 저장 없이 돌려주며,
                # 다른 파일이면 원본을 보존하고 덧붙이지 않는다(409).
                try:
                    existing_sha = session.audio_sha256()
                    existing_bytes = session.audio_path.stat().st_size
                except (Exception, OSError):
                    existing_sha, existing_bytes = "", 0
                if existing_bytes and incoming_sha == existing_sha:
                    self._write_json(
                        HTTPStatus.OK,
                        {"ok": True, "session_id": session.session_id,
                         "session": session.to_dict(),
                         "bytes_written": session.bytes_written,
                         "chunks_received": session.chunks_received,
                         "dedup": True},
                    )
                    return
                if existing_bytes:
                    self._write_json(
                        HTTPStatus.CONFLICT,
                        {"ok": False, "block": "upload-mismatch",
                         "error": "이 녹음에 이미 다른 음성이 있습니다. 같은 파일을 "
                                  "다시 올리거나, 다른 파일이면 새 회의로 접수하세요. "
                                  "기존 수신본은 그대로 보존됩니다.",
                         "session_id": session.session_id,
                         "audio_sha256": existing_sha},
                    )
                    return
                append_res = session.append_chunk_checked(data, seq=None)
                if append_res.get("finish_cutoff"):
                    self._meet_recording_finish_cutoff(session)
                    return
                if append_res.get("stopped"):
                    # 사전 검사 뒤 stop이 끼어들면 파일 전체가 거부된다.
                    # 받은 척 200을 주거나 올리기 기록을 남기지 않는다 (#50).
                    self._meet_upload_stopped(session)
                    return
                if append_res.get("conflict"):
                    try:
                        audio_sha = session.audio_sha256()
                    except Exception:
                        audio_sha = ""
                    self._write_json(
                        HTTPStatus.CONFLICT,
                        {"ok": False, "block": "upload-mismatch",
                         "error": "이 녹음은 조각 방식으로 받는 중이라 파일을 덧붙일 수 없습니다. "
                                  "새 회의로 접수하세요. 기존 수신본은 그대로 보존됩니다.",
                         "session_id": session.session_id,
                         "audio_sha256": audio_sha},
                    )
                    return
                written = append_res.get("bytes_written")
            finally:
                append_lock.release()
            from realminute.recording import parse_file_modified_at
            file_modified_at = parse_file_modified_at(
                (qs.get("file_modified_at") or [""])[0],
                getattr(session, "time_zone", "") or None,
            )
            session.recording_source = "upload"
            if file_modified_at:
                session.source_file_modified_at = file_modified_at
            appended_here = True
        else:
            params, err_resp = self._meet_upload_new_params(qs)
            if err_resp is not None:
                self._write_json(*err_resp)
                return
            session, upload_notice = self._meet_create_upload_session(backend, qs, params)
            created_here = True
            if self._meet_own_standing(backend, session) == "removed":
                self._meet_answer_blind()
            appended_here = False
        if not appended_here:
            # P1-3: chunked 녹음 세션에 파일을 덧붙이지 않는다. 충돌이면 409로
            # 멈추고 기존 수신본을 보존한다.
            append_res = session.append_chunk_checked(data, seq=None)
            if append_res.get("finish_cutoff"):
                self._meet_recording_finish_cutoff(session)
                return
            if append_res.get("stopped"):
                self._meet_upload_stopped(session)
                return
            if append_res.get("conflict"):
                try:
                    audio_sha = session.audio_sha256()
                except Exception:
                    audio_sha = ""
                self._write_json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "block": "upload-mismatch",
                     "error": "이 녹음은 조각 방식으로 받는 중이라 파일을 덧붙일 수 없습니다. "
                              "새 회의로 접수하세요. 기존 수신본은 그대로 보존됩니다.",
                     "session_id": session.session_id,
                     "audio_sha256": audio_sha},
                )
                return
            written = append_res.get("bytes_written")
        # 녹음 시각 근거(2026-09-17): 길이를 모르면 ffprobe 판독으로 채우고
        # 파일 내부 생성 시각도 함께 저장한다. 판독 실패는 업로드 실패가 아니다.
        if not getattr(session, "duration_seconds", 0):
            try:
                from realminute.transcribe import get_audio_duration_sec
                probed = get_audio_duration_sec(session.audio_path)
            except Exception:
                probed = None
            try:
                if probed and float(probed) > 0:
                    session.duration_seconds = float(probed)
            except (TypeError, ValueError):
                pass
        if not getattr(session, "audio_creation_time", None):
            try:
                from realminute.recording import get_audio_creation_time
                created = get_audio_creation_time(session.audio_path)
            except Exception:
                created = None
            if created:
                session.audio_creation_time = created
        session._save_metadata()
        if upload_key:
            try:
                self._meet_upload_key_record_or_fail(backend, upload_key, {
                    "session_id": session.session_id,
                    "audio_sha": incoming_sha,
                })
            except OSError as exc:
                lock_busy = "잠금을 얻지 못했습니다" in str(exc)
                self._write_json(
                    HTTPStatus.SERVICE_UNAVAILABLE if lock_busy else HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "block": "upload-ledger-unavailable",
                     "error": f"음성은 보관됐으나 올리기 기록에 실패했습니다: {public_error(exc)}. "
                              + ("잠시 뒤 같은 표시로 다시 보내면 기존 회의로 회수됩니다."
                                 if lock_busy else "지난 회의에서 세션을 확인하세요."),
                     "session_id": session.session_id,
                     "audio_sha256": incoming_sha,
                     "audio_received": MeetingsHandlerMixin._meet_audio_received(session),
                     **({"upload_key": upload_key, "retryable": True} if lock_busy else {})},
                )
                return
        payload: dict = {
            "ok": True, "session_id": session.session_id, "session": session.to_dict(),
            "bytes_written": written, "chunks_received": session.chunks_received,
            **({"notice": upload_notice} if upload_notice else {}),
        }
        from realminute.recording import clean_speaker_mapping, store_optional_inputs
        if speaker_mapping is None:
            # 바이너리 업로드 흐름: 쿼리 파라미터로 전달될 수 있다.
            # 형식은 append 전에 미리 검사했으므로(pre_mapping) 여기서는
            # 저장만 한다. 만일 여기서도 틀리면 세션 ID·오디오 해시를 함께
            # 돌려줘 화면이 기존 세션을 회수하게 한다 (표 2c).
            if pre_mapping is not None:
                speaker_mapping, mapping_ok = pre_mapping, True
            else:
                first = qs.get("speaker_mapping") or [""]
                speaker_mapping, mapping_ok = clean_speaker_mapping(first[0])
            if not mapping_ok:
                try:
                    audio_sha = session.audio_sha256()
                except Exception:
                    audio_sha = ""
                self._write_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "화자 매핑 형식이 올바르지 않습니다. "
                             "음성은 보관됐으니 같은 세션에서 입력만 고쳐 보내세요.",
                     "session_id": session.session_id,
                     "audio_sha256": audio_sha},
                )
                return
        if not created_here and not self._meet_guest_or_editor(backend, session):
            memo_text = speaker_mapping = memo_blocks = None
        if memo_text or attachment_ids or extra_paths or speaker_mapping or memo_blocks:
            try:
                if memo_blocks:
                    memo_lines.merge_outside(session, memo_blocks)
                payload["stored_inputs"] = store_optional_inputs(
                    session, memo_text, attachment_ids, extra_paths, extra_note,
                    speaker_mapping)
            except OSError as exc:
                # 0·1 부분: 파일은 보관됐으므로 세션 ID를 함께 돌려준다.
                try:
                    audio_sha = session.audio_sha256()
                except Exception:
                    audio_sha = ""
                self._write_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False,
                     "error": f"음성은 보관됐으나 선택 입력 저장에 실패했습니다: {public_error(exc)}. "
                              "같은 세션에서 입력만 다시 저장하세요.",
                     "session_id": session.session_id,
                     "audio_sha256": audio_sha},
                )
                return
            payload["session"] = session.to_dict()
        self._write_json(HTTPStatus.OK, payload)

    def _handle_meet_attachment(self, qs: dict) -> None:
        """참고 파일 1건 올리기(바이너리 본문) → inputs/attachments/에 원본 저장.

        쿼리: session_id(필수), filename(필수). 응답의 attachment_id를
        /transcribe의 attachment_ids[]에 넣어 함께 전달한다 (결함 1).
        상한(계획 2026-09-16 v1): 파일당 512MB·합계 1GB·최대 10개.
        저장은 청크 스트리밍(메모리 고정) + 임시파일→원자 이동이다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        from realminute.recording import (
            ATTACHMENT_FILENAME_BYTES_MAX,
            ATTACHMENT_IDS_MAX,
            AttachmentLimitError,
            AttachmentNameTooLongError,
            ATTACHMENT_MAX_BYTES,
            ATTACHMENT_TOTAL_MAX_BYTES,
            sanitize_filename,
        )
        sid = (qs.get("session_id") or [""])[0]
        session = self._meet_session(backend, sid)
        if session is None:
            return
        filename = (qs.get("filename") or [""])[0]
        if not isinstance(filename, str) or not filename.strip() or len(filename) > 200:
            self._err(HTTPStatus.BAD_REQUEST, "파일 이름이 올바르지 않습니다.")
            return
        if len((sanitize_filename(filename.strip()) or "attachment").encode("utf-8")) > ATTACHMENT_FILENAME_BYTES_MAX:
            self._err(HTTPStatus.BAD_REQUEST, "파일 이름이 너무 깁니다. 이름을 짧게 바꿔 다시 올려 주세요.")
            return
        try:
            count, total = session.attachments_usage()
        except AttributeError:
            count, total = 0, 0
        if count >= ATTACHMENT_IDS_MAX:
            self._err(HTTPStatus.BAD_REQUEST, "한 번에 올릴 수 있는 파일은 최대 10개입니다.")
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > ATTACHMENT_MAX_BYTES:
            self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "한 번에 올릴 수 있는 크기를 넘었습니다(최대 512MB).")
            return
        if total + length > ATTACHMENT_TOTAL_MAX_BYTES:
            self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "모두 합쳐 올릴 수 있는 크기를 넘었습니다(최대 1GB).")
            return
        if not length:
            self._err(HTTPStatus.BAD_REQUEST, "데이터가 비어있습니다.")
            return
        remaining = [length]
        written = [0]
        too_large = [False]

        def _reader(n: int) -> bytes:
            if remaining[0] <= 0:
                return b""
            # 선언한 길이를 다 받기 전에 끊기면 예외로 저장을 취소한다.
            # EOF로 넘기면 잘린 파일이 첨부로 확정되고, 화면의 자동 재시도분(_2)과
            # 함께 작성 입력에 실려 모델 쪽 PDF 해석이 실패했다(2026-10-06).
            try:
                piece = self.rfile.read(min(int(n), remaining[0]))
            except OSError as exc:
                raise safe_to_show(ConnectionError(
                    f"전송이 중간에 끊겼습니다({written[0]}/{length}바이트)")) from exc
            if not piece:
                raise safe_to_show(ConnectionError(
                    f"전송이 중간에 끊겼습니다({written[0]}/{length}바이트)"))
            remaining[0] -= len(piece)
            written[0] += len(piece)
            if written[0] > ATTACHMENT_MAX_BYTES:
                too_large[0] = True
                return b""
            return piece

        try:
            target = session.save_attachment_stream(filename.strip(), _reader, max_files=ATTACHMENT_IDS_MAX)
        except AttachmentNameTooLongError:
            self._err(HTTPStatus.BAD_REQUEST, "파일 이름이 너무 깁니다. 이름을 짧게 바꿔 다시 올려 주세요.")
            return
        except AttachmentLimitError:
            # The pre-check ran before the body stream; the count is decided again under the
            # session lock at commit, so a racing upload never lands over the cap (#380).
            self._err(HTTPStatus.BAD_REQUEST, "한 번에 올릴 수 있는 파일은 최대 10개입니다.")
            return
        except ConnectionError as exc:
            # 받는 쪽이 이미 떠났을 수 있다. 응답 쓰기 실패는 무시한다.
            try:
                self._err(HTTPStatus.BAD_REQUEST, f"{public_error(exc)}. 다시 올려 주세요.")
            except OSError:
                pass
            return
        except OSError as exc:
            if getattr(exc, "errno", None) == errno.ENAMETOOLONG:
                self._err(HTTPStatus.BAD_REQUEST, "파일 이름이 너무 깁니다. 이름을 짧게 바꿔 다시 올려 주세요.")
                return
            self._err(HTTPStatus.INTERNAL_SERVER_ERROR, f"저장에 실패했습니다: {public_error(exc)}")
            return
        if too_large[0]:
            try:
                target.unlink()
            except OSError:
                pass
            self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "한 번에 올릴 수 있는 크기를 넘었습니다(최대 512MB).")
            return
        try:
            _, new_total = session.attachments_usage()
        except AttributeError:
            new_total = total + written[0]
        if new_total > ATTACHMENT_TOTAL_MAX_BYTES:
            try:
                target.unlink()
            except OSError:
                pass
            self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "모두 합쳐 올릴 수 있는 크기를 넘었습니다(최대 1GB).")
            return
        rel = f"inputs/attachments/{target.name}"
        attachments = self._meet_broadcast_attachments(session.session_id, session)
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "session_id": session.session_id,
             "attachment_id": rel, "bytes_written": written[0],
             "attachments": attachments},
        )

    def _handle_meet_photo_upload(self, qs: dict) -> None:
        """현장 사진 1장 올리기(바이너리 본문) → photos/에 정규화본·원본 저장.

        쿼리: session_id, filename. 사진이 바뀌면 만들어 둔 HWPX를 지운다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        session = self._meet_session(backend, (qs.get("session_id") or [""])[0])
        if session is None:
            return
        data = self._meet_read_body(meeting_photos.PHOTO_MAX_BYTES)
        if data is None:
            self._meet_write_body_unread("사진 한 장은 40MB 이하로 올리세요.")
            return
        session_dir = Path(session.session_dir)
        try:
            name = meeting_photos.save_photo(
                session_dir, data, (qs.get("filename") or [""])[0])
        except meeting_photos.PhotoError as exc:
            self._err(HTTPStatus.BAD_REQUEST, public_error(safe_to_show(exc)))
            return
        except OSError as exc:
            self._err(HTTPStatus.INTERNAL_SERVER_ERROR, f"저장에 실패했습니다: {public_error(exc)}")
            return
        meeting_photos.invalidate_hwpx(session_dir)
        photos = self._meet_broadcast_photos(session.session_id, session_dir)
        self._write_json(HTTPStatus.OK, {
            "ok": True, "session_id": session.session_id, "photo": name,
            "photos": photos})

    def _meet_broadcast_photos(self, session_id: str, session_dir) -> list:
        """사진 목록을 읽고 번호를 붙여 방송한 뒤 그 목록을 돌려준다.

        캡처→번호 부여→방송을 한 잠금 안에서 묶으므로, 겹친 올리기/지우기가
        있어도 방송 순서가 목록 순서와 어긋나지 않는다. 보는 화면은 번호가 가장
        큰 목록을 남기면 된다.
        """
        with _PHOTOS_LOCK:
            photos = list(meeting_photos.list_photos(Path(session_dir)))
            version = _PHOTO_VERSIONS.get(session_id, 0) + 1
            _PHOTO_VERSIONS[session_id] = version
            try:
                live.HUB.broadcast({"t": "photos", "session_id": session_id,
                                    "photos": photos, "v": version})
            except Exception:
                pass
        return photos

    @staticmethod
    def _meet_attachment_name(raw) -> str | None:
        if not isinstance(raw, str) or not raw.strip() or len(raw) > 260:
            return None
        raw = raw.strip()
        if "\x00" in raw or raw.startswith("/") or "\\" in raw:
            return None
        parts = raw.split("/")
        if len(parts) == 1:
            name = parts[0]
        elif len(parts) == 3 and parts[0] == "inputs" and parts[1] == "attachments":
            name = parts[2]
        else:
            return None
        if not name or name in (".", ".."):
            return None
        return name

    def _meet_broadcast_attachments(self, session_id: str, session) -> list:
        with _ATTACHMENTS_LOCK:
            attachments = session.list_attachments()
            version = _ATTACHMENT_VERSIONS.get(session_id, 0) + 1
            _ATTACHMENT_VERSIONS[session_id] = version
            try:
                live.HUB.broadcast({"t": "attachments", "session_id": session_id,
                                    "attachments": attachments, "v": version})
            except Exception:
                pass
        return attachments

    def _handle_meet_photo_delete(self) -> None:
        """현장 사진 1장 지우기. 본문: {session_id, photo: "NNN.jpg"}."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        session_dir = Path(session.session_dir)
        try:
            removed = meeting_photos.delete_photo(session_dir, body.get("photo"))
        except meeting_photos.PhotoError as exc:
            self._err(HTTPStatus.BAD_REQUEST, public_error(safe_to_show(exc)))
            return
        except OSError as exc:
            self._err(HTTPStatus.INTERNAL_SERVER_ERROR, f"삭제에 실패했습니다: {public_error(exc)}")
            return
        if not removed:
            self._err(HTTPStatus.NOT_FOUND, "사진을 찾을 수 없습니다.")
            return
        meeting_photos.invalidate_hwpx(session_dir)
        photos = self._meet_broadcast_photos(session.session_id, session_dir)
        self._write_json(HTTPStatus.OK, {
            "ok": True, "session_id": session.session_id,
            "photos": photos})

    def _handle_meet_attachment_delete(self) -> None:
        """올린 참고 파일 1건 삭제 → 세션 첨부 디렉터리 안 실파일 삭제 + 목록 반환.

        본문: {session_id(필수), attachment_id(필수, inputs/attachments/…)}.
        디렉터리 밖 탈출은 400, 없는 파일은 404, CSRF는 라우터에서 동일 검사.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        raw = body.get("attachment_id")
        # 허용 형태: 파일명 그대로 또는 inputs/attachments/<파일명>. 그 외
        # 슬래시 포함·상위 참조는 탈출 시도로 400이다.
        name = self._meet_attachment_name(raw)
        if name is None:
            self._err(HTTPStatus.BAD_REQUEST, "첨부 식별자가 올바르지 않습니다.")
            return
        candidate = self._meet_within(backend, session.attachments_dir / name)
        if candidate is None:
            self._err(HTTPStatus.BAD_REQUEST, "첨부 식별자가 올바르지 않습니다.")
            return
        try:
            base = session.attachments_dir.resolve()
            cand = candidate.resolve()
        except OSError:
            cand, base = None, None
        if cand is None or base is None or cand.parent != base or not cand.is_file():
            self._err(HTTPStatus.NOT_FOUND, "첨부 파일을 찾을 수 없습니다.")
            return
        with session._lock:
            try:
                cand.unlink()
            except OSError as exc:
                self._err(HTTPStatus.INTERNAL_SERVER_ERROR, f"삭제에 실패했습니다: {public_error(exc)}")
                return
            try:
                (session.inputs_dir / "attachment_text" / f"{name}.txt").unlink(missing_ok=True)
            except OSError:
                pass
            if backend.rebuilds_inputs_bundle:
                try:
                    from realminute.recording.inputs import refresh_session_inputs_bundle
                    refresh_session_inputs_bundle(session)
                except Exception:
                    pass
        attachments = self._meet_broadcast_attachments(session.session_id, session)
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "session_id": session.session_id,
             "attachment_id": f"inputs/attachments/{name}",
             "attachments": attachments},
        )

    def _handle_meet_answer(self) -> None:
        """답변 전달 전용 (결함 4): {job_id, answers[]} → 같은 실행 세션 재개.

        기존 /transcribe 재호출이 아니다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        job_id = body.get("job_id")
        answers = body.get("answers")
        if not isinstance(job_id, str) or not job_id:
            self._err(HTTPStatus.BAD_REQUEST, "작업 식별자가 올바르지 않습니다.")
            return
        if not isinstance(answers, list) or not answers or len(answers) > 20:
            self._err(HTTPStatus.BAD_REQUEST, "답변 목록이 올바르지 않습니다.")
            return
        cleaned = []
        for ans in answers:
            if not isinstance(ans, dict):
                continue
            text = ans.get("answer", ans.get("text", ""))
            # 작성 전 차단 질문은 빈칸을 미확인 확정으로 받으므로 빈 문자열을
            # 버리지 않고 그대로 둔다. 전부 빈 전송도 유효하다.
            if not isinstance(text, str) or len(text) > 4000:
                continue
            cleaned.append({
                "id": str(ans.get("id", ans.get("question_id", "")))[:100],
                "answer": text.strip(),
            })
        if not cleaned:
            self._err(HTTPStatus.BAD_REQUEST, "유효한 답변이 없습니다.")
            return
        record = backend.job_store.load(job_id) or {}
        if self._meet_gated():
            if self._meet_session(backend, record.get("session_id")) is None:
                return
        reference_kw: dict = {}
        answer_session = backend.session_manager.get_session_for_write(record.get("session_id", ""))
        if answer_session is not None:
            reference_kw_or_none, consent_conflict = self._meet_reference_consent_gate(
                backend, answer_session, body,
                base_version=answer_session.minutes_current_version
                or (record.get("result") or {}).get("minutes_version"))
            if consent_conflict is not None:
                self._write_json(HTTPStatus.CONFLICT, consent_conflict)
                return
            reference_kw = reference_kw_or_none or {}
        # 접수만 하고 바로 답한다 — 작성·검토(몇 분)는 뒤에서 이어지고 화면은 /job으로 따라간다.
        res = backend.resume_minutes_job(job_id, cleaned, background=True, **self._press_kw(backend, body),
                                         **reference_kw, **self._requester_kw())
        if not res.get("ok"):
            self._write_json(
                HTTPStatus(res.get("status", 400)),
                {"ok": False, "error": res.get("error", "재개 실패"), "block": res.get("block")}
            )
            return
        self._write_json(
            HTTPStatus.ACCEPTED,
            {"ok": True, "accepted": True, "already": bool(res.get("already")), "job_id": job_id,
             "status": res.get("stage"), "session_id": (backend.job_store.load(job_id) or {}).get("session_id")},
        )

    def _handle_meet_questions_dismiss(self) -> None:
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            self._err(HTTPStatus.BAD_REQUEST, "세션 식별자가 올바르지 않습니다.")
            return
        if self._meet_gated() and self._meet_session(backend, session_id) is None:
            return
        if "base_version" in body:
            base_version = body["base_version"]
            if not is_whole_number(base_version, low=1):
                self._err(HTTPStatus.BAD_REQUEST, "판본 번호가 올바르지 않습니다.")
                return
            res = backend.dismiss_minutes_questions(session_id, base_version=base_version)
        else:
            res = backend.dismiss_minutes_questions(session_id)
        if not res.get("ok"):
            status = res.get("status") or HTTPStatus.BAD_REQUEST
            try:
                status = HTTPStatus(int(status))
            except ValueError:
                status = HTTPStatus.BAD_REQUEST
            self._write_json(
                status, {"ok": False, "error": res.get("error", "질문 닫기 실패")}
            )
            return
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "session_id": session_id, "stage": res.get("stage")},
        )

    def _meet_highlight_owner(self) -> str:
        return str(self._meet_identity().get("id") or "") if _ACCESS else ""

    def _handle_meet_transcript_highlight(self) -> None:
        from realminute import fields, fileio, transcript_highlights
        from realminute.recording import _TRASH_LOCK
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        with _TRASH_LOCK:
            session = self._meet_session(backend, body.get("session_id"))
            if session is None:
                return
            segments = self._meet_transcript_segments(backend, session)
            if segments is None:
                self._err(HTTPStatus.NOT_FOUND, "시간 정보가 있는 녹취가 아직 없습니다.")
                return
            revision = transcript_highlights.revision(segments)
            if body.get("transcript_revision", revision) != revision:
                self._err(HTTPStatus.CONFLICT, "녹취가 바뀌었습니다. 화면을 새로고침하고 문장을 다시 선택하세요.")
                return
            index, on = body.get("index"), body.get("highlight")
            if not fields.is_whole_number(index, 0, len(segments) - 1) or not isinstance(on, bool):
                self._err(HTTPStatus.BAD_REQUEST, "하이라이트할 녹취 문장이 올바르지 않습니다.")
                return
            owner = self._meet_highlight_owner()
            path = transcript_highlights.path_for(session.session_dir, owner, revision)
            fileio.require_session_folders(path, create=True)
            with fileio.exclusive_file_lock(path.parent / ".lock"):
                saved = transcript_highlights.load(path, len(segments))
                if saved is None:
                    self._err(HTTPStatus.SERVICE_UNAVAILABLE, "기존 하이라이트를 읽지 못해 저장하지 않았습니다. 잠시 뒤 다시 시도하세요.")
                    return
                held = set(saved)
                if on:
                    held.add(index)
                else:
                    held.discard(index)
                highlights = sorted(held)
                transcript_highlights.save(path, highlights)
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "session_id": session.session_id, "index": index,
             "highlight": on, "highlights": highlights},
        )

    def _handle_meet_memo(self) -> None:
        """메모 주기 저장(데스크톱 개편 §4.3): {session_id, memo_text?,
        memo_blocks?, speaker_mapping?, participants_text?} → inputs/ 저장 후 저장 상태 반환.
        회의 정보(title·project·project_source·project_id·venue·author_model)도 보낸 것만 고친다.

        녹음 중·종료 후 모두 호출할 수 있다. 서버 저장 확인 후에만 클라이언트가
        '저장됨'으로 표시한다. 전사·작성을 시작하지 않는다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        from realminute.recording import _TRASH_LOCK
        # Read the body before locking: a delayed sender must not hold up trash.
        # Lookup, revision check and persistence share restore/delete's lock so
        # an old session object cannot write into the restored directory either.
        with _TRASH_LOCK:
            self._store_meet_memo(backend, body)

    def _store_meet_memo(self, backend, body: dict) -> None:
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        if "info_cas" in body:
            self._store_meet_info_cas(backend, session, body)
            return
        if "memo_lines" in body:
            self._store_meet_memo_lines(session, body)
            return
        if self.headers.get("X-Meeting-Revision", "") != session.note_revision:
            self._refuse_note_revision(session)
            return
        if "memo_blocks" in body:
            self._store_legacy_full_memo(session, body)
            return
        from realminute.recording import (
            clean_optional_memo,
            clean_participants_text,
            clean_speaker_mapping,
            store_optional_inputs,
        )
        from realminute.recording.rebuild import remember_legacy_info_edit, stored_info_tokens
        memo_text, memo_ok = clean_optional_memo(body.get("memo_text"))
        speaker_mapping, mapping_ok = clean_speaker_mapping(body.get("speaker_mapping"))
        participants_text, participants_ok = clean_participants_text(
            body.get("participants_text"))
        if not memo_ok or not mapping_ok or not participants_ok:
            self._err(HTTPStatus.BAD_REQUEST, "메모 형식이 올바르지 않습니다.")
            return
        # 회의 정보(#228): 어느 회의의 노트에서든 제목·사업·장소·작성 모델을 고친다. 보낸 필드만 바꾼다.
        # 새 길 대신 이 길을 넓힌 것은 호스트가 허용한 경로만 넘겨 주기 때문이다.
        info, bad_info = self._meet_clean_info(body)
        if bad_info:
            self._write_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": f"입력값이 올바르지 않습니다: {', '.join(bad_info)}"},
            )
            return
        legacy_info = sorted(set(info) | ({"participants_text"} & body.keys()))
        if legacy_info:
            info_cas.log.warning("info saved without info_cas: session=%s fields=%s",
                                 session.session_id, ",".join(legacy_info))
        with session._lock:
            if self.headers.get("X-Meeting-Revision", "") != session.note_revision:
                self._refuse_note_revision(session)
                return
            self._meet_strip_left_project(backend, session, info)
            confirmed = body.get("confirm_viewers") is True
            if self._meet_deny_project_change(backend, session, info):
                self._err(HTTPStatus.FORBIDDEN, "이 회의의 프로젝트를 바꿀 권한이 없습니다.")
                return
            before = stored_info_tokens(session) if legacy_info else None
            with self._meet_wiki_refusal_hold(backend, session, info, confirmed=confirmed) as refused:
                if refused:
                    self._write_json(HTTPStatus.CONFLICT, {
                        "ok": False, "block": refused, "session_id": session.session_id,
                        "error": _WIKI_SAVE_REFUSALS[refused]})
                    return
                self._meet_apply_info(session, info)
            stored = None
            try:
                stored = store_optional_inputs(
                    session, memo_text, speaker_mapping=speaker_mapping, participants_text=participants_text)
                raw = body.get("participants_text")
                if isinstance(raw, str) and not raw.strip():
                    session.clear_optional_input("participants_text")
                raw_mapping = body.get("speaker_mapping")
                if isinstance(raw_mapping, str) and not raw_mapping.strip():
                    session.clear_optional_input("speaker_mapping")
            except OSError as exc:
                self._write_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "block": "input-unsaved",
                     "error": f"입력을 저장하지 못했습니다: {public_error(exc)}. "
                              "옛 보관본이 그대로 있으니 고친 뒤 다시 저장하세요.",
                     "session_id": session.session_id},
                )
                return
            if before is not None:
                remember_legacy_info_edit(session, self._meet_read_minutes_index(backend, session), before)
            session._save_metadata()
            try:
                session.clear_input_warnings([
                    key for key in ("memo_text", "speaker_mapping", "participants_text") if key in body])
            except Exception:
                pass
            self._write_json(
                HTTPStatus.OK,
                {"ok": True, "session_id": session.session_id, "stored": stored,
                 "saved_at": datetime.now().isoformat(timespec="seconds")},
            )

    def _refuse_note_revision(self, session) -> None:
        self._write_json(HTTPStatus.PRECONDITION_FAILED, {
            "ok": False, "block": "note-revision", "session_id": session.session_id,
            "error": "복원 전의 노트에서는 저장할 수 없습니다. 회의를 다시 열어 주세요.",
        })

    def _store_legacy_full_memo(self, session, body: dict) -> None:
        from realminute.recording import clean_memo_blocks
        blocks, ok = clean_memo_blocks(body.get("memo_blocks"))
        with session._lock:
            if ok and blocks and self.headers.get("X-Meeting-Revision", "") == session.note_revision:
                try:
                    if memo_lines.merge_outside(session, blocks):
                        live.HUB.note_edited(session.session_id)
                        session._save_metadata()
                except OSError as exc:
                    _LOG.warning("legacy memo not stored: session=%s error=%s", session.session_id, exc)
            self._refuse_note_revision(session)

    def _store_meet_memo_lines(self, session, body: dict) -> None:
        ops = memo_lines.parse(body.get("memo_lines"))
        if ops is None or set(body) - {"session_id", "memo_lines"}:
            self._err(HTTPStatus.BAD_REQUEST, "메모 형식이 올바르지 않습니다.")
            return
        with session._lock:
            if self.headers.get("X-Meeting-Revision", "") != session.note_revision:
                self._refuse_note_revision(session)
                return
            try:
                results, events, rev = memo_lines.apply(session, ops)
            except memo_lines.ProjectionFailed as exc:
                live.HUB.note_edited(session.session_id)
                try:
                    session._save_metadata()
                except Exception:
                    pass
                try:
                    session.clear_input_warnings(["memo_blocks"])
                except Exception:
                    pass
                self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False, "block": "input-unsaved", "session_id": session.session_id,
                    "error": f"메모를 저장하지 못했습니다: {public_error(exc)}. 다시 저장하세요."})
                return
            except OSError as exc:
                self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False, "block": "input-unsaved", "session_id": session.session_id,
                    "error": f"메모를 저장하지 못했습니다: {public_error(exc)}. 다시 저장하세요."})
                return
            if events:
                live.HUB.note_edited(session.session_id)
                session._save_metadata()
            try:
                session.clear_input_warnings(["memo_blocks"])
            except Exception:
                pass
            self._write_json(HTTPStatus.OK, {
                "ok": True, "session_id": session.session_id, "memo_rev": rev,
                "results": results})

    def _store_meet_info_cas(self, backend, session, body: dict) -> None:
        from realminute.recording.rebuild import remember_legacy_info_edit, stored_info_tokens

        request = info_cas.parse(body.get("info_cas"))
        if request is None or set(body) - {"session_id", "info_cas", "confirm_viewers"}:
            self._err(HTTPStatus.BAD_REQUEST, "회의 정보 형식이 올바르지 않습니다.")
            return
        with session._lock:
            if self.headers.get("X-Meeting-Revision", "") != session.note_revision:
                self._write_json(HTTPStatus.PRECONDITION_FAILED, {
                    "ok": False, "block": "note-revision", "session_id": session.session_id,
                    "error": "복원 전의 노트에서는 저장할 수 없습니다. 회의를 다시 열어 주세요.",
                })
                return
            live.HUB.note_edited(session.session_id)
            before = stored_info_tokens(session)
            rev_before = session.info_rev
            forbidden = {}
            asked = request.get("project", {}).get("value")
            asked_info = self._meet_clean_info(asked)[0] if isinstance(asked, dict) else {}

            def clean_info(raw: dict) -> tuple[dict, list]:
                info, bad = self._meet_clean_info(raw)
                if not bad and self._meet_deny_project_change(backend, session, info):
                    forbidden["project"] = "forbidden"
                    bad = ["project_id"]
                elif not bad and refused and "project_id" in info:
                    forbidden["project"] = refused
                    bad = ["project_id"]
                return info, bad

            try:
                with self._meet_wiki_refusal_hold(
                        backend, session, asked_info, confirmed=body.get("confirm_viewers") is True) as refused:
                    results, stored = info_cas.apply(session, request, clean_info, self._meet_apply_info)
            except OSError as exc:
                session._save_metadata()
                self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False, "block": "input-unsaved", "session_id": session.session_id,
                    "error": f"회의 정보를 저장하지 못했습니다: {public_error(exc)}. 다시 저장하세요."})
                return
            for unit, reason in forbidden.items():
                if results.get(unit, {}).get("status") == "invalid":
                    results[unit]["reason"] = reason
            if stored:
                remember_legacy_info_edit(session, self._meet_read_minutes_index(backend, session), before)
                session._save_metadata()
            self._write_json(HTTPStatus.OK, {
                "ok": True, "session_id": session.session_id, "info_results": results,
                "info_rev": session.info_rev, "info_rev_before": rev_before, "saved_at": datetime.now().isoformat(timespec="seconds")})

    def _meet_ingest_guard(self, backend, session) -> bool:
        """등재 요청 저장소(세션 안 `ingest/`)가 세션 안에 있는지 확인.

        벗어나면 False (호출부는 403으로 응답한다 — 백엔드가 소유한 세션
        경로라 실제로는 도달하지 않는 방어선이다).
        """
        return self._meet_within(
            backend, Path(session.session_dir) / "ingest" / "state.json") is not None

    @staticmethod
    def _meet_wiki_bucket(present_status: Optional[str]) -> str:
        if present_status in ("done", "existing"):
            return "done"
        if present_status in ("pending", "running"):
            return "working"
        if present_status in ("needs_confirm", "failed"):
            return "needs"
        return "none"

    def _meet_wiki_list_summary(self, backend, session) -> Optional[dict]:
        """목록 행용 위키 요약: 현 판본 요청 + 판본별 개요 + 버킷.

        파일이 없으면 None (배지 없음). 내용 판단은 하지 않고 B 저장소의
        기록과 판본 목록만 읽는다.
        """
        try:
            minutes_dir = Path(session.session_dir) / "minutes"
            index_path = self._meet_within(backend, minutes_dir / "index.json")
            if index_path is None or not index_path.is_file():
                return None
            index = json.loads(read_session_text(index_path, encoding="utf-8"))
            vnum = int((index.get("current_version") or 0))
        except (OSError, ValueError, TypeError):
            return None
        if vnum <= 0:
            return None
        if _PUBLISHER is None:
            return None
        recs = publish.records_for_version(Path(session.session_dir), vnum)
        ov = publish.overview(Path(session.session_dir), index, _PUBLISHER)
        current = publish.display_request(Path(session.session_dir), vnum, recs, _PUBLISHER)
        try:
            refusal = publish.read_refusal(Path(session.session_dir), vnum)
        except Exception:
            refusal = None
        if current is None and isinstance(refusal, dict):
            current = {"status": "failed", "version": vnum, "request_id": None,
                       "revision": None, "requested_at": refusal.get("at"),
                       "project": None, "error": refusal.get("error"),
                       "block": refusal.get("block"), "resume_count": 0,
                       "questions": None, "wiki_slug": None, "wiki_url": None}
        status = current.get("status") if isinstance(current, dict) else None
        bucket = self._meet_wiki_bucket(status)
        if bucket == "none":
            if isinstance(refusal, dict):
                bucket = "needs"
            else:
                # A failed/held confirmed version stays actionable after a later
                # edit: the past-list badge must not hide it behind the new
                # version's "none".
                try:
                    confirmed = publish.read_confirmation(Path(session.session_dir))
                except Exception:
                    confirmed = None
                if isinstance(confirmed, dict) and isinstance(confirmed.get("version"), int) \
                        and confirmed["version"] != vnum:
                    crecs = publish.records_for_version(
                        Path(session.session_dir), confirmed["version"])
                    cshown = publish.display_request(
                        Path(session.session_dir), confirmed["version"], crecs, _PUBLISHER)
                    cstatus = cshown.get("status") if isinstance(cshown, dict) else None
                    if cstatus in ("needs_confirm", "failed"):
                        bucket = "needs"
                    else:
                        try:
                            cref = publish.read_refusal(
                                Path(session.session_dir), confirmed["version"])
                        except Exception:
                            cref = None
                        if isinstance(cref, dict):
                            bucket = "needs"
        payload: dict = {"request": current, "overview": ov, "version": vnum,
                         "bucket": bucket}
        if isinstance(refusal, dict):
            payload["refusal"] = refusal
        return payload

    def _handle_meet_wiki_status(self, params: dict) -> None:
        """판본별 위키 반영 상태 조회: B 저장소의 기록 + 판본별 요약."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        sid = (params.get("session_id") or [""])[0]
        session = self._meet_session(backend, sid)
        if session is None:
            return
        vnum, target = self._meet_minutes_target(
            backend, session, (params.get("version") or ["current"])[0]
        )
        if target is None:
            status = HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND
            self._write_json(
                status,
                {"ok": False, "error": (
                    "판본 번호가 올바르지 않습니다."
                    if vnum == -1 else "작성된 회의록이 아직 없습니다."
                )},
            )
            return
        if not self._meet_ingest_guard(backend, session):
            self._err(HTTPStatus.FORBIDDEN, "요청한 경로에 접근할 수 없습니다.")
            return
        minutes_dir = Path(session.session_dir) / "minutes"
        index_path = self._meet_within(backend, minutes_dir / "index.json")
        index = None
        if index_path is not None and index_path.is_file():
            try:
                index = json.loads(read_session_text(index_path, encoding="utf-8"))
            except (OSError, ValueError):
                index = None
        flags = self._meet_wiki_flags(backend, session)
        directions = self._meet_wiki_directions()
        if _PUBLISHER is None:
            self._write_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "block": "wiki-unconnected", "error": publish.unavailable_reason(None),
                 "wiki_directions": directions, **flags},
            )
            return
        recs = publish.records_for_version(Path(session.session_dir), vnum)
        ov = publish.overview(Path(session.session_dir), index, _PUBLISHER)
        current = publish.display_request(Path(session.session_dir), vnum, recs, _PUBLISHER)
        try:
            refusal = publish.read_refusal(Path(session.session_dir), vnum)
        except Exception:
            refusal = None
        if current is None and isinstance(refusal, dict):
            current = {"status": "failed", "version": vnum, "request_id": None,
                       "revision": None, "requested_at": refusal.get("at"),
                       "project": None, "error": refusal.get("error"),
                       "block": refusal.get("block"), "resume_count": 0,
                       "questions": None, "wiki_slug": None, "wiki_url": None}
        payload: dict = {"ok": True, "session_id": session.session_id, "version": vnum,
                         "request": current, "overview": ov,
                         "queue": self._meet_active_queue(backend, session.session_id),
                         "wiki_directions": directions, **flags}
        if isinstance(refusal, dict):
            payload["refusal"] = refusal
        self._write_json(HTTPStatus.OK, payload)

    def _meet_wiki_directions(self) -> dict:
        app = getattr(self, "app", None)
        index = getattr(app, "search_index", None) if app is not None else None
        reference = app is None
        if index is not None:
            try:
                status = index.status()
                reference = bool(status.get("folder")) and status.get("state") != "unreachable"
            except Exception:
                reference = False
        if _PUBLISHER is None:
            state, reason, connected = "off", publish.unavailable_reason(None), False
        else:
            reason = publish.unavailable_reason(_PUBLISHER)
            connected = not reason
            state = "connected" if connected else "unconnected"
        return {"reference": {"connected": reference},
                "publish": {"connected": connected, "state": state, "reason": reason}}

    def _meet_may_edit_wiki_folder(self) -> bool:
        store = getattr(self, "account_store", None)
        if store is not None:
            return (bool(getattr(self.app, "desktop", False))
                    and getattr(self, "door", None) == "this_pc"
                    and store.admin_group in (self._meet_identity().get("groups") or ()))
        return not _ACCESS or self._meet_is_admin()

    def _meet_wiki_publish_block(self, directions: dict) -> tuple[str, str]:
        ref = "연결됨" if directions["reference"]["connected"] else "연결 안 됨"
        if directions["publish"]["state"] == "off":
            write, next_step = "꺼짐", "회의록은 내려받기·복사로 이용하세요."
        elif self._meet_may_edit_wiki_folder():
            write, next_step = "연결 안 됨", "자료·연결 설정에서 위키 폴더를 고른 뒤 다시 올려 주세요."
        else:
            write, next_step = ("연결 안 됨",
                                "이 PC의 관리자에게 위키 폴더 연결을 확인해 달라고 요청하거나, "
                                "회의록은 내려받기·복사로 이용하세요.")
        return (f"wiki-publish-{directions['publish']['state']}",
                f"자료 참고(읽기): {ref} · 위키 올리기(쓰기): {write}. {next_step}")

    def _meet_wiki_flags(self, backend, session) -> dict:
        session_dir = Path(session.session_dir)
        private = access.private_meeting(session_dir)
        may_have = publish.wiki_may_have(session_dir)
        allowed = False
        if _ACCESS and may_have:
            level = self._meet_access_level(backend, session)
            allowed = (self._meet_may_confirm(level) if private
                       else self._meet_is_admin() and level >= access.VIEW)
        leftover = private and may_have
        if leftover:
            allowed = allowed and publish.can_withdraw(session_dir, _PUBLISHER)
        flags = {"private_leftover": leftover, "withdraw_button": allowed, "withdrawn": False,
                 "leftover_documents": publish.leftover_documents(session_dir) if leftover else []}
        if _ACCESS and not private and not may_have:
            flags["withdrawn"] = bool(publish.was_withdrawn(session_dir))
        return flags

    def _handle_meet_wiki_withdraw(self) -> None:
        """{session_id}: 위키 문서를 내리고, 비공개가 아니면 비공개로 바꾼다. 내리지 못해도 바꾸며 `remaining`으로 알린다."""
        from realminute.recording import _TRASH_LOCK
        from realminute.recording.rebuild import remember_legacy_info_edit, stored_info_tokens

        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        if not _ACCESS:
            self._err(HTTPStatus.NOT_FOUND, "이 서버에는 비공개 회의가 없습니다.")
            return
        if not self._meet_ingest_guard(backend, session):
            self._err(HTTPStatus.FORBIDDEN, "요청한 경로에 접근할 수 없습니다.")
            return
        session_dir = Path(session.session_dir)
        private = access.private_meeting(session_dir)
        level, shared = self._meet_judged(backend, session)
        if not private and not (self._meet_is_admin() or (level >= access.MANAGE and not shared)):
            self._meet_audit(backend, session.session_id, "denied")
            self._err(HTTPStatus.FORBIDDEN, "이 회의에서 이 작업을 할 권한이 없습니다.")
            return
        with publish.wiki_lock(session_dir) as held:
            if not held:
                self._write_json(HTTPStatus.CONFLICT, {
                    "ok": False, "block": "busy", "error": _WIKI_SAVE_REFUSALS["wiki_busy"]})
                return
            out = publish.withdraw(session_dir, _PUBLISHER, actor=self._meet_identity()["id"])
            remaining = out["state"] != "removed" or bool(out["missing"])
            if not private:
                with _TRASH_LOCK, session._lock:
                    before = stored_info_tokens(session)
                    self._meet_apply_info(session, {"project": "", "project_source": "", "project_id": ""})
                    remember_legacy_info_edit(session, self._meet_read_minutes_index(backend, session), before)
                    session._save_metadata()
                live.HUB.note_edited(session.session_id)
        self._write_json(HTTPStatus.OK, {
            "ok": True, "session_id": session.session_id, "made_private": not private,
            "remaining": remaining, "documents": out["missing"] if remaining else out["ids"],
            "session": session.to_dict()})

    def _meet_ingest_exec_wiring(self, backend):
        return publish.submit_kwargs(_PUBLISHER, backend.job_runner, backend.job_store,
                                     _owner_resolve=backend.session_manager.get_session)

    def _handle_meet_wiki_approve(self) -> None:
        """확인 필요 건 승인 + 답변 전달 (approve→resume 배선, 단계 3).

        {session_id, request_id, answers?[{id, answer}], note?}를 받아
        B의 approve_ingest에 전달한다. 답변은 기록에 보관돼 다음 실행이
        원래 ingest 세션으로 재개 호출한다 (`resume()`). 자동 진행은 없다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        if not self._meet_ingest_guard(backend, session):
            self._err(HTTPStatus.FORBIDDEN, "요청한 경로에 접근할 수 없습니다.")
            return
        request_id = str(body.get("request_id") or "")
        if not request_id:
            self._err(HTTPStatus.BAD_REQUEST, "request_id가 필요합니다.")
            return
        answers = body.get("answers") or []
        if not isinstance(answers, list) or any(
                not isinstance(a, dict) for a in answers):
            self._err(HTTPStatus.BAD_REQUEST, "answers는 [{id, answer}] 목록이어야 합니다.")
            return
        record = publish.load_record(Path(session.session_dir), request_id)
        refusal = record and self._meet_needs_approval(backend, session, record.get("version"), record.get("sha256"))
        if refusal:
            self._write_json(HTTPStatus.CONFLICT, refusal)
            return
        if access.private_meeting(session.session_dir):
            self._write_json(HTTPStatus.CONFLICT, _PRIVATE_WIKI_REFUSAL)
            return
        submit_kw, wiring_err = self._meet_ingest_exec_wiring(backend)
        if submit_kw is None:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, wiring_err)
            return
        try:
            approved = publish.approve_request(
                Path(session.session_dir), request_id, str(body.get("note") or ""),
                answers=answers, **submit_kw)
        except RuntimeError as exc:
            self._write_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": public_error(exc) or "등재 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요."},
            )
            return
        if not approved.get("ok"):
            if approved.get("note") == "busy":
                self._write_json(
                    HTTPStatus.CONFLICT,
                    {"ok": False, "block": "busy",
                     "error": approved.get("error") or "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요."},
                )
                return
            if approved.get("note") == "resume_limit":
                record = approved.get("record") or {}
                try:
                    recs = publish.records_for_version(
                        Path(session.session_dir), record.get("version", 0))
                    rev = len(recs)
                    presented = publish.present(record, rev, _PUBLISHER)
                except Exception:
                    presented = None
                payload: dict = {"ok": False, "block": "resume_limit",
                                 "error": approved.get("error") or "재시도 횟수 상한을 초과했습니다."}
                if presented is not None:
                    payload["request"] = presented
                self._write_json(HTTPStatus.UNPROCESSABLE_ENTITY, payload)
                return
            self._write_json(
                HTTPStatus.NOT_FOUND, {"ok": False, "error": approved.get("error")},
            )
            return
        record = approved.get("record") or {}
        recs = publish.records_for_version(Path(session.session_dir), record.get("version", 0))
        rev = len(recs)
        # P1-5: 승인됐으나 예약 실패면 성공으로 위장하지 않고 503+사유로 돌린다.
        if approved.get("note") == "approved_submit_failed":
            self._write_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": approved.get("error", "실행 예약에 실패했습니다."),
                 "request": publish.present(record, rev, _PUBLISHER)},
            )
            return
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "approved": True, "note": approved.get("note"),
             "request": publish.present(record, rev, _PUBLISHER),
             "job_id": approved.get("job_id"),
             "job_url": f"/api/meetings/wiki/status?session_id={session.session_id}"
                        f"&version={record.get('version', 0)}"},
        )

    def _handle_meet_wiki_request(self) -> None:
        """위키 반영 요청 접수 (계획 v1 구현순서 4, 워커C).

        확정 1건 = 원본 보관 + 위키 반영 요청 1건이다. 적격 판정·스냅샷 고정·
        멱등·상태 기록은 워커B 모듈에 위임하고, 포털은 사전확인·일시적 충돌·
        입력 형식만 맡는다. 접수된 요청은 기존 작업 실행기(phase="ingest")에
        넣어 실제 runner까지 연결한다 (R1). runner 미연결이면 202로 위장하지
        않고 503 실행불가로 응답한다 — 절차를 여기서 실행하지 않는다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        # 1벌 원칙: 기록형(record)만 받는다. 제출형·산출물 별도 등재는 거부한다.
        if body.get("kind", "record") != "record":
            self._err(HTTPStatus.BAD_REQUEST, "위키 반영은 기록형 판본만 요청할 수 있습니다.")
            return
        status, payload = self._meet_wiki_submit(backend, session, body)
        self._write_json(status, payload)

    def _handle_meet_minutes_confirm(self) -> None:
        """Confirm one version as the meeting's final minutes: {session_id, version?, sha256?, confirmed?,
        meeting_date?, project?}.

        Without `confirmed: true` it only answers what will be confirmed (`preview`, fields still to fill in
        `needs_confirm`). A version is confirmed once per meeting and only when it could be published (reviewed,
        no open questions or structural errors, project settled). With auto publishing on, the confirmed
        version is then requested like the wiki button does; a publishing failure does not undo the
        confirmation, and later versions go through the wiki button.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._write_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "요청 형식이 올바르지 않습니다."})
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        session_dir = Path(session.session_dir)
        auto = bool(_AUTO_PUBLISH and _PUBLISHER is not None and not access.private_meeting(session_dir))
        existing = publish.read_confirmation(session_dir)
        if existing is not None:
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": "confirmed", "confirmed": existing,
                "error": f"이미 v{existing['version']}을 확정했습니다. 이후 판본은 위키에 반영 버튼으로 올리세요."})
            return
        vnum, target = self._meet_minutes_target(backend, session, body.get("version", "current"))
        if target is None:
            status = HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND
            self._write_json(status, {"ok": False, "error": (
                "판본 번호가 올바르지 않습니다." if vnum == -1 else "작성된 회의록이 아직 없습니다.")})
            return
        import hashlib
        try:
            measured = hashlib.sha256(read_session_bytes(target)).hexdigest()
        except OSError:
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "작성된 회의록이 아직 없습니다."})
            return
        claimed = body.get("sha256")
        if isinstance(claimed, str) and claimed.strip() and claimed.strip().lower() != measured:
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": "changed", "sha256": measured,
                "error": "요청한 판본이 바뀌었습니다. 판본을 다시 확인한 뒤 확정하세요."})
            return
        try:
            busy = backend.job_store.find_active(session.session_id, "minutes") is not None
        except Exception:
            busy = False
        if busy:
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": "active",
                "error": "생성·수정 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요."})
            return
        response, preview, meeting_date, project, project_id = self._meet_publish_preflight(
            session, vnum, body)
        if response is not None:
            status, payload = response
            if status == HTTPStatus.OK:
                payload = {**payload, "auto_publish": auto, "sha256": measured}
            self._write_json(status, payload)
            return
        if body.get("confirmed") is not True:
            self._write_json(HTTPStatus.OK, {"ok": True, "needs_confirm": [], "preview": preview,
                                             "auto_publish": auto, "sha256": measured})
            return
        built = publish.build_snapshot(session_dir, session.session_id, vnum, "record", project,
                                       project_id=project_id, meeting_date=meeting_date)
        if not built.get("ok"):
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": built.get("error")})
            return
        refusal = self._meet_needs_approval(backend, session, vnum, built["snapshot"]["sha256"])
        if refusal is not None:
            self._write_json(HTTPStatus.CONFLICT, refusal)
            return
        ok, reasons, _verdict = publish.check_eligibility(session_dir, built["snapshot"])
        if not ok:
            self._write_json(HTTPStatus.UNPROCESSABLE_ENTITY, {
                "ok": False, "block": "eligibility", "reasons": reasons,
                "error": "아직 확정할 수 없습니다: " + "; ".join(reasons)})
            return
        confirmation = {"version": vnum, "sha256": measured, "meeting_date": meeting_date,
                        "project": project, "project_id": project_id,
                        "confirmed_at": datetime.now().isoformat(timespec="seconds")}
        raced = publish.write_confirmation(session_dir, confirmation)
        if raced is not None:
            self._write_json(HTTPStatus.CONFLICT, {
                "ok": False, "block": "confirmed", "confirmed": raced,
                "error": "다른 요청이 먼저 확정했습니다."})
            return
        result: dict = {"ok": True, "confirmed": publish.read_confirmation(session_dir), "auto_publish": auto,
                        "publish": None}
        if auto:
            status, payload = self._meet_wiki_submit(backend, session, {
                "version": vnum, "sha256": measured, "confirmed": True,
                "meeting_date": meeting_date, "project": project, "project_id": project_id})
            result["publish"] = {"status": int(status), **payload}
        self._write_json(HTTPStatus.OK, result)

    def _meet_publish_preflight(self, session, vnum: int, body: dict):
        """Meeting date and project for publishing or confirming one version.

        Returns (response, preview, meeting_date, project_label, project_id). `response` is set when
        the caller must answer now: fields still to confirm (`needs_confirm`) or invalid input.
        `project_label` is the display name kept for receipts; `project_id` is the adapter's opaque
        identifier ("" for a general meeting or free-text input, resolved later by the publisher).
        """
        # 사전확인: 기존 메타로 채우고 불명확한 항목만 확인받는다.
        # 귀속이 비면 일반 회의가 기본값이고, '미확인'만 명시적 확인 대상이다.
        title = (session.display_title() or "").strip() or "회의"
        stored_date = (getattr(session, "meeting_date", None) or "").strip()
        stored_project = (getattr(session, "project", None) or "").strip()
        stored_pid = (getattr(session, "project_id", None) or "").strip()
        stored_project, _, stored_pid = access.plain_project(stored_project, "", stored_pid)
        confirmed = body.get("confirmed") is True
        needs = []
        if not stored_date:
            needs.append({"key": "meeting_date", "label": "회의 날짜"})
        if stored_project == "미확인":
            needs.append({"key": "project", "label": "귀속"})
        document_id = publish.document_id_for(title, session.session_id)
        preview = {
            "version": vnum,
            "title": title,
            "meeting_date": stored_date or None,
            "project": stored_project or "일반 회의",
            "project_id": stored_pid,
            "store_path": publish.preview_location(_PUBLISHER, document_id, vnum),
        }
        if needs and not confirmed:
            return (HTTPStatus.OK,
                    {"ok": True, "needs_confirm": needs, "preview": preview}), preview, None, None, None
        meeting_date = stored_date or None
        project_label = stored_project or "일반 회의"
        project_id = stored_pid
        if confirmed:
            if body.get("meeting_date") not in (None, ""):
                meeting_date, date_ok = self._meet_clean_date(
                    body.get("meeting_date"))
                if not date_ok or not meeting_date:
                    return (HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "회의 날짜 형식이 올바르지 않습니다."}), preview, None, None, None
            if not meeting_date:
                return (HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "회의 날짜를 입력하세요."}), preview, None, None, None
            body_pid = None
            if "project_id" in body:
                body_pid = self._meet_clean_project_id(body.get("project_id"))
                if body_pid is None:
                    return (HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "귀속 입력값이 올바르지 않습니다."}), preview, None, None, None
            proj = body.get("project")
            if proj is not None:
                if not isinstance(proj, str) or len(proj) > 200:
                    return (HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "귀속 입력값이 올바르지 않습니다."}), preview, None, None, None
                if proj.strip() and proj.strip() != "미확인":
                    project_label = proj.strip()
                    if body_pid is not None:
                        project_id = body_pid
                    elif proj.strip() == stored_project:
                        project_id = stored_pid
                    else:
                        # Free-text override: no trusted id; the publisher resolves
                        # a unique match later and refuses the rest before writing.
                        project_id = ""
                elif "project" in {n["key"] for n in needs}:
                    return (HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "귀속을 확정하세요."}), preview, None, None, None
            elif body_pid is not None:
                project_id = body_pid
            if project_id == access.COMMON_PROJECT_ID:
                project_label, _, project_id = access.plain_project(project_label, "", project_id)
                project_label = project_label or "일반 회의"
            preview = {
                "version": vnum,
                "title": title,
                "meeting_date": meeting_date,
                "project": project_label,
                "project_id": project_id,
                "store_path": publish.preview_location(_PUBLISHER, document_id, vnum),
            }
        return None, preview, meeting_date, project_label, project_id

    def _meet_wiki_submit(self, backend, session, body: dict):
        """Shared core of the wiki request and minutes confirmation: preflight, snapshot, submit.

        Returns (HTTPStatus, payload). `body` carries version, sha256?, confirmed?, meeting_date?, project?.
        """
        vnum, target = self._meet_minutes_target(
            backend, session, body.get("version", "current"))
        if vnum == -1:
            return (HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "판본 번호가 올바르지 않습니다."})
        if not self._meet_ingest_guard(backend, session):
            return (HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "요청한 경로에 접근할 수 없습니다."})
        session_dir = Path(session.session_dir)
        def submission_failure(exc):
            busy = isinstance(exc, publish.IngestBusyError)
            error = ("위키 반영 작업이 진행 중입니다. 기존 요청과 입력은 보관돼 있습니다. 잠시 후 다시 확인하세요."
                     if busy else "회의록 작업을 받을 수 없는 상태입니다. 운영자에게 알려 주세요.")
            block = "eligibility_busy" if busy else "runner_missing"
            publish.record_refusal(session_dir, vnum, error, block)
            return (HTTPStatus.CONFLICT if busy else HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": error, "block": "busy" if busy else block, "version": vnum})

        minutes_dir = session_dir / "minutes"
        index_path = self._meet_within(backend, minutes_dir / "index.json")
        index = None
        if index_path is not None and index_path.is_file():
            try:
                index = json.loads(read_session_text(index_path, encoding="utf-8"))
            except (OSError, ValueError):
                index = None
        lookup_vnum = vnum
        if not lookup_vnum and isinstance(index, dict):
            try:
                lookup_vnum = int(index.get("current_version") or 0)
            except (TypeError, ValueError):
                lookup_vnum = 0
        record = publish.find_version_record(index, lookup_vnum) \
            if lookup_vnum else None
        if target is None:
            # 제출형만 있으면 기록형을 자동 추정하지 않고 선택·보완을 요청한다.
            if record is not None and publish.version_is_external_only(record):
                return (HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"ok": False, "block": "record-missing",
                         "error": "제출형 판본만 있어 기록형을 특정할 수 없습니다. "
                                  "기록형 판본을 먼저 완성하거나 보완한 뒤 요청하세요."})
            return (HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "작성된 회의록이 아직 없습니다."})
        import hashlib
        try:
            measured = hashlib.sha256(read_session_bytes(target)).hexdigest()
        except OSError:
            return (HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "작성된 회의록이 아직 없습니다."})
        claimed = body.get("sha256")
        if isinstance(claimed, str) and claimed.strip() \
                and claimed.strip().lower() != measured:
            return (HTTPStatus.CONFLICT,
                    {"ok": False, "block": "changed",
                     "error": "요청한 판본이 바뀌었습니다. 판본을 다시 확인한 뒤 요청하세요.",
                     "sha256": measured})
        if access.private_meeting(session.session_dir):
            return (HTTPStatus.CONFLICT, self._meet_needs_approval(backend, session, vnum, measured)
                    or {**_PRIVATE_WIKI_REFUSAL, "version": vnum})
        directions = self._meet_wiki_directions()
        if not directions["publish"]["connected"]:
            block, error = self._meet_wiki_publish_block(directions)
            return (HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": error, "block": block, "version": vnum,
                     "wiki_directions": directions})
        # 생성·수정 중인 판본은 확정 등재를 막는다 (일시적 충돌 — 기록을 남기지 않음).
        try:
            active = backend.job_store.find_active(session.session_id, "minutes")
        except Exception:
            active = None
        if active is not None:
            try:
                publish.record_refusal(Path(session.session_dir), vnum,
                                       "생성·수정 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요.",
                                       "eligibility_busy")
            except Exception:
                pass
            return (HTTPStatus.CONFLICT,
                    {"ok": False, "block": "active",
                     "error": "생성·수정 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요.",
                     "version": vnum})
        response, preview, meeting_date, project_label, project_id = self._meet_publish_preflight(
            session, vnum, body)
        if response is not None:
            return response
        built = publish.build_snapshot(
            session_dir, session.session_id, vnum, "record", project_label, project_id=project_id,
            requested_at=publish.utc_now_iso(), meeting_date=meeting_date,
        )
        if not built.get("ok"):
            return (HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": built.get("error", "요청을 만들지 못했습니다.")})
        snapshot = built["snapshot"]
        refusal = self._meet_needs_approval(backend, session, vnum, snapshot["sha256"])
        if refusal is not None:
            return (HTTPStatus.CONFLICT, refusal)
        # 실행기 연결 (R1): 기존 JobStore/SingleJobRunner에 phase="ingest"로
        # 접수해 실제 runner→스킬→파일→상태까지 잇는다. runner 미연결이면
        # 202로 위장하지 않고 503 실행불가로 응답한다 (F1).
        submit_kw, wiring_err = self._meet_ingest_exec_wiring(backend)
        if submit_kw is None:
            try:
                publish.record_refusal(Path(session.session_dir), vnum, wiring_err, "runner_missing")
            except Exception:
                pass
            return (HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": wiring_err, "block": "runner_missing", "version": vnum})
        # 중복 클릭 합류: 같은 판본·같은 내용의 진행 중 요청이 있으면 합류한다.
        # 단 합류로 끝내지 않고 원본 스냅샷으로 submit을 거쳐 실행 예약을
        # 회수한다 (P1-1 — busy 때 저장된 pending이 find_open에 잡혀
        # 큐 길이 0으로 영원히 대기하는 우회를 막는다).
        open_rec = publish.find_open(session_dir, vnum, snapshot["sha256"], snapshot)
        if open_rec is not None:
            retry_snapshot = {
                "session_id": open_rec.get("session_id") or session.session_id,
                "version": open_rec.get("version", vnum),
                "kind": open_rec.get("kind", "record"),
                "sha256": open_rec.get("sha256"),
                "project": open_rec.get("project", project_label),
                "project_id": open_rec.get("project_id", project_id),
                "requested_at": open_rec.get("requested_at"),
                "source_rel": open_rec.get("source_rel"),
            }
            if open_rec.get("meeting_date"):
                retry_snapshot["meeting_date"] = open_rec["meeting_date"]
            try:
                joined = publish.submit_request(
                    session_dir, retry_snapshot, **submit_kw)
            except RuntimeError as exc:
                return submission_failure(exc)
            if joined.get("note") == "metadata_conflict":
                rec = joined.get("record") or {}
                return (HTTPStatus.CONFLICT,
                        {"ok": False, "accepted": False, "block": "metadata_conflict",
                         "request": publish.present(rec, len(
                             publish.records_for_version(session_dir, vnum)), _PUBLISHER)
                         if rec else None,
                         "preview": preview, "conflict": joined.get("conflict"),
                         "error": joined.get("error") or "이미 등재 요청된 내용과 날짜·귀속이 다릅니다.",
                         "job_url": f"/api/meetings/wiki/status?session_id={session.session_id}"
                                    f"&version={vnum}"})
            rec = joined.get("record") or {}
            recs = publish.records_for_version(session_dir, vnum)
            rev = recs.index(next(
                r for r in recs
                if r.get("request_id") == rec.get("request_id"))) + 1 \
                if any(r.get("request_id") == rec.get("request_id") for r in recs) \
                else len(recs)
            joined_body: dict = {
                "ok": True, "accepted": True, "reused": True,
                "request": publish.present(rec, rev, _PUBLISHER),
                "preview": preview,
                "job_url": f"/api/meetings/wiki/status?session_id={session.session_id}"
                           f"&version={vnum}",
            }
            if joined.get("job_id"):
                joined_body["job_id"] = joined["job_id"]
            return (HTTPStatus.OK, joined_body)
        try:
            out = publish.submit_request(
                session_dir, snapshot, **submit_kw)
        except RuntimeError as exc:
            return submission_failure(exc)
        rec = out.get("record") or {}
        note = out.get("note", "")
        if note == "metadata_conflict":
            recs = publish.records_for_version(session_dir, vnum)
            rev = recs.index(next(
                r for r in recs
                if r.get("request_id") == rec.get("request_id"))) + 1 \
                if any(r.get("request_id") == rec.get("request_id") for r in recs) \
                else len(recs)
            return (HTTPStatus.CONFLICT,
                    {"ok": False, "accepted": False, "block": "metadata_conflict",
                     "request": publish.present(rec, rev, _PUBLISHER) if rec else None,
                     "preview": preview, "conflict": out.get("conflict"),
                     "error": out.get("error") or "이미 등재 요청된 내용과 날짜·귀속이 다릅니다.",
                     "job_url": f"/api/meetings/wiki/status?session_id={session.session_id}"
                                f"&version={vnum}"})
        if note in ("resent", "same_content"):
            # (4차-D7) 운영 보류·실패 기록의 재전송은 성공으로 위장하지 않는다.
            # 보류 사유·차단 코드·요청 ID를 반환해 승인·이어하기 경로로 잇는다.
            if rec.get("state") in ("needs_review", "failed"):
                recs = publish.records_for_version(session_dir, vnum)
                rev = recs.index(next(
                    r for r in recs
                    if r.get("request_id") == rec.get("request_id"))) + 1 \
                    if any(r.get("request_id") == rec.get("request_id") for r in recs) \
                    else len(recs)
                presented = publish.present(rec, rev, _PUBLISHER)
                return (HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"ok": False, "accepted": False,
                         "block": rec.get("block") or "on-hold",
                         "request": presented,
                         "preview": preview,
                         "error": rec.get("error") or
                         "위키 반영이 보류 상태입니다. 사유를 확인하고 질문 답변(승인)이나 "
                         "반영 이어하기로 진행하세요.",
                         "job_url": f"/api/meetings/wiki/status?session_id={session.session_id}"
                                    f"&version={vnum}"})
            recs = publish.records_for_version(session_dir, vnum)
            rev = recs.index(next(
                r for r in recs
                if r.get("request_id") == rec.get("request_id"))) + 1 \
                if any(r.get("request_id") == rec.get("request_id") for r in recs) \
                else len(recs)
            return (HTTPStatus.OK,
                    {"ok": True, "accepted": True, "reused": True,
                     "request": publish.present(rec, rev, _PUBLISHER),
                     "preview": preview,
                     "job_url": f"/api/meetings/wiki/status?session_id={session.session_id}"
                                f"&version={vnum}"})
        if note in ("block", "fail"):
            presented = publish.present(rec, len(
                publish.records_for_version(session_dir, vnum)), _PUBLISHER)
            return (HTTPStatus.UNPROCESSABLE_ENTITY,
                    {"ok": False, "block": "eligibility",
                     "request": presented,
                     "error": rec.get("error", "등재 조건을 충족하지 못했습니다.")})
        if note == "busy":
            # N1: 다른 판본 작업이 진행 중이면 가짜 합류 대신 명시 거절한다.
            # The refusal is already stored apart by submit_request; return it
            # so the caller can show it without hiding the held request.
            try:
                refusal = publish.read_refusal(session_dir, vnum)
            except Exception:
                refusal = None
            body: dict = {"ok": False, "block": "busy",
                          "error": out.get("error") or "다른 등재 작업이 진행 중입니다. 끝난 뒤 다시 요청하세요.",
                          "version": vnum}
            if refusal is not None:
                body["refusal"] = refusal
                held = publish.display_request(
                    session_dir, vnum, publish.records_for_version(session_dir, vnum), _PUBLISHER)
                if held is not None:
                    body["request"] = held
            return (HTTPStatus.CONFLICT, body)
        if note == "submit_failed":
            # P1-5: 예약 실패를 접수 성공으로 위장하지 않는다.
            presented = publish.present(rec, len(
                publish.records_for_version(session_dir, vnum)), _PUBLISHER)
            return (HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "block": "submit_failed",
                     "request": presented,
                     "error": out.get("error") or "실행 예약에 실패했습니다."})
        recs = publish.records_for_version(session_dir, vnum)
        accepted_body: dict = {
            "ok": True, "accepted": True, "reused": False,
            "request": publish.present(rec, len(recs), _PUBLISHER),
            "preview": preview,
            "job_url": f"/api/meetings/wiki/status?session_id={session.session_id}"
                       f"&version={vnum}",
        }
        if out.get("job_id"):
            accepted_body["job_id"] = out["job_id"]
        return (HTTPStatus.ACCEPTED, accepted_body)

    def _handle_meet_hwpx_render(self) -> None:
        """HWPX 렌더 지시(계획 2026-09-16 v1): {session_id, version?, template?}.

        `variant`(선택): "main"(기록용, 기본) 또는 "external"(제출용, 판본의 -e.md에서 렌더).
        DOCX·서명표는 범위 밖이다. 응답에 `variant`가 들어간다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        template = body.get("template") or _MEET_HWPX_DEFAULT_TEMPLATE
        if template not in _MEET_HWPX_TEMPLATES:
            self._err(HTTPStatus.BAD_REQUEST, f"지원하지 않는 HWPX 서식입니다: {template}.")
            return
        vnum, target = self._meet_minutes_target(
            backend, session, body.get("version", "current"))
        if target is None:
            status = HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND
            self._write_json(
                status,
                {"ok": False, "error": (
                    "판본 번호가 올바르지 않습니다."
                    if vnum == -1 else "작성된 회의록이 아직 없습니다."
                )},
            )
            return
        variant = self._meet_hwpx_variant(body.get("variant"))
        if variant is None:
            self._err(HTTPStatus.BAD_REQUEST, "variant는 main 또는 external입니다.")
            return
        status, payload = self._meet_hwpx_render(
            backend, session, vnum, target, template, variant)
        payload.setdefault("variant", variant)
        self._write_json(status, payload)

    # ------------------------------------------------------------------
    # 중단복구 상태 분류·재개 (표 0~13 — 서버 정본 기반 읽기·재개 전용).
    # 화면은 오류 문자열을 파싱하지 않고 이 응답의 phase·reason_code·
    # recoverability·action으로 분기한다. 새 DB·큐·범용 오류 프레임워크 없음:
    # 기존 JobStore·판본 meta·ingest state 읽기 조합이다.
    # ------------------------------------------------------------------
    def _meet_latest_terminal_job(self, backend, session_id: str) -> Optional[dict]:
        """해당 세션 minutes 단계의 가장 최근 종료 기록 (실패 근거용 읽기)."""
        try:
            jobs_dir = Path(backend.job_store.jobs_dir)
        except Exception:
            return None
        latest = None
        try:
            files = sorted(jobs_dir.glob("*.json"))
        except OSError:
            return None
        for path in files:
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            if rec.get("session_id") != session_id or rec.get("phase") != "minutes":
                continue
            if _retranscribe_request(rec):
                continue
            if rec.get("stage") in ("queued", "running", "authoring", "awaiting_answer"):
                continue
            if latest is None or str(rec.get("updated_at") or "") >= str(
                    latest.get("updated_at") or ""):
                latest = rec
        return latest

    def _meet_latest_transcript_only_job(self, backend, session_id: str) -> Optional[dict]:
        """Latest terminal transcript-only attempt for a session, if any."""
        try:
            jobs_dir = Path(backend.job_store.jobs_dir)
        except Exception:
            return None
        latest = None
        try:
            files = sorted(jobs_dir.glob("*.json"))
        except OSError:
            return None
        for path in files:
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            if rec.get("session_id") != session_id or rec.get("phase") != "minutes":
                continue
            if not _retranscribe_request(rec):
                continue
            if rec.get("stage") not in ("failed", "unclear_retry_needed", "cancelled"):
                continue
            if latest is None or str(rec.get("updated_at") or "") >= str(
                    latest.get("updated_at") or ""):
                latest = rec
        return latest

    def _meet_retranscribe_failure_response(
        self, backend, session, vnum: Optional[int], attempt: dict,
    ) -> dict:
        """Recovery payload for a failed/interrupted transcript-only attempt."""
        from realminute.recording import TRANSCRIBE_RETRYABLE_KINDS

        err = str((attempt or {}).get("error") or "작업이 끝났습니다.")
        stage = str((attempt or {}).get("stage") or "")
        kind = self._meet_transcribe_failure_kind(attempt)
        shown = user_facing_error(stored_error_for_reply(attempt or {}, kind) or err, kind) or err
        interrupted = stage == "unclear_retry_needed" or (
            "서버 재시작" in err and "완료 여부 불명확" in err)
        kept = f"기존 회의록 v{vnum}은 그대로 보존돼 있습니다. " if vnum else ""
        if interrupted:
            detail = (
                "서버가 다시 켜지면서 녹취록 다시 전사가 중간에 끊겼습니다. "
                f"{kept}"
                "「녹취록 다시 전사」로 다시 시도하세요."
            )
            return {
                "phase": "minutes_failed",
                "reason_code": "retranscribe_interrupted",
                "recoverability": "user",
                "action": "retranscribe",
                "action_detail": detail,
                "job_id": attempt.get("job_id"),
                "target_version": vnum or None,
                **failure_fields(err, kind, shown),
            }
        if "전사 실패" in err:
            rec = ("user" if kind in TRANSCRIBE_RETRYABLE_KINDS | {"silent"}
                   else "ops")
        else:
            rec = "ops" if self._meet_ops_hint(err) else "user"
        if rec == "ops":
            detail = (
                f"녹취록 다시 전사를 마치지 못했습니다 — {shown.rstrip('.')}. "
                f"{kept}"
                "운영자에게 전달하세요."
            )
            action = "ops"
        else:
            cause = self._meet_transcribe_failed_detail(
                shown, session, {"audio": {}}, attempt)
            detail = (
                f"녹취록 다시 전사를 마치지 못했습니다. {kept}{cause} "
                "「녹취록 다시 전사」로 다시 시도하세요."
            )
            action = "retranscribe"
        return {
            "phase": "minutes_failed",
            "reason_code": "retranscribe_failed",
            "recoverability": rec,
            "action": action,
            "action_detail": detail,
            "job_id": attempt.get("job_id"),
            "target_version": vnum or None,
            **failure_fields(err, kind, shown),
        }

    @staticmethod
    def _meet_ops_hint(error_text: str) -> bool:
        """사용자 조작으로 해결 불가한 힌트(권한·서비스·할당량·실행기)가 있으면 True."""
        text = str(error_text or "")
        return any(k in text for k in (
            "미연결", "종료됐", "503", "401", "403", "인증", "할당량", "429",
            "접수기", "재시작", "권한", "타임아웃", "시간 초과",
            # 전사 하위 프로세스 실패는 내부 재시도(429·네트워크·반복 루프)를
            # 다 거친 뒤라 사람이 다시 눌러도 결과가 같다(2026-10-02). 실패 종류가 기록된
            # 작업은 복구 상태에서 종류로 다시 나눈다(`_meet_transcribe_failure_kind`).
            "전사 실패"))

    @staticmethod
    def _meet_transcribe_failure_kind(terminal: dict) -> str:
        """작업 기록의 전사 실패 종류(RealMinute `classify_transcribe_failure`). 옛 기록은 "unknown"."""
        result = (terminal or {}).get("result")
        kind = result.get("failure_kind") if isinstance(result, dict) else None
        return str(kind or "unknown")

    @staticmethod
    def _meet_transcribe_failed_detail(err: str, session, body: dict, terminal: dict) -> str:
        """전사 실패 안내: 원인 · 보존 상태 · 다음 행동(실패 종류로 나눔) · 전달할 식별자.

        서비스 일시 오류·사용 한도는 시간이 지나면 「다시 작성」으로 풀린다. 나머지는 같은
        입력으로 다시 돌려도 같은 결과라 운영자 몫이다. 예전에는 모든 전사 실패를 "화면에서
        다시 작성해도 해결되지 않는 문제"로 안내했다.
        """
        from realminute.recording import TRANSCRIBE_RETRYABLE_KINDS, transcribe_failure_next_step

        cause = err.split("전사 실패", 1)[1].lstrip(" :")
        # 구 기록("전사 실패 (returncode=1)")은 원인 문장이 없다.
        if not cause or cause.startswith("(returncode"):
            cause = "자동 전사 프로그램이 오류로 멈췄습니다"
        kind = MeetingsHandlerMixin._meet_transcribe_failure_kind(terminal)
        parts = [f"자동 전사에 실패했습니다 — {cause.rstrip('.')}."]
        audio_ok = bool((body.get("audio") or {}).get("original_bytes"))
        try:
            notes_ok = Path(session.notes_path).is_file()
        except Exception:
            notes_ok = False
        if audio_ok and notes_ok:
            parts.append("녹음 원본과 메모는 그대로 보존돼 있습니다.")
        elif audio_ok:
            parts.append("녹음 원본은 보존돼 있습니다.")
        else:
            parts.append("녹음 원본 파일을 확인하지 못했습니다.")
        parts.append(transcribe_failure_next_step(kind))
        if kind not in TRANSCRIBE_RETRYABLE_KINDS and kind != "silent":
            parts.append("회의 제목과 날짜를 운영자에게 알려 주세요.")
            result = terminal.get("result")
            if isinstance(result, dict) and result.get("log_path"):
                parts.append("전사 기록은 서버에 남아 있습니다.")
        return " ".join(parts)

    def _handle_meet_recovery_status(self, params: dict) -> None:
        """복구 상태 한 번에 조회: phase·사유·조치 주체·다음 행동·대상."""
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        sid = (params.get("session_id") or [""])[0]
        session = self._meet_session(backend, sid)
        if session is None:
            return
        version_raw = (params.get("version") or ["current"])[0]
        vnum, target = self._meet_minutes_target(backend, session, version_raw)
        if vnum == -1:
            self._err(HTTPStatus.BAD_REQUEST, "판본 번호가 올바르지 않습니다.")
            return
        body: dict = {
            "ok": True, "session_id": session.session_id,
            "phase": "idle", "reason_code": "idle",
            "recoverability": "user", "action": "none", "action_detail": "",
            "target_version": vnum or None, "job_id": None, "request_id": None,
            "wiki_directions": self._meet_wiki_directions(),
        }
        # (3차-7·표 2a) 전처리 원본/사용 사본 증거: 잘라내기 사본 사용 여부와
        # 원본 길이를 함께 둔다. 잘라내기 실패는 trim API가 직접 오류로 낸다.
        try:
            trim = getattr(session, "trim_info", {}) or {}
            if not isinstance(trim, dict):
                trim = {}
            trimmed_in_use = bool(trim.get("trimmed_file")) and Path(
                str(trim["trimmed_file"])).is_file()
            try:
                orig_bytes = session.audio_path.stat().st_size
            except OSError:
                orig_bytes = 0
            body["audio"] = {
                "original_bytes": orig_bytes,
                "trimmed_in_use": bool(trimmed_in_use),
                "original_duration_sec": trim.get("original_duration_sec"),
                "trimmed_duration_sec": trim.get("trimmed_duration_sec"),
                "trimmed_end_sec": trim.get("end_sec"),
                "expected_chunks": getattr(session, "expected_chunks", None),
                "expected_source": getattr(session, "expected_source", "") or "",
                "excluded_chunks": list(getattr(session, "audio_excluded", []) or []),
            }
        except Exception:
            body["audio"] = {}

        def _finish(**kw) -> None:
            body.update(kw)
            self._write_json(HTTPStatus.OK, body)

        try:
            active = backend.job_store.find_active(session.session_id, "minutes")
        except Exception:
            active = None
        review = active or (self._meet_latest_terminal_job(backend, session.session_id) if vnum else None) or {}
        request = review.get("request")
        result = review.get("result")
        result_version = result.get("minutes_version") if isinstance(result, dict) else None
        review_result = result.get("review") if isinstance(result, dict) else None
        if isinstance(request, dict) and request.get("kind") == "review_only":
            base_version = request.get("base_version")
            if vnum in (base_version, result_version):
                stage = review.get("stage")
                if isinstance(review_result, dict) and review_result.get("error"):
                    stage = "failed"
                body["review_job"] = {
                    "job_id": review.get("job_id"),
                    "stage": stage,
                    "base_version": base_version,
                    "result_version": result_version,
                    "created_at": review.get("created_at"),
                    "now": datetime.now().isoformat(),
                }
        if active is not None:
            stage = str(active.get("stage") or "")
            body["job_id"] = active.get("job_id")
            try:
                queue_info = backend.job_runner.queue_info(str(active.get("job_id") or ""))
            except Exception:
                queue_info = None
            if queue_info is not None:
                body["queue"] = queue_info
            if stage == "awaiting_answer":
                _finish(phase="awaiting_answer", reason_code="active_job",
                        recoverability="user", action="answer",
                        action_detail="기존 질문 폼에서 답변을 보내세요. 답을 모르면 비워 보내면 미확인으로 진행됩니다.")
                return
            _finish(phase=stage or "working", reason_code="active_job",
                    recoverability="working", action="wait",
                    action_detail="작업이 진행 중입니다. 끝나면 같은 화면에서 결과를 확인하세요. "
                                 "멈추려면 작업 취소를 누르세요.")
            return
        try:
            active_ingest = backend.job_store.find_active(
                session.session_id, "ingest")
        except Exception:
            active_ingest = None
        if active_ingest is not None and \
                str(active_ingest.get("stage") or "") == "awaiting_answer":
            # A held publish outlives its worker: the record below (questions
            # or approve path) is what the screen must show, not "working".
            active_ingest = None
        if active_ingest is not None:
            try:
                body["queue"] = backend.job_runner.queue_info(
                    str(active_ingest.get("job_id") or ""))
            except Exception:
                pass
            if body.get("queue") is None:
                body.pop("queue", None)
            _finish(phase="ingest_working", reason_code="active_ingest",
                    recoverability="working", action="wait",
                    action_detail="위키 반영이 진행 중입니다. 상태가 바뀌면 같은 화면에서 확인하세요.",
                    job_id=active_ingest.get("job_id"))
            return
        if session.recording_finish_pending():
            _finish(phase="recording", reason_code="finish-pending", recoverability="working",
                    action="wait", action_detail="녹음한 기기에서 음성이 보관되는지 확인하고 있습니다.")
            return
        # 전사 분량 미달로 멈춘 회의(2026-10-02): 판본 유무와 관계없이 먼저 묻는다.
        if getattr(session, "review_stage", "") == "transcript_low":
            from realminute.recording import describe_low_transcript
            check = getattr(session, "transcript_check", {}) or {}
            terminal = self._meet_latest_terminal_job(backend, session.session_id) or {}
            body["transcript_check"] = check
            body["speech_language"] = getattr(session, "speech_language", "ko")
            _finish(phase="transcript_low", reason_code="transcript_low",
                    recoverability="user", action="transcript_check",
                    action_detail=describe_low_transcript(check),
                    job_id=terminal.get("job_id"))
            return
        try:
            sess_dict = session.to_dict()
        except Exception:
            sess_dict = {}
        if str(sess_dict.get("transcribe_status") or "") == "unclear_retry_needed":
            # #508: 재시작으로 끊긴 전사 — 끝난 작업 규칙(#220)과 같은 잣대로
            # 사용자 재시도를 먼저 둔다. 운영자 몫으로만 두지 않는다.
            terminal = self._meet_latest_terminal_job(backend, session.session_id) or {}
            try:
                transcript_ok = bool(backend._verified_transcript_available(session, account_id=self._requester_id()))
            except Exception:
                transcript_ok = False
            if transcript_ok:
                from realminute.recording import AUTHORING_RETRY_HINT
                _finish(phase="transcribe_unclear", reason_code="transcribe_unclear",
                        recoverability="user", action="retry_rewrite",
                        action_detail=("서버가 다시 켜지면서 회의록 작성이 중간에 끊겼습니다. "
                                       "검증된 전사는 그대로 보존돼 있습니다."
                                       + AUTHORING_RETRY_HINT),
                        job_id=terminal.get("job_id"))
            else:
                _finish(phase="transcribe_unclear", reason_code="transcribe_unclear",
                        recoverability="user", action="transcribe",
                        action_detail=("서버가 다시 켜지면서 전사가 중간에 끊겼습니다. "
                                       "녹음 원본과 메모는 세션에 보존돼 있습니다. "
                                       "「다시 작성」(전사부터)을 눌러 다시 시도하세요."),
                        job_id=terminal.get("job_id"))
            return

        def _finish_revise(job, base, *, interrupted: bool) -> None:
            minutes_dir = Path(session.session_dir) / "minutes"
            try:
                current_revise = int(json.loads(
                    read_session_text(minutes_dir / "index.json", encoding="utf-8")
                ).get("current_version") or 0)
            except (OSError, ValueError, TypeError, AttributeError):
                current_revise = 0
            base_file = None
            if type(base) is int and base > 0 and current_revise == base:
                base_file = self._meet_within(backend, minutes_dir / f"v{base}" / "minutes.md")
            if base_file is None or not base_file.is_file():
                _finish(phase="version_changed", reason_code="version_changed",
                        recoverability="user", action="select_version",
                        action_detail="기준 판본이 바뀌었거나 읽을 수 없습니다. "
                                     "현재 판본을 확인한 뒤 다시 정리해 주세요.",
                        job_id=job.get("job_id"),
                        target_version=current_revise or None)
                return
            if interrupted:
                _finish(phase="minutes_failed", reason_code="author_interrupted",
                        recoverability="user", action="revise",
                        action_detail=("서버가 다시 켜지면서 수정 요청이 중간에 끊겼습니다. "
                                       "수정 대화에서 같은 요청을 다시 보내 새 판본을 만드세요."),
                        job_id=job.get("job_id"), target_version=base)
                return
            err = str(job.get("error") or "")
            kind = self._meet_transcribe_failure_kind(job)
            shown = user_facing_error(stored_error_for_reply(job, kind), kind)
            fields = failure_fields(err, kind, shown)
            _finish(phase="minutes_failed", reason_code="author_failed",
                    recoverability="user", action="revise",
                    action_detail=(f"기존 회의록 v{base}은 그대로 보존돼 있습니다. "
                                   f"{fields['fail_cause']} {fields['fail_hint']} "
                                   "수정 대화에서 같은 요청을 다시 보내 주세요."),
                    job_id=job.get("job_id"), target_version=base,
                    **fields)

        try:
            interrupted = backend._interrupted_author_attempt(session)
        except Exception:
            interrupted = None
        interrupted_request = (interrupted or {}).get("request")
        if interrupted is not None:
            req = interrupted_request
            kind = str(req.get("kind") or "") if isinstance(req, dict) else ""
            eligible = True
            stored_base = None
            if kind == "review_only":
                try:
                    stored_base = int(req.get("base_version"))
                except (TypeError, ValueError):
                    stored_base = None
                if stored_base is None or vnum != stored_base:
                    eligible = False
                else:
                    source, stored_record, _, _ = backend._review_source(session, stored_base)
                    eligible = (source is not None and stored_record is not None
                                and stored_record.get("origin") not in ("user_edit", "info_undo", "info_sync")
                                and source.matches_interrupted_request(req))
            if eligible:
                if kind == "review_only":
                    action = "review_resume"
                    detail = ("서버가 다시 켜지면서 검토 이어하기가 중간에 끊겼습니다. "
                              "같은 판본의 검토만 다시 실행합니다 (전사·작성은 다시 실행하지 않음).")
                elif kind == "revise":
                    _finish_revise(interrupted, req.get("base_version"), interrupted=True)
                    return
                else:
                    try:
                        transcript_ok = bool(backend._verified_transcript_available(session, account_id=self._requester_id()))
                    except Exception:
                        transcript_ok = False
                    if transcript_ok:
                        from realminute.recording import AUTHORING_RETRY_HINT
                        action = "retry_rewrite"
                        detail = ("서버가 다시 켜지면서 회의록 작성이 중간에 끊겼습니다. "
                                  "검증된 전사는 그대로 보존돼 있습니다."
                                  + AUTHORING_RETRY_HINT)
                    else:
                        action = "transcribe"
                        detail = ("서버가 다시 켜지면서 회의록 작성이 중간에 끊겼습니다. "
                                  "녹음 원본과 메모는 세션에 보존돼 있습니다. "
                                  "「다시 작성」(전사부터)을 눌러 다시 시도하세요.")
                _finish(phase="minutes_failed", reason_code="author_interrupted",
                        recoverability="user", action=action,
                        action_detail=detail,
                        job_id=interrupted.get("job_id"),
                        target_version=(stored_base if kind == "review_only"
                                        else (vnum or None)))
                return
        # (5차-R3/R4) 실제 전사 게이트와 같은 reason/action을 먼저 둔다.
        # 여기서 transcribe를 권하면 실제 409와 어긋난다.
        try:
            trim_state = session.verify_effective_audio()
        except Exception:
            trim_state = {"ok": True}
        if not trim_state.get("ok"):
            _finish(phase="trim-broken",
                    reason_code=str(trim_state.get("mode") or "trim-missing"),
                    recoverability="ops", action="ops",
                    action_detail=f"{trim_state.get('error') or '사용할 음성을 확인하지 못했습니다.'} "
                                 "원본은 보존돼 있습니다. 잘라내기를 다시 적용하거나 "
                                 "회의 제목과 날짜를 운영자에게 알려 주세요. "
                                 "다시 눌러도 결과는 같습니다.",
                    target_version=vnum or None)
            return
        try:
            rec_chunked = session.chunk_mode == "chunked" or bool(session.chunk_index)
        except Exception:
            rec_chunked = False
        if rec_chunked and getattr(session, "expected_chunks", None) is None:
            if session.status == "recording" and session.recording_source == "portal_recording":
                _finish(phase="recording", reason_code="recording-open", recoverability="working",
                        action="wait", action_detail="")
                return
            try:
                received_n = len(session.chunk_index or {})
            except Exception:
                received_n = 0
            # (7차-2) 구형식 마침(total 없음)은 같은 탭 반복으로도 해결되지
            # 않으므로 restore가 아니라 ops다. 원본 보존·ID·재녹음/운영 동선 안내.
            _finish(phase="chunk-total-missing",
                    reason_code="chunk-total-missing",
                    recoverability="ops", action="ops",
                    action_detail="이전 형식의 녹음이라 이 화면에서는 마칠 수 없습니다. "
                                 f"받은 조각 {received_n}건의 원본은 보존돼 있습니다. "
                                 "같은 탭에서 반복해도 같은 결과이므로, 기존 회의를 삭제하고 다시 녹음하거나 "
                                 "회의 제목과 날짜를 운영자에게 알려 주세요.",
                    target_version=vnum or None)
            return
        if rec_chunked and session.client_stop_unconfirmed():
            _finish(phase="auto-stop-uncertain",
                    reason_code="auto-stop-unconfirmed",
                    recoverability="user", action="restore",
                    action_detail=session.unconfirmed_recording_notice(),
                    target_version=vnum or None)
            return
        # 판본 기록 읽기 (정본: minutes/index.json).
        index_rec: Optional[dict] = None
        if vnum:
            try:
                index = json.loads(
                    read_session_text(Path(session.session_dir) / "minutes" / "index.json", encoding="utf-8"))
                for v in (index.get("versions") or []):
                    if isinstance(v, dict) and v.get("version") == vnum:
                        index_rec = v
                        break
            except (OSError, ValueError):
                index_rec = None
        retranscribe_attempt = self._meet_latest_transcript_only_job(
            backend, session.session_id)
        failed_revise = self._meet_latest_terminal_job(backend, session.session_id)
        failed_req = (failed_revise or {}).get("request")
        revise_base = failed_req.get("base_version") if isinstance(failed_req, dict) else None
        # A failed or interrupted revise stays on the revise branch even when
        # the requested version has not been registered yet; otherwise the
        # first-authoring branch would describe it as a v1 failure.
        if failed_revise is not None and (retranscribe_attempt is None
                or str(failed_revise.get("updated_at") or "")
                >= str(retranscribe_attempt.get("updated_at") or "")) \
                and str(failed_revise.get("stage") or "") in (
                "failed", "unclear_retry_needed") and isinstance(failed_req, dict) \
                and failed_req.get("kind") in ("revise", "answer"):
            if failed_req["kind"] == "revise":
                _finish_revise(failed_revise, revise_base, interrupted=False)
                return
            if (not vnum or revise_base is None or revise_base == vnum) and (
                    vnum or isinstance(revise_base, int) and revise_base > 0):
                _finish_revise(failed_revise, vnum or revise_base, interrupted=False)
                return
        if target is None or not vnum:
            # (6차-3) 전사를 권하기 전에 실제 게이트와 대조한다. 막혀 있으면
            # 게이트의 reason/action을 그대로 돌려준다.
            try:
                pre_blocked = self._meet_transcribe_blocked(session)
            except Exception:
                pre_blocked = None
            if pre_blocked is not None:
                mapped = self._meet_blocked_phase(pre_blocked, session, vnum)
                mapped["job_id"] = None
                _finish(**mapped)
                return
            terminal = self._meet_latest_terminal_job(backend, session.session_id)
            retranscribe_attempt = self._meet_latest_transcript_only_job(
                backend, session.session_id)
            if retranscribe_attempt is not None and (
                terminal is None
                or str(retranscribe_attempt.get("updated_at") or "")
                >= str(terminal.get("updated_at") or "")
            ):
                _finish(**self._meet_retranscribe_failure_response(
                    backend, session, vnum, retranscribe_attempt))
                return
            err = str((terminal or {}).get("error") or "")
            if terminal is not None and str(terminal.get("stage") or "") in (
                    "failed", "unclear_retry_needed", "cancelled"):
                rec = "ops" if self._meet_ops_hint(err) else "user"
                kind = self._meet_transcribe_failure_kind(terminal)
                shown = user_facing_error(stored_error_for_reply(terminal, kind), kind)
                detail = shown or "작업이 끝났습니다."
                # #220: 검증된 전사가 있으면 작성 단계에서 멈춘 것이다. 서버 재시작으로 끊긴 작업도
                # 「다시 작성」(전사 재사용)으로 풀리니 운영자 몫이 아니다. 「다시 전사」를 누르면
                # 음성을 처음부터 다시 받아 적는다(2026-10-13 세 번 되풀이).
                try:
                    transcript_ok = bool(backend._verified_transcript_available(session, account_id=self._requester_id()))
                except Exception:
                    transcript_ok = False
                restarted = "서버 재시작" in err and "완료 여부 불명확" in err
                if "전사 실패" not in err and transcript_ok and (rec == "user" or restarted):
                    rec = "user"
                    if restarted:
                        detail = "서버가 다시 켜지면서 회의록 작성이 중간에 끊겼습니다"
                    from realminute.recording import AUTHORING_RETRY_HINT
                    if AUTHORING_RETRY_HINT not in detail:
                        detail += AUTHORING_RETRY_HINT
                # P2-7: 전사·전처리 실패와 작성 실패의 조치를 분리해 안내한다.
                # 단계 기록이 없으면 양쪽 점검 순서를 함께 준다.
                elif "전사 실패" in err:
                    from realminute.recording import TRANSCRIBE_RETRYABLE_KINDS
                    rec = ("user" if self._meet_transcribe_failure_kind(terminal)
                           in TRANSCRIBE_RETRYABLE_KINDS | {"silent"} else "ops")
                    detail = self._meet_transcribe_failed_detail(shown, session, body, terminal)
                elif rec == "user":
                    detail += (" — 전사 단계(길이 판독·무음 분석 포함) 실패면 원본 음성과 메모가 "
                               "보존됐는지 지난 회의에서 확인한 뒤 다시 작성하세요. "
                               "작성 단계 실패면 유효한 전사가 재사용됩니다.")
                    audio_info = body.get("audio") or {}
                    if audio_info.get("trimmed_in_use"):
                        detail += (f" 지금은 잘라낸 사본"
                                   f"({audio_info.get('trimmed_duration_sec')}초)으로 전사하고 "
                                   f"원본({audio_info.get('original_duration_sec')}초)은 보존돼 있습니다.")
                else:
                    detail += " — 회의 제목과 날짜를 운영자에게 알려 주세요."
                action = "ops" if rec == "ops" else "retry_rewrite"
                if rec == "user":
                    # (6차-3) 다시 작성을 권하기 전에 실제 게이트와 대조한다.
                    try:
                        pre_blocked = self._meet_transcribe_blocked(session)
                    except Exception:
                        pre_blocked = None
                    if pre_blocked is not None:
                        mapped = self._meet_blocked_phase(pre_blocked, session, vnum)
                        mapped["job_id"] = terminal.get("job_id")
                        _finish(**mapped)
                        return
                _finish(phase="minutes_failed", reason_code="minutes_failed",
                        recoverability=rec, action=action,
                        action_detail=detail,
                        job_id=terminal.get("job_id"),
                        **failure_fields(err, kind, shown))
                return
            _finish(phase="no_minutes", reason_code="no_minutes",
                    recoverability="user", action="transcribe",
                    action_detail="작성된 회의록이 아직 없습니다. 전사·작성을 접수하거나 지난 기록을 확인하세요.")
            return
        if retranscribe_attempt is not None:
            _finish(**self._meet_retranscribe_failure_response(
                backend, session, vnum, retranscribe_attempt))
            return
        if index_rec is None:
            _finish(phase="version_missing", reason_code="version_missing",
                    recoverability="user", action="select_version",
                    action_detail="판본 기록을 읽지 못했습니다. 판본을 다시 선택하세요.")
            return
        existing = publish.existing_for_version(_PUBLISHER, Path(session.session_dir), vnum)
        if existing is not None:
            _finish(phase="done", reason_code="existing_wiki",
                    recoverability="done", action="view",
                    action_detail="같은 회의의 기존 위키 문서가 확인됐습니다. 현재 판본을 새로 반영한 기록은 아닙니다.")
            return
        trace = index_rec.get("trace") if isinstance(index_rec.get("trace"), dict) else {}
        needs_review = (index_rec.get("origin") not in ("user_edit", "info_undo", "info_sync")
                        and not isinstance(trace.get("review"), dict) and not index_rec.get("validation_errors"))
        if needs_review:
            source, _, _, _ = backend._review_source(session, vnum)
            version_changed = (source is None or source.source_registration == "user_edit"
                               or not source.matches_interrupted_request(interrupted_request))
        else:
            try:
                import hashlib as _hashlib

                disk_sha = _hashlib.sha256(read_session_bytes(target)).hexdigest()
            except OSError:
                disk_sha = ""
            version_changed = bool(disk_sha and (index_rec.get("sha256") or "") and
                                   disk_sha != index_rec.get("sha256"))
        if version_changed:
            _finish(phase="version_changed", reason_code="version_changed",
                    recoverability="user", action="select_version",
                    action_detail="요청 뒤 판본이 바뀌었습니다. 최신 판본을 다시 확인하세요.")
            return
        if index_rec.get("validation_errors"):
            errs = "; ".join(str(e) for e in index_rec["validation_errors"][:3])
            _finish(phase="validation_failed", reason_code="validation_failed",
                    recoverability="user", action="revise",
                    action_detail=f"양식 오류가 있습니다: {errs} — 수정 대화에서 새 판본을 만드세요.")
            return
        # 사람이 직접 고친 판본은 모델 검토를 권하지 않는다(유료 호출 안내 금지).
        if needs_review:
            _finish(phase="review_missing", reason_code="review_missing",
                    recoverability="resume", action="review_resume",
                    action_detail="작성본은 유효하지만 검토가 끝나지 않았습니다. "
                                 "검토 이어하기는 이 판본만 검토합니다 (검토 모델 1회 호출, 전사·작성은 다시 실행하지 않음).")
            return
        # 등재 상태 (정본: ingest state).
        if not body["wiki_directions"]["publish"]["connected"]:
            reason = publish.unavailable_reason(_PUBLISHER) if _PUBLISHER is not None else publish.unavailable_reason(None)
            _finish(phase="ingest_unknown", reason_code="ingest_backend_missing",
                    recoverability="user", action="none",
                    action_detail=f"{reason} 회의록은 저장돼 있으니 내려받기·복사로 이용하세요.")
            return
        recs = publish.records_for_version(Path(session.session_dir), vnum)
        try:
            minutes_index = json.loads(
                read_session_text(Path(session.session_dir) / "minutes" / "index.json", encoding="utf-8"))
        except (OSError, ValueError):
            minutes_index = None
        void = publish.overview(Path(session.session_dir), minutes_index, _PUBLISHER).get("reflected_version")
        current = publish.display_request(Path(session.session_dir), vnum, recs, _PUBLISHER)
        status = current.get("status") if isinstance(current, dict) else "none"
        if status == "done":
            _finish(phase="done", reason_code="done",
                    recoverability="done", action="view",
                    action_detail="위키 반영이 끝났습니다. 위키 링크에서 확인하세요.",
                    request_id=(current or {}).get("request_id"))
            return
        if status in ("pending", "running"):
            # P1-5: 예약 없는 pending은 진행 중으로 위장하지 않는다. 실제
            # 실행과 같은 요청 ID로 묶여 있을 때만 대기다.
            rid = (current or {}).get("request_id")
            try:
                open_job = backend.job_store.find_active(
                    session.session_id, "ingest")
            except Exception:
                open_job = None
            open_rid = (open_job.get("request") or {}).get("ingest_request_id") \
                if isinstance(open_job, dict) else None
            if open_rid == rid and rid:
                _finish(phase="ingest_working", reason_code="ingest_open",
                        recoverability="working", action="wait",
                        action_detail="위키 반영 요청이 진행 중입니다. 잠시 뒤 상태를 확인하세요.",
                        request_id=rid, job_id=open_job.get("job_id"))
                return
            _finish(phase="ingest_stalled", reason_code="ingest_no_job",
                    recoverability="resume", action="wiki_resume",
                    action_detail="반영 요청은 있으나 실행 예약이 없습니다. "
                                 "반영 이어하기로 다시 예약하세요.",
                    request_id=rid)
            return
        if status == "needs_confirm":
            has_q = bool((current or {}).get("questions"))
            if has_q:
                _finish(phase="ingest_needs_confirm", reason_code="ingest_questions",
                        recoverability="user", action="wiki_approve",
                        action_detail="등재 확인 질문에 답하세요. 답변은 기존 승인 입력에 보냅니다.",
                        request_id=(current or {}).get("request_id"))
                return
            # P2-6: 차단 코드로 분기한다. 코드가 없는 옛 기록만 문구 판별한다.
            block = (current or {}).get("block")
            err = user_facing_error((current or {}).get("error"))
            rid = (current or {}).get("request_id")
            stored = next((r.get("error") for r in recs if r.get("request_id") == rid), None) or err
            if block in ("wiki_changed", "receipt_unverified", "verify_failed",
                         "wiki_reader_missing", "resume_limit"):
                _finish(phase="ingest_needs_confirm", reason_code=f"ingest_{block}",
                        recoverability="ops", action="ops",
                        action_detail=f"{err} — 회의 제목과 날짜를 운영자에게 알려 주세요. "
                                      "이어하기로 풀 수 없는 상태입니다.",
                        request_id=rid)
                return
            if block in ("eligibility_busy", "submit_failed", "runner_missing",
                         "runner_error", "wiki_lookup_failed", None):
                if block is None and self._meet_ops_hint(stored):
                    _finish(phase="ingest_needs_confirm", reason_code="ingest_blocked_ops",
                            recoverability="ops", action="ops",
                            action_detail=f"{err} — 회의 제목과 날짜를 운영자에게 알려 주세요.",
                            request_id=rid)
                    return
                _finish(phase="ingest_needs_confirm", reason_code="ingest_resumable",
                        recoverability="resume", action="wiki_resume",
                        action_detail=f"{err} — 같은 판본의 적용본은 살피고 미완료만 이어합니다 "
                                      "(재시도 횟수 제한 있음). 승인만으로는 풀리지 않습니다.",
                        request_id=rid)
                return
            _finish(phase="ingest_needs_confirm", reason_code="ingest_blocked",
                    recoverability="user", action="wiki_request",
                    action_detail=f"{err} — 조건을 고친 뒤 위키에 반영을 다시 요청하세요.",
                    request_id=rid)
            return
        if status == "failed":
            # P2-6: 차단 코드로 분기한다. 코드가 없는 옛 기록만 문구 판별한다.
            block = (current or {}).get("block")
            err = user_facing_error((current or {}).get("error"))
            rid = (current or {}).get("request_id")
            stored = next((r.get("error") for r in recs if r.get("request_id") == rid), None) or err
            if block in ("submit_failed", "runner_missing", "runner_error",
                         "wiki_lookup_failed", "eligibility_busy"):
                _finish(phase="ingest_failed", reason_code=f"ingest_{block}",
                        recoverability="resume", action="wiki_resume",
                        action_detail=f"{err} — 같은 판본의 적용본은 살피고 미완료만 이어합니다 "
                                      "(재시도 횟수 제한 있음).",
                        request_id=rid)
                return
            if block in ("version_changed", "eligibility_failed"):
                _finish(phase="ingest_failed", reason_code=f"ingest_{block}",
                        recoverability="user", action="wiki_request",
                        action_detail=f"{err} — 최신 판본으로 위키에 반영을 새로 요청하세요.",
                        request_id=rid)
                return
            if block is None and not self._meet_ops_hint(stored):
                _finish(phase="ingest_failed", reason_code="ingest_failed_resumable",
                        recoverability="resume", action="wiki_resume",
                        action_detail=f"{err} — 같은 판본의 적용본은 살피고 미완료만 이어합니다 "
                                      "(재시도 횟수 제한 있음).",
                        request_id=rid)
                return
            _finish(phase="ingest_failed", reason_code=f"ingest_{block or 'failed_ops'}",
                    recoverability="ops", action="ops",
                    action_detail=f"{err} — 회의 제목과 날짜를 운영자에게 알려 주세요. "
                                  "이어하기로 풀 수 없는 상태입니다.",
                    request_id=rid)
            return
        try:
            refusal = publish.read_refusal(Path(session.session_dir), vnum)
        except Exception:
            refusal = None
        if isinstance(refusal, dict) and str(refusal.get("error") or ""):
            if not body["wiki_directions"]["publish"]["connected"]:
                _finish(phase="ingest_unknown", reason_code="ingest_backend_missing",
                        recoverability="user", action="none",
                        action_detail=f"{refusal.get('error')} 회의록은 저장돼 있으니 내려받기·복사로 이용하세요.")
                return
            err = str(refusal.get("error"))
            block = refusal.get("block")
            _finish(phase="ingest_failed", reason_code=f"ingest_{block or 'refused'}",
                    recoverability="user", action="wiki_request",
                    action_detail=f"{err} — 위키에 반영을 다시 요청하세요.")
            return
        reflected = void
        if isinstance(reflected, int) and reflected != vnum:
            _finish(phase="ingest_none", reason_code="ingest_none",
                    recoverability="user", action="wiki_request",
                    action_detail=f"v{reflected}은 반영됐고 v{vnum}은 아직입니다. 위키에 반영을 누르세요.")
            return
        _finish(phase="review_pending", reason_code="review_pending",
                recoverability="user", action="revise_or_request",
                action_detail="검토된 판본입니다. 수정하거나 위키에 반영하세요.")

    def _handle_meet_review_resume(self) -> None:
        """검토만 재개 접수 (표 7): {session_id, version} → 검토 잡 1건.

        전사·작성은 다시 실행하지 않는다. 실행 중·이미 검토된 판본·해시
        변경은 서버가 거절한다. 검토 실행은 모델 비용이 들므로 사용자
        조작(버튼)으로만 시작한다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        version = body.get("version", "current")
        if version in (None, "", "current"):
            try:
                index = json.loads(
                    read_session_text(Path(session.session_dir) / "minutes" / "index.json", encoding="utf-8"))
                version = int(index.get("current_version") or 0)
            except (OSError, ValueError, TypeError):
                version = 0
        reference_kw_or_none, consent_conflict = self._meet_reference_consent_gate(
            backend, session, body, review_only=True, base_version=int(version) if str(version).isdigit() else None,
        )
        if consent_conflict is not None:
            self._write_json(HTTPStatus.CONFLICT, consent_conflict)
            return
        try:
            res = backend.submit_review_only_job(
                session.session_id, int(version), **self._press_kw(backend, body),
                **(reference_kw_or_none or {}), **self._requester_kw(),
                requester_admin=_ACCESS and _in_admin_group(self._meet_identity()))
        except (TypeError, ValueError):
            self._err(HTTPStatus.BAD_REQUEST, "판본 번호가 올바르지 않습니다.")
            return
        if not res.get("ok"):
            status = {
                400: HTTPStatus.BAD_REQUEST, 404: HTTPStatus.NOT_FOUND,
                409: HTTPStatus.CONFLICT, 422: HTTPStatus.UNPROCESSABLE_ENTITY,
                503: HTTPStatus.SERVICE_UNAVAILABLE,
            }.get(int(res.get("status", 400)), HTTPStatus.BAD_REQUEST)
            payload: dict = {"ok": False, "error": res.get("error", "검토 재개를 접수하지 못했습니다.")}
            if res.get("job_id"):
                payload["job_id"] = res["job_id"]
            self._write_json(status, payload)
            return
        self._write_json(
            HTTPStatus.ACCEPTED,
            {"ok": True, "accepted": True, "job_id": res["job_id"],
             "status": res.get("stage"), "session_id": session.session_id,
             "base_version": res.get("base_version"),
             "cost_note": "검토 모델 1회 호출. 전사·작성은 다시 실행하지 않습니다.",
             "job_url": f"/api/meetings/job?job_id={res['job_id']}"},
        )

    def _handle_meet_minutes_restore_shared(self) -> None:
        from realminute.recording import _TRASH_LOCK
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json(8192)
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        _wire_live(backend)
        try:
            with _TRASH_LOCK:
                session = self._meet_session(backend, body.get("session_id"))
                if session is None:
                    return
                with live.HUB.minutes_write(session.session_id) as room:
                    admission = body.get("admission")
                    live.HUB.check_shared_admission(room, admission, self._meet_identity())
                    generation = room.generation
                    commit = None
                    retired = [(m, room.envelope(m)) for m in room.members if not m.closed]
                    try:
                        with backend.shared_restore_source(session.session_id, room.base) as source:
                            expected = live.HUB.restore_expected(room, admission, source)
                            if body.get("review") is True:
                                if type(body.get("next_seq")) is not int or body["next_seq"] != room.next_seq:
                                    raise live.SharedRestoreConflict("다른 편집 내용이 도착했습니다. 반영된 내용을 확인한 뒤 다시 눌러 주세요.")
                                result = {"ok": True, "expected": expected.payload()}
                            else:
                                supplied = body.get("expected")
                                if not isinstance(supplied, dict) or type(supplied.get("next_seq")) is not int \
                                        or type(supplied.get("version")) is not int or supplied != expected.payload():
                                    raise live.SharedRestoreConflict("그 사이 공유 본문이나 저장 판본이 바뀌었습니다. 다시 확인한 뒤 되돌려 주세요.")
                                commit = live.HUB.restore_shared(room, expected, source)
                                version = source.version
                    except (OSError, ValueError, TypeError) as exc:
                        if room.unavailable or room.generation != generation:
                            room.unavailable = True
                            live.HUB.restore_abort(room, retired)
                            raise live.SharedRestoreUncertain("공유 문서 교체 뒤 확인을 마치지 못해 편집을 멈췄습니다. 보관 원문은 유지됩니다.") from exc
                        raise
                    if commit is not None:
                        try:
                            with backend.shared_restore_source(session.session_id, room.base) as fresh:
                                live.HUB.restore_finalize(room, commit, fresh)
                        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                            room.unavailable = True
                            live.HUB.restore_abort(room, retired)
                            raise live.SharedRestoreUncertain("공유 문서 교체 뒤 확인을 마치지 못해 편집을 멈췄습니다. 보관 원문은 유지됩니다.") from exc
                        live.HUB.restore_commit(room, retired)
                        result = {"ok": True, "version": version, "archive_id": commit.archive_id}
        except live.SharedRestoreConflict as exc:
            self._write_json(HTTPStatus.CONFLICT, {"ok": False, "error": public_error(exc)})
            return
        except live.SharedRestoreUncertain as exc:
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "uncertain": True, "error": public_error(exc)})
            return
        except (OSError, ValueError, TypeError):
            self._write_json(HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False, "error": "보관 또는 저장 판본 확인에 실패하여 되돌리기를 완료하지 못했습니다. 보관 초안은 유지됩니다."})
            return
        self._write_json(HTTPStatus.OK, result)

    def _handle_meet_minutes_share_brief_save(self) -> None:
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json(32768)
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        cleaned = share_brief.clean_share_brief(body.get("brief"))
        if cleaned is None:
            self._err(HTTPStatus.BAD_REQUEST, "공유문이 너무 길거나 형식이 올바르지 않습니다.")
            return
        expected_sha = body.get("source_sha256")
        if not isinstance(expected_sha, str) or not expected_sha.strip():
            self._err(HTTPStatus.BAD_REQUEST, "기준 판본 해시가 필요합니다.")
            return
        expected_sha = expected_sha.strip()
        with session._lock:
            vnum, target = self._meet_minutes_target(backend, session, body.get("version"))
            if target is None:
                self._err(
                    HTTPStatus.BAD_REQUEST if vnum == -1 else HTTPStatus.NOT_FOUND,
                    "판본 번호가 올바르지 않습니다." if vnum == -1 else "작성된 회의록이 아직 없습니다.",
                )
                return
            try:
                text = read_session_text(target, encoding="utf-8")
            except OSError:
                self._err(HTTPStatus.NOT_FOUND, "작성된 회의록이 아직 없습니다.")
                return
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if expected_sha != digest:
                self._write_json(
                    HTTPStatus.CONFLICT,
                    {
                        "ok": False,
                        "error": "회의록이 바뀌었습니다. 최신 판본을 확인한 뒤 공유문을 다시 저장하세요.",
                        "source_sha256": digest,
                    },
                )
                return
            try:
                state = share_brief.save_manual_share_brief(session.session_dir, vnum, digest, cleaned)
            except (OSError, ValueError):
                self._err(HTTPStatus.INTERNAL_SERVER_ERROR, "공유문을 저장하지 못했습니다.")
                return
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "session_id": session.session_id, **state, **_brief_html(state["brief"])},
        )

    def _handle_meet_minutes_edit(self) -> None:
        """사람 직접 수정 백필: {session_id, base_version, minutes, origin_versions?, hwpx_template?, shared_edit?}.

        새 판본 저장·목록 제목은 백엔드(`backfill_user_edit`)가 맡는다.
        HWPX는 이 요청에서 다시 만들지 않는다 — 서식마다 최대 180초씩 걸려
        저장은 됐는데 응답이 끊겨 실패로 보이는 일이 있었다(#189). 저장이
        끝나면 바로 응답하고, HWPX는 내려받기의 "HWPX 만들기"
        (`/api/meetings/hwpx/render`, 상태는 `/api/meetings/hwpx/status`)로
        따로 만든다. `hwpx_template` 값은 예전 화면 호환용으로만 받는다.
        위키 재등재가 필요한지 알려 준다. 등재 요청 자체는
        화면이 기존 위키 반영 버튼과 같은 경로로 보낸다 — 확인 대화상자가 거기 있다.
        모델은 부르지 않는다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json(_MEET_EDIT_BODY_MAX)
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않거나 본문이 너무 깁니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        _wire_live(backend)  # A plain HTTP save also resets a log left by a previous process.
        # Keep the version write and room publication in the same critical section. A joining
        # screen must never seed/relabel the old room between persistence and its reset.
        with live.HUB.minutes_write(session.session_id) as room:
            try:
                if room is not None and room.unavailable:
                    raise live.SharedRestoreConflict("공유 문서 상태를 확인할 때까지 저장할 수 없습니다.")
                if body.get("shared_edit") is True:
                    live.HUB.check_shared_admission(room, body.get("admission"), self._meet_identity(), legacy=True)
            except live.SharedRestoreConflict as exc:
                self._write_json(HTTPStatus.CONFLICT, {"ok": False, "error": public_error(exc)})
                return
            res = backend.backfill_user_edit(
                session.session_id, body.get("base_version"), body.get("minutes"),
                body.get("info"), body.get("info_base"), body.get("origin_versions"))
            if res.get("ok") and not res.get("unchanged"):
                if body.get("shared_edit") is True:
                    live.HUB.saved(session.session_id, int(res["version"]), self._meet_identity().get("name", ""),
                                   str(body.get("screen_id") or "")[:64])
                else:
                    live.HUB.minutes_replaced(session.session_id, int(res["version"]))
        if not res.get("ok"):
            status = {
                400: HTTPStatus.BAD_REQUEST, 404: HTTPStatus.NOT_FOUND,
                409: HTTPStatus.CONFLICT, 413: HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                422: HTTPStatus.UNPROCESSABLE_ENTITY,
            }.get(int(res.get("status", 400)), HTTPStatus.BAD_REQUEST)
            payload: dict = {"ok": False, "error": res.get("error", "백필하지 못했습니다.")}
            for key in ("errors", "current_version", "current_minutes", "job_id", "block", "field"):
                if key in res:
                    payload[key] = res[key]
            if status == HTTPStatus.CONFLICT and "current_minutes" in res:
                payload["current_info"] = {
                    field: meeting_info.current_value(session, field) for field in meeting_info.INFO_FIELDS}
            self._write_json(status, payload)
            return
        if res.get("unchanged"):
            self._write_json(HTTPStatus.OK, {
                "ok": True, "unchanged": True, "session_id": session.session_id,
                "version": res.get("version"), "session": session.to_dict(),
                "info": res.get("info")})
            return
        vnum, base = int(res["version"]), int(res["base_version"])
        # HWPX는 저장 응답 뒤에 화면이 `/api/meetings/hwpx/render`로 따로 만든다
        # (#189: 저장 요청 안에서 기다리면 저장이 됐는데 실패로 보였다).
        hwpx: list = []
        session_dir = Path(session.session_dir)
        try:
            index = json.loads(read_session_text(session_dir / "minutes" / "index.json", encoding="utf-8"))
            reflected = publish.overview(session_dir, index, _PUBLISHER).get("reflected_version")
        except Exception:
            reflected = None
        self._write_json(HTTPStatus.OK, {
            "ok": True, "session_id": session.session_id, "version": vnum,
            "base_version": base, "title": res.get("title"),
            "title_changed": bool(res.get("title_changed")),
            "hwpx": hwpx,
            "wiki_reflected_version": reflected,
            "wiki_existing": (publish.ingest_dir(session_dir) / publish.EXISTING_LINK_FILENAME).is_file(),
            "info_changed": bool(res.get("info_changed")),
            "info_fields": list(res.get("info_fields") or []),
            "info": res.get("info"),
            "session": session.to_dict(),
        })

    def _handle_meet_info_undo(self) -> None:
        """회의 정보 변경 되돌리기·다시 적용: {session_id, change_id, direction: "undo"|"redo"}.

        지금 값이 기록의 반대편 값과 같을 때만 움직이고, 아니면 409 `info-changed`.
        움직이면 머리글을 맞춘 새 판본 하나(origin `info_undo`)를 만든다. 모델은 부르지 않는다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        def deny(current) -> bool:
            return self._meet_deny_project_change(backend, current, {"project_source": "etc", "project_id": ""})

        leaving = {}
        if any(c.get("field") == "project" and c.get("id") == body.get("change_id") for c in session.info_changes):
            leaving = {"project_source": "etc", "project_id": ""}
            if deny(session):
                self._err(HTTPStatus.FORBIDDEN, "이 회의의 프로젝트를 바꿀 권한이 없습니다.")
                return
        with self._meet_wiki_refusal_hold(
                backend, session, leaving, confirmed=body.get("confirm_viewers") is True) as refused:
            if refused:
                self._write_json(HTTPStatus.CONFLICT, {
                    "ok": False, "block": refused, "error": _WIKI_SAVE_REFUSALS[refused],
                    "session": session.to_dict()})
                return
            res = backend.apply_info_undo(session.session_id, body.get("change_id"), body.get("direction"),
                                          deny_project_change=deny)
        if not res.get("ok"):
            status = {
                400: HTTPStatus.BAD_REQUEST, 403: HTTPStatus.FORBIDDEN, 404: HTTPStatus.NOT_FOUND,
                409: HTTPStatus.CONFLICT, 422: HTTPStatus.UNPROCESSABLE_ENTITY,
            }.get(int(res.get("status", 400)), HTTPStatus.BAD_REQUEST)
            payload: dict = {"ok": False, "error": res.get("error", "되돌리지 못했습니다.")}
            for key in ("block", "errors", "current", "job_id"):
                if key in res:
                    payload[key] = res[key]
            payload["session"] = session.to_dict()
            self._write_json(status, payload)
            return
        self._write_json(HTTPStatus.OK, {
            "ok": True, "session_id": session.session_id, "version": res["version"],
            "base_version": res["base_version"], "change": res["change"],
            "session": session.to_dict(),
        })

    def _handle_meet_minutes_preview(self) -> None:
        """편집 미리보기: {session_id, minutes} → 정제 HTML + 형식 검사 결과. 저장하지 않는다.

        회의록 본문 표시와 같은 렌더(`markdown_render.render` → `sanitize_html`)를 쓴다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json(_MEET_EDIT_BODY_MAX)
        if body is None or not isinstance(body.get("minutes"), str):
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않거나 본문이 너무 깁니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        text = body["minutes"]
        try:
            safe_html = meet_security.sanitize_html(meet_markdown_render.render(text).html)
        except Exception as exc:
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": "미리보기를 만들지 못했습니다.",
                 **failure_fields(exc, safe_detail=public_error(exc))},
            )
            return
        errors = backend.check_user_edit(session, backend._normalize_user_edit(text))
        self._write_json(HTTPStatus.OK, {"ok": True, "html": safe_html, "errors": errors})

    def _handle_meet_wiki_resume(self) -> None:
        """등재만 제한 재개 (표 12): {session_id, request_id?, version?, note?}.

        같은 판본의 유효 적용본은 회수하고 미완료만 이어한다. 질문 잔류·
        상한 초과·판본 변경·충돌은 재개하지 않고 사유를 돌려준다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        if not self._meet_ingest_guard(backend, session):
            self._err(HTTPStatus.FORBIDDEN, "요청한 경로에 접근할 수 없습니다.")
            return
        if _PUBLISHER is None:
            self._write_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"ok": False, "error": publish.unavailable_reason(None)},
            )
            return
        request_id = str(body.get("request_id") or "")
        if not request_id and body.get("version") is not None:
            vnum, target = self._meet_minutes_target(
                backend, session, body.get("version", "current"))
            if target is None:
                self._err(HTTPStatus.NOT_FOUND, "작성된 회의록이 아직 없습니다.")
                return
            recs = publish.records_for_version(Path(session.session_dir), vnum)
            if recs:
                request_id = str(recs[-1].get("request_id") or "")
        if not request_id:
            self._err(HTTPStatus.BAD_REQUEST, "request_id가 필요합니다.")
            return
        record = publish.load_record(Path(session.session_dir), request_id)
        refusal = record and self._meet_needs_approval(backend, session, record.get("version"), record.get("sha256"))
        if refusal:
            self._write_json(HTTPStatus.CONFLICT, refusal)
            return
        if access.private_meeting(session.session_dir):
            self._write_json(HTTPStatus.CONFLICT, _PRIVATE_WIKI_REFUSAL)
            return
        submit_kw, wiring_err = self._meet_ingest_exec_wiring(backend)
        if submit_kw is None:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, wiring_err)
            return
        try:
            out = publish.resume_request(
                Path(session.session_dir), request_id,
                note=str(body.get("note") or "")[:300], **submit_kw)
        except RuntimeError as exc:
            self._err(HTTPStatus.SERVICE_UNAVAILABLE, public_error(exc))
            return
        if not out.get("ok"):
            note = out.get("note", "")
            status = HTTPStatus.CONFLICT if note in ("busy",) else \
                HTTPStatus.UNPROCESSABLE_ENTITY
            payload = {"ok": False, "error": out.get("error", "등재 이어하기를 시작하지 못했습니다.")}
            if out.get("record"):
                recs = publish.records_for_version(
                    Path(session.session_dir), out["record"].get("version", 0))
                rev = len(recs)
                payload["request"] = publish.present(out["record"], rev, _PUBLISHER)
            self._write_json(status, payload)
            return
        rec = out.get("record") or {}
        recs = publish.records_for_version(
            Path(session.session_dir), rec.get("version", 0))
        rev = next(
            (i + 1 for i, r in enumerate(recs)
             if r.get("request_id") == rec.get("request_id")), len(recs))
        response: dict = {
            "ok": True, "accepted": True, "note": out.get("note"),
            "request": publish.present(rec, rev, _PUBLISHER),
            "cost_note": "같은 판본의 적용본은 재사용하고 미완료 단계만 실행합니다. 재시도 횟수에 상한이 있습니다.",
            "job_url": f"/api/meetings/wiki/status?session_id={session.session_id}"
                       f"&version={rec.get('version', 0)}",
        }
        if out.get("job_id"):
            response["job_id"] = out["job_id"]
        self._write_json(HTTPStatus.ACCEPTED, response)

    # ------------------------------------------------------------------
    # 회의 삭제·복원 (2차 개편 §8) — 새 블록. 위 회의록 변경 API는 그대로 둔다.
    # ------------------------------------------------------------------
    def _handle_meet_delete(self) -> None:
        """회의 삭제: 휴지통 이동. {session_id, confirm_title}.

        confirm_title이 세션 제목과 다르면 400. 진행 중 잡(queued|running|
        authoring|awaiting_answer)이 있으면 409 — 취소는 /api/meetings/cancel로 하며,
        작업이 끝난 뒤 다시 시도하라고 안내한다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        confirm_title = body.get("confirm_title")
        if not isinstance(confirm_title, str) or confirm_title != session.display_title():
            self._err(HTTPStatus.BAD_REQUEST, "회의명이 일치하지 않습니다.")
            return
        from realminute.job import _SubmitFileLock
        # #207: hold the guard SingleJobRunner.submit takes, across the final
        # active-job check and the trash move. Otherwise a minutes or ingest
        # job submitted after the check but before the move is swept into
        # _trash with the session and loses its live records.
        with _SubmitFileLock(backend.job_store.jobs_dir):
            active = backend.job_store.find_active(session.session_id, "minutes")
            if active is None:
                active = backend.job_store.find_active(session.session_id, "ingest")
            if active is not None:
                self._err(HTTPStatus.CONFLICT, "진행 중인 작업이 있습니다. 작업을 취소하거나 끝난 뒤 지울 수 있습니다.")
                return
            # #473: ordinary delete never trashes a session that is still
            # recording — not even before its first chunk arrives (a real
            # recorder reports recording status up to an upload interval
            # before any audio lands), or the recorder's next chunk/stop
            # 404s. The check and the trash move are one critical section
            # with adoption (/start), so an already-open delete dialog
            # cannot win after a recording started. The recorder's own
            # cancel (/discard) keeps calling delete_session directly.
            result = backend.session_manager.delete_session_unless_recording(
                session.session_id)
            if result.get("block"):
                self._write_json(HTTPStatus.CONFLICT, result)
                return
        if not result.get("ok"):
            self._err(HTTPStatus.CONFLICT if result.get("block") else HTTPStatus.INTERNAL_SERVER_ERROR, result.get("error", "삭제에 실패했습니다."))
            return
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "session_id": session.session_id,
             "deleted_at": result.get("deleted_at"), "purge_after": result.get("purge_after")},
        )

    def _meet_discard_hint(self, backend, session) -> dict:
        if not _ACCESS or self._meet_access_level(backend, session) >= access.MANAGE \
                or self._meet_guest_may_discard(backend, session):
            return {}
        return {"can_discard": False}

    def _meet_may_retry_discard(self, backend, rows: list, sid: str) -> bool:
        if not _ACCESS:
            return True
        who = self._meet_identity()
        rows = [row for row in rows if row.get("session_id") == sid
                and not _pc_only_blocks(who, sid, row.get("backup_of"))]
        return self._meet_trash_judged(backend, rows, sid).level >= access.MANAGE or any(
            self._meet_guest_owns(row.get("owner")) for row in rows)

    def _meet_refuse_discard(self, backend, session, sid: str) -> None:
        self._meet_audit(backend, sid, "denied")
        guest_owns = not self._meet_blocked_by_pc_policy(session) and self._meet_guest_owns(session.owner)
        if guest_owns and not self._meet_audio_pending(session):
            self._err(HTTPStatus.CONFLICT, "녹음이 끝난 회의는 취소할 수 없습니다.")
        elif guest_owns and self._meet_project_standing(backend, _judged_meeting(session)) == "unknown":
            self._meet_refuse_own("unknown")
        elif guest_owns or self._meet_access_level(backend, session) >= access.VIEW:
            self._write_json(HTTPStatus.NOT_FOUND, {"ok": False, "block": "discard-forbidden",
                                                    "error": "이 녹음을 취소할 권한이 없습니다."})
        elif standing := self._meet_own_standing(backend, session):
            self._meet_refuse_own(standing)
        else:
            self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")

    def _handle_meet_discard(self) -> None:
        """녹음 취소: {session_id} → 회의록 없이 휴지통으로 옮긴다(30일 안 복원).

        녹음 도크의 「취소」 전용이다. 회의명 입력 확인(`/delete`)을 받지 않는 대신
        회의록 판본이 없고 진행 중 작업도 없는 회의만 옮긴다 — 잃을 회의록이 없다.
        응답을 못 받아 다시 보내면 이미 휴지통에 있는 것을 성공으로 돌려준다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        sid = (body or {}).get("session_id")
        if not isinstance(sid, str) or not _MEET_SESSION_RE.match(sid):
            self._err(HTTPStatus.BAD_REQUEST, "세션 식별자가 올바르지 않습니다.")
            return
        from realminute.recording import _TRASH_LOCK, backups
        from realminute.recording.inputs import _trash_candidates_for
        with _TRASH_LOCK:
            backup = backups.find(backend, sid)
            if _pc_only_blocks(self._meet_identity(), sid, getattr(backup, "backup_of", None)):
                self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
                return
            if backup is not None:
                if _ACCESS:
                    level, shared = self._meet_judged(backend, backup)
                    owner_allowed = level >= access.EDIT and backup.owner == self._meet_identity().get("id")
                    if level < access.MANAGE and not owner_allowed and not self._meet_guest_may_discard(backend, backup):
                        self._meet_refuse_discard(backend, backup, sid)
                        return
                    if shared and not owner_allowed and not self._meet_record_shared_or_refuse(backend, sid, "discard"):
                        return
                if backup.finish_meeting().recording_finish_requested \
                        and backup.recording_finish_request_active():
                    self._meet_recording_finish_cutoff(backup)
                    return
                result = backups.discard(backend, backup)
                self._write_json(HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT,
                                 {**result, "session_id": sid})
                return
        backup_trash = Path(backend.backup_manager.base_dir) / "_trash"
        if _trash_candidates_for(backup_trash, sid):
            rows = backend.backup_manager.list_trash()
            if not self._meet_may_retry_discard(backend, rows, sid):
                self._meet_audit(backend, sid, "denied")
                self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
                return
            self._write_json(HTTPStatus.OK, {"ok": True, "session_id": sid, "already": True})
            return
        session = backend.session_manager.get_session_for_write(sid)
        if session is None:
            trash = Path(backend.session_manager.base_dir) / "_trash"
            if _trash_candidates_for(trash, sid):
                rows = backend.session_manager.list_trash()
                if not self._meet_may_retry_discard(backend, rows, sid):
                    self._meet_audit(backend, sid, "denied")
                    self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
                    return
                self._write_json(HTTPStatus.OK, {"ok": True, "session_id": sid, "already": True})
                return
            self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
            return
        level, shared = self._meet_judged(backend, session)
        if _ACCESS and level < access.MANAGE and not self._meet_guest_may_discard(backend, session):
            self._meet_refuse_discard(backend, session, sid)
            return
        if getattr(session, "minutes_current_version", None):
            self._err(HTTPStatus.CONFLICT, "회의록이 있는 회의는 지난 회의에서 삭제하세요.")
            return
        from realminute.job import _SubmitFileLock
        # #207: same shared guard as _handle_meet_delete — the final
        # active-job check and the trash move are one critical section with
        # job submission.
        with _SubmitFileLock(backend.job_store.jobs_dir), _TRASH_LOCK:
            if session.recording_finish_requested and session.recording_finish_request_active():
                self._meet_recording_finish_cutoff(session)
                return
            if backend.job_store.find_active(sid, "minutes") is not None or \
                    backend.job_store.find_active(sid, "ingest") is not None:
                self._err(HTTPStatus.CONFLICT, "진행 중인 작업이 있습니다. 작업을 취소한 뒤 지울 수 있습니다.")
                return
            if shared and not self._meet_record_shared_or_refuse(backend, sid, "discard"):
                return
            if body.get("empty_preparing_only") is True or session.status == "preparing":
                result = backend.session_manager.discard_untouched_preparing(sid)
            else:
                result = backend.session_manager.delete_session(sid)
            if result.get("block"):
                self._write_json(HTTPStatus.CONFLICT, result)
                return
        if not result.get("ok"):
            self._err(HTTPStatus.INTERNAL_SERVER_ERROR, result.get("error", "휴지통으로 옮기지 못했습니다."))
            return
        self._meet_audit(backend, sid, "allowed")
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "session_id": sid,
             "deleted_at": result.get("deleted_at"), "purge_after": result.get("purge_after")},
        )

    def _handle_meet_restore(self) -> None:
        """회의 복원: 휴지통 → 원래 위치. {session_id}.

        원래 위치에 동명 세션이 이미 있으면(동명 재접수) 409로 거절한다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        sid = body.get("session_id")
        if not isinstance(sid, str) or not _MEET_SESSION_RE.match(sid):
            self._err(HTTPStatus.BAD_REQUEST, "세션 식별자가 올바르지 않습니다.")
            return
        if self._meet_identity().get("kept_here"):
            rows = backend.session_manager.list_trash() + backend.backup_manager.list_trash()
            if _pc_only_blocks(self._meet_identity(), sid,
                               *(row.get("backup_of") for row in rows if row.get("session_id") == sid)):
                self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
                return
        if _ACCESS:
            trashed = backend.session_manager.list_trash() + backend.backup_manager.list_trash()
            level, shared = self._meet_trash_judged(backend, trashed, sid)
            if level < access.MANAGE:
                if any(row.get("session_id") == sid for row in trashed):
                    self._meet_audit(backend, sid, "denied")
                self._err(HTTPStatus.NOT_FOUND, "녹음 세션을 찾을 수 없습니다.")
                return
            if shared and not self._meet_record_shared_or_refuse(backend, sid, "restore"):
                return
        result = backend.session_manager.restore_session(sid)
        if not result.get("ok") and "찾을 수 없습니다" in str(result.get("error", "")):
            result = backend.backup_manager.restore_session(sid)
        if not result.get("ok"):
            err = str(result.get("error", ""))
            if "찾을 수 없습니다" in err:
                status = HTTPStatus.NOT_FOUND
            elif "이미 존재" in err:
                status = HTTPStatus.CONFLICT
            else:
                status = HTTPStatus.INTERNAL_SERVER_ERROR
            self._write_json(status, {"ok": False, "error": result.get("error", "복원에 실패했습니다.")})
            return
        self._meet_audit(backend, sid, "allowed")
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "session_id": sid, "session": result.get("session")},
        )

    # ------------------------------------------------------------------
    # 회의록 대화형 작업공간 변경 API (2차 개편 §4.4·§4.6-5)
    # 수정 요청과 취소. 기존 핸들러와 같은 CSRF·경로 검사를 탄다.
    # ------------------------------------------------------------------
    def _handle_meet_revise(self) -> None:
        """수정 요청 접수: {session_id, request_text, base_version?} → 새 판본 작업.

        진행 중 작업이 있으면 409다. 전사는 재사용하며 이 경로에서 유료 전사를
        다시 부르지 않는다. 요청문은 해석하지 않고 그대로 스킬에 전달한다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        account_id = self._requester_id()
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        request_text = body.get("request_text")
        answers = None
        if "question_answers" in body:
            raw = body["question_answers"]
            if "request_text" in body or "meeting_purpose" in body or not isinstance(raw, list) or not 0 < len(raw) <= 20:
                self._err(HTTPStatus.BAD_REQUEST, "확인 질문 답변 목록이 올바르지 않습니다.")
                return
            answers = {}
            for item in raw:
                if not isinstance(item, dict):
                    self._err(HTTPStatus.BAD_REQUEST, "확인 질문 답변이 올바르지 않습니다.")
                    return
                key, question, answer = item.get("id"), item.get("question"), item.get("answer")
                if (not isinstance(key, str) or not key or key in answers or not isinstance(question, str)
                        or not isinstance(answer, str) or not answer.strip() or len(answer) > 4000):
                    self._err(HTTPStatus.BAD_REQUEST, "확인 질문 답변이 올바르지 않습니다.")
                    return
                answers[key] = (question.strip(), answer.strip())
            request_text = ""
        elif not isinstance(request_text, str):
            self._err(HTTPStatus.BAD_REQUEST, "수정 요청문이 올바르지 않습니다.")
            return
        elif not 0 < len(request_text.strip()) <= 4000:
            self._err(HTTPStatus.BAD_REQUEST, "수정 요청문은 1자 이상 4000자 이하로 입력하세요.")
            return
        else:
            request_text = request_text.strip()
        base_version = body.get("base_version")
        if base_version is not None:
            m = _MEET_VERSION_RE.match(str(base_version).strip())
            if not m:
                self._err(HTTPStatus.BAD_REQUEST, "판본 번호가 올바르지 않습니다.")
                return
            base_version = int(m.group(1))
        from realminute.meeting_purpose import clean_purpose
        purpose = body.get("meeting_purpose")
        if "meeting_purpose" in body and (not isinstance(purpose, str) or clean_purpose(purpose) is None):
            self._err(HTTPStatus.BAD_REQUEST, "회의 성격이 올바르지 않습니다.")
            return
        kwargs = {"meeting_purpose": clean_purpose(purpose)} if "meeting_purpose" in body else {}
        if answers is not None:
            kwargs["question_answers"] = answers
        reference_kw_or_none, consent_conflict = self._meet_reference_consent_gate(
            backend, session, body, base_version=base_version or session.minutes_current_version)
        if consent_conflict is not None:
            self._write_json(HTTPStatus.CONFLICT, consent_conflict)
            return
        kwargs.update(self._press_kw(backend, body))
        kwargs.update(reference_kw_or_none or {})
        requester_kw = self._requester_kw()
        if _ACCESS and (not requester_kw or requester_kw["requester"]["id"] != account_id):
            self._err(HTTPStatus.UNAUTHORIZED, "로그인한 뒤 다시 시도하세요.")
            return
        kwargs.update(requester_kw)
        res = backend.submit_revise_job(session.session_id, request_text, base_version, **kwargs)
        if not res.get("ok"):
            status = {
                404: HTTPStatus.NOT_FOUND,
                409: HTTPStatus.CONFLICT,
                422: HTTPStatus.UNPROCESSABLE_ENTITY,
                503: HTTPStatus.SERVICE_UNAVAILABLE,
            }.get(int(res.get("status", 400)), HTTPStatus.BAD_REQUEST)
            self._write_json(
                status,
                {"ok": False, "error": res.get("error", "수정 요청을 접수하지 못했습니다."),
                 "job_id": res.get("job_id"),
                 **({"block": res["block"]} if res.get("block") else {})},
            )
            return
        # 사용자 발신 메시지는 포털 핸들러가 남긴다 (계획 §4.3 쓰기 주체 구분).
        if answers is None:
            try:
                from realminute.job import append_chat_message
                append_chat_message(
                    session.session_dir, role="user", kind="revise_request",
                    text=request_text, job_id=res.get("job_id"),
                    version=base_version if isinstance(base_version, int) else None,
                )
            except Exception:
                pass
        self._write_json(
            HTTPStatus.ACCEPTED,
            {"ok": True, "accepted": True, "job_id": res["job_id"],
             "status": res.get("stage"), "session_id": session.session_id,
             "base_version": base_version,
             "job_url": f"/api/meetings/job?job_id={res['job_id']}"},
        )

    def _handle_meet_cancel(self) -> None:
        """취소: {session_id} → 실행 중단 + 남은 확인 질문 정리 → `cancelled`.

        전사 영수증은 지우지 않으므로 다시 작성할 때 전사를 재사용한다.
        """
        backend = self._meet_backend_or_503()
        if backend is None:
            return
        body = self._meet_read_json()
        if body is None:
            self._err(HTTPStatus.BAD_REQUEST, "요청 형식이 올바르지 않습니다.")
            return
        session = self._meet_session(backend, body.get("session_id"))
        if session is None:
            return
        res = backend.cancel_minutes_job(session.session_id)
        if not res.get("ok"):
            status = {
                404: HTTPStatus.NOT_FOUND,
                409: HTTPStatus.CONFLICT,
            }.get(int(res.get("status", 400)), HTTPStatus.BAD_REQUEST)
            self._write_json(
                status, {"ok": False, "error": res.get("error", "취소하지 못했습니다.")}
            )
            return
        self._write_json(
            HTTPStatus.OK,
            {"ok": True, "cancelled": True, "job_id": res.get("job_id"),
             "status": res.get("stage"), "session_id": session.session_id,
             "rejected_questions": res.get("rejected_questions") or []},
        )
