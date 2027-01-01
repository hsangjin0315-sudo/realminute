"""클라우드 접수(apps/intake)와 이 서버를 잇는다: 접수 열쇠 발급과 봉인된 녹음 가져오기.

녹음(kind=recording)은 봉인 전에도 가져온다. 기기가 녹음을 시작하며 남긴 시작 정보로 세션을 열고(`/start`),
클라우드에 쌓이는 1초 조각을 화면이 하던 것처럼 `/chunk`로 이어 넣는다. 세션 번호는 클라우드에 적어 두어
기기가 서버 회의를 알게 한다. 봉인되면 남은 조각을 넣고 마침(`/stop`)과 회의록 요청(또는 휴지통 이동)을 한다.
그래서 서버 쪽에서는 화면에서 바로 녹음한 것과 같은 세션이 되고, 다만 최대 한 회차(15초 안팎) 늦다.

회의 서버가 꺼져 있거나 연결이 끊긴 동안 기기는 녹음을 클라우드 접수에 조각으로 맡긴다. 이 모듈의
`pull_once`가 봉인된 항목을 내려받아 크기와 SHA-256을 확인하고, 화면이 하던 순서 그대로 이 서버의
API를 부른다: 올리기(`upload_key`로 중복 없이) → 남은 단계(마침·회의록 요청). 음성이 서버에 저장되면
남은 단계가 실패해도 음성은 서버에 있으므로 화면에서 이어 갈 수 있다.

    python3 -m realminute.intake pull --backend http://127.0.0.1:8877 [--interval 60] [--notify-cmd CMD]

설정(환경변수): MINUTES_INTAKE_URL(Worker 주소), MINUTES_INTAKE_PULL_TOKEN, MINUTES_INTAKE_KEY_SECRET(열쇠 서명).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import struct
import tempfile
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Dict, Iterable, List, Optional, Tuple, Union

KEY_TTL_SEC = 30 * 24 * 3600
# 봉인이 다음에 부를 수 있는 서버 단계와 넘길 수 있는 필드. 기기가 적어 보낸 값은 이 목록으로 거른다.
# 서버 파일 경로(extra_paths)·기존 세션 지정(session_id)처럼 화면 밖 권한을 여는 값은 넘기지 않는다
# (게이트웨이도 팀원 요청의 extra_paths를 거절한다).
_INPUT_FIELDS = ("participants_text", "memo_blocks", "memo_text", "speaker_mapping")
FOLLOW_UP_FIELDS = {
    "/api/meetings/stop": _INPUT_FIELDS + ("audience", "profile", "duration_seconds", "chunk_total",
                                           "chunk_produced", "title", "project", "project_source",
                                           "project_id", "venue", "author_model", "mic_events",
                                           "send_failures", "device_offline", "tab_closed"),
    "/api/meetings/memo": _INPUT_FIELDS,
    "/api/meetings/transcribe": _INPUT_FIELDS + ("dry_run", "force_short", "reuse_transcript", "speech_language",
                                                 "audience", "profile", "meeting_date", "accept_low_transcript"),
}
WORKER_VERIFIED_LOSS_FIELDS = ("unrecoverable_chunks", "unrecoverable_bitmap")
# 클라우드 녹음은 이 서버가 단계를 만든다. 녹음한 사람이 취소한 녹음만 휴지통으로 옮길 수 있다.
RECORDING_STEP_FIELDS = {**FOLLOW_UP_FIELDS, "/api/meetings/stop": FOLLOW_UP_FIELDS["/api/meetings/stop"] + WORKER_VERIFIED_LOSS_FIELDS + ("recording_finish_at", "recording_finish_unverified"),
                         "/api/meetings/discard": ()}
ANONYMOUS_OWNER = "익명"
# prepared_session_id는 「준비 중」 회의(#228 C)를 넘겨받는다. session_id와 달리 음성이 없는 준비 중 회의만 열고,
# 그 회의의 제목·정보·메모는 바꾸지 않으므로 화면 밖 권한을 열지 않는다(web.py adopt_prepared).
UPLOAD_QUERY_FIELDS = ("prepared_session_id", "title", "title_ui_snapshot", "project", "project_source", "project_id", "venue",
                       "author_model", "speech_language", "mime_type", "meeting_date", "time_zone", "audience",
                       "profile", "file_modified_at", "upload_key", "speaker_mapping")
# 녹음 시작 때 기기가 남길 수 있는 필드(`/api/meetings/start`). owner처럼 서버가 정하는 값은 넘기지 않는다.
START_FIELDS = ("prepared_session_id", "title", "title_ui_snapshot", "project", "project_source", "project_id", "venue", "author_model",
                "speech_language", "mime_type", "meeting_date", "time_zone", "recording_started_at", "audience",
                "profile", "participants_text", "memo_blocks", "speaker_mapping", "mic_info", "backup_of", "record_choice")
FILE_KINDS = {"photo": "/api/meetings/photo", "attachment": "/api/meetings/attachment"}
AUDIO_KINDS = ("recording", "upload")
SESSION_ID_RE = re.compile(r"^[\w.-]{1,200}$")
ITEM_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
# 봉인한 녹음 뒤에 서버가 할 일. client = 기기가 이어 한다(참고 파일을 붙인 뒤 회의록 요청 등).
RECORDING_AFTER = ("transcribe", "stop", "discard", "client")
# 조각이 이만큼 오지 않은 열린 녹음(기기가 사라짐)은 10분에 한 번만 들여다본다.
QUIET_OPEN_SEC = 6 * 3600
QUIET_OPEN_CHECK_SEC = 600
USER_AGENT = "realminute-intake-pull/1"
# 401(서버 로그인 만료)은 연결 문제처럼 다시 시도한다: 영구 실패로 찍으면 클라우드 사본이
# 목록에 남는데도 다음 회차부터 건너뛰어 사용자는 이유를 볼 수 없다.
RETRY_STATUSES = {0, 401, 408, 429}
DOWNLOAD_TRIES = 3
# 녹음 조각은 1초 분량이라, 왕복 지연이 1초쯤인 연결에서 하나씩 받으면 실시간과 같은 속도밖에 안 난다.
# 여러 개를 함께 받고, 한 회차에 한 녹음에서 넣는 조각 수를 묶어 두어 동시에 녹음된 회의들이 번갈아 따라잡게 한다.
RELAY_PARALLEL = 8
RELAY_PER_ROUND = 600
# 조각을 묶음(parts frame)으로 받는다: 한 번에 이만큼(Worker 쪽 상한은 40, 무료 요금제 하위 요청 50개 안에서).
# Worker가 묶음을 모르면(404·405 또는 묶음이 아닌 답) 이 시간 동안 낱개 받기로 돌아갔다가 다시 시험한다.
RELAY_FRAME_PARTS = 30
BATCH_RETRY_SEC = 600
# 다시 시도가 이만큼 이어지면 사람에게 알린다(서버·클라우드가 잠깐 끊긴 것은 알리지 않는다).
RETRY_ALERT_SEC = 30 * 60
LIST_ID = "(목록)"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def mint_intake_key(secret: str, email: str, ttl_sec: int = KEY_TTL_SEC,
                    now: Optional[float] = None) -> Tuple[str, int]:
    """(열쇠, 만료 epoch 초). 형식은 Worker의 `apps/intake/src/token.ts`와 같다."""
    if not secret or not email:
        raise ValueError("secret and email are required")
    exp = int((time.time() if now is None else now) + ttl_sec)
    sig = hmac.new(secret.encode(), f"v1|{email}|{exp}".encode(), hashlib.sha256).digest()
    return f"v1.{_b64url(email.encode())}.{exp}.{_b64url(sig)}", exp


def intake_config(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    source = os.environ if env is None else env
    return {name: (source.get(var) or "").strip() for name, var in (
        ("url", "MINUTES_INTAKE_URL"), ("pull_token", "MINUTES_INTAKE_PULL_TOKEN"),
        ("key_secret", "MINUTES_INTAKE_KEY_SECRET"))}


class Http:
    """http.client 한 겹. 같은 주소로는 스레드마다 연결을 이어 쓴다(조각마다 TLS를 새로 맺지 않게).
    시험은 같은 모양의 가짜로 바꿔 끼운다. (상태, 본문 바이트)를 돌려주고 연결 실패는 상태 0."""

    def __init__(self, timeout: float = 120.0):
        self.timeout = timeout
        self._local = threading.local()

    def _conn(self, scheme: str, netloc: str):
        conns = self._local.__dict__.setdefault("conns", {})
        conn = conns.get((scheme, netloc))
        if conn is not None:
            return conn, True
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = conns[(scheme, netloc)] = cls(netloc, timeout=self.timeout)
        return conn, False

    def _drop(self, scheme: str, netloc: str) -> None:
        conn = self._local.__dict__.get("conns", {}).pop((scheme, netloc), None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def __call__(self, method: str, url: str, body: Optional[Union[bytes, BinaryIO, Iterable[bytes]]] = None,
                 headers: Optional[Dict[str, str]] = None) -> Tuple[int, bytes]:
        parts = urllib.parse.urlsplit(url)
        scheme, netloc = parts.scheme or "http", parts.netloc
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        # Cloudflare는 파이썬 기본 User-Agent(Python-urllib)를 봇으로 보고 403(1010)으로 막는다.
        hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
        start: Optional[int] = None
        rewind = None
        replayable = True
        if body is not None and not isinstance(body, (bytes, bytearray, str)):
            tell = getattr(body, "tell", None)
            seek = getattr(body, "seek", None)
            if callable(tell) and callable(seek):
                try:
                    start = tell()
                    rewind = seek
                except (OSError, ValueError):
                    replayable = False
            else:
                replayable = False
        for _attempt in range(2):
            try:
                conn, reused = self._conn(scheme, netloc)
            except (OSError, ValueError):
                return 0, b""
            if start is not None and rewind is not None:
                try:
                    rewind(start)
                except (OSError, ValueError):
                    return 0, b""
            try:
                conn.request(method, target, body=body, headers=hdrs)
                resp = conn.getresponse()
                data = resp.read()
            except (OSError, http.client.HTTPException):
                # 응답이 도중에 잘린 경우(IncompleteRead)도 연결 문제로 본다.
                self._drop(scheme, netloc)
                if reused and replayable:  # 이어 쓰던 연결이 서버 쪽에서 닫혀 있었을 수 있다: 새 연결로 한 번만 다시
                    continue
                return 0, b""
            if resp.will_close:
                self._drop(scheme, netloc)
            return resp.status, data
        return 0, b""


def parse_frame(raw: bytes) -> Optional[Dict[int, bytes]]:
    """묶음 본문을 {번호: 바이트}로 푼다. 형식이 맞지 않으면(잘림·JSON 오류 답 등) None."""
    out: Dict[int, bytes] = {}
    at, size = 0, len(raw)
    while at < size:
        if at + 8 > size:
            return None
        seq, length = struct.unpack_from(">II", raw, at)
        at += 8
        if length == 0 or at + length > size:
            return None
        out[seq] = raw[at:at + length]
        at += length
    return out


def _json(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _finish_instant(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return instant if instant.utcoffset() is not None else None
    except ValueError:
        return None


def _finish_marker(data: dict) -> Optional[str]:
    marker = data.get("recording_finish_requested")
    at = marker.get("at") if isinstance(marker, dict) else None
    return at if _finish_instant(at) else None


def _capture_bound(seq: int, receipt: Any, stop: dict, at: str) -> Optional[str]:
    cutoff = _finish_instant(at)
    prefix = stop.get("recording_finish_prefix")
    candidates = [receipt]
    if type(prefix) is int and 0 <= seq < prefix and stop.get("recording_finish_at") == at:
        candidates.append(stop.get("recording_finish_captured_before"))
    for value in candidates:
        instant = _finish_instant(value)
        if instant and cutoff and instant <= cutoff:
            return value
    return None


def _retryable(status: int) -> bool:
    return status in RETRY_STATUSES or status >= 500


def clean_upload_query(raw: str) -> str:
    """기기가 보낸 올리기 쿼리에서 알려진 필드만 남긴다(예: session_id로 남의 세션을 덮지 못하게)."""
    pairs = urllib.parse.parse_qsl(raw or "", keep_blank_values=True)
    return urllib.parse.urlencode([(k, v) for k, v in pairs if k in UPLOAD_QUERY_FIELDS])


def _other_account(principal: Any, account: Any) -> bool:
    return bool(principal) and principal != hashlib.sha256(str(account).encode()).hexdigest()


OTHER_ACCOUNT_TEXT = "녹음한 계정이 아닌 계정으로 보낸 녹음입니다"


def _declared_loss(seal: dict) -> set:
    loss = {name: seal[name] for name in WORKER_VERIFIED_LOSS_FIELDS if name in seal}
    if not loss:
        return set()
    from realminute.recording.audio import unrecoverable_chunk_seqs
    lost = set(unrecoverable_chunk_seqs(loss))
    if any(seq >= seal.get("parts", 0) for seq in lost):
        raise ValueError("declared lost part at or above the sealed count")
    return lost


def _advance_mark_over_relayed_and_lost(state: dict, above: set, lost: set) -> None:
    while state["mark"] + 1 in above or state["mark"] + 1 in lost:
        state["mark"] += 1
        above.discard(state["mark"])
    state["above"] = sorted(above)


class Puller:
    def __init__(self, intake_url: str, pull_token: str, backend_url: str, state_dir: Path,
                 http: Optional[Callable[..., Tuple[int, bytes]]] = None,
                 backend_headers: Optional[Dict[str, str]] = None,
                 log: Callable[[str], None] = lambda m: print(m, file=sys.stderr, flush=True),
                 owner_header: str = ""):
        self.intake = intake_url.rstrip("/") + "/intake/v1/pull"
        self.auth = {"Authorization": f"Bearer {pull_token}"}
        self.backend = backend_url.rstrip("/")
        self.backend_headers = {"X-Requested-With": "XMLHttpRequest", **(backend_headers or {})}
        self.state_dir = Path(state_dir)
        self.http = http or Http()
        self.log = log
        self._parts_failure_ids: dict[str, str] = {}
        # 클라우드가 확인한 녹음한 사람(접수 열쇠의 이메일)을 서버에 넘길 헤더. 비우면 넘기지 않는다.
        self.owner_header = owner_header
        self._owner = ""
        self._pool: Optional[ThreadPoolExecutor] = None
        self._warned_old_worker = False
        self._batch_off_until = 0.0  # 이 시각까지는 Worker가 묶음을 모른다고 보고 낱개로 받는다

    def _headers(self, extra: Dict[str, str]) -> Dict[str, str]:
        out = {**self.backend_headers, **extra}
        if self.owner_header and self._owner:
            out[self.owner_header] = urllib.parse.quote(self._owner, safe="@")
        return out

    # 진행 기록: 서버가 중간에 멈춰도 마친 단계를 다시 부르지 않게 한다.
    def _state_path(self, item_id: str) -> Path:
        if not isinstance(item_id, str) or not ITEM_ID_RE.fullmatch(item_id):
            raise ValueError("올바르지 않은 접수 id입니다")
        return self.state_dir / f"{item_id}.json"

    def _load_state(self, item_id: str) -> dict:
        try:
            return json.loads(self._state_path(item_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_state(self, item_id: str, state: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path(item_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._state_path(item_id))
        if state.get("failed"):
            error = str(state.get("error") or "접수 처리 실패")[:1000]
            marker = hashlib.sha256(error.encode()).hexdigest()
            if state.get("failure_reported") == marker:
                return
            try:
                status, _ = self.http("PUT", f"{self.intake}/{item_id}/failure",
                                      body=json.dumps({"error": error}).encode(),
                                      headers={**self.auth, "Content-Type": "application/json"})
                if status == 200:
                    state["failure_reported"] = marker
                    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(self._state_path(item_id))
            except Exception:
                pass  # Local failure remains authoritative when the Worker is unreachable.

    def _refresh_failed(self, item_id: str, state: dict) -> None:
        """Expose pre-upgrade failures too; a daily read also enforces sealed-item expiry."""
        now = time.time()
        if now - float(state.get("failure_checked_at") or 0) >= 86400:
            status, raw = self.http("GET", f"{self.intake}/{item_id}", headers=self.auth)
            state["failure_checked_at"] = now
            if status == 410:
                state["error"] = _json(raw).get("error") or "클라우드 접수 만료"
            self._save_state(item_id, state)
        elif not state.get("failure_reported"):
            self._save_state(item_id, state)

    def pull_once(self) -> List[dict]:
        """봉인된 항목을 모두 한 번씩 처리하고 항목별 결과를 돌려준다."""
        status, raw = self.http("GET", self.intake, headers=self.auth)
        if status != 200:
            return [{"id": LIST_ID, "outcome": "retry", "error": f"클라우드 접수 목록을 읽지 못했습니다(HTTP {status})"}]
        results = []
        for item_id in _json(raw).get("items") or []:
            if not isinstance(item_id, str):
                continue
            if not ITEM_ID_RE.fullmatch(item_id):
                results.append({"id": item_id, "outcome": "failed", "error": "올바르지 않은 접수 id입니다"})
                continue
            results.append({"id": item_id, **self._guard(self._take, item_id)})
        seen = {r["id"] for r in results}
        status, raw = self.http("GET", f"{self.intake}/open", headers=self.auth)
        if status == 200:
            for item_id in _json(raw).get("items") or []:
                if not isinstance(item_id, str) or item_id in seen:
                    continue
                seen.add(item_id)
                if not ITEM_ID_RE.fullmatch(item_id):
                    results.append({"id": item_id, "outcome": "failed", "error": "올바르지 않은 접수 id입니다"})
                    continue
                results.append({"id": item_id, **self._guard(self._relay, item_id, None)})
        else:
            results.append({"id": LIST_ID, "outcome": "retry", "error": f"열린 녹음 목록을 읽지 못했습니다(HTTP {status})"})
        self._erase_deleted(results)
        self._sync_blocked(results)
        if self.state_dir.is_dir():
            for path in sorted(self.state_dir.glob("*.json")):
                if not ITEM_ID_RE.fullmatch(path.stem):
                    continue
                state = self._load_state(path.stem)
                if path.stem not in seen and state.get("session_id") and not state.get("relaying") \
                        and not state.get("done") and not state.get("failed"):
                    results.append({"id": path.stem, **self._guard(self._follow_up, path.stem, state)})
        return results

    def _guard(self, fn, item_id: str, *args) -> dict:
        """항목 하나의 예기치 않은 오류가 다른 항목과 반복 실행을 멈추지 않게 한다. 다음 회차에 다시 한다."""
        self._owner = str(self._load_state(item_id).get("owner") or "")
        try:
            return fn(item_id, *args)
        except Exception as exc:  # noqa: BLE001
            self.log(f"[intake] {item_id}: {type(exc).__name__}: {exc}")
            return {"outcome": "retry", "error": f"{type(exc).__name__}: {exc}"}

    def _erase_deleted(self, results: List[dict]) -> None:
        self._owner = ""
        try:
            status, data = self._post_json("/api/meetings/relay-seen", {"cloud_erase": True})
            if status != 200:
                return
            erased = []
            for sid in data.get("erase") or []:
                status, raw = self.http("DELETE", f"{self.intake}/by-session/{urllib.parse.quote(str(sid), safe='')}",
                                        headers=self.auth)
                if status == 200 and _json(raw).get("complete") is True:
                    erased.append(sid)
            if erased:
                self._post_json("/api/meetings/relay-seen", {"cloud_erase": True, "erased": erased})
        except Exception as exc:  # noqa: BLE001
            results.append({"id": LIST_ID, "outcome": "retry", "error": f"클라우드 음성 삭제: {type(exc).__name__}: {exc}"})

    def _sync_blocked(self, results: List[dict]) -> None:
        """Hand the server's suspended and deleted accounts to the Worker, every round so a failure is retried."""
        self._owner = ""
        error = ""
        try:
            # A meeting server that predates the list reads this as an erase poll and answers without `blocked`.
            status, data = self._post_json("/api/meetings/relay-seen", {"cloud_erase": True, "intake_accounts": True})
            if status != 200:
                error = f"relay-seen HTTP {status}"
            elif "blocked" in data:
                status, _ = self.http("PUT", f"{self.intake}/blocked-accounts",
                                      body=json.dumps({"version": data["version"], "blocked": data["blocked"]}).encode(),
                                      headers={**self.auth, "Content-Type": "application/json"})
                if status in (404, 405):
                    if data["blocked"] and not self._warned_old_worker:
                        self._warned_old_worker = True
                        self.log("[intake] 클라우드가 계정 차단을 모릅니다. Worker를 새로 배포하세요.")
                elif status != 200:
                    error = f"HTTP {status}"
        except Exception as exc:  # noqa: BLE001
            error = type(exc).__name__
        if error:
            results.append({"id": LIST_ID, "outcome": "retry", "error": f"계정 차단 알림: {error}"})

    def _seal_kind(self, item_id: str) -> str:
        status, raw = self.http("GET", f"{self.intake}/{urllib.parse.quote(str(item_id), safe='')}", headers=self.auth)
        seal = _json(raw).get("seal") if status == 200 else None
        meta = seal.get("meta") if isinstance(seal, dict) else None
        return str(meta.get("kind") or "") if isinstance(meta, dict) else ""

    @staticmethod
    def _is_safe_restore_id(value: object) -> bool:
        return (isinstance(value, str) and bool(value) and value not in (".", "..")
                and not any(c in value for c in ("/", "\\", "\x00", "?", "#")))

    def restore(self, session_or_item: str, out: Path) -> dict:
        if not self._is_safe_restore_id(session_or_item):
            raise ValueError("올바르지 않은 접수 id입니다")
        status, raw = self.http("GET", f"{self.intake}/by-session/{urllib.parse.quote(session_or_item, safe='')}", headers=self.auth)
        items = (_json(raw).get("items") or []) if status == 200 else []
        items = [item for item in items if self._is_safe_restore_id(item) and self._seal_kind(item) in AUDIO_KINDS]
        if len(items) > 1:
            raise ValueError(f"이 회의에 접수가 {len(items)}개 있습니다. 접수 id로 고르세요: {', '.join(items)}")
        item_id = items[0] if items else session_or_item
        if not self._is_safe_restore_id(item_id):
            raise ValueError("올바르지 않은 접수 id입니다")
        quoted_id = urllib.parse.quote(item_id, safe="")
        status, raw = self.http("GET", f"{self.intake}/{quoted_id}", headers=self.auth)
        seal = _json(raw).get("seal") if status == 200 else None
        if not isinstance(seal, dict):
            raise ValueError(f"봉인된 접수를 찾지 못했습니다(HTTP {status})")
        lost = _declared_loss(seal)
        digest = hashlib.sha256()
        total, mark = 0, -1
        tmp = out.with_name(out.name + ".part")
        with tmp.open("wb") as fh:
            while True:
                while mark + 1 in lost:
                    mark += 1
                if mark >= seal["parts"] - 1:
                    break
                status, raw = self.http("GET", f"{self.intake}/{quoted_id}/parts-data?after={mark}&max=40", headers=self.auth)
                frame = parse_frame(raw) if status == 200 else None
                if not frame:
                    raise ValueError(f"조각 {mark + 1}번을 받지 못했습니다(HTTP {status})")
                for seq in sorted(frame):
                    while mark + 1 in lost:
                        mark += 1
                    if seq != mark + 1:
                        raise ValueError(f"조각 {mark + 1}번이 없습니다")
                    fh.write(frame[seq])
                    digest.update(frame[seq])
                    total += len(frame[seq])
                    mark = seq
        if total != seal["bytes"] or (seal.get("sha256") and digest.hexdigest() != seal["sha256"]):
            raise ValueError("이어 붙인 음성의 크기나 SHA-256이 봉인과 다릅니다")
        tmp.replace(out)
        return {"item": item_id, "parts": seal["parts"], "bytes": total, "sha256": digest.hexdigest(),
                **({"lost": sorted(lost)} if lost else {})}

    def _take(self, item_id: str) -> dict:
        state = self._load_state(item_id)
        if state.get("finish_handoff"):
            return self._finish_handoff(item_id, state)
        if state.get("failed"):
            self._refresh_failed(item_id, state)
            return {"outcome": "failed", "error": state.get("error")}
        if state.get("relaying"):
            status, raw = self.http("GET", f"{self.intake}/{item_id}", headers=self.auth)
            if status == 410:
                return self._fail(item_id, state, _json(raw).get("error") or "클라우드 접수 만료")
            seal = _json(raw).get("seal") if status == 200 else None
            if not isinstance(seal, dict):
                return {"outcome": "retry", "session_id": state.get("session_id"), "error": f"seal HTTP {status}"}
            return self._relay(item_id, seal)
        if not state.get("session_id"):
            status, raw = self.http("GET", f"{self.intake}/{item_id}", headers=self.auth)
            if status == 410:
                return self._fail(item_id, state, _json(raw).get("error") or "클라우드 접수 만료")
            seal = _json(raw).get("seal") if status == 200 else None
            if not isinstance(seal, dict):
                return {"outcome": "retry", "error": f"seal HTTP {status}"}
            meta = seal.get("meta") if isinstance(seal.get("meta"), dict) else {}
            if meta.get("kind") == "recording":
                return self._relay(item_id, seal)
            self._owner = str(seal.get("owner") or "")
            file = meta.get("kind") in FILE_KINDS
            got = self._put_file(item_id, seal) if file else self._upload(item_id, seal)
            if got.get("outcome") != "uploaded":
                if got.get("outcome") == "failed":
                    self._save_state(item_id, {"failed": True, "error": got.get("error")})
                return got
            steps = [] if file else meta.get("steps") or []
            state = {"session_id": got["session_id"], "steps": steps, "next": 0, "owner": self._owner}
            self._save_state(item_id, state)
        # A file upload needs the same confirmed-handoff marker as a recording.
        status, _ = self.http("PUT", f"{self.intake}/{item_id}/session",
                              body=str(state["session_id"]).encode(), headers=self.auth)
        if status != 200:
            return {"outcome": "retry", "session_id": state["session_id"], "error": f"handoff marker HTTP {status}"}
        status, _ = self.http("DELETE", f"{self.intake}/{item_id}", headers=self.auth)
        if status != 200:
            self.log(f"[intake] {item_id}: 서버에 저장했지만 클라우드 목록에서 빼지 못했습니다(HTTP {status})")
        return self._follow_up(item_id, state)

    def _tell_session(self, item_id: str, state: dict) -> bool:
        if state.get("told"):
            return True
        status, _ = self.http("PUT", f"{self.intake}/{item_id}/session", body=str(state["session_id"]).encode(), headers=self.auth)
        if status != 200:
            return False
        state["told"] = True
        self._save_state(item_id, state)
        return True

    def _post_json(self, path: str, body: dict) -> Tuple[int, dict]:
        status, raw = self.http("POST", self.backend + path, body=json.dumps(body).encode("utf-8"),
                                headers=self._headers({"Content-Type": "application/json"}))
        return status, _json(raw)

    def _fail(self, item_id: str, state: dict, error: str) -> dict:
        state.update(failed=True, error=error)
        self._save_state(item_id, state)
        self.log(f"[intake] {item_id}: {error}")
        return {"outcome": "failed", "session_id": state.get("session_id"), "error": error}

    def _relay(self, item_id: str, seal: Optional[dict]) -> dict:
        """녹음을 세션으로 이어 넣는다. 봉인 전이면 지금까지 온 조각만, 봉인됐으면 끝까지 넣고 마친다."""
        state = self._load_state(item_id)
        if state.get("failed"):
            self._refresh_failed(item_id, state)
            return {"outcome": "failed", "session_id": state.get("session_id"), "error": state.get("error")}
        if state.get("session_id") and not state.get("relaying"):
            if not self._tell_session(item_id, state):
                return {"outcome": "retry", "session_id": state["session_id"], "error": "handoff marker not accepted"}
            self.http("DELETE", f"{self.intake}/{item_id}", headers=self.auth)
            return self._follow_up(item_id, state)
        now = time.time()
        if seal is None and now - state.get("last_new_at", now) > QUIET_OPEN_SEC \
                and now - state.get("checked_at", 0) < QUIET_OPEN_CHECK_SEC:
            self._report_quiet(state, now)
            return {"outcome": "relaying", "session_id": state.get("session_id")}
        meta = seal.get("meta") if seal and isinstance(seal.get("meta"), dict) else {}
        if not state.get("session_id"):
            start = meta.get("start") if seal else None
            self._owner = str(seal.get("owner") or "") if seal else ""
            if not isinstance(start, dict):
                status, raw = self.http("GET", f"{self.intake}/{item_id}/start", headers=self.auth)
                start = _json(raw).get("start") if status == 200 else None
                self._owner = str(_json(raw).get("owner") or "")
                if not isinstance(start, dict):
                    # 기기가 시작 정보를 아직 못 보냈다. 봉인됐는데도 없으면 열 수 없다.
                    if seal:
                        return self._fail(item_id, {}, "녹음 시작 정보가 없습니다")
                    return {"outcome": "waiting"}
            key_owner, anonymous = self._owner, start.get("anonymous") is True
            if _other_account(start.get("device_principal"), key_owner):
                return self._fail(item_id, {}, OTHER_ACCOUNT_TEXT)
            if anonymous:
                self._owner = ANONYMOUS_OWNER
            fields = {k: v for k, v in start.items() if k in START_FIELDS}
            status, data = self._post_json("/api/meetings/start", {**fields, "relay": "cloud", "relay_item": item_id})
            if status != 200 or not data.get("session_id"):
                if _retryable(status):
                    return {"outcome": "retry", "error": f"/api/meetings/start HTTP {status}"}
                return self._fail(item_id, {}, f"/api/meetings/start HTTP {status}: {data.get('error') or ''}".strip())
            state = {"relaying": True, "recording": True, "session_id": data["session_id"], "mark": -1, "above": [], "excluded": [],
                     "last_new_at": now, "owner": self._owner,
                     **({"key_owner": key_owner} if anonymous else {})}
            self._save_state(item_id, state)
            self.log(f"[intake] {item_id}: 녹음을 세션 {state['session_id']}로 넣습니다")
        sid = state["session_id"]
        try:
            lost = _declared_loss(seal) if seal else set()
        except (ValueError, TypeError):
            return self._fail(item_id, state, "봉인 정보가 올바르지 않습니다")
        if lost:
            state["first_declared_loss"] = min(lost)
        self._tell_session(item_id, state)
        state["checked_at"] = now
        request_id = uuid.uuid4().hex
        status, raw = self.http(
            "GET", f"{self.intake}/{item_id}/parts?after={state['mark']}",
            headers={**self.auth, "X-RealMinute-Request-ID": request_id, "X-RealMinute-Partial-Listing": "1"},
        )
        listing = _json(raw) if status == 200 else {}
        listed = listing.get("parts")
        if not isinstance(listed, list):
            self._parts_failure_ids[item_id] = request_id
            self.log(json.dumps({
                "event": "intake_parts_failed", "request_id": request_id,
                "timestamp": datetime.now(timezone.utc).isoformat(), "status": status,
            }))
            return {"outcome": "retry", "session_id": sid, "error": f"parts HTTP {status}"}
        if failed_request_id := self._parts_failure_ids.pop(item_id, None):
            self.log(json.dumps({
                "event": "intake_parts_recovered", "request_id": request_id,
                "failed_request_id": failed_request_id,
                "timestamp": datetime.now(timezone.utc).isoformat(), "status": status,
                "listed_parts": len(listed),
            }))
        missing_status = listing.get("unavailable")
        unavailable = [name for name in ("pause", "mic_events")
                       if isinstance(missing_status, list) and name in missing_status]
        if unavailable:
            self.log(json.dumps({
                "event": "intake_parts_partial", "request_id": request_id, "unavailable": unavailable,
                "timestamp": datetime.now(timezone.utc).isoformat(), "status": status,
            }))
        if "pause" in unavailable:
            state["pause_unavailable"] = True
        else:
            state.pop("pause_unavailable", None)
            if isinstance(listing.get("paused"), bool):
                state["paused"] = listing["paused"]
            state.pop("relay_resume_id", None)
            if listing.get("paused") is False and isinstance(listing.get("relay_resume_id"), str):
                state["relay_resume_id"] = listing["relay_resume_id"]
        # 기기가 Worker에 주기적으로 남긴 마이크 사건 목록(#552). 봉인 전에 창이 닫혀도
        # 가져오기가 매 회차 relay-seen으로 전하므로 기록이 남는다(서버는 가장 긴 목록만 둔다).
        if isinstance(listing.get("mic_events"), list):
            state["mic_events"] = listing["mic_events"][:64]
        above = set(state.get("above") or [])
        receipts = {part["seq"]: part.get("received_before") for part in listed
                    if isinstance(part, dict) and type(part.get("seq")) is int}
        stop_meta = meta.get("stop") if isinstance(meta.get("stop"), dict) else {}
        wanted = list(receipts)
        wanted = sorted({seq for seq in wanted if isinstance(seq, int) and seq > state["mark"] and seq not in above})
        behind = len(wanted)  # 클라우드에 있지만 서버로 아직 못 옮긴 조각
        capped = len(wanted) > RELAY_PER_ROUND
        wanted = wanted[:RELAY_PER_ROUND]
        pool = self._get_pool()
        # 묶음이 되면 RELAY_FRAME_PARTS개씩, 낱개로 받는 중이면 한 개씩 나눠 함께 받는다.
        step = RELAY_FRAME_PARTS if time.time() >= self._batch_off_until else 1
        chunks = [wanted[i:i + step] for i in range(0, len(wanted), step)]
        futures = [pool.submit(self._fetch_chunk, item_id, chunk) for chunk in chunks]  # 받는 것은 함께
        received = []
        try:
            for chunk, future in zip(chunks, futures):  # 서버에 넣는 것은 번호 순서대로
                got, error = future.result()
                for seq in chunk:
                    if seq not in got:
                        self._report_quiet(state, now, behind, seal is not None)
                        return {"outcome": "retry", "session_id": sid, "error": error or f"part {seq} missing"}
                    target = f"{self.backend}/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq={seq}"
                    headers = self._headers({"Content-Type": "application/octet-stream"})
                    status, raw = self.http("POST", target, body=got[seq], headers=headers)
                    if status == 409 and _json(raw).get("block") == "finish-cutoff":
                        at = _finish_marker(_json(raw))
                        if not at:
                            return {"outcome": "retry", "session_id": sid, "error": "종료 시각 확인 대기"}
                        state["recording_finish_at"] = at
                        bound = _capture_bound(seq, receipts.get(seq), stop_meta, at)
                        if bound:
                            proof = urllib.parse.urlencode({"recording_finish_at": at, "captured_before": bound})
                            status, raw = self.http("POST", target + "&" + proof, body=got[seq], headers=headers)
                        if status == 409 and _json(raw).get("block") == "finish-cutoff":
                            self._save_state(item_id, state)
                            if not seal:
                                return {"outcome": "relaying", "session_id": sid}
                            return self._prepare_finish_handoff(item_id, state, stop_meta, held=True)
                    if status == 409 and _json(raw).get("block") == "session-completed":
                        state["excluded"] = sorted(set(state.get("excluded") or []) | {seq})  # 화면과 같다: 전사 범위 밖
                    elif _retryable(status):
                        return {"outcome": "retry", "session_id": sid, "error": f"/api/meetings/chunk HTTP {status}"}
                    elif status != 200:
                        return self._fail(item_id, state, f"조각 {seq}을 서버가 받지 않았습니다(HTTP {status}): "
                                                          f"{_json(raw).get('error') or ''}".strip())
                    else:
                        received.append(seq)
                    above.add(seq)
                    behind -= 1
                    _advance_mark_over_relayed_and_lost(state, above, lost)
                    state["last_new_at"] = now
                    self._save_state(item_id, state)
        finally:
            for future in futures:  # 실패로 멈췄으면 남은 받기는 버린다(다음 회차에 다시)
                future.cancel()
            if received:
                self.log(json.dumps({
                    "event": "intake_audio_received", "request_id": request_id,
                    "recording_ref": hashlib.sha256(item_id.encode()).hexdigest()[:16], "seqs": received,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }))
        sealed = seal is not None
        if seal is None or capped:  # 남은 조각은 다음 회차에(다른 녹음도 차례가 오게)
            self._save_state(item_id, state)
            self._report_quiet(state, now, max(0, behind), sealed)
            return {"outcome": "relaying", "session_id": sid}
        parts, produced = seal.get("parts"), meta.get("produced")
        after = meta.get("after")
        if not isinstance(parts, int) or not isinstance(produced, int) or after not in RECORDING_AFTER:
            return self._fail(item_id, state, "봉인 정보가 올바르지 않습니다")
        _advance_mark_over_relayed_and_lost(state, above, lost)
        self._save_state(item_id, state)
        if state["mark"] < parts - 1:
            return {"outcome": "retry", "session_id": sid, "error": f"조각 {state['mark'] + 1}번부터 아직 넣지 못했습니다"}
        self._report_quiet(state, now, 0, True)  # 다 옮겼다: 화면이 「옮기는 중」을 걷을 수 있게
        if state.get("recording_finish_at"):
            return self._prepare_finish_handoff(
                item_id, state, stop_meta, held=stop_meta.get("recording_finish_unverified") is True,
            )
        if after == "discard":
            steps = [{"path": "/api/meetings/discard", "body": {}}]
        else:
            stop = dict(meta.get("stop") or {}) if isinstance(meta.get("stop"), dict) else {}
            for name in WORKER_VERIFIED_LOSS_FIELDS:
                stop.pop(name, None)
            stop.update(duration_seconds=meta.get("duration_seconds"), chunk_produced=produced,
                        chunk_total=max(0, produced - len(state.get("excluded") or [])),
                        **{name: seal[name] for name in WORKER_VERIFIED_LOSS_FIELDS if name in seal})
            steps = [{"path": "/api/meetings/stop", "body": stop}]
            if after == "transcribe":
                minutes = dict(meta.get("transcribe") or {}) if isinstance(meta.get("transcribe"), dict) else {}
                steps.append({"path": "/api/meetings/transcribe", "body": {**minutes, "reuse_transcript": True}})
        state.update(relaying=False, steps=steps, next=0)
        self._save_state(item_id, state)
        if not self._tell_session(item_id, state):
            return {"outcome": "retry", "session_id": state["session_id"], "error": "handoff marker not accepted"}
        status, _ = self.http("DELETE", f"{self.intake}/{item_id}", headers=self.auth)
        if status != 200:
            self.log(f"[intake] {item_id}: 서버에 넣었지만 클라우드 목록에서 빼지 못했습니다(HTTP {status})")
        return self._follow_up(item_id, state)

    def _prepare_finish_handoff(self, item_id: str, state: dict, stop_meta: dict,
                                *, held: bool) -> dict:
        relayed_until = state["mark"] + 1
        limits = [relayed_until, *state.get("excluded", [])]
        if state.get("first_declared_loss") is not None:
            limits.append(state["first_declared_loss"])
        count = min(limits)
        held = held or count < relayed_until or bool(state.get("above"))
        body = {k: v for k, v in stop_meta.items() if k in _INPUT_FIELDS}
        body.update(chunk_produced=count, chunk_total=count, recording_finish_at=state["recording_finish_at"],
                    recording_finish_unverified=held)
        state.update(finish_handoff=True, held=held, relaying=False, next=0,
                     steps=[{"path": "/api/meetings/stop", "body": body}])
        self._save_state(item_id, state)
        return self._finish_handoff(item_id, state)

    def _finish_handoff(self, item_id: str, state: dict) -> dict:
        sid = state["session_id"]
        if state.get("failed"):
            return {"outcome": "failed", "session_id": sid, "error": state.get("error")}
        result = self._follow_up(item_id, state) if not state.get("done") else {"outcome": "done", "session_id": sid}
        if result["outcome"] != "done":
            return result
        if state.get("held"):
            return {"outcome": "held", "session_id": sid}
        if not self._tell_session(item_id, state):
            return {"outcome": "retry", "session_id": sid, "error": "handoff marker not accepted"}
        status, _ = self.http("DELETE", f"{self.intake}/{item_id}", headers=self.auth)
        if status != 200:
            return {"outcome": "retry", "session_id": sid, "error": f"cloud handoff HTTP {status}"}
        return result

    def _get_pool(self) -> ThreadPoolExecutor:
        if self._pool is None:  # 스레드를 회차마다 새로 만들지 않아야 스레드별 연결이 이어진다
            self._pool = ThreadPoolExecutor(max_workers=RELAY_PARALLEL)
        return self._pool

    def _fetch_chunk(self, item_id: str, seqs: List[int]) -> Tuple[Dict[int, bytes], str]:
        """원하는 번호(오름차순)의 조각을 {번호: 바이트}로 받는다. 묶음이 되면 한 번에, 아니면(옛 Worker·실패·빠진 조각)
        낱개로 받는다. 못 받은 번호는 결과에 없고, 이유를 함께 돌려준다."""
        got: Dict[int, bytes] = {}
        error = ""
        if time.time() >= self._batch_off_until:
            url = f"{self.intake}/{item_id}/parts-data?after={seqs[0] - 1}&max={len(seqs)}"
            status, raw = self.http("GET", url, headers=self.auth)
            frame = parse_frame(raw) if status == 200 else None
            if status in (404, 405) or (status == 200 and frame is None):
                # 묶음을 모르는 Worker(또는 묶음이 아닌 답). 한동안 낱개로 받고 나중에 다시 시험한다.
                self._batch_off_until = time.time() + BATCH_RETRY_SEC
                self.log(f"[intake] {item_id}: Worker가 조각 묶음을 지원하지 않아 낱개로 받습니다(HTTP {status})")
            elif frame:
                want = set(seqs)
                got = {seq: data for seq, data in frame.items() if seq in want}
            else:
                error = f"parts-data HTTP {status}"
        for seq in seqs:
            if seq in got:
                continue
            status, data = self.http("GET", f"{self.intake}/{item_id}/parts/{seq}", headers=self.auth)
            if status != 200:
                return got, f"part {seq} HTTP {status}"
            got[seq] = data
        return got, error

    def _report_quiet(self, state: dict, now: float, behind: Optional[int] = None,
                      sealed: Optional[bool] = None) -> None:
        """클라우드에 이 녹음의 새 조각이 없던 시간과 따라잡기 상태(behind_parts: 서버로 못 옮긴 조각 수,
        sealed: 기기가 마침을 눌렀는지)를 서버에 알린다. 서버는 quiet로 기기 끊김을 판정한다
        (서버 도착이 늦는 것은 가져오기가 밀린 것일 수 있다). 실패해도 다음 회차에 다시 알린다."""
        if not state.get("session_id"):
            return
        pause_known = not state.get("pause_unavailable")
        quiet = max(0.0, now - float(state.get("last_new_at", now))) if pause_known else 0.0
        body = {"session_id": state["session_id"], "quiet_sec": round(quiet, 1)}
        if behind is not None:
            body.update(behind_parts=int(behind), sealed=bool(sealed))
        if pause_known and isinstance(state.get("paused"), bool):
            body["paused"] = state["paused"]
        if pause_known and state.get("relay_resume_id") is not None:
            body["relay_resume_id"] = state["relay_resume_id"]
        if isinstance(state.get("mic_events"), list):
            body["mic_events"] = state["mic_events"]
        status, data = self._post_json("/api/meetings/relay-seen", body)
        if status == 200 and (at := _finish_marker(data)):
            state["recording_finish_at"] = at

    def _download(self, item_id: str, seal: dict) -> Tuple[Optional[BinaryIO], int, dict]:
        parts, size, sha = seal.get("parts"), seal.get("bytes"), seal.get("sha256")
        if not isinstance(parts, int) or not isinstance(size, int) or parts < 1:
            return None, 0, {"outcome": "failed", "error": "봉인 정보가 올바르지 않습니다"}
        for _try in range(DOWNLOAD_TRIES):
            digest = hashlib.sha256()
            fh = tempfile.TemporaryFile()
            try:
                part_error = None
                for seq in range(parts):
                    status, chunk = self.http("GET", f"{self.intake}/{item_id}/parts/{seq}", headers=self.auth)
                    if status != 200:
                        part_error = {"outcome": "retry", "error": f"part {seq} HTTP {status}"}
                        break
                    fh.write(chunk)
                    digest.update(chunk)
                if part_error is not None:
                    try:
                        fh.close()
                    except OSError:
                        pass
                    return None, 0, part_error
                if fh.tell() == size and (not sha or digest.hexdigest() == sha):
                    fh.seek(0)
                    return fh, size, {}
            except BaseException:
                try:
                    fh.close()
                except OSError:
                    pass
                raise
            try:
                fh.close()
            except OSError:
                pass
        return None, 0, {"outcome": "failed", "error": "내려받은 파일의 크기나 SHA-256이 봉인과 다릅니다"}

    def _file_session(self, seal: dict) -> Tuple[str, dict]:
        meta = seal["meta"]
        sid, ref = meta.get("session_id"), meta.get("item")
        if isinstance(sid, str) and SESSION_ID_RE.match(sid):
            return sid, {}
        if not isinstance(ref, str) or not ITEM_ID_RE.match(ref):
            return "", {"outcome": "failed", "error": "봉인 정보가 올바르지 않습니다"}
        target = self._load_state(ref)
        if target.get("session_id"):
            if str(seal.get("owner") or "") not in {str(target.get("owner") or ""), str(target.get("key_owner") or "")}:
                return "", {"outcome": "failed", "error": "다른 사람이 보낸 녹음에는 붙일 수 없습니다"}
            return str(target["session_id"]), {}
        if target.get("failed"):
            return "", {"outcome": "failed", "error": "붙일 녹음이 서버에 들어가지 못했습니다"}
        return "", {"outcome": "waiting", "error": "붙일 녹음의 회의가 아직 열리지 않았습니다"}

    def _put_file(self, item_id: str, seal: dict) -> dict:
        meta = seal["meta"]
        filename = meta.get("filename")
        if not isinstance(filename, str) or not filename.strip() or len(filename) > 200:
            return {"outcome": "failed", "error": "봉인 정보가 올바르지 않습니다"}
        sid, wait = self._file_session(seal)
        if wait:
            return wait
        fh, size, got = self._download(item_id, seal)
        if fh is None:
            return got
        try:
            path = FILE_KINDS[meta["kind"]]
            query = urllib.parse.urlencode({"session_id": sid, "filename": filename})
            mime = meta.get("mime_type") if isinstance(meta.get("mime_type"), str) else "application/octet-stream"
            status, raw = self.http("POST", f"{self.backend}{path}?{query}", body=fh,
                                    headers=self._headers({"Content-Type": mime, "Content-Length": str(size)}))
        finally:
            try:
                fh.close()
            except OSError:
                pass
        if status == 200:
            self.log(f"[intake] {item_id}: 세션 {sid}에 {meta['kind']}을 넣었습니다")
            return {"outcome": "uploaded", "session_id": sid}
        if _retryable(status):
            return {"outcome": "retry", "error": f"{path} HTTP {status}"}
        return {"outcome": "failed", "error": _json(raw).get("error") or f"서버가 받지 않았습니다(HTTP {status})"}

    def _upload(self, item_id: str, seal: dict) -> dict:
        meta = seal.get("meta") if isinstance(seal.get("meta"), dict) else {}
        query = meta.get("upload_query")
        if meta.get("kind") != "upload" or not isinstance(query, str):
            return {"outcome": "failed", "error": "봉인 정보가 올바르지 않습니다"}
        if _other_account(dict(urllib.parse.parse_qsl(query)).get("device_principal"), seal.get("owner")):
            return {"outcome": "failed", "error": OTHER_ACCOUNT_TEXT}
        fh, size, got = self._download(item_id, seal)
        if fh is None:
            return got
        try:
            query = clean_upload_query(query)
            mime = meta.get("mime_type") if isinstance(meta.get("mime_type"), str) else "application/octet-stream"
            status, raw = self.http("POST", f"{self.backend}/api/meetings/upload?{query}", body=fh,
                                    headers=self._headers({"Content-Type": mime, "Content-Length": str(size)}))
        finally:
            try:
                fh.close()
            except OSError:
                pass
        data = _json(raw)
        if status == 200 and data.get("session_id"):
            self.log(f"[intake] {item_id}: 세션 {data['session_id']}에 저장했습니다")
            return {"outcome": "uploaded", "session_id": data["session_id"]}
        if _retryable(status):
            return {"outcome": "retry", "error": f"upload HTTP {status}"}
        return {"outcome": "failed", "error": f"upload HTTP {status}: {data.get('error') or ''}".strip()}

    def _follow_up(self, item_id: str, state: dict) -> dict:
        steps = state.get("steps") or []
        while state.get("next", 0) < len(steps):
            step = steps[state["next"]]
            path = step.get("path") if isinstance(step, dict) else None
            body = step.get("body") if isinstance(step, dict) else None
            allowed = RECORDING_STEP_FIELDS if state.get("recording") else FOLLOW_UP_FIELDS
            if path not in allowed or not isinstance(body, dict):
                state.update(failed=True, error=f"허용하지 않는 단계: {path}")
                self._save_state(item_id, state)
                return {"outcome": "failed", "session_id": state["session_id"], "error": state["error"]}
            sent = {k: v for k, v in body.items() if k in allowed[path]}
            if path == "/api/meetings/transcribe":
                sent["consent_later"] = True
            status, raw = self.http(
                "POST", self.backend + path,
                body=json.dumps({**sent, "session_id": state["session_id"]}).encode("utf-8"),
                headers=self._headers({"Content-Type": "application/json"}))
            data = _json(raw)
            if (status == 409 and data.get("block") in ("finish-cutoff", "finish-pending")
                    and state.get("recording") and not state.get("finish_handoff")):
                if at := _finish_marker(data):
                    state["recording_finish_at"] = at
                    return self._prepare_finish_handoff(item_id, state, {}, held=False)
            if _retryable(status):
                return {"outcome": "retry", "session_id": state["session_id"], "error": f"{path} HTTP {status}"}
            if status >= 300:
                # 음성은 저장됐다. 남은 단계는 화면(지난 회의)에서 이어 간다.
                state.update(failed=True, error=f"{path} HTTP {status}: {_json(raw).get('error') or ''}".strip())
                self._save_state(item_id, state)
                self.log(f"[intake] {item_id}: {state['error']}")
                return {"outcome": "failed", "session_id": state["session_id"], "error": state["error"]}
            warnings = data.get("warnings")
            if isinstance(warnings, list) and warnings:
                # 화면과 같다: 입력이 덜 저장됐으면 회의록을 만들지 않고 멈춘다. 지난 회의에서 이어 간다.
                state.update(failed=True, error=f"{path}: 입력 {len(warnings)}건이 저장되지 않았습니다: "
                                               + " ".join(str(w) for w in warnings[:3]))
                self._save_state(item_id, state)
                self.log(f"[intake] {item_id}: {state['error']}")
                return {"outcome": "failed", "session_id": state["session_id"], "error": state["error"]}
            state["next"] = state.get("next", 0) + 1
            self._save_state(item_id, state)
        state["done"] = True
        self._save_state(item_id, state)
        return {"outcome": "done", "session_id": state["session_id"]}


