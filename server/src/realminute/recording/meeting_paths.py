"""Recording folders, canonical meeting paths, project lists and the weekly-plan input."""
from __future__ import annotations

import datetime
import re
import time
from pathlib import Path
from typing import Any
from typing import Dict
from typing import List
from typing import Optional

from .. import access
from .. import context as minutes_context
from . import config as _host_config
from .config import canonical_layer_root, log
from .audio import clean_recording_issues
from ..fileio import write_session_text

# 만료 대기 스위프 간격 (휴지통 정리용). 답변 대기 자동 재개는 2026-09-17
# pass-through 전환으로 삭제 — 연결부가 답변을 지어내지 않는다.
AWAITING_SWEEP_INTERVAL_SEC = 1800
# 소리 검사 첫 훑기는 서버가 뜬 뒤 이만큼 기다렸다 한다(시작을 막지 않게). 이후는 30분 주기 정리에 붙는다.
AUDIO_CHECK_START_DELAY_SEC = 30
SILENT_AUDIO_CHAT = ("이 녹음 파일에는 처음부터 끝까지 소리가 없습니다. 녹음한 PC의 마이크가 소리를 받지 못했습니다. "
                     "이 회의의 전사와 회의록은 실제 대화가 아니라 지어낸 내용일 수 있습니다.")


def format_bytes(size: int) -> str:
    """바이트 크기를 사람이 읽기 쉬운 단위(B, KB, MB)로 변환."""
    if size < 1024:
        return f"{size} B"
    elif size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    else:
        return f"{size / (1024 * 1024):.2f} MB"


def sanitize_filename(name: str) -> str:
    """파일명으로 안전한 문자열 생성."""
    s = re.sub(r"[^\w\s\-\.]", "", name, flags=re.UNICODE)
    s = re.sub(r"\s+", "_", s.strip())
    return s or "meeting"


# ==============================================================================
# Phase 2-C Canonical Paths & Pipeline Integration
# ==============================================================================

def resolve_canonical_meeting_paths(
    title: str,
    project: Optional[str] = None,
    created_at: Optional[datetime.datetime] = None,
    workspace_root: Optional[Path] = None,
    project_id: Optional[str] = None,
) -> Dict[str, Path]:
    """회의록 원시 입력 번들(raw) 및 공식 회의록(wiki)의 정본 경로를 계산합니다(호스트 정본 층 루트 기준)."""
    if workspace_root is None:
        workspace_root = _host_config.repo_root()
    if isinstance(created_at, (datetime.datetime, datetime.date)):
        date_prefix = created_at.strftime("%y%m%d")
    elif isinstance(created_at, time.struct_time):
        date_prefix = time.strftime("%y%m%d", created_at)
    else:
        date_prefix = datetime.datetime.now().strftime("%y%m%d")
    safe_title = sanitize_filename(title)

    # 정본 해석 실패는 오류로 처리한다. 워크트리 경로로 조용히 대체하지 않는다.
    raw_root = canonical_layer_root("raw", workspace_root=workspace_root, required=True)
    wiki_root = canonical_layer_root("wiki", workspace_root=workspace_root, required=True)

    # 정본 폴더 기준은 project_id(드롭다운 확정값, 정본 폴더명 그대로) 우선,
    # 없으면 기존 project 힌트를 파일명 안전 형태로 쓴다. 경로 탈출 시도는
    # project 힌트로 떨어진다.
    project_key = (project_id or "").strip()
    if project_key and ("/" in project_key or "\\" in project_key or ".." in project_key):
        project_key = ""
    if not project_key and project:
        project_key = sanitize_filename(project)
    # raw 경로 (입력 번들 적재용)
    raw_bundle_filename = f"{date_prefix}_회의록_입력번들_{safe_title}.md"
    if project_key:
        canonical_raw_dir = raw_root / "projects" / project_key / "meetings"
    else:
        canonical_raw_dir = raw_root / "meetings"
    canonical_raw_path = canonical_raw_dir / raw_bundle_filename

    # wiki 경로 (공식 회의록 산출물용)
    wiki_filename = f"{date_prefix}_회의록_{safe_title}.md"
    if project_key:
        canonical_wiki_dir = wiki_root / "projects" / project_key
    else:
        canonical_wiki_dir = wiki_root / "meetings"
    canonical_wiki_path = canonical_wiki_dir / wiki_filename

    return {
        "raw_bundle_path": canonical_raw_path,
        "wiki_minutes_path": canonical_wiki_path,
        "raw_dir": canonical_raw_dir,
        "wiki_dir": canonical_wiki_dir,
    }


