from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any, Dict, NamedTuple, Optional, Tuple

from .fileio import read_session_text
from .minutes_artifacts import MinutesArtifacts, artifact_text

SHARE_BRIEF_RAW_FILE = "share_brief.txt"
SHARE_BRIEF_FILE = "share_brief.json"
SHARE_BRIEF_MAX_CHARS = 2000
SHARE_BRIEF_MAX_BYTES = 16384
SHARE_BRIEF_SOURCES = ("ai", "manual")


class ResponseShareBrief(NamedTuple):
    version: int
    minutes_sha256: str
    text: str


def clean_share_brief(value: Any) -> Optional[str]:
    if value is None:
        return ""
    if not isinstance(value, str) or "\x00" in value:
        return None
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(normalized) > SHARE_BRIEF_MAX_CHARS:
        return None
    return normalized


def share_brief_clause(target_version: int, session_dir: Optional[Path] = None) -> str:
    if session_dir is not None:
        try:
            prefix = f"{Path(session_dir).resolve()}/"
        except OSError:
            prefix = f"{session_dir}/"
    else:
        prefix = ""
    return (
        "\n짧은 공유문 작성(별도 파일):\n"
        f"같은 작업에서 공유 미리보기용 짧은 공유문을 {prefix}minutes/v{target_version}/{SHARE_BRIEF_RAW_FILE}에 따로 저장하라. "
        "확정된 결정과 보류·미확인 사항을 구분해 적고, 담당자와 기한은 전사·메모·첨부에 명시된 것만 포함하라. "
        "근거 없는 담당자·기한·합의를 만들지 마라. "
        f"공유문은 회의록 본문(minutes.md)이나 외부제출형(v{target_version}-e.md)에 섞지 마라. "
        "공유할 내용이 없거나 근거가 부족하면 이 파일을 만들지 마라.\n"
    )


def build_share_brief_record(
    version: int,
    source_sha256: str,
    source: str,
    brief: str,
    updated_at: Optional[str] = None,
) -> Dict[str, Any]:
    if source not in SHARE_BRIEF_SOURCES:
        raise ValueError("invalid share brief source")
    return {
        "version": int(version),
        "source_sha256": str(source_sha256),
        "source": source,
        "brief": brief,
        "updated_at": updated_at or datetime.datetime.now().isoformat(),
    }


def _is_manual(saved: bytes) -> bool:
    try:
        data = json.loads(saved)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("source") == "manual"


def harvest_share_brief(
    artifacts: MinutesArtifacts,
    parts: Tuple[str, ...],
    version: int,
    source_sha256: str,
    *,
    response_text: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    saved = artifacts.read(parts, SHARE_BRIEF_FILE, optional=True, limit=SHARE_BRIEF_MAX_BYTES + 1)
    if saved is not None and _is_manual(saved):
        return None
    if response_text is None:
        raw = artifacts.read(parts, SHARE_BRIEF_RAW_FILE, optional=True, limit=SHARE_BRIEF_MAX_BYTES + 1)
        if raw is None or len(raw) > SHARE_BRIEF_MAX_BYTES:
            return None
        try:
            response_text = artifact_text(raw)
        except UnicodeDecodeError:
            return None
    cleaned = clean_share_brief(response_text)
    if not cleaned:
        return None
    record = build_share_brief_record(version, source_sha256, "ai", cleaned)
    payload = json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8")
    artifacts.write(parts, SHARE_BRIEF_FILE, payload)
    return record


def _read_share_brief_record(version_dir: Path) -> Optional[Dict[str, Any]]:
    path = Path(version_dir) / SHARE_BRIEF_FILE
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > SHARE_BRIEF_MAX_BYTES:
            return None
        data = json.loads(read_session_text(path, encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    source = data.get("source")
    brief = clean_share_brief(data.get("brief"))
    if source not in SHARE_BRIEF_SOURCES or brief is None:
        return None
    return {
        "version": data.get("version"),
        "source_sha256": str(data.get("source_sha256") or ""),
        "source": source,
        "brief": brief,
        "updated_at": data.get("updated_at") if isinstance(data.get("updated_at"), str) else None,
    }


def read_share_brief_state(version_dir: Path, version: int, minutes_sha256: str) -> Dict[str, Any]:
    record = _read_share_brief_record(version_dir)
    if record is None or not record["brief"]:
        return {
            "status": "missing",
            "source": "none",
            "stale": False,
            "brief": "",
            "version": int(version),
            "source_sha256": str(minutes_sha256),
            "updated_at": None,
        }
    try:
        rec_version = int(record["version"])
    except (TypeError, ValueError):
        rec_version = -1
    if rec_version != int(version) or record["source_sha256"] != str(minutes_sha256):
        return {
            "status": "stale",
            "source": record["source"],
            "stale": True,
            "brief": "",
            "version": int(version),
            "source_sha256": str(minutes_sha256),
            "updated_at": record["updated_at"],
        }
    return {
        "status": "ready",
        "source": record["source"],
        "stale": False,
        "brief": record["brief"],
        "version": int(version),
        "source_sha256": str(minutes_sha256),
        "updated_at": record["updated_at"],
    }


def save_manual_share_brief(
    session_dir: Path,
    version: int,
    minutes_sha256: str,
    brief: str,
) -> Dict[str, Any]:
    cleaned = clean_share_brief(brief)
    if cleaned is None:
        raise ValueError("공유문이 너무 길거나 올바르지 않습니다.")
    parts = ("minutes", f"v{int(version)}")
    record = build_share_brief_record(int(version), str(minutes_sha256), "manual", cleaned)
    payload = json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8")
    with MinutesArtifacts(session_dir) as artifacts:
        artifacts.directory(parts)
        artifacts.write(parts, SHARE_BRIEF_FILE, payload)
        artifacts.commit()
    if not cleaned:
        return {
            "status": "missing",
            "source": "none",
            "stale": False,
            "brief": "",
            "version": int(version),
            "source_sha256": str(minutes_sha256),
            "updated_at": record["updated_at"],
        }
    return {
        "status": "ready",
        "source": "manual",
        "stale": False,
        "brief": cleaned,
        "version": int(version),
        "source_sha256": str(minutes_sha256),
        "updated_at": record["updated_at"],
    }