class Alerts:
    """가져오기 결과 중 사람이 봐야 할 것만 한 번씩 알린다.

    실패는 처음 볼 때 한 번, 다시 시도는 RETRY_ALERT_SEC 넘게 이어질 때 한 번 알린다. 다시 시도하던 항목이
    끝나면(목록에서 빠지거나 done) 「풀림」을 한 번 알린다. 알림에는 항목 번호·세션·오류만 싣는다(회의 내용 없음).
    """

    def __init__(self, send: Callable[[str], None], retry_alert_sec: float = RETRY_ALERT_SEC,
                 clock: Callable[[], float] = time.time):
        self.send = send
        self.retry_alert_sec = retry_alert_sec
        self.clock = clock
        self.retry_since: Dict[str, float] = {}
        self.told_retry: set = set()
        self.told_failed: set = set()

    def see(self, results: List[dict]) -> None:
        now = self.clock()
        lines = []
        retrying = set()
        for r in results:
            rid, outcome = str(r.get("id") or ""), r.get("outcome")
            where = f" (서버 세션 {r['session_id']})" if r.get("session_id") else ""
            if outcome == "failed" and rid not in self.told_failed:
                self.told_failed.add(rid)
                lines.append(f"- 실패 {rid}{where}: {r.get('error') or ''}".rstrip())
            elif outcome == "retry":
                retrying.add(rid)
                since = self.retry_since.setdefault(rid, now)
                if now - since >= self.retry_alert_sec and rid not in self.told_retry:
                    self.told_retry.add(rid)
                    lines.append(f"- {int((now - since) // 60)}분째 다시 시도 중 {rid}{where}: {r.get('error') or ''}".rstrip())
        for rid in list(self.retry_since):
            if rid not in retrying:
                del self.retry_since[rid]
                if rid in self.told_retry:
                    self.told_retry.discard(rid)
                    lines.append(f"- 풀림 {rid}")
        if lines:
            self.send("[회의록 클라우드 접수] 확인이 필요합니다\n" + "\n".join(lines))