def session_meeting_meta(session: Any, meeting_date: Optional[str] = None) -> Dict[str, Any]:
    """작성 프롬프트용 회의 메타. project 출처와 녹음 시각 근거도 함께 넘긴다."""
    from ..meeting_info import recording_time_estimate

    date_value = meeting_date
    if date_value is None:
        date_value = getattr(session, "meeting_date", None)
    if hasattr(session, "_default_meeting_time"):
        session._default_meeting_time()  # 발화 종료 위치 등 전사 뒤에 생긴 근거까지 반영한다
    time_source = getattr(session, "meeting_time_source", "")
    project, project_source, project_id = access.plain_project(
        getattr(session, "project", ""), getattr(session, "project_source", "") or "",
        getattr(session, "project_id", "") or "")
    return {
        "title": getattr(session, "title", ""),
        "title_source": getattr(session, "title_source", ""),
        "project": project,
        "project_source": project_source,
        "project_id": project_id,
        "meeting_date": date_value,
        "meeting_time": getattr(session, "meeting_time", "") or "",
        "meeting_time_source": time_source,
        "recording_estimate": recording_time_estimate(session) if time_source == "recording" else "",
        "participants_status": getattr(session, "participants_status", ""),
        "venue": getattr(session, "venue", "") or "",
        "agenda": getattr(session, "agenda", "") or "",
        "meeting_purpose": getattr(session, "meeting_purpose", "auto"),
        "recording_source": getattr(session, "recording_source", "") or "",
        "time_zone": getattr(session, "time_zone", "") or "",
        "recording_started_at": getattr(session, "recording_started_at", None),
        "source_file_modified_at": getattr(session, "source_file_modified_at", None),
        "audio_creation_time": getattr(session, "audio_creation_time", None),
        "duration_seconds": getattr(session, "duration_seconds", 0) or 0,
        "recording_issues": clean_recording_issues(
            getattr(session, "recording_issues", [])),
    }


def list_canonical_projects(
    workspace_root: Optional[Path] = None,
    *,
    active_only: bool = False,
) -> List[Dict[str, str]]:
    """드롭다운용 프로젝트 목록: `[{id, label}]` — 맥락 계층의 프로젝트 레지스트리.

    `active_only`(진행 중만)는 호스트 구현이 가린다. 연결 실패는 호출부에 알린다.
    """
    items = minutes_context.resolve_project_registry().list()
    return [{"id": ref.id, "label": ref.label} for ref in items]


def prepare_weekly_plan_input(
    session: Any, meeting_date: Optional[str] = None
) -> Optional[Path]:
    """회의 주차 주간계획을 `inputs/weekly_plan.md`로 준비한다. 없으면 None.

    주간계획이 없어도 작성은 진행하므로 모든 실패는 삼키고 None을 돌려준다.
    실패 사유는 `logging`으로만 남긴다. 기존 파일은 덮어쓴다 — 회의일이
    바뀌면 문서도 바뀐다.
    """
    try:
        if not meeting_date:
            return None
        try:
            parsed = datetime.date.fromisoformat(str(meeting_date))
        except (TypeError, ValueError):
            return None
        doc = minutes_context.resolve_weekly_plan_provider().find(parsed)
        if doc is None:
            return None
        session_dir = Path(session.session_dir)
        inputs_dir = session_dir / "inputs"
        out_path = inputs_dir / "weekly_plan.md"
        if getattr(doc, "source", "pptx") == "wiki":
            try:
                body_text = minutes_context._read_wiki_body(Path(doc.path))
            except (OSError, UnicodeDecodeError):
                return None
            if not body_text.strip():
                return None
            inputs_dir.mkdir(parents=True, exist_ok=True)
            write_session_text(out_path, minutes_context.weekly_plan_markdown_from_wiki(doc, body_text), encoding="utf-8")
            return out_path
        slides = minutes_context.extract_pptx_text(Path(doc.path))
        if not slides or not any(
            str(text or "").strip() for _, text in slides
        ):
            return None
        inputs_dir.mkdir(parents=True, exist_ok=True)
        write_session_text(out_path, minutes_context.weekly_plan_markdown(doc, slides), encoding="utf-8")
        return out_path
    except Exception as exc:
        log.debug("prepare_weekly_plan_input 실패: %s", exc)
        return None
