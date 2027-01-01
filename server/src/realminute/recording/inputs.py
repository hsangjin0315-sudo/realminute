"""Optional meeting inputs: memos, participants, attachments, extra paths, trash and the inputs bundle."""
from __future__ import annotations

import datetime
import functools
import hashlib
import json
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple

from ..fields import is_finite_number
from ..fileio import atomic_write_bytes, read_session_bytes, read_session_text, require_session_folders
from ..job import is_user_edit_record
from ..job import sha256_text
from ..meeting_info import PARTICIPANTS_PLANNED
from ..minutes_header import ROSTER_ITEM, is_non_attendee_field, participant_lines, roster_evidence, roster_items
from .backup_merge import WORKDIR_PREFIX as _MERGE_WORKDIR_PREFIX
from typing import TYPE_CHECKING
from .config import log
from .transcribing import transcribe_failure_next_step

if TYPE_CHECKING:
    from .session import RecordingSession

# ==============================================================================
# 선택 자료 접수 검증 (결함 1·4): 포털·녹음 서버 공통 — 모두 선택, 필수화 금지
# ==============================================================================
MEMO_TEXT_MAX = 20000
PLANNED_PARTICIPANTS_NOTICE = (
    "지난 회의에서 복사한 예정 명단이다. 오늘 참석 여부는 확인되지 않았다.",
    "머리글 참석자 목록에는 전사·메모로 참석이 확인된 사람만 쓴다. 확인된 사람이 없으면 `- 참석자:` 줄만 두고 하위 목록은 비운다.",
    "참석이 확인되면 확인된 명단을 info_update.json의 participants_text에도 쓴다. 명단이 그대로 맞아도 쓴다.",
    "",
)
EXTRA_PATHS_MAX_ITEMS = 20
EXTRA_PATH_MAX_LEN = 500
ATTACHMENT_IDS_MAX = 10
ATTACHMENT_MAX_BYTES = 512 * 1024 * 1024
# 첨부 합계 상한(계획 2026-09-16 v1): 세션당 첨부 전체 1GB.
ATTACHMENT_TOTAL_MAX_BYTES = 1024 * 1024 * 1024
# 스트리밍 청크(계획 2026-09-16 v1): 서버 메모리 사용량을 이 크기로 고정한다.
ATTACHMENT_STREAM_CHUNK = 1024 * 1024
# Filesystems commonly limit filename components to 255 bytes (NAME_MAX).
# Reserve space for the staging UUID suffix and duplicate-name numbering.
ATTACHMENT_FILENAME_BYTES_MAX = 200
SPEAKER_MAPPING_MAX = 2000

# 시간 메모 블록(데스크톱 개편 2026-09-15): 첫 입력 시각 고정 줄 블록.
# 기존 memo_text·시간 없는 원문과 병존한다. 블록이 있으면 스킬용 읽기 자료를
# 파생한다. 원문을 덮어쓰거나 화자 확정값으로 바꾸지 않는다.
MEMO_BLOCKS_MAX = 500
MEMO_BLOCK_TEXT_MAX = 5000
MEMO_BLOCKS_TEXT_TOTAL_MAX = 20000
MEMO_BLOCK_ID_RE = re.compile(r"^[\w\-.]{1,64}$")
# 시간 출처: recording(녹음 경과) playback(재생 위치) manual(사용자 지정)
# pre(녹음 전) post(녹음 후) none(시간 없음·업로드 등 연결 불가)
MEMO_BLOCK_SOURCES = frozenset({"recording", "playback", "manual", "pre", "post", "none"})
LEGACY_DELIVERY_KEYS = ("delivery_dest", "delivery")
# 지난 회의 상태 필터(데스크톱 개편 §9): 전체|진행 중|답변 필요|작성 완료|문제 발생.
# "deleted"는 휴지통 전용 조회 값이다 — session_status_bucket()은 이 값을
# 돌려주지 않는다(휴지통 세션은 SessionManager.sessions에 없음).
SESSION_STATUS_BUCKETS = ("active", "awaiting", "done", "failed", "deleted")

# 참석자 입력(선택, 2차 개편 §9.1): "기관: 이름 직급, 이름 직급" 한 줄 한 기관.
# 스킬 1a 기본 정보로 그대로 전달할 뿐, 연결부가 실명을 확정·매핑하지 않는다.
PARTICIPANTS_TEXT_MAX = 2000

# 삭제(휴지통 이동)·복원(2차 개편 §8) 보관 기간(일). sweeper가 이 기간이 지난
# 휴지통 항목만 영구 삭제한다. 사용자 설정화는 하지 않는다.
TRASH_RETENTION_DAYS = 30
CLOUD_ERASE_FILE = "_cloud_erase.json"
# restore_session의 이동·되돌림과 sweeper의 기한 확인·삭제를 직렬화한다.
# 없으면 sweeper가 복원 도중 사라진 폴더를 "읽을 수 없음"으로 보고 대체 기한으로
# 만료 처리해, 되돌아온 원본을 지울 수 있다(#95).
_TRASH_LOCK = threading.RLock()


RESTORE_RETENTION_FILE = "restore_retention.json"