def run_notify_cmd(cmd: str) -> Callable[[str], None]:
    """알림 글을 표준 입력으로 받는 명령(예: 텔레그램 발송기). 실패해도 가져오기는 계속한다."""
    def send(text: str) -> None:
        print(text, file=sys.stderr, flush=True)
        try:
            subprocess.run([cmd], input=text, text=True, timeout=60, check=False, capture_output=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[intake] 알림 발송 실패: {type(exc).__name__}", file=sys.stderr, flush=True)
    return send


_HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_HEADER_VALUE_RE = re.compile(r"[ -~]+")


def read_header_file(path: str) -> Dict[str, str]:
    from realminute.context import default_data_home

    real = Path(os.path.realpath(path))
    home = default_data_home()
    try:
        # 글자 비교는 대소문자를 구분하지 않는 디스크에서 새므로 같은 폴더인지로 판정한다.
        if home.exists() and any(os.path.samefile(parent, home) for parent in real.parents):
            raise ValueError("자료 폴더 밖에 둔 파일이어야 합니다.")
        # O_NONBLOCK: FIFO를 열며 멈추지 않는다.
        with os.fdopen(os.open(real, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("일반 파일이 아닙니다.")
            if os.name != "nt" and info.st_mode & 0o077:
                raise ValueError("소유자만 읽을 수 있어야 합니다(chmod 600).")
            raw = stream.read()
    except OSError:
        raise ValueError("파일을 읽을 수 없습니다.") from None
    headers: Dict[str, str] = {}
    seen = set()
    for number, line in enumerate(raw.split(b"\n"), 1):
        line = line.strip()
        if not line or line.startswith(b"#"):
            continue
        name, colon, value = (part.strip() for part in line.decode("latin-1").partition(":"))
        if not colon or not _HEADER_NAME_RE.fullmatch(name) or not _HEADER_VALUE_RE.fullmatch(value):
            raise ValueError(f"{number}번째 줄이 'Name: value' 형식이 아니거나 쓸 수 없는 문자가 있습니다.")
        if name.lower() in seen:
            raise ValueError(f"{number}번째 줄의 헤더 이름이 겹칩니다.")
        seen.add(name.lower())
        headers[name] = value
    if not headers:
        raise ValueError("헤더가 하나도 없습니다.")
    return headers


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m realminute.intake")
    sub = parser.add_subparsers(dest="cmd", required=True)
    pull = sub.add_parser("pull", help="클라우드 접수의 봉인된 녹음을 이 서버로 가져온다")
    pull.add_argument("--backend", required=True, help="회의 서버 API 주소(예: http://127.0.0.1:8877)")
    pull.add_argument("--state-dir", default="", help="진행 기록 폴더(기본: 데이터 폴더/intake-pull)")
    pull.add_argument("--header", action="append", default=[], help="서버에 함께 보낼 헤더 'Name: value'")
    pull.add_argument("--header-file", default="",
                      help="'Name: value'를 한 줄에 하나씩 적은 파일(권한 600, 자료 폴더 밖). 비밀값은 여기에 둔다")
    pull.add_argument("--interval", type=float, default=0, help="초 단위 반복 간격. 0이면 한 번만")
    pull.add_argument("--owner-header", default="", help="녹음한 사람(클라우드가 확인한 이메일)을 넘길 헤더 이름")
    pull.add_argument("--notify-cmd", default="", help="실패·오래 이어지는 다시 시도를 알릴 명령(글은 표준 입력)")
    restore = sub.add_parser("restore", help="클라우드에 쌓인 조각을 원래 음성 파일로 되돌린다")
    restore.add_argument("ref", help="회의 세션 번호 또는 접수 id")
    restore.add_argument("--out", required=True, help="저장할 파일 경로")
    revoke = sub.add_parser("revoke-key", help="표준 입력으로 받은 접수 열쇠를 폐기한다(열쇠는 출력하지 않음)")
    args = parser.parse_args(argv)

    cfg = intake_config()
    if not cfg["url"] or not cfg["pull_token"]:
        print("MINUTES_INTAKE_URL과 MINUTES_INTAKE_PULL_TOKEN을 설정하세요.", file=sys.stderr)
        return 2
    if args.cmd == "revoke-key":
        key = sys.stdin.read(4097).strip()
        if not key or len(key) > 4096:
            print("표준 입력으로 접수 열쇠 하나를 전달하세요.", file=sys.stderr)
            return 2
        status, _ = Http()("POST", cfg["url"].rstrip("/") + "/intake/v1/pull/revoke-key",
                           body=json.dumps({"key": key}).encode(),
                           headers={"Authorization": "Bearer " + cfg["pull_token"], "Content-Type": "application/json"})
        if status != 200:
            print(f"열쇠 폐기 실패: HTTP {status}", file=sys.stderr)
            return 1
        print("접수 열쇠를 폐기했습니다.")
        return 0
    if args.cmd == "restore":
        try:
            print(json.dumps(Puller(cfg["url"], cfg["pull_token"], "", Path(".")).restore(args.ref, Path(args.out))))
        except (ValueError, OSError) as exc:
            print(f"복원 실패: {exc}", file=sys.stderr)
            return 1
        return 0
    headers = {}
    for item in args.header:
        name, _, value = item.partition(":")
        if name.strip() and value.strip():
            headers[name.strip()] = value.strip()
    if args.header_file:
        try:
            from_file = read_header_file(args.header_file)
            if {name.lower() for name in headers} & {name.lower() for name in from_file}:
                raise ValueError("--header와 같은 이름의 헤더가 있습니다.")
        except ValueError as exc:
            print(f"--header-file: {exc}", file=sys.stderr)
            return 2
        headers.update(from_file)
    if args.state_dir:
        state_dir = Path(args.state_dir)
    else:
        from realminute.context import default_data_home
        state_dir = default_data_home() / "intake-pull"
    puller = Puller(cfg["url"], cfg["pull_token"], args.backend, state_dir, backend_headers=headers,
                    owner_header=args.owner_header)
    alerts = Alerts(run_notify_cmd(args.notify_cmd)) if args.notify_cmd else None
    last: Dict[str, str] = {}
    while True:
        results = puller.pull_once()
        for result in results:
            # 같은 상태를 매 회차 되풀이해 적지 않는다(짧은 간격으로 돌 때 기록이 넘치지 않게).
            line = f"{result.get('outcome')} {result.get('error') or ''}".strip()
            if result.get("outcome") != "done" and last.get(result["id"]) != line:
                print(f"[intake] {result['id']}: {line}", file=sys.stderr, flush=True)
            last[result["id"]] = line
        if alerts:
            alerts.see(results)
        if args.interval <= 0:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