def _under_trash_lock(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _TRASH_LOCK:
            return fn(*args, **kwargs)
    return wrapper

# 휴지통 폴더명 접미의 삭제 시각(__YYYYMMDDTHHMMSS, delete_session이 붙인다).
_TRASH_DIR_TS_RE = re.compile(r"__(\d{8}T\d{6})(?:-\d+)?$")


_TRASH_SUFFIX_RE = re.compile(r"^(.*__\d{8}T\d{6})-(\d+)$")


def _trash_order_key(name: str) -> tuple[str, int]:
    """휴지통 폴더명 정렬 키: 같은 초 삭제의 `-N` 접미사를 숫자 순서로 둔다.

    접미사 없는 첫 삭제가 가장 먼저, `-1`, `-2`, … 순이다. 사전식 정렬은
    `-9`를 `-10`보다 뒤에 둬 복원이 한 세대 낡은 회의를 살린다(#629).
    """
    m = _TRASH_SUFFIX_RE.match(name)
    if m:
        return (m.group(1), int(m.group(2)))
    return (name, -1)


_TRASH_ENTRY_SUFFIX_RE = re.compile(r"^\d{8}T\d{6}(?:-\d+)?$")


def _trash_candidates_for(trash_root: Path, session_id: str) -> List[Path]:
    prefix = f"{session_id}__"
    try:
        children = list(trash_root.iterdir())
    except OSError:
        return []
    found = [
        d for d in children
        if d.is_dir() and d.name.startswith(prefix)
        and _TRASH_ENTRY_SUFFIX_RE.match(d.name[len(prefix):]) is not None
    ]
    found.sort(key=lambda d: _trash_order_key(d.name))
    return found


def _trash_deletion_time(trash_entry: Path) -> Optional[datetime.datetime]:
    """폴더명에서 삭제 시각을 읽는다(#95). 없거나 깨지면 None(보수적 유지)."""
    m = _TRASH_DIR_TS_RE.search(trash_entry.name)
    if not m:
        return None
    try:
        return datetime.datetime.strptime(m.group(1), "%Y%m%dT%H%M%S")
    except ValueError:
        return None

# 중단된 업로드 staging 파일(.part / .part.tmp) 보관 기간(초). 시작 때와
# 주기 정리 때 이보다 오래된 것만 지운다 — 진행 중 업로드를 건드리지 않기 위함 (#37).
ORPHAN_UPLOAD_TEMP_MAX_AGE_SEC = 24 * 3600
# 따로 치워 둔 메모 기록(collab/memo-<stamp>.jsonl) 보관 기간(초). 30일이
# 지나면 자동으로 정리한다. 현재 메모와 30일 안의 기록은 건드리지 않는다.
MEMO_ARCHIVE_MAX_AGE_SEC = 30 * 24 * 3600
SUPERSEDED_MAX_AGE_SEC = 30 * 24 * 3600

# New staging files live outside attachments (#37); every file committed to
# attachments/ is a completed upload regardless of its name (#196).
ATTACHMENT_STAGING_DIR_NAME = ".attachment-staging"
_ATTACHMENT_STAGE_RE = re.compile(r"^\..+\.[0-9a-fA-F]{32}\.part$")
_MEMO_ARCHIVE_RE = re.compile(r"^memo-(\d{8})-(\d{6})-.+\.jsonl$")


def _is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _memo_archive_set_aside_time(name: str) -> Optional[float]:
    m = _MEMO_ARCHIVE_RE.match(name)
    if m is None:
        return None
    try:
        return datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _sweep_session_dirs(base_dir: Path) -> List[Path]:
    try:
        top_dirs = [p for p in Path(base_dir).iterdir() if p.is_dir() and not _is_symlink(p)]
    except OSError:
        return []
    session_dirs: List[Path] = []
    for top in top_dirs:
        if top.name == "_trash":
            try:
                session_dirs.extend(p for p in top.iterdir() if p.is_dir() and not _is_symlink(p))
            except OSError:
                continue
        elif top.name == "_jobs":
            continue
        else:
            session_dirs.append(top)
    return session_dirs


def sweep_orphan_upload_temps(base_dir: Path,
                              max_age_sec: float = ORPHAN_UPLOAD_TEMP_MAX_AGE_SEC) -> int:
    """Remove expired crash-debris temp files and return the number removed.

    Besides the attachment stages and chunks/*.part.tmp, this covers the other
    temp files the server itself can leave on a crash: chunks/assembly.json.tmp,
    the ledger upload_keys.json.tmp at the recordings root, and atomic-write
    leftovers (*.tmp, e.g. memo_blocks.json.<rand>.tmp) in the session, inputs,
    chunks and collab directories. Files in inputs/attachments are never swept:
    old stages and completed uploads can have identical names. Fresh files and
    completed chunk parts are preserved. Files that cannot be inspected or
    removed are skipped.
    """
    removed = 0
    now = time.time()
    base = Path(base_dir)
    session_dirs = _sweep_session_dirs(base)
    targets: List[Path] = []
    seen: set = set()
    for s_dir in session_dirs:
        if _is_symlink(s_dir):
            continue
        for probe_dir, pattern_dir, suffix in (
            (s_dir / "inputs", s_dir / "inputs" / ATTACHMENT_STAGING_DIR_NAME, ".part"),
            (s_dir / "chunks", s_dir / "chunks", ".part.tmp"),
        ):
            if _is_symlink(probe_dir) or _is_symlink(pattern_dir):
                continue
            try:
                children = list(pattern_dir.iterdir())
            except OSError:
                continue
            for child in children:
                if _is_symlink(child) or not child.is_file():
                    continue
                if suffix == ".part":
                    if _ATTACHMENT_STAGE_RE.match(child.name) is None:
                        continue
                elif not child.name.endswith(suffix):
                    continue
                if str(child) not in seen:
                    seen.add(str(child))
                    targets.append(child)
    try:
        ledger_tmp = base / "upload_keys.json.tmp"
        if not _is_symlink(ledger_tmp) and ledger_tmp.is_file() and str(ledger_tmp) not in seen:
            seen.add(str(ledger_tmp))
            targets.append(ledger_tmp)
    except OSError:
        pass
    for s_dir in session_dirs:
        if _is_symlink(s_dir):
            continue
        for sub in ("", "inputs", "chunks", "collab"):
            probe = s_dir if not sub else s_dir / sub
            if _is_symlink(probe):
                continue
            try:
                children = list(probe.iterdir())
            except OSError:
                continue
            for child in children:
                if _is_symlink(child) or not child.is_file() or not child.name.endswith(".tmp"):
                    continue
                if str(child) not in seen:
                    seen.add(str(child))
                    targets.append(child)
    for target in targets:
        try:
            if _is_symlink(target):
                continue
            if now - target.stat().st_mtime <= max_age_sec:
                continue
            target.unlink()
        except OSError:
            continue
        removed += 1
    log.info("orphan upload temp sweep: removed %d file(s)", removed)
    return removed


def _sweep_private_folders(base_dir: Path, max_age_sec: float) -> int:
    removed = 0
    for child in Path(base_dir).glob(".ax-*"):
        try:
            if (_is_symlink(child) or not child.is_dir()
                    or time.time() - child.stat().st_mtime <= max_age_sec):
                continue
            shutil.rmtree(child)
        except OSError:
            continue
        removed += 1
    return removed


def sweep_merge_workdirs(base_dir: Path,
                         max_age_sec: float = ORPHAN_UPLOAD_TEMP_MAX_AGE_SEC,
                         private_max_age_sec: float = ORPHAN_UPLOAD_TEMP_MAX_AGE_SEC) -> int:
    removed = _sweep_private_folders(base_dir, private_max_age_sec)
    now = time.time()
    for s_dir in _sweep_session_dirs(base_dir):
        if _is_symlink(s_dir):
            continue
        try:
            children = list(s_dir.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.name.startswith(_MERGE_WORKDIR_PREFIX):
                continue
            if _is_symlink(child):
                continue
            try:
                if now - child.stat().st_mtime <= max_age_sec:
                    continue
            except OSError:
                continue
            try:
                if child.is_dir():
                    shutil.rmtree(child)
                elif child.is_file():
                    child.unlink()
                else:
                    continue
            except OSError:
                continue
            removed += 1
    if removed:
        log.info("merge workdir sweep: removed %d directories", removed)
    return removed


def sweep_stale_memo_archives(base_dir: Path,
                              max_age_sec: float = MEMO_ARCHIVE_MAX_AGE_SEC) -> int:
    """Remove set-aside memo room logs older than 30 days.

    The live collab/memo.jsonl log and archives from the last 30 days are preserved.
    """
    removed = 0
    now = time.time()
    for s_dir in _sweep_session_dirs(base_dir):
        if _is_symlink(s_dir):
            continue
        collab = s_dir / "collab"
        if _is_symlink(collab):
            continue
        try:
            children = list(collab.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if _is_symlink(child) or not child.is_file() or not child.name.startswith("memo-") \
                        or not child.name.endswith(".jsonl"):
                    continue
                set_aside = _memo_archive_set_aside_time(child.name)
                if set_aside is None or now - set_aside <= max_age_sec:
                    continue
                if now - child.stat().st_mtime <= max_age_sec:
                    continue
                child.unlink()
            except OSError:
                continue
            removed += 1
    if removed:
        log.info("memo archive sweep: removed %d file(s)", removed)
    return removed


def sweep_superseded_archives(base_dir: Path,
                              max_age_sec: float = SUPERSEDED_MAX_AGE_SEC) -> int:
    """Remove superseded pre-memo-only archives older than 30 days."""
    removed = 0
    now = time.time()
    for s_dir in _sweep_session_dirs(base_dir):
        if _is_symlink(s_dir):
            continue
        archive_root = s_dir / "superseded"
        if _is_symlink(archive_root):
            continue
        try:
            entries = [p for p in archive_root.iterdir()]
        except OSError:
            continue
        for stale in entries:
            try:
                if _is_symlink(stale):
                    continue
                if not stale.is_dir() and not stale.is_file():
                    continue
                if now - stale.stat().st_mtime <= max_age_sec:
                    continue
                if stale.is_dir():
                    shutil.rmtree(stale)
                else:
                    stale.unlink()
            except OSError:
                continue
            removed += 1
    if removed:
        log.info("superseded sweep: removed %d archive(s)", removed)
    return removed


def _valid_replaces(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {"id", "was"} \
        and isinstance(value["id"], str) and bool(MEMO_BLOCK_ID_RE.match(value["id"])) \
        and isinstance(value["was"], list) and len(value["was"]) <= 2 \
        and all(isinstance(text, str) and len(text) <= MEMO_BLOCK_TEXT_MAX for text in value["was"])


def clean_memo_blocks(value: Any) -> Tuple[Optional[List[Dict[str, Any]]], bool]:
    """시간 메모 블록 목록 검증. (blocks|None, ok). 없으면 (None, True).

    각 블록: {id(필수), text, clock_ts(실제 시계, ISO), audio_sec(오디오 위치,
    없을 수 있음), source(시간 출처), updated_ts(수정 시각)}.
    text 원문은 verbatim 보존(검증만 하고 다듬지 않는다).
    고친 줄은 replaces {id, was[]}로 옛 줄의 id와 서버가 가졌을 글을 함께 싣는다(memo_lines.merge_outside).
    """
    if value in (None, ""):
        return None, True
    if not isinstance(value, list) or len(value) > MEMO_BLOCKS_MAX:
        return None, False
    cleaned: List[Dict[str, Any]] = []
    total = 0
    for item in value:
        if not isinstance(item, dict):
            return None, False
        bid = item.get("id")
        if not isinstance(bid, str) or not MEMO_BLOCK_ID_RE.match(bid):
            return None, False
        text = item.get("text", "")
        if not isinstance(text, str) or len(text) > MEMO_BLOCK_TEXT_MAX:
            return None, False
        total += len(text)
        if total > MEMO_BLOCKS_TEXT_TOTAL_MAX:
            return None, False
        clock_ts = item.get("clock_ts", "")
        if clock_ts is None:
            clock_ts = ""
        if not isinstance(clock_ts, str) or len(clock_ts) > 64:
            return None, False
        audio_sec = item.get("audio_sec")
        if audio_sec is not None:
            if not is_finite_number(audio_sec) or not 0 <= audio_sec <= 86400:
                return None, False
            audio_sec = float(audio_sec)
        source = item.get("source", "none")
        if source is None:
            source = "none"
        if not isinstance(source, str) or source not in MEMO_BLOCK_SOURCES:
            return None, False
        updated_ts = item.get("updated_ts", "")
        if updated_ts is None:
            updated_ts = ""
        if not isinstance(updated_ts, str) or len(updated_ts) > 64:
            return None, False
        replaces = item.get("replaces")
        if replaces is not None and not _valid_replaces(replaces):
            return None, False
        cleaned.append({
            **({"replaces": replaces} if replaces else {}),
            "id": bid,
            "text": text,
            "clock_ts": clock_ts.strip(),
            "audio_sec": audio_sec,
            "source": source,
            "updated_ts": updated_ts.strip(),
        })
    return (cleaned if cleaned else None), True


def format_memo_block_label(block: Dict[str, Any]) -> str:
    """메모 블록의 시간 표시. 녹음 시작을 0으로 한 HH:MM:SS, 없으면 상태 표기."""
    source = block.get("source", "none")
    if source == "pre":
        return "회의 전"
    if source == "post":
        return "회의 후"
    audio_sec = block.get("audio_sec")
    if audio_sec is None:
        return "시간 없음"
    try:
        total = max(0, int(float(audio_sec)))
    except (TypeError, ValueError):
        return "시간 없음"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _clean_optional_text(value: Any, limit: int) -> Tuple[Optional[str], bool]:
    if value in (None, ""):
        return None, True
    if not isinstance(value, str) or len(value) > limit:
        return None, False
    text = value.strip()
    return (text if text else None), True


def clean_optional_memo(value: Any) -> Tuple[Optional[str], bool]:
    """선택 메모 텍스트 검증. (memo_text|None, ok). 없으면 (None, True)."""
    return _clean_optional_text(value, MEMO_TEXT_MAX)


def clean_speaker_mapping(value: Any) -> Tuple[Optional[str], bool]:
    """화자 매핑 힌트 검증. (mapping|None, ok). 없으면 (None, True)."""
    return _clean_optional_text(value, SPEAKER_MAPPING_MAX)


def clean_participants_text(value: Any) -> Tuple[Optional[str], bool]:
    """회의 정보 참석자(선택) 입력 검증. (text|None, ok). 없으면 (None, True).

    형식은 한 줄 한 기관 "기관: 이름 직급, 이름 직급"이며, 형식 검증은 여기서
    하지 않는다(저장·전달만). 파싱은 색인 계산 시점에 한다(§9.1).
    """
    return _clean_optional_text(value, PARTICIPANTS_TEXT_MAX)


_PARTICIPANT_LINE_RE = re.compile(r"^([^:：]+)[:：]\s*(.+)$")


def parse_participant_line(raw: str) -> Dict[str, Any]:
    """`기관: 이름 직급, 이름 직급` 한 줄을 파싱한다 (§9.1).

    형식을 벗어나면 org에 원문을 그대로 보존하고 names는 빈 목록으로 둔다
    (검색에서 제외되지 않게 raw는 항상 보존).
    """
    raw = str(raw or "").strip()
    m = _PARTICIPANT_LINE_RE.match(raw)
    if not m:
        return {"org": raw, "names": [], "raw": raw}
    org = m.group(1).strip()
    names_part = m.group(2).strip()
    names = [n.strip() for n in re.split(r"[,、，]", names_part) if n.strip()]
    return {"org": org, "names": names, "raw": raw}


def parse_participants_from_text(text: str) -> List[Dict[str, Any]]:
    """회의 정보 `참석자(선택)` 입력(한 줄 한 기관)을 파싱한다 (§9.1)."""
    result: List[Dict[str, Any]] = []
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        result.append(parse_participant_line(line))
    return result


def authoring_transcript(bundle_path: Path) -> str:
    base = read_session_text(bundle_path, encoding="utf-8").partition(INPUTS_SECTION_MARKER)[0]
    for heading in ("\n## [상세 전사 세그먼트]\n", "\n## [전사 출력]\n"):
        _, found, said = ("\n" + base).rpartition(heading)
        if found:
            return said.strip()
    return base.strip()


def _transcript_attendees(session: Any) -> frozenset[str]:
    try:
        bundle = session.bundle_path
        stat = bundle.lstat()
        key = (bundle, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        cached = getattr(session, "_transcript_attendees_cache", None)
        if cached and cached[0] == key:
            return cached[1]
        entries = roster_evidence(authoring_transcript(bundle), attending_only=True)
        session._transcript_attendees_cache = (key, entries)
        return entries
    except (AttributeError, OSError, ValueError):
        return frozenset()


def _memo_attendees(session: Any) -> frozenset[str]:
    parts = []
    try:
        parts.append(read_session_text(session.memo_raw_path, encoding="utf-8"))
    except (AttributeError, OSError, ValueError):
        pass
    try:
        blocks = json.loads(read_session_text(session.memo_blocks_path, encoding="utf-8"))
        if isinstance(blocks, list):
            parts.extend(str(item.get("text", "")) for item in blocks if isinstance(item, dict))
    except (AttributeError, OSError, ValueError):
        pass
    return roster_evidence("\n".join(parts), attending_only=True)


def roster_signature(items):
    raw = "".join(item["raw"] + "\n" for item in items)
    return {"roster_rows": len(items), "roster_sha256": sha256_text(raw)}


def saved_roster(session_dir: Path, text: str, version: Optional[int] = None, *, for_index=False):
    try:
        folder = session_dir / "minutes"
        index = json.loads(read_session_text(folder / "index.json"))
        number = int(version if version is not None else index.get("current_version"))
        record = next((r for r in index.get("versions", []) if r.get("version") == number), {})
        digest = sha256_text(text)
        if record.get("sha256") == digest:
            result = verified_roster(text, record.get("roster_sha256"))
            if result is not None:
                return result
        meta = json.loads(read_session_text(folder / f"v{number}" / "meta.json"))
        if meta.get("version") == number and meta.get("sha256") == digest:
            rows = verified_roster(text, meta.get("roster_sha256"))
            if (rows is None and for_index and record.get("sha256") == digest
                    and record.get("stage") == meta.get("stage") == "review_pending"
                    and "roster_sha256" not in record and "roster_sha256" not in meta):
                section = [line for line in (_lines_after_attendee_heading(text) or []) if line.strip()]
                if len(section) == 1:
                    return [item for _, item in roster_items(section, 0, 1, legacy_index=True)] or None
            return rows
    except (AttributeError, OSError, ValueError, TypeError):
        pass
    return None


def verified_roster(text: str, signature):
    if not isinstance(signature, str) or len(signature) != 64:
        return None
    result = []
    digest = hashlib.sha256()
    if digest.hexdigest() == signature:
        return result
    for line in _lines_after_attendee_heading(text) or []:
        if not line.strip():
            continue
        match = ROSTER_ITEM.match(line)
        if not match:
            break
        raw = match.group(1).strip()
        digest.update((raw + "\n").encode("utf-8"))
        result.append(parse_participant_line(raw))
        if digest.hexdigest() == signature:
            return result
    return None


def _lines_after_attendee_heading(text: str) -> Optional[List[str]]:
    lines = str(text or "").splitlines()
    section_start = None
    for i, ln in enumerate(lines):
        if ln.strip() == "## 회의 개요":
            section_start = i + 1
            break
    if section_start is None:
        return None
    section_end = len(lines)
    for i in range(section_start, len(lines)):
        if lines[i].startswith("## "):
            section_end = i
            break
    section = lines[section_start:section_end]
    attendee_idx = None
    for i, ln in enumerate(section):
        if re.match(r"^-\s*참석자\s*:\s*$", ln.strip()):
            attendee_idx = i
            break
    if attendee_idx is None:
        return None
    return section[attendee_idx + 1:]


def _roster_prefix(text: str) -> Optional[List[str]]:
    lines = _lines_after_attendee_heading(text)
    if lines is None:
        return None
    prefix = []
    for line in lines:
        if not line.strip():
            continue
        item = re.match(r"^[ \t]*-[ \t]+(\S.*)$", line)
        if item and is_non_attendee_field(item.group(1)):
            break
        prefix.append(line.rstrip())
    return prefix


def same_roster_tail(base: str, original: int, body: str, edited: int) -> bool:
    before = _roster_prefix(base)
    after = _roster_prefix(body)
    return (before is not None and after is not None and original <= len(before) and edited <= len(after)
            and before[original:] == after[edited:])


def edited_roster(session_dir: Path, base: str, version: int, body: str, requested: Optional[str] = None):
    def bullets(text):
        result = []
        for line in _roster_prefix(text) or []:
            match = ROSTER_ITEM.match(line)
            if not match:
                break
            result.append(match.group(1).strip())
        return result

    rows = saved_roster(session_dir, base, version)
    if rows is None:
        return None
    prior = [item["raw"] for item in rows]
    original = bullets(base)
    current = bullets(body)
    if current == original:
        return prior
    common = 0
    while common < min(len(prior), len(current)) and prior[common] == current[common]:
        common += 1
    if requested is not None:
        replacement = [line.removeprefix("- ") for line in participant_lines(requested)]
        if len(replacement) > common and current[:len(replacement)] == replacement:
            return replacement
        return prior[:common]

    def boundary_key(raw):
        row = parse_participant_line(raw)
        return row["org"], [name.split()[1:] for name in row["names"]]

    outside = original[len(prior):]
    end = len(current)
    if outside:
        first_non_roster = outside[0]
        if common and any(roster_items([f"  - {first_non_roster}"], 0, 1)):
            return prior[:common]
        boundary = boundary_key(first_non_roster)
        end = next((i for i in range(common, len(current)) if boundary_key(current[i]) == boundary), common)
    section = [f"  - {row}" for row in current[:end]]
    known = {"- " + row for row in prior}
    return [item["raw"] for _, item in roster_items(section, 0, end, known)]


def parse_participants_from_minutes(text: str, *, confirmed: str = "", session: Any = None,
                                    role_entries=frozenset(), for_index=True) -> List[Dict[str, Any]]:
    section = _lines_after_attendee_heading(text)
    if not section:
        return []
    known = set(participant_lines(confirmed))
    lookup = None
    if session is not None:
        saved = saved_roster(session.session_dir, text, for_index=for_index)
        if saved is not None:
            return saved
        role_entries = _memo_attendees(session)
        lookup = lambda: _transcript_attendees(session)
    return [item for _, item in roster_items(section, 0, len(section), known, role_entries, lookup)]


def normalize_project_key(project: Optional[str]) -> str:
    """사업명을 색인·필터 비교용 키로 정규화한다: 공백 정리 + 소문자화."""
    text = re.sub(r"\s+", " ", str(project or "").strip())
    return text.lower()


def clean_extra_paths(value: Any) -> Tuple[Optional[List[str]], bool]:
    """선택 로컬 경로 목록 검증. (paths|None, ok). 없으면 (None, True)."""
    if value in (None, ""):
        return None, True
    if not isinstance(value, list) or len(value) > EXTRA_PATHS_MAX_ITEMS:
        return None, False
    cleaned: List[str] = []
    for item in value:
        if not isinstance(item, str):
            return None, False
        text = item.strip()
        if not text:
            continue
        if len(text) > EXTRA_PATH_MAX_LEN:
            return None, False
        cleaned.append(text)
    return (cleaned if cleaned else None), True


def clean_attachment_ids(value: Any) -> Tuple[Optional[List[str]], bool]:
    """선택 첨부 참조 검증. (ids|None, ok). 없으면 (None, True)."""
    if value in (None, ""):
        return None, True
    if not isinstance(value, list) or len(value) > ATTACHMENT_IDS_MAX:
        return None, False
    cleaned = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 260:
            return None, False
        cleaned.append(item.strip())
    return (cleaned if cleaned else None), True


def resolve_attachment_id(session: RecordingSession, attachment_id: str) -> Optional[Path]:
    """첨부 참조를 세션 첨부 디렉터리 안의 실경로로 해석. 벗어나면 None."""
    try:
        base = session.attachments_dir.resolve()
    except OSError:
        return None
    candidate = (session.attachments_dir / Path(attachment_id).name).resolve()
    try:
        if not candidate.is_relative_to(base) or not candidate.is_file():
            return None
    except OSError:
        return None
    return candidate


def missing_attachment_conflict(session, attachment_ids, acknowledged):
    """Only explicit acknowledgement of these exact missing IDs permits omission."""
    acknowledged, valid = clean_attachment_ids(acknowledged)
    if not valid or set(acknowledged or []) - set(attachment_ids or []):
        return {"ok": False, "status": 400, "error": "제외 확인한 첨부 목록이 올바르지 않습니다."}
    missing = [aid for aid in attachment_ids or [] if resolve_attachment_id(session, aid) is None]
    unseen = [aid for aid in missing if aid not in (acknowledged or [])]
    if unseen:
        return {"ok": False, "status": 409, "block": "missing-attachments",
                "error": "선택한 참고 파일 일부가 삭제되었거나 읽을 수 없습니다. 제외할 파일을 확인해 주세요.",
                "missing_attachments": [{"id": aid, "name": Path(aid).name} for aid in unseen]}
    return None


def store_optional_inputs(
    session: RecordingSession,
    memo_text: Optional[str] = None,
    attachment_ids: Optional[List[str]] = None,
    extra_paths: Optional[List[str]] = None,
    extra_paths_note: str = "",
    speaker_mapping: Optional[str] = None,
    participants_text: Optional[str] = None,
) -> Dict[str, Any]:
    """선택 자료 원본을 세션 inputs/에 바이트 그대로 저장한다.

    저장만 하고 의미 판단은 하지 않는다. 저장된 실제 경로를 돌려준다.
    attachment_ids는 이미 저장된 첨부(attachment 엔드포인트 경유)를 가리킨다.
    participants_text(참석자, §9.1)도 원문 그대로 저장하고 색인 파생에만 쓰인다
    (실명 확정·화자 매핑 아님).
    """
    stored: Dict[str, Any] = {}
    if memo_text:
        stored["memo_raw"] = str(session.save_memo_raw(memo_text))
    if speaker_mapping:
        stored["speaker_mapping"] = str(session.save_speaker_mapping(speaker_mapping))
    if participants_text:
        stored["participants_raw"] = str(session.save_participants_text(participants_text))
    resolved = []
    for aid in attachment_ids or []:
        path = resolve_attachment_id(session, aid)
        if path is not None:
            resolved.append(str(path))
    if resolved:
        stored["attachments"] = resolved
    if extra_paths:
        stored["extra_paths"] = str(session.save_extra_paths(extra_paths, extra_paths_note))
    return stored


# append_chat_message는 realminute.job에서 import한다(잠금·경로 검사 포함, 단일 정의).

INPUTS_SECTION_MARKER = "<!-- ax:session-inputs -->"


MEMO_ONLY_BUNDLE = """# 회의 입력 (메모만으로 작성)

> 이 회의는 녹음 파일에 처음부터 끝까지 소리가 없어 전사가 없습니다(녹음한 PC의 마이크가 소리를 받지 못함).
> 회의록은 아래 메모·참석자·참고 자료만으로 작성하고, 회의록 첫머리에 「녹음 없음 — 메모 기반 작성」이라고 밝히세요.
> 메모에 없는 발언·결정·수치·이름을 만들어 넣지 마세요. 메모로 알 수 없는 것은 비워 두거나 「메모에 없음」으로 적으세요.

## 전사

(없음 — 녹음에 소리가 없음)
"""


def _memo_only_bundle_text(reason: str) -> str:
    """Describe the missing transcript without inferring silence from missing text."""
    if reason == "silent_audio":
        return MEMO_ONLY_BUNDLE
    return """# 회의 입력 (메모만으로 작성)

> 이 회의는 사용할 수 있는 전사 내용이 없습니다. 녹음의 소리 유무나 마이크 상태는 이 사실만으로 알 수 없습니다.
> 회의록은 아래 메모·참석자·참고 자료만으로 작성하고, 회의록 첫머리에 「전사 없음 — 메모 기반 작성」이라고 밝히세요.
> 메모에 없는 발언·결정·수치·이름을 만들어 넣지 마세요. 메모로 알 수 없는 것은 비워 두거나 「메모에 없음」으로 적으세요.

## 전사

(없음 — 사용할 수 있는 전사 내용이 없음)
"""


def session_has_memo_inputs(session: RecordingSession) -> bool:
    """메모만으로 쓸 거리가 있는지: 메모 블록·자유 메모·참석자·첨부 가운데 하나라도 내용이 있으면 True."""
    try:
        blocks = json.loads(read_session_text(session.memo_blocks_path, encoding="utf-8"))
        if isinstance(blocks, list) and any(
                isinstance(b, dict) and str(b.get("text") or "").strip() for b in blocks):
            return True
    except (OSError, ValueError):
        pass
    for path in (session.memo_raw_path, session.participants_raw_path):
        try:
            if read_session_text(path, encoding="utf-8").strip():
                return True
        except (OSError, UnicodeDecodeError):
            pass
    try:
        return bool(session.list_attachments())
    except Exception:
        return False


def prepare_memo_only_bundle(
    session: RecordingSession, *, reason: str = "silent_audio",
) -> Optional[Path]:
    """Archive the previous transcript and write memo-only inputs with the actual reason.

    옮긴 폴더를 돌려준다(옮길 것이 없으면 None). 지우지 않는다 — 무엇이 지어졌는지 뒤에서 확인할 수 있게.
    """
    moved_to: Optional[Path] = None
    transcript_json = session.session_dir / "transcription_bundle.json"
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    for src in (transcript_json, session.bundle_path):
        if src.is_file():
            if moved_to is None:
                archive_root = session.session_dir / "superseded"
                require_session_folders(archive_root / "entry", create=True)
                archive_root.mkdir(parents=True, exist_ok=True)
                # Reserve a fresh directory even after a partial move or same-second retry.
                moved_to = Path(tempfile.mkdtemp(prefix=f"{stamp}_", dir=archive_root))
            src.replace(moved_to / src.name)
    atomic_write_bytes(transcript_json, json.dumps(
        {"metadata": {"memo_only": True, "reason": reason}, "segments": [], "notes": [],
         "context": [], "custom_vocabulary_count": 0}, ensure_ascii=False).encode("utf-8"))
    atomic_write_bytes(session.bundle_path, _memo_only_bundle_text(reason).encode("utf-8"))
    return moved_to


def begin_memo_only(session: RecordingSession, *, silent: bool) -> str:
    reason = "silent_audio" if silent else "transcript_low"
    prepare_memo_only_bundle(session, reason=reason)
    session.last_transcript_receipt = {"mode": "memo_only", "reason": reason,
                                       "at": datetime.datetime.now().isoformat()}
    session.transcript_ack = {}
    session._save_metadata()
    return reason


def transcript_bundle_is_memo_only(session: RecordingSession) -> bool:
    """전사 없이 메모만으로 다시 쓴 번들이면 True. 판독 실패는 False(차단 쪽으로)."""
    try:
        data = json.loads(
            read_session_text(Path(session.session_dir) / "transcription_bundle.json", encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    meta = data.get("metadata")
    return bool(isinstance(meta, dict) and meta.get("memo_only"))


def _completed_memo_only_replacement(
    session: RecordingSession, result: Dict[str, Any],
) -> Optional[int]:
    """Verify the job's replacement bytes and any subsequent user-edit lineage."""
    if (result.get("memo_only_used") is not True
            or result.get("review_stage") != "review_pending"
            or result.get("validation_errors")
            or not transcript_bundle_is_memo_only(session)):
        return None
    try:
        source = int(result["minutes_version"])
        if (source <= int(result["authoring_base_version"])
                or source not in (result.get("minutes_versions") or [])):
            return None
        minutes_dir = session.session_dir / "minutes"
        index = json.loads(read_session_text(minutes_dir / "index.json", encoding="utf-8"))
        records = {int(r["version"]): r for r in (index.get("versions") or [])
                   if isinstance(r, dict)}
        source_record = records[source]
        if (source_record.get("stage") != "review_pending"
                or source_record.get("validation_errors")
                or source_record.get("sha256") != result.get("minutes_sha256")):
            return None
        # Current may have moved while questions were pending; the job's source
        # remains the completion proof. Only validated edits descending from it pass.
        version = int(session.minutes_current_version)
        while True:
            record = records[version]
            text = read_session_text(minutes_dir / f"v{version}" / "minutes.md", encoding="utf-8")
            if record.get("validation_errors") or sha256_text(text) != record.get("sha256"):
                return None
            if version == source:
                return source
            if not is_user_edit_record(record) or record.get("stage") != "user_edited":
                return None
            parent = int(record["base_version"])
            edit_trace = (record.get("trace") or {}).get("user_edit") or {}
            if (not source <= parent < version
                    or edit_trace.get("base_version") != parent
                    or edit_trace.get("base_sha256") != records[parent].get("sha256")):
                return None
            version = parent
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None


def silent_legacy_bundle_error(
    session: RecordingSession, base_version: Optional[int] = None,
) -> Optional[str]:
    """무음 녹음의 낡은 전사를 쓸 수 없으면 안내문, 메모-only 재작성 뒤면 None.

    면제는 번들 표식이 아니라 성공 등록 provenance에 묶는다: 표식은 작성 전에
    이미 서므로 실패·중단된 재작성 뒤에도 남아 있다. 성공한 메모-only 판본이
    있고 실제 수정 기준이 그 판본 이후일 때만 None이다.
    """
    silent = bool((getattr(session, "audio_check", {}) or {}).get("silent"))
    if not silent:
        return None
    blocked = ("이전 전사를 수정 바탕으로 쓸 수 없습니다. "
               + transcribe_failure_next_step("silent"))
    if not transcript_bundle_is_memo_only(session):
        return blocked
    try:
        rebuilt = int(getattr(session, "memo_only_rebuilt_version", None))
    except (TypeError, ValueError):
        rebuilt = None
    if rebuilt is None:
        return blocked
    base = base_version
    if base is None:
        base = getattr(session, "minutes_current_version", None)
    try:
        base = int(base) if base is not None else None
    except (TypeError, ValueError):
        base = None
    if base is None or base < rebuilt:
        return blocked
    return None


def _transcript_bundle_data(raw: bytes | str) -> Optional[Dict[str, Any]]:
    """Read a complete reconstruction source; never silently drop bad segments."""
    try:
        data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    segments = data.get("segments")
    if not isinstance(segments, list):
        return None
    for seg in segments:
        if not isinstance(seg, dict) or not isinstance(seg.get("text"), str):
            return None
        if any(not isinstance(seg.get(key, default), str) for key, default in (
                ("speaker", "spk_1"), ("start", "00:00:00"), ("end", "00:00:00"))):
            return None
        notes = seg.get("matched_notes", [])
        if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
            return None
    return data


def _transcript_segment_lines(segments: List[Dict[str, Any]]) -> List[str]:
    """Match format_meeting_input_markdown, including the notes inside turns."""
    lines: List[str] = []
    for seg in segments:
        lines.append(
            f"**[{seg.get('speaker', 'spk_1')}] "
            f"{seg.get('start', '00:00:00')} ~ {seg.get('end', '00:00:00')}**")
        for note in seg.get("matched_notes", []):
            lines.append(f"> 📌 *실시간 메모*: {note}")
        lines.extend([seg["text"], ""])
    return lines


def _transcript_base_is_torn(base: str, segments: List[Dict[str, Any]]) -> bool:
    """Compare the complete, ordered turns only inside the transcript section."""
    _, marker, transcript = ("\n" + base).rpartition("\n## [상세 전사 세그먼트]\n")
    return (not marker
            or transcript.strip() != "\n".join(_transcript_segment_lines(segments)).strip())


def _rebuild_transcript_base(segments: List[Dict[str, Any]]) -> str:
    """Rebuild the transcript base from the JSON sidecar, in the segment shape
    the transcribe pipeline writes. The caller appends inputs on top."""
    lines = ["# 회의 원시 전사록 및 통합 컨텍스트", "", "## [상세 전사 세그먼트]", ""]
    lines.extend(_transcript_segment_lines(segments))
    return "\n".join(lines)


def _verified_or_rebuilt_bundle_base(session: RecordingSession, base: str) -> Optional[str]:
    """Return a verified base or its reconstruction, refusing unavailable sources."""
    if not base.strip():
        return None
    try:
        data = _transcript_bundle_data(read_session_text(session.session_dir / "transcription_bundle.json", encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if data is None:
        return None
    segments = data["segments"]
    meta = data.get("metadata")
    if isinstance(meta, dict) and meta.get("memo_only") is True:
        return _memo_only_bundle_text(meta.get("reason", "")) if not segments else None
    if _transcript_base_is_torn(base, segments):
        return _rebuild_transcript_base(segments)
    return base


def session_inputs_bundle_is_complete(session: RecordingSession) -> bool:
    """Check the bytes authoring will read, including after a failed refresh."""
    try:
        base = read_session_text(session.bundle_path, encoding="utf-8").split(INPUTS_SECTION_MARKER)[0]
        verified = _verified_or_rebuilt_bundle_base(session, base)
        return verified is not None and base.rstrip() == verified.rstrip()
    except (OSError, UnicodeDecodeError):
        return False


def refresh_session_inputs_bundle(
    session: RecordingSession, *, participants_snapshot: Optional[Dict[str, str]] = None,
) -> bool:
    """세션 inputs/ 선택 자료를 입력 번들에 반영한다 (결함 1·2).

    메모 원문·첨부 목록·경로 지정을 번들末尾 섹션으로 덧붙인다. 기존 섹션은
    마커 기준으로 교체하므로 반복 호출해도 중복되지 않는다. 전사 재사용 시에도
    새 메모·자료가 작성 입력에 전달된다 (전사 재실행 없음, 결함 6).
    선택 자료가 하나도 없으면 예전에 덧붙인 파생 절을 걷어내고 True를,
    걷을 것이 없으면 번들을 건드리지 않고 False를 돌려준다 (#100: 마지막
    화자 대응을 지웠는데 옛 절이 남으면 작성 입력이 지운 실명을 쓴다).
    찢긴 번들은 바탕(base)으로 쓰지 않는다. transcription_bundle.json으로
    전사 전체를 확인하거나 복원하며, 근거를 읽을 수 없으면 False를 돌려준다 (#691).
    """
    bundled_participants = {"text": "", "status": session.participants_status or ""}
    try:
        has_memo = session.memo_raw_path.is_file()
        has_mapping = session.speaker_mapping_path.is_file()
        has_blocks = session.memo_blocks_path.is_file()
        attachments = session.list_attachments()
        has_paths = session.extra_paths_path.is_file()
        has_participants = session.participants_raw_path.is_file()
        bundle_text = read_session_text(session.bundle_path, encoding="utf-8")
        if not bundle_text.strip():
            # A torn (truncated) bundle is never a valid base: refuse to
            # rebuild inputs on top of it and report no change.
            return False
        rebuilt_base: Optional[str] = None
        original_base = bundle_text.split(INPUTS_SECTION_MARKER)[0]
        verified_base = _verified_or_rebuilt_bundle_base(session, original_base)
        if verified_base is None:
            return False
        if verified_base.rstrip() != original_base.rstrip():
            rebuilt_base = verified_base
        if not (has_memo or has_mapping or has_blocks or attachments or has_paths
                or has_participants):
            if INPUTS_SECTION_MARKER not in bundle_text and rebuilt_base is None:
                if participants_snapshot is not None:
                    participants_snapshot.update(bundled_participants)
                return False
            if rebuilt_base is not None:
                base = rebuilt_base.rstrip() + "\n"
            else:
                base = bundle_text.split(INPUTS_SECTION_MARKER)[0].rstrip() + "\n"
            base = base.replace("- **타임스탬프 메모**:", "- **notes.txt 시간 매핑**:")
            try:
                atomic_write_bytes(session.bundle_path, base.encode("utf-8"))
            except OSError:
                return False
            if participants_snapshot is not None:
                participants_snapshot.update(bundled_participants)
            return True
    except (OSError, UnicodeDecodeError):
        return False
    if rebuilt_base is not None:
        base = rebuilt_base.rstrip() + "\n"
    else:
        base = bundle_text.split(INPUTS_SECTION_MARKER)[0].rstrip() + "\n"
    # notes.txt 매핑 건수와 화면 메모 블록 건수는 서로 다른 입력이다.
    base = base.replace("- **타임스탬프 메모**:", "- **notes.txt 시간 매핑**:")
    parts = ["", INPUTS_SECTION_MARKER, "", "## [세션 선택 자료]", ""]
    if has_memo:
        try:
            memo = read_session_text(session.memo_raw_path, encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            memo = ""
        if memo.strip():
            parts.extend([
                "### 자유 메모 원문 (`inputs/memo_raw.txt`)",
                "",
                memo.rstrip(),
                "",
            ])
    if has_blocks:
        try:
            blocks = json.loads(read_session_text(session.memo_blocks_path, encoding="utf-8"))
        except (OSError, ValueError):
            blocks = []
        lines = []
        block_count = 0
        if isinstance(blocks, list):
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                text = str(b.get("text", "")).rstrip()
                if not text:
                    continue
                block_count += 1
                label = format_memo_block_label(b)
                first, *rest = text.split("\n")
                lines.append(f"- [{label}] {first}")
                lines.extend(f"  {ln}" for ln in rest)
        if lines:
            parts.extend([
                f"### 녹음 중 입력한 시간 메모 {block_count}건 (`inputs/memo_blocks.json` 파생 읽기 자료)",
                "",
                "시각은 메모 첫 입력 시점이다. 발언 시점과 같다는 보장이 없으므로",
                "전사 구간 연결은 참고 근거로만 취급한다.",
                "",
                *lines,
                "",
            ])
    if has_mapping:
        try:
            mapping = read_session_text(session.speaker_mapping_path, encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            mapping = ""
        if mapping.strip():
            parts.extend([
                "### 화자 매핑 힌트 (`inputs/speaker_mapping_raw.txt`)",
                "",
                mapping.rstrip(),
                "",
            ])
            # #100: 원문 힌트만으로는 작성 모델이 `spk_N`을 실명으로 바꾸지
            # 않는다. 파싱된 대응표를 같은 자리에 함께 넣어 본문에 실명을 쓰게 한다.
            try:
                from ..speaker_names import (
                    load_speaker_mapping,
                    speaker_candidates_from_participants,
                    speaker_mapping_clause,
                )
                from ..transcribe import normalize_speaker_label as _normalize_spk
                resolved = load_speaker_mapping(session)
                candidates: List[str] = []
                if has_participants:
                    try:
                        candidates = speaker_candidates_from_participants(
                            read_session_text(session.participants_raw_path, encoding="utf-8"))
                    except (OSError, UnicodeDecodeError):
                        candidates = []
                unmapped: List[str] = []
                try:
                    bundle_data = json.loads(
                        read_session_text(session.session_dir / "transcription_bundle.json", encoding="utf-8"))
                    seen = []
                    for seg in bundle_data.get("segments") or []:
                        if isinstance(seg, dict) and isinstance(seg.get("speaker"), str):
                            label = _normalize_spk(seg["speaker"]).lower()
                            if label not in seen:
                                seen.append(label)
                    unmapped = [l for l in seen if l not in resolved][:64]
                except (OSError, ValueError):
                    unmapped = []
                clause = speaker_mapping_clause(resolved, candidates, unmapped)
                if clause:
                    parts.extend([
                        "### 화자 이름 대응 (`spk_N` → 실명)",
                        "",
                        clause,
                        "",
                    ])
            except Exception:
                pass
    if has_participants:
        try:
            raw = read_session_bytes(session.participants_raw_path).decode("utf-8")
            bundled_participants["text"] = raw
            participants = raw.replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeDecodeError):
            bundled_participants = None
            participants = ""
        if participants.strip():
            parts.extend([
                "### 참석자 (`inputs/participants_raw.txt`)",
                "",
                *(PLANNED_PARTICIPANTS_NOTICE if session.participants_status == PARTICIPANTS_PLANNED else ()),
                participants.rstrip(),
                "",
            ])
    if attachments:
        parts.extend(["### 참고 첨부 파일", ""])
        parts.extend(f"- `{rel}`" for rel in attachments)
        parts.append("")
    if has_paths:
        try:
            extra = read_session_text(session.extra_paths_path, encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            extra = ""
        if extra.strip():
            parts.extend([
                "### 로컬 경로 지정 (`inputs/extra_paths.json`)",
                "",
                "```json",
                extra.rstrip(),
                "```",
                "",
            ])
    try:
        atomic_write_bytes(session.bundle_path, (base + "\n".join(parts)).encode("utf-8"))
    except OSError:
        return False
    if participants_snapshot is not None and bundled_participants is not None:
        participants_snapshot.update(bundled_participants)
    return True
