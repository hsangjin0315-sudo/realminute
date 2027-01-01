#!/usr/bin/env python3
"""realminute.transcribe — 회의 녹음 전사, 전사 어휘, 실시간 메모 정합, 회의록 입력 번들.

1. Gemini 전사 API 클라이언트: 파일 올리기, 화자 구분, 시각, 사용자 어휘. 전사 전용 모델이 건너뛰는
   언어(예: 몽골어)는 범용 모델 받아 적기(`llm` 모드)로 전사한다.
2. 전사 어휘는 어휘 공급자(`realminute.context.resolve_vocabulary_provider()`)에서 받는다.
3. 회의 중 적은 시각 메모를 파싱해 발화 구간에 맞춘다.
4. 검색 공급자 맥락·엔티티 카드를 번들에 넣을 수 있다(기본은 넣지 않는다). 위키 루트는
   `WIKI_ROOT`(호스트가 정하거나 `MINUTES_WIKI_ROOT`)다.

긴 오디오는 조각으로 나눠 전사하고(조각마다 체크포인트), 쿼터·네트워크 오류는 한정 재시도하며,
잘린 응답은 다시 받는다. 전사 직후 분량 검사(`transcript_density`)로 빠진 구간을 알린다.

사용법:
  # 1. 전사 어휘 추출
  python3 -m realminute.transcribe vocab [--project "NIDF"] [--limit 500]

  # 2. 메모·맥락과 함께 전사
  python3 -m realminute.transcribe transcribe \
      --audio /path/to/meeting.mp3 \
      [--notes /path/to/notes.txt] \
      [--project "NIDF"] \
      [--query "무수수량 저감"] \
      [--output-md /path/to/out.md] \
      [--output-json /path/to/out.json] \
      [--dry-run]

  # 3. 메모 파서·정합 확인
  python3 -m realminute.transcribe parse-notes --notes /path/to/notes.txt
"""
from __future__ import annotations

import argparse
import atexit
import concurrent.futures
import hashlib
import http.client
import json
import logging
import mimetypes
import os
import re
import shutil
import signal
import socket
import subprocess
from realminute import media_process
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple, TypedDict

from . import context as minutes_context
from . import glossary_layers
from .failure_cause import external_failure_sentence, public_error, sanitize_detail
from .fileio import (
    make_private_folder,
    atomic_write_text, read_session_text, require_session_folders, session_output, write_session_text)
from .speech_languages import LANGUAGE_NAMES, clean_meeting_language
from .speech_languages import LANGUAGE_NAMES as LLM_LANGUAGE_NAMES

log = logging.getLogger(__name__)


def _env_wiki_root() -> Optional[Path]:
    raw = (os.environ.get("MINUTES_WIKI_ROOT") or "").strip()
    return Path(raw) if raw else None


# 검색 결과 경로(`hits[].path`)와 엔티티 카드(`entities/*.md`)를 읽는 위키 루트. 호스트가 시작할 때
# 정하고, 없으면 `MINUTES_WIKI_ROOT`, 그것도 없으면 None(맥락 스니펫·엔티티 카드 없이 진행).
WIKI_ROOT: Optional[Path] = _env_wiki_root()

DEFAULT_MODEL = "gemini-transcribe-1"
# 전사 전용 모델이 HTTP 오류를 내면 범용 모델로 넘어가지 않고 실패로 멈춘다(2026-10-07).
# 넘어가던 시절 gemini-2.5-flash는 단어 시각 없이 시각을 지어내고(8분 청크에 12분대 시각) 같은 문장을
# 화자만 바꿔 두 번씩 적은 결과(268줄 중 90줄)를 STOP으로 돌려줘 성공으로 통과했고, 그 결과가 기본
# 모델 열쇠로 청크 이어받기 저장소에 남아 재시도 때 그대로 재사용될 뻔했다. 녹음은 보존되니 실패가 낫다.


# ==============================================================================
# 1. Custom Vocabulary Extraction Module
# ==============================================================================

def extract_custom_vocabulary(
    project_hint: Optional[str] = None,
    limit: int = 1000,
    min_word_len: int = 2,
    provider: Any = None,
    layers: Optional[Tuple[str, ...]] = None,
) -> List[str]:
    """어휘 공급자(`minutes_context.resolve_vocabulary_provider()`)에서 전사 어휘를 가져옵니다.

    어휘 출처(위키·연락처·학습 단어집 등) 읽기는 공급자가 맡는다. `min_word_len`은
    과거 시그니처 호환용으로만 받는다(D 구현은 내부 고정값 2를 쓴다).
    테스트용 가짜 공급자는 `provider=`로 꽂는다.
    공급자를 지정하지 않으면 `minutes_context.resolve_vocabulary_provider()`로
    풀되, `MINUTES_WIKI_ROOT`가 없으면 이 모듈의 `WIKI_ROOT`를 넘긴다.
    """
    if provider is not None:
        return minutes_context.strict_terms(provider, project_hint or "", limit)
    env = dict(os.environ)
    if WIKI_ROOT is not None:
        env.setdefault("MINUTES_WIKI_ROOT", str(WIKI_ROOT))
    scope = minutes_context.Scope(layers, None) if layers else glossary_layers.scope_from_env(env)
    return minutes_context.strict_terms(
        glossary_layers.provider_for(scope, env),
        project_hint or "", limit,
    )


# ==============================================================================
# 2. Timestamped Notes Parser & Alignment Module
# ==============================================================================

def parse_time_to_seconds(time_str: str) -> Optional[float]:
    """시간 문자열을 초(seconds) 단위 부동소수점으로 변환합니다.

    지원 형식:
      - 01:23:45 -> 5025.0
      - 23:45 -> 1425.0
      - 14분 20초 -> 860.0
      - 14분 -> 840.0
    """
    time_str = time_str.strip()

    # 1. HH:MM:SS or MM:SS (seconds may carry a fraction, e.g. 00:01:02.5)
    colon_match = re.match(r"^(\d{1,2}):(\d{2}(?:\.\d+)?)(?::(\d{2}(?:\.\d+)?))?$", time_str)
    if colon_match:
        g1, g2, g3 = colon_match.groups()
        try:
            if g3 is not None:
                # HH:MM:SS (minutes are whole; a fraction there means malformed)
                if "." in g2:
                    return None
                if int(g2) >= 60 or float(g3) >= 60:
                    return None
                return int(g1) * 3600 + int(g2) * 60 + float(g3)
            else:
                # MM:SS
                if float(g2) >= 60:
                    return None
                return int(g1) * 60 + float(g2)
        except ValueError:
            return None

    # 2. Korean style: 14분 20초
    kr_match = re.match(r"^(?:(\d+)시간\s*)?(?:(\d+)분\s*)?(?:(\d+(?:\.\d+)?)초)?$", time_str)
    if kr_match:
        h, m, s = kr_match.groups()
        sec = 0.0
        if h:
            sec += int(h) * 3600
        if m:
            sec += int(m) * 60
        if s:
            sec += float(s)
        if h is not None or m is not None or s is not None:
            return sec

    return None


def format_seconds_to_time(seconds: float) -> str:
    """초를 MM:SS 또는 HH:MM:SS 형식으로 변환합니다."""
    tot_sec = int(round(seconds))
    h = tot_sec // 3600
    m = (tot_sec % 3600) // 60
    s = tot_sec % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_offset_to_seconds(val: Any) -> float:
    """오프셋/시간 표현('0.200s', '1s', 숫자 등)을 초(float) 단위로 변환합니다."""
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return max(0.0, float(val))
    if isinstance(val, str):
        val_s = val.strip()
        if not val_s:
            return 0.0
        if val_s.lower().endswith("s"):
            num_part = val_s[:-1].strip()
            try:
                return max(0.0, float(num_part))
            except ValueError:
                pass
        parsed = parse_time_to_seconds(val_s)
        if parsed is not None:
            return parsed
        try:
            return max(0.0, float(val_s))
        except ValueError:
            pass
    return 0.0


def normalize_speaker_label(val: Any) -> str:
    """화자 라벨을 정규화합니다.

    콜론·0기반 형식(예: 'spk:0')은 언더스코어·1기반('spk_1')으로 변환합니다.
    """
    if val is None:
        return "spk_1"
    s = str(val).strip()
    if not s:
        return "spk_1"
    # spk:0 -> spk_1, spk:1 -> spk_2 (콜론 -> 언더스코어, 번호 + 1)
    m = re.match(r"^spk:(\d+)$", s, re.IGNORECASE)
    if m:
        return f"spk_{int(m.group(1)) + 1}"
    m = re.match(r"^([a-zA-Z]+):(\d+)$", s)
    if m:
        return f"{m.group(1).lower()}_{int(m.group(2)) + 1}"
    if isinstance(val, int) or (isinstance(val, str) and val.isdigit()):
        v_int = int(val)
        if v_int == 0:
            return "spk_1"
        return f"spk_{v_int}"
    return s


def parse_timestamped_notes(notes_content: str) -> List[Dict[str, Any]]:
    """사용자가 회의 중 실시간 작성한 타임스탬프 메모를 구조화된 목록으로 파싱합니다.

    예:
      [14:20] 박서연 팀장: NIDF 협의 범위 논의
      00:15:30 10월 3차 출장 일정 12~16일로 잠정 합의
      18:05 - 예산 협의 마무리

    유실 금지(결함 2 최소 수정): 시간표시가 없는 줄은 버리거나 앞 항목에
    합치지 않고 `seconds=None`인 독립 자유 메모 항목으로 보존한다.
    시간 정규식·정렬 로직은 그대로 둔다.
    """
    lines = notes_content.splitlines()
    parsed_notes = []

    # Regex for leading timestamp pattern
    pattern = re.compile(
        r"^\s*\[?(?P<time>(?:\d{1,2}:\d{2}(?:\.\d+)?(?::\d{2}(?:\.\d+)?)?)|(?:\d+시간(?:\s*\d+분)?(?:\s*\d+(?:\.\d+)?초)?|\d+분(?:\s*\d+(?:\.\d+)?초)?|\d+(?:\.\d+)?초))\]?\s*[-:]?\s*(?P<note>.*)$"
    )

    for line in lines:
        line_str = line.strip()
        if not line_str or line_str.startswith("#"):
            continue

        match = pattern.match(line_str)
        if match:
            time_raw = match.group("time").strip()
            note_text = match.group("note").strip()
            sec = parse_time_to_seconds(time_raw)
            if sec is not None and note_text:
                parsed_notes.append({
                    "raw_time": time_raw,
                    "seconds": sec,
                    "time_formatted": format_seconds_to_time(sec),
                    "note": note_text,
                    "original_line": line_str,
                })
            elif note_text:
                # 시간표시는 있으나 초 변환에 실패한 줄도 자유 메모로 보존
                parsed_notes.append({
                    "raw_time": time_raw,
                    "seconds": None,
                    "time_formatted": "",
                    "note": note_text,
                    "original_line": line_str,
                })
            else:
                parsed_notes.append({
                    "raw_time": None,
                    "seconds": None,
                    "time_formatted": "",
                    "note": line_str,
                    "original_line": line_str,
                })
        else:
            # 시간표시 없는 줄: 독립 자유 메모 항목으로 보존 (유실 금지)
            parsed_notes.append({
                "raw_time": None,
                "seconds": None,
                "time_formatted": "",
                "note": line_str,
                "original_line": line_str,
            })

    return parsed_notes


def align_notes_with_segments(
    segments: List[Dict[str, Any]],
    notes: List[Dict[str, Any]],
    time_window_sec: float = 15.0,
) -> List[Dict[str, Any]]:
    """타임스탬프 메모를 전사 세그먼트에 시간대별로 매핑합니다."""
    enriched_segments = [dict(seg) for seg in segments]
    for seg in enriched_segments:
        seg.setdefault("matched_notes", [])

    for note in notes:
        n_sec = note.get("seconds")
        if n_sec is None:
            # 시간표시 없는 자유 메모: 세그먼트 시간대 매칭 대상이 아니며
            # 번들의 자유 메모 원문 섹션에 그대로 보존된다.
            continue
        matched = False

        # 1. Direct interval containment: seg.start <= note.sec <= seg.end
        for seg in enriched_segments:
            s_start = seg.get("start_sec", 0.0)
            s_end = seg.get("end_sec", s_start)
            if s_start <= n_sec <= s_end:
                seg["matched_notes"].append(note["note"])
                matched = True
                break

        # 2. Proximity fallback: nearest segment within time_window_sec
        if not matched and enriched_segments:
            best_seg = None
            min_dist = float("inf")
            for seg in enriched_segments:
                s_start = seg.get("start_sec", 0.0)
                dist = abs(s_start - n_sec)
                if dist < min_dist:
                    min_dist = dist
                    best_seg = seg

            if best_seg is not None and min_dist <= time_window_sec:
                best_seg["matched_notes"].append(f"[메모 {note['time_formatted']}] {note['note']}")

    return enriched_segments


# ==============================================================================
# 3. Knowledge Search Context Retrieval
# ==============================================================================

def _pick_query_snippet(text: str, query: str, limit: int = 400) -> str:
    tokens = [t for t in re.split(r"\s+", (query or "").lower().strip()) if t]
    if not tokens or not text:
        return ""
    body = minutes_context._strip_wiki_frontmatter(text)
    best, best_score = "", 0
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        lowered = stripped.lower()
        score = sum(1 for t in tokens if t in lowered)
        if score > best_score:
            best, best_score = stripped, score
    if not best:
        return ""
    if len(best) <= limit:
        return best
    lowered = best.lower()
    pos = min((lowered.find(t) for t in tokens if t in lowered), default=0)
    start = max(0, pos - limit // 4)
    return best[start:start + limit].strip()


def fetch_meeting_context(query: str, top_k: int = 4, provider=None) -> List[Dict[str, str]]:
    """검색 공급자(minutes_context)를 통해 회의 관련 사전 맥락을 조회합니다."""
    try:
        prov = provider if provider is not None else minutes_context.resolve_search_provider()
        hits = prov.search(query, top_k) or []
    except Exception:
        return []

    try:
        context_cards = []
        for hit in list(hits)[:top_k]:
            doc_path = getattr(hit, "path", "")
            title = getattr(hit, "title", "")
            if not doc_path:
                continue
            f_path = (WIKI_ROOT / doc_path) if WIKI_ROOT is not None else None
            snippet = ""
            if f_path is not None and f_path.exists():
                try:
                    raw = minutes_context._read_wiki_body(f_path)
                    snippet = _pick_query_snippet(raw, query)
                    if not snippet:
                        body = minutes_context._strip_wiki_frontmatter(raw)
                        sum_match = re.search(r"## (?:요약|개요|추진현황).*?\n(.*?)(?=\n## |\Z)", body, re.DOTALL)
                        if sum_match:
                            snippet = sum_match.group(1).strip()[:400]
                        else:
                            snippet = body[:400].strip()
                except Exception:
                    pass
            context_cards.append({
                "path": doc_path,
                "title": title,
                "snippet": snippet,
            })

        return context_cards
    except Exception:
        return []


# Korean particles and honorifics that attach to an entity name inside a query
# token ("김철수가", "니드프를"). Same set as job._ANSWER_TERM_SUFFIXES,
# longest first so stacked endings strip from the outside in.
_ENTITY_QUERY_SUFFIXES = (
    "께서", "에게", "한테", "에서", "으로", "로는", "에는", "에도",
    "까지", "부터", "처럼", "보다",
    "과", "와", "은", "는", "이", "가", "을", "를", "의", "도",
    "로", "에", "께", "님", "씨",
)


def _strip_query_suffix(token: str) -> str:
    """Token minus trailing Korean particles ("김철수가" -> "김철수")."""
    stem = token
    while len(stem) > 1:
        for suffix in _ENTITY_QUERY_SUFFIXES:
            if len(suffix) < len(stem) and stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        else:
            break
    return stem if len(stem) >= 2 else ""


def fetch_entity_context(
    query: str,
    project_hint: Optional[str] = None,
    top_k: int = 3,
    wiki_root: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """WIKI_ROOT/entities/*.md 정본을 대상으로 질의어/프로젝트 힌트 기반 엔티티 카드를 조회합니다.

    파일명·title·description·tags·별칭(aka) 대소문자 무시 부분일치 대조.
    '소속 임직원' 절 우선 추출, 부재 시 본문 앞 400자 snippet 반환.
    """
    if wiki_root is None and WIKI_ROOT is None:
        return []
    root = Path(wiki_root or WIKI_ROOT)
    if not root.exists():
        return []
    try:
        root_resolved = root.resolve()
    except Exception:
        return []

    entities_dir = root / "entities"
    if not entities_dir.is_dir():
        return []

    keywords: set[str] = set()
    for raw in (query, project_hint):
        if not raw:
            continue
        raw_str = str(raw).strip()
        if not raw_str:
            continue
        keywords.add(raw_str.lower())
        for token in re.split(r"[\s,._\-/]+", raw_str):
            token = token.strip().lower()
            if len(token) >= 2 or len(raw_str) < 2:
                keywords.add(token)
            stripped = _strip_query_suffix(token)
            if stripped:
                keywords.add(stripped)

    if not keywords:
        return []

    candidates = []
    for p in sorted(entities_dir.rglob("*.md")):
        if p.name.lower() in ("readme.md", "home.md"):
            continue
        try:
            if not p.resolve().is_relative_to(root_resolved):
                continue
        except Exception:
            continue
        try:
            text = minutes_context._read_wiki_body(p)
        except Exception:
            continue

        fm: Dict[str, Any] = {}
        body = text
        if text.startswith("---"):
            end_idx = text.find("\n---", 3)
            if end_idx != -1:
                fm_text = text[3:end_idx]
                body = text[end_idx + 4:]
                try:
                    import yaml
                    parsed = yaml.safe_load(fm_text)
                    if isinstance(parsed, dict):
                        fm = parsed
                except Exception:
                    pass
                if not fm:
                    for line in fm_text.splitlines():
                        if ":" in line:
                            k, v = line.split(":", 1)
                            k = k.strip()
                            v = v.strip().strip("'\"")
                            if v.startswith("[") and v.endswith("]"):
                                fm[k] = [x.strip().strip("'\"") for x in v[1:-1].split(",") if x.strip()]
                            else:
                                fm[k] = v

        title = ""
        if fm.get("title"):
            title = str(fm["title"]).strip()
        else:
            m_h1 = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
            if m_h1:
                title = m_h1.group(1).strip()
            else:
                title = p.stem

        desc = str(fm.get("description") or "")
        tags_raw = fm.get("tags") or []
        tag_list = []
        if isinstance(tags_raw, list):
            tag_list = [str(t) for t in tags_raw]
        elif isinstance(tags_raw, str):
            tag_list = [tags_raw]

        aka_list = []
        for aka_key in ("aka", "aliases", "alias"):
            val = fm.get(aka_key)
            if isinstance(val, list):
                aka_list.extend(str(x) for x in val)
            elif isinstance(val, str):
                aka_list.append(val)
        for name_key in ("legal_name", "english_name", "entity_id"):
            val = fm.get(name_key)
            if val:
                aka_list.append(str(val))
        for par in re.findall(r"\(([^)]+)\)", title):
            par_clean = par.strip()
            if par_clean:
                aka_list.append(par_clean)

        score = 0
        fname_lower = p.name.lower()
        fstem_lower = p.stem.lower()
        title_lower = title.lower()
        desc_lower = desc.lower()
        tag_lowers = [t.lower() for t in tag_list]
        aka_lowers = [a.lower() for a in aka_list]

        for kw in keywords:
            if kw in fname_lower or kw in fstem_lower:
                score += 10
            if kw in title_lower:
                score += 8
            for a in aka_lowers:
                if kw in a:
                    score += 7
                    break
            for t in tag_lowers:
                if kw in t:
                    score += 5
                    break
            if desc_lower and kw in desc_lower:
                score += 3

        if score > 0:
            candidates.append((score, p, title, body))

    candidates.sort(key=lambda item: (-item[0], str(item[1])))
    selected = candidates[:top_k]

    results: List[Dict[str, str]] = []
    for _score, p, title, body in selected:
        snippet = ""
        emp_match = re.search(
            r"^#{1,4}\s*[^\n]*(?:소속\s*임직원|소속\s*공무원|임직원)[^\n]*\n(.*?)(?=\n#{1,2}\s|\Z)",
            body,
            re.DOTALL | re.MULTILINE,
        )
        if emp_match and emp_match.group(1).strip():
            snippet = emp_match.group(1).strip()
        else:
            snippet = body[:400].strip()

        try:
            rel_path = str(p.relative_to(root))
        except Exception:
            try:
                rel_path = str(Path("entities") / p.relative_to(entities_dir))
            except Exception:
                rel_path = f"entities/{p.name}"

        results.append({
            "path": rel_path,
            "title": title,
            "snippet": snippet,
        })

    return results


# ==============================================================================
# 4. Gemini Transcribe 1 API Client
# ==============================================================================

def _looks_like_unparsed_transcript_json(text: str) -> bool:
    """파싱에 실패한 응답 본문이 '전사록 JSON이 잘린 것'인지 가린다.

    잘린 JSON을 평문 전사록으로 오인해 그대로 싣는 일을 막기 위한 판별이다.
    """
    head = text.lstrip()[:400]
    return head.startswith(("{", "[")) and '"segments"' in text[:2000]


FILES_REQUEST_TIMEOUT_SEC = 60
FILES_UPLOAD_TIMEOUT_SEC = 600


DELETE_THREAD_NAME = "gemini-file-delete"
DELETE_EXIT_WAIT_SEC = 1.0


def _wait_for_deletes() -> None:
    deadline = time.monotonic() + DELETE_EXIT_WAIT_SEC
    for thread in threading.enumerate():
        if thread.name == DELETE_THREAD_NAME:
            thread.join(max(0.0, deadline - time.monotonic()))


atexit.register(_wait_for_deletes)


class FileNotReadyError(RuntimeError):
    """The uploaded audio was still being processed when the wait ran out; worth another try."""


class GeminiTranscribeClient:
    """Google Gemini Transcribe API 클라이언트.

    - Google Generative Language Files API 통한 대용량 오디오 업로드
    - gemini-transcribe-1 모델을 통한 화자 분리(Diarization), 타임스탬프, Custom Vocabulary 처리
    - API 키 부재 또는 실패 시 안정적인 폴백 지원
    """

    BASE_URL = "https://generativelanguage.googleapis.com"
    UPLOAD_URL = "https://generativelanguage.googleapis.com/upload/v1beta/files"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")

    def _get_api_key(self) -> str:
        if not self.api_key:
            raise ValueError(
                "Gemini API 키가 설정되지 않았습니다. GEMINI_API_KEY 환경변수를 지정하세요."
            )
        return self.api_key

    def upload_file(self, file_path: Path) -> Dict[str, Any]:
        """Files API를 통해 오디오 파일을 업로드합니다."""
        api_key = self._get_api_key()
        mime_type, _ = mimetypes.guess_type(str(file_path))
        # 전사 전용: OS의 video/webm 추정값은 오디오 전용 녹음을 잘못 분류한다.
        mime_type = {".webm": "audio/webm", ".mp4": "audio/mp4"}.get(file_path.suffix.lower(), mime_type)
        if not mime_type:
            mime_type = "audio/mp3"

        file_size = file_path.stat().st_size
        file_bytes = file_path.read_bytes()

        headers = {
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(file_size),
            "X-Goog-Upload-Header-Content-Type": mime_type,
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        metadata = {
            "file": {
                "display_name": file_path.name,
            }
        }
        init_url = self.UPLOAD_URL
        req = urllib.request.Request(init_url, data=json.dumps(metadata).encode("utf-8"), headers=headers, method="POST")

        with urllib.request.urlopen(req, timeout=FILES_REQUEST_TIMEOUT_SEC) as resp:
            upload_url = resp.headers.get("X-Goog-Upload-URL")
            if not upload_url:
                raise RuntimeError("Files API에서 X-Goog-Upload-URL 헤더를 받지 못했습니다.")

        upload_headers = {
            "Content-Length": str(file_size),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        }
        upload_req = urllib.request.Request(upload_url, data=file_bytes, headers=upload_headers, method="POST")
        with urllib.request.urlopen(upload_req, timeout=FILES_UPLOAD_TIMEOUT_SEC) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))

        file_info = resp_data.get("file", {})
        file_name = file_info.get("name")
        if file_info.get("state") != "PROCESSING" or not file_name:
            return file_info
        try:
            check_url = f"{self.BASE_URL}/v1beta/{file_name}"
            for _ in range(30):
                time.sleep(2)
                check_req = urllib.request.Request(check_url, headers={"x-goog-api-key": api_key}, method="GET")
                with urllib.request.urlopen(check_req, timeout=FILES_REQUEST_TIMEOUT_SEC) as c_resp:
                    c_data = json.loads(c_resp.read().decode("utf-8"))
                    if c_data.get("state") == "ACTIVE":
                        return c_data
                    elif c_data.get("state") == "FAILED":
                        raise RuntimeError(f"파일 처리 실패: {c_data}")
            raise FileNotReadyError("음성 파일 준비가 늦어져 받아 적지 못했습니다. 잠시 뒤 다시 시도해 주세요.")
        except BaseException:
            self._delete_file(file_name)
            raise

    def _delete_file(self, name: Optional[str]) -> None:
        """지우지 못한 Files API 파일은 48시간 뒤 자동 삭제된다."""
        if not name:
            return
        url = f"{self.BASE_URL}/v1beta/{name}"
        headers = {"x-goog-api-key": self._get_api_key()}
        urlopen = urllib.request.urlopen

        def send() -> None:
            try:
                req = urllib.request.Request(url, headers=headers, method="DELETE")
                with urlopen(req, timeout=FILES_REQUEST_TIMEOUT_SEC):
                    pass
            except Exception as exc:
                sys.stderr.write(f"[받아 적기] 올린 음성을 지우지 못했습니다({type(exc).__name__}). 48시간 뒤 자동 삭제됩니다.\n")
                sys.stderr.flush()

        # shortcut: a delete still unsent when the exit wait ends is dropped and left to the
        # 48h expiry; queue it durably if that stops being enough.
        threading.Thread(target=send, name=DELETE_THREAD_NAME, daemon=True).start()

    def transcribe(
        self,
        audio_path: Path,
        custom_vocabulary: Optional[List[str]] = None,
        model: str = DEFAULT_MODEL,
        language_codes: Optional[List[str]] = None,
        mode: str = "diarized",
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """오디오 파일을 전사하여 화자 분리 및 타임스탬프 세그먼트를 반환합니다.

        Args:
            audio_path: 전사할 오디오 파일 경로
            custom_vocabulary: 어휘 힌트 목록 (최대 1000개)
            model: 사용할 STT 모델명 (기본: gemini-transcribe-1)
            language_codes: BCP-47 언어 우선순위 코드 목록
            mode: 전사 모드 ('diarized' [기본]: Mode B 화자분리+단어타임스탬프, 'vocab': Mode A 어휘힌트)
            dry_run: API 호출 없이 모의 전사 결과 반환 여부
        """
        if dry_run:
            return self._mock_transcription(audio_path, custom_vocabulary)

        api_key = self._get_api_key()
        file_info = self.upload_file(audio_path)
        file_uri = file_info.get("uri")

        if not language_codes:
            language_codes = ["ko-KR", "en-US"]

        prompt_lines = [
            "이 회의 녹음 파일을 전사하십시오.",
            f"인식 언어 우선순위: {', '.join(language_codes)}",
        ]
        if custom_vocabulary:
            prompt_lines.append(f"전문용어 목록: {', '.join(custom_vocabulary[:1000])}")
        prompt_lines.append(
            "화자를 분리하고(spk_1, spk_2 등), 각 발화의 시작과 종료 타임스탬프를 포함하여 "
            "다음 JSON 형식으로만 응답하십시오:\n"
            "{\n"
            '  "segments": [\n'
            '    {"speaker": "spk_1", "start": "00:00:05", "end": "00:00:18", "start_sec": 5.0, "end_sec": 18.0, "text": "..."}\n'
            "  ]\n"
            "}"
        )

        # 25분 이상 장문 청크 전사 잘림 방지 (모델 허용 초과 시 API 에러가 발생하므로, 초과 에러 발생 시 값을 낮출 것)
        generation_config: Dict[str, Any] = {
            "maxOutputTokens": 65536,
        }
        if "transcribe" in model:
            if mode == "vocab":
                atc: Dict[str, Any] = {}
                if custom_vocabulary:
                    atc["customVocabulary"] = custom_vocabulary[:1000]
                generation_config["audioTranscriptionConfig"] = atc
            else:
                # Mode B: diarized (기본: 화자분리 + 단어 타임스탬프, customVocabulary 함께 전달)
                # Transcribe 1은 customVocabulary를 화자 분리·단어 시각과 함께
                # 지원한다. 어휘가 비어 있으면 키를 넣지 않는다.
                atc_diarized: Dict[str, Any] = {
                    "mode": "VERBATIM",
                    "diarization": True,
                    "wordTimestamp": True,
                }
                if custom_vocabulary:
                    atc_diarized["customVocabulary"] = custom_vocabulary[:1000]
                generation_config["audioTranscriptionConfig"] = atc_diarized
        else:
            generation_config["response_mime_type"] = "application/json"

        payload: Dict[str, Any] = {
            "store": False,
            "contents": [
                {
                    "parts": [
                        {
                            "file_data": {
                                "mime_type": file_info.get("mimeType", "audio/mp3"),
                                "file_uri": file_uri,
                            }
                        },
                        {
                            "text": "\n".join(prompt_lines)
                        }
                    ]
                }
            ],
            "generationConfig": generation_config,
        }

        generate_url = f"{self.BASE_URL}/v1beta/models/{model}:generateContent"
        req = urllib.request.Request(
            generate_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=GENERATE_TIMEOUT_SEC) as resp:
                resp_json = json.loads(resp.read().decode("utf-8"))
                return self._parse_api_response(resp_json, model, audio_path)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code == 429:
                retry_after = getattr(e, "headers", None).get("Retry-After") if getattr(e, "headers", None) else None
                retry_info = f" (Retry-After: {retry_after})" if retry_after else ""
                raise RuntimeError(
                    f"HTTP 429 할당량 초과: 즉시 중단합니다. Retry-After 확인 후 재시도하십시오.{retry_info} 상세: {err_body}"
                )
            # 상태 번호를 맨 앞에 한 줄로 둔다: 호출부는 출력 끝 2,000자만 남기므로 여러 줄 본문이
            # 앞의 번호를 밀어내면 원인을 알 수 없다.
            detail = " ".join(err_body.split())[:300]
            raise RuntimeError(f"API 호출 실패 ({e.code}, {model}): {detail}")
        finally:
            self._delete_file(file_info.get("name"))

    def transcribe_llm(
        self,
        audio_path: Path,
        model: Optional[str] = None,
        languages: Optional[List[str]] = None,
        custom_vocabulary: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """범용 Gemini 모델에 받아 적기를 시켜 세그먼트를 돌려준다(엔진 'llm').

        전사 전용 모델이 일부 언어 구간을 통째로 건너뛸 수 있어 한국어 외 회의에 쓴다.
        시각은 모델이 적은 「분:초」이고 단어 단위가 아니다.
        """
        model = model or LLM_TRANSCRIBE_MODELS[0]
        api_key = self._get_api_key()
        file_info = self.upload_file(audio_path)
        prompt = build_llm_transcribe_prompt(languages, custom_vocabulary)
        payload = {
            "store": False,
            "contents": [{"parts": [
                {"file_data": {"mime_type": file_info.get("mimeType", "audio/mp4"),
                               "file_uri": file_info.get("uri")}},
                {"text": prompt},
            ]}],
            "generationConfig": {"maxOutputTokens": 65536},
        }
        req = urllib.request.Request(
            f"{self.BASE_URL}/v1beta/models/{model}:generateContent",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=GENERATE_TIMEOUT_SEC) as resp:
                resp_json = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code == 429:
                raise RuntimeError(f"HTTP 429 할당량 초과: {err_body}")
            raise RuntimeError(f"API 호출 실패 ({e.code}): {err_body}")
        finally:
            self._delete_file(file_info.get("name"))
        block = (resp_json.get("promptFeedback") or {}).get("blockReason")
        candidates = resp_json.get("candidates") or []
        if block or not candidates:
            raise TranscribeBlockedError(
                f"{model} 응답 차단(blockReason={block or '없음'}, 후보 {len(candidates)}개)")
        cand = candidates[0]
        reason = cand.get("finishReason")
        if reason not in ("STOP", "MAX_TOKENS"):
            raise TranscribeBlockedError(f"{model} 비정상 종료(finishReason={reason})")
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
        duration = get_audio_duration_sec(audio_path)
        segments = parse_llm_transcript(text, duration)
        if not segments and reason == "STOP":
            raise TranscribeEmptyError(f"{model} 빈 응답(본문 {len(text.strip())}자)")
        return {
            "segments": segments,
            "full_transcript": "\n".join(s["text"] for s in segments),
            "metadata": {
                "audio_file": str(audio_path),
                "model": model,
                "engine": "llm",
                "segments_count": len(segments),
                "finishReason": cand.get("finishReason"),
                "finish_reason": cand.get("finishReason"),
            },
        }

    @staticmethod
    def _format_hhmmss(sec: float) -> str:
        tot_sec = max(0, int(round(sec)))
        h = tot_sec // 3600
        m = (tot_sec % 3600) // 60
        s = tot_sec % 60
        return f"{h:02d}:{m:02d}:{s:02d}"

    @classmethod
    def _parse_time_value(cls, val: Any) -> Tuple[str, float]:
        if val is None:
            return "00:00:00", 0.0
        try:
            sec = max(0.0, float(parse_offset_to_seconds(val)))
        except (TypeError, ValueError):
            sec = 0.0
        try:
            return cls._format_hhmmss(sec), sec
        except (ValueError, OverflowError):
            return "00:00:00", 0.0

    @classmethod
    def _convert_words_to_segments(cls, words: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """audioTranscription.words[]를 화자별 발화 세그먼트 목록으로 변환합니다.

        같은 speakerLabel 연속 단어를 묶어 세그먼트(text 결합, start=min, end=max)로 만들되,
        화자가 바뀔 때마다 새 세그먼트를 시작합니다.
        """
        parsed_words: List[Dict[str, Any]] = []
        for item in words:
            if not isinstance(item, dict):
                continue
            t_val = (
                item.get("word")
                or item.get("text")
                or item.get("transcript")
                or item.get("sentence")
                or ""
            )
            if isinstance(t_val, dict):
                t_val = t_val.get("word") or t_val.get("text") or ""
            t_str = str(t_val).strip()
            if not t_str:
                continue

            spk_val = (
                item.get("speakerLabel")
                or item.get("speaker_label")
                or item.get("speaker")
                or item.get("speakerTag")
                or item.get("speaker_tag")
                or "spk:0"
            )
            spk_str = normalize_speaker_label(spk_val)

            raw_s = (
                item.get("startOffset")
                or item.get("start_offset")
                or item.get("startTime")
                or item.get("start_time")
                or item.get("start")
                or item.get("start_sec")
            )
            start_sec = parse_offset_to_seconds(raw_s)

            raw_e = (
                item.get("endOffset")
                or item.get("end_offset")
                or item.get("endTime")
                or item.get("end_time")
                or item.get("end")
                or item.get("end_sec")
            )
            end_sec = parse_offset_to_seconds(raw_e)
            if end_sec < start_sec:
                end_sec = start_sec

            parsed_words.append({
                "word": t_str,
                "speaker": spk_str,
                "start_sec": start_sec,
                "end_sec": end_sec,
            })

        if not parsed_words:
            return []

        segments: List[Dict[str, Any]] = []
        current_seg: Optional[Dict[str, Any]] = None

        for pw in parsed_words:
            if current_seg is None:
                current_seg = {
                    "speaker": pw["speaker"],
                    "start_sec": pw["start_sec"],
                    "end_sec": pw["end_sec"],
                    "word_list": [pw["word"]],
                    "words": [pw],
                }
            elif pw["speaker"] == current_seg["speaker"]:
                current_seg["word_list"].append(pw["word"])
                current_seg["start_sec"] = min(current_seg["start_sec"], pw["start_sec"])
                current_seg["end_sec"] = max(current_seg["end_sec"], pw["end_sec"])
                current_seg["words"].append(pw)
            else:
                # 화자 전환: 이전 세그먼트 완료 후 새 세그먼트 시작
                seg_text = " ".join(current_seg["word_list"])
                segments.append({
                    "speaker": current_seg["speaker"],
                    "start": cls._format_hhmmss(current_seg["start_sec"]),
                    "end": cls._format_hhmmss(current_seg["end_sec"]),
                    "start_sec": current_seg["start_sec"],
                    "end_sec": current_seg["end_sec"],
                    "text": seg_text,
                    "words": current_seg["words"],
                })
                current_seg = {
                    "speaker": pw["speaker"],
                    "start_sec": pw["start_sec"],
                    "end_sec": pw["end_sec"],
                    "word_list": [pw["word"]],
                    "words": [pw],
                }

        if current_seg is not None:
            seg_text = " ".join(current_seg["word_list"])
            segments.append({
                "speaker": current_seg["speaker"],
                "start": cls._format_hhmmss(current_seg["start_sec"]),
                "end": cls._format_hhmmss(current_seg["end_sec"]),
                "start_sec": current_seg["start_sec"],
                "end_sec": current_seg["end_sec"],
                "text": seg_text,
                "words": current_seg["words"],
            })

        return segments

    @classmethod
    def _convert_word_annotations_to_segments(
        cls, annotations: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """word-level annotations 및 speaker label을 발화 세그먼트 목록으로 변환합니다."""
        words: List[Dict[str, Any]] = []
        for ann in annotations:
            if not isinstance(ann, dict):
                continue
            ann_type = ann.get("type")
            if ann_type and str(ann_type).lower() not in {"word_info", "word", "wordinfo"}:
                if not ((ann.get("text") or ann.get("word")) and (ann.get("start_offset") or ann.get("startOffset") or ann.get("startTime"))):
                    continue

            t_val = ann.get("text") or ann.get("word") or ""
            if isinstance(t_val, dict):
                t_val = t_val.get("text") or t_val.get("word") or ""
            t_str = str(t_val).strip()
            if not t_str:
                continue

            spk_val = (
                ann.get("speaker")
                or ann.get("speakerLabel")
                or ann.get("speaker_label")
                or ann.get("speakerTag")
                or ann.get("speaker_tag")
                or "spk_1"
            )
            spk_str = normalize_speaker_label(spk_val)

            raw_s = (
                ann.get("start_offset")
                or ann.get("startOffset")
                or ann.get("startTime")
                or ann.get("start_time")
                or ann.get("start")
                or ann.get("start_sec")
            )
            start_str, start_sec = cls._parse_time_value(raw_s)

            raw_e = (
                ann.get("end_offset")
                or ann.get("endOffset")
                or ann.get("endTime")
                or ann.get("end_time")
                or ann.get("end")
                or ann.get("end_sec")
            )
            end_str, end_sec = cls._parse_time_value(raw_e)
            if end_sec < start_sec:
                end_sec = start_sec
                end_str = start_str

            words.append({
                "speaker": spk_str,
                "start": start_str,
                "end": end_str,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "text": t_str,
            })

        if not words:
            return []

        segments: List[Dict[str, Any]] = []
        current_seg: Optional[Dict[str, Any]] = None

        for w in words:
            if current_seg is None:
                current_seg = {
                    "speaker": w["speaker"],
                    "start": w["start"],
                    "end": w["end"],
                    "start_sec": w["start_sec"],
                    "end_sec": w["end_sec"],
                    "text": w["text"],
                    "words": [w],
                }
            else:
                time_gap = w["start_sec"] - current_seg["end_sec"]
                if w["speaker"] == current_seg["speaker"] and time_gap <= 3.0:
                    current_seg["text"] += " " + w["text"]
                    current_seg["end_sec"] = max(current_seg["end_sec"], w["end_sec"])
                    current_seg["end"] = cls._format_hhmmss(current_seg["end_sec"])
                    current_seg["words"].append(w)
                else:
                    segments.append(current_seg)
                    current_seg = {
                        "speaker": w["speaker"],
                        "start": w["start"],
                        "end": w["end"],
                        "start_sec": w["start_sec"],
                        "end_sec": w["end_sec"],
                        "text": w["text"],
                        "words": [w],
                    }

        if current_seg:
            segments.append(current_seg)

        return segments

    def _parse_api_response(self, resp_json: Dict[str, Any], model: str, audio_path: Path) -> Dict[str, Any]:
        """API 응답 JSON에서 세그먼트와 텍스트를 추출합니다."""
        candidates = resp_json.get("candidates", [])
        steps = resp_json.get("steps", [])
        if not candidates and not steps:
            raise RuntimeError(f"응답에 후보 결과가 없습니다: {resp_json}")

        finish_reason = None
        if candidates and isinstance(candidates[0], dict):
            finish_reason = candidates[0].get("finishReason") or candidates[0].get("finish_reason")
        if not finish_reason and steps:
            for step in steps:
                if isinstance(step, dict):
                    finish_reason = step.get("finishReason") or step.get("finish_reason")
                    if finish_reason:
                        break
        if not finish_reason:
            finish_reason = resp_json.get("finishReason") or resp_json.get("finish_reason")

        content_parts = []
        if candidates:
            content_parts = candidates[0].get("content", {}).get("parts", [])

        if not content_parts and not steps:
            meta: Dict[str, Any] = {
                "audio_file": str(audio_path),
                "model": model,
                "segments_count": 0,
                "empty": True,
            }
            if finish_reason is not None:
                meta["finishReason"] = finish_reason
                meta["finish_reason"] = finish_reason
            return {
                "metadata": meta,
                "segments": [],
                "full_transcript": "",
            }

        # 1) 파트에서 text를 먼저 읽고, JSON 형식인지 시도
        out_text = "".join(part.get("text", "") for part in content_parts if isinstance(part, dict)).strip()

        # steps (Interactions API 형식) 텍스트 폴백
        if not out_text and steps:
            step_texts = []
            for step in steps:
                if isinstance(step, dict):
                    for sc in step.get("content", []):
                        if isinstance(sc, dict) and sc.get("text"):
                            step_texts.append(sc["text"])
            out_text = "\n".join(step_texts).strip()

        segments: List[Dict[str, Any]] = []
        json_parse_failed = False

        if out_text:
            try:
                clean_json = re.sub(r"^```(?:json)?\s*", "", out_text, flags=re.MULTILINE)
                clean_json = re.sub(r"```\s*$", "", clean_json, flags=re.MULTILINE).strip()
                data = json.loads(clean_json)
                if isinstance(data, dict):
                    segments = data.get("segments", [])
                elif isinstance(data, list):
                    segments = data
            except Exception:
                json_parse_failed = True

        # 2) audioTranscription 파싱: words[] 우선 변환, 없으면 segments 또는 text 합치기 폴백
        collected_transcripts: List[str] = []
        if not segments:
            words_to_convert: List[Dict[str, Any]] = []
            extracted_segments: List[Dict[str, Any]] = []

            for part in content_parts:
                if not isinstance(part, dict):
                    continue
                at = part.get("audioTranscription") or part.get("audio_transcription")
                if not at:
                    continue
                if isinstance(at, str):
                    if at.strip() and at.strip() not in collected_transcripts:
                        collected_transcripts.append(at.strip())
                    continue
                if not isinstance(at, dict):
                    continue

                # transcript/text 계열 문자열 필드를 수집 (단어 목록 없을 때 폴백용)
                for k in (
                    "transcript",
                    "text",
                    "formattedTranscript",
                    "formatted_transcript",
                    "transcription",
                    "rawTranscript",
                    "raw_transcript",
                    "fullTranscript",
                    "full_transcript",
                ):
                    v = at.get(k)
                    if isinstance(v, str) and v.strip() and v.strip() not in collected_transcripts:
                        collected_transcripts.append(v.strip())

                # 동적 키 검사 (transcript/text 포함 문자열 필드)
                for k, v in at.items():
                    if isinstance(v, str) and v.strip():
                        k_lower = k.lower()
                        if ("transcript" in k_lower or "text" in k_lower) and v.strip() not in collected_transcripts:
                            collected_transcripts.append(v.strip())

                # audioTranscription.words[] 추출
                raw_words = at.get("words")
                if isinstance(raw_words, list) and raw_words:
                    at_speaker = at.get("speakerLabel") or at.get("speaker_label") or at.get("speaker") or "spk:0"
                    for w in raw_words:
                        if isinstance(w, dict):
                            w_item = dict(w)
                            if not (w_item.get("speakerLabel") or w_item.get("speaker_label") or w_item.get("speaker") or w_item.get("speakerTag") or w_item.get("speaker_tag")):
                                w_item["speakerLabel"] = at_speaker
                            words_to_convert.append(w_item)

                # words가 없고 segments 계열이 있는 경우 (기존 호환성)
                elif not words_to_convert:
                    raw_segs = (
                        at.get("segments")
                        or at.get("transcriptionSegments")
                        or at.get("transcription_segments")
                        or at.get("chunks")
                    )
                    if isinstance(raw_segs, list):
                        for item in raw_segs:
                            if not isinstance(item, dict):
                                continue
                            t_val = (
                                item.get("text")
                                or item.get("word")
                                or item.get("transcript")
                                or item.get("sentence")
                                or ""
                            )
                            if isinstance(t_val, dict):
                                t_val = t_val.get("text") or t_val.get("word") or t_val.get("transcript") or ""
                            t_str = str(t_val).strip()
                            if not t_str:
                                continue

                            spk_val = (
                                item.get("speaker")
                                or item.get("speakerTag")
                                or item.get("speaker_tag")
                                or item.get("speakerLabel")
                                or item.get("speaker_label")
                                or "spk_1"
                            )
                            spk_str = normalize_speaker_label(spk_val)

                            start_str, start_sec = self._parse_time_value(
                                item.get("start_sec") or item.get("start_time") or item.get("startTime") or item.get("start")
                            )
                            end_str, end_sec = self._parse_time_value(
                                item.get("end_sec") or item.get("end_time") or item.get("endTime") or item.get("end")
                            )

                            extracted_segments.append({
                                "speaker": spk_str,
                                "start": start_str,
                                "end": end_str,
                                "start_sec": start_sec,
                                "end_sec": end_sec,
                                "text": t_str,
                            })

            if words_to_convert:
                segments = self._convert_words_to_segments(words_to_convert)
            elif extracted_segments:
                segments = extracted_segments

        # 3) JSON 및 audioTranscription에 세그먼트/단어가 없을 때: word-level annotations 수집 및 변환
        if not segments:
            annotations: List[Dict[str, Any]] = []
            for part in content_parts:
                if isinstance(part, dict):
                    for ann_key in ("annotations", "word_level_annotations", "wordLevelAnnotations"):
                        raw_anns = part.get(ann_key)
                        if isinstance(raw_anns, list):
                            annotations.extend(raw_anns)
                    at = part.get("audioTranscription") or part.get("audio_transcription")
                    if isinstance(at, dict):
                        for ann_key in ("annotations", "word_level_annotations", "wordLevelAnnotations"):
                            raw_anns = at.get(ann_key)
                            if isinstance(raw_anns, list):
                                annotations.extend(raw_anns)
            for cand in candidates:
                if isinstance(cand, dict):
                    content = cand.get("content", {})
                    if isinstance(content, dict):
                        raw_anns = content.get("annotations")
                        if isinstance(raw_anns, list):
                            annotations.extend(raw_anns)
            for step in steps:
                if isinstance(step, dict):
                    for sc in step.get("content", []):
                        if isinstance(sc, dict):
                            raw_anns = sc.get("annotations")
                            if isinstance(raw_anns, list):
                                annotations.extend(raw_anns)

            if annotations:
                segments = self._convert_word_annotations_to_segments(annotations)

        # 4) words도 annotations도 없으면 텍스트 합치기 폴백
        if not segments:
            if collected_transcripts:
                full_body = " ".join(collected_transcripts).strip()
                if full_body:
                    segments = [{
                        "speaker": "spk_1",
                        "start": "00:00:00",
                        "end": "00:00:00",
                        "start_sec": 0.0,
                        "end_sec": 0.0,
                        "text": full_body,
                    }]
            elif out_text:
                # 2026-09-21 결함: 응답이 MAX_TOKENS로 잘리면 JSON이 문장 중간에
                # 끊겨 파싱에 실패하고, 이 폴백이 그 깨진 원문 12만 자를
                # "세그먼트 1개"로 만들어 번들에 실었다(전사 성공으로 통과).
                # 전사록 모양의 JSON이 파싱에 실패한 것은 폴백 대상이 아니라 실패다.
                if json_parse_failed and _looks_like_unparsed_transcript_json(out_text):
                    raise RuntimeError(
                        "전사 응답 JSON이 잘려 파싱에 실패했습니다"
                        f"(finishReason={finish_reason}, 길이 {len(out_text)}자). "
                        "원문을 그대로 전사록으로 쓰지 않고 실패 처리합니다."
                    )
                segments = [{
                    "speaker": "spk_1",
                    "start": "00:00:00",
                    "end": "00:00:00",
                    "start_sec": 0.0,
                    "end_sec": 0.0,
                    "text": out_text,
                }]

        # 2) text도 audioTranscription도 비어 있으면 빈 세그먼트 대신 segments=[] 와 full_transcript='' 반환 및 empty=True
        if not segments or not any(seg.get("text", "").strip() for seg in segments):
            meta: Dict[str, Any] = {
                "audio_file": str(audio_path),
                "model": model,
                "segments_count": 0,
                "empty": True,
            }
            if finish_reason is not None:
                meta["finishReason"] = finish_reason
                meta["finish_reason"] = finish_reason
            return {
                "metadata": meta,
                "segments": [],
                "full_transcript": "",
            }

        full_text = "\n".join(f"[{seg.get('speaker', 'spk_1')}] {seg.get('text', '')}" for seg in segments)

        metadata: Dict[str, Any] = {
            "audio_file": str(audio_path),
            "model": model,
            "segments_count": len(segments),
        }
        if finish_reason is not None:
            metadata["finishReason"] = finish_reason
            metadata["finish_reason"] = finish_reason

        return {
            "metadata": metadata,
            "segments": segments,
            "full_transcript": full_text,
        }

    def _mock_transcription(self, audio_path: Path, custom_vocab: Optional[List[str]] = None) -> Dict[str, Any]:
        """테스트 및 드라이런용 정밀 모의 전사 데이터를 생성합니다."""
        vocab_sample = ", ".join(custom_vocab[:5]) if custom_vocab else "NIDF, MBWI, IKCA"
        segments = [
            {
                "speaker": "spk_1",
                "start": "00:00:05",
                "end": "00:00:45",
                "start_sec": 5.0,
                "end_sec": 45.0,
                "text": f"네, 참석자 여러분 안녕하십니까. 오늘 회의에서는 {vocab_sample} 관련 후속 사업 연계 및 3차 출장 추진 계획을 협의하겠습니다.",
            },
            {
                "speaker": "spk_2",
                "start": "00:00:46",
                "end": "00:02:10",
                "start_sec": 46.0,
                "end_sec": 130.0,
                "text": "현재 라오스 현지 사업장에서의 1차 진단 결과와 2차 중간보고 내용을 바탕으로, 이번 10월 3차 출장은 12일부터 16일까지 현장 실사와 성과공유회 중심 일정으로 구성하고자 합니다.",
            },
            {
                "speaker": "spk_1",
                "start": "00:02:12",
                "end": "00:03:30",
                "start_sec": 132.0,
                "end_sec": 210.0,
                "text": "NIDF와의 연계 범위에 대해서는 오는 14일까지 실무 차원에서 확정하고, 협회 측 공식 발송은 16일 전후로 진행하도록 정리하겠습니다.",
            },
            {
                "speaker": "spk_3",
                "start": "00:03:32",
                "end": "00:04:15",
                "start_sec": 212.0,
                "end_sec": 255.0,
                "text": "동의합니다. 결과보고서 및 예산 집행 내역도 이번 출장 일정과 맞춰 정합성을 유지하도록 사전 점검을 완료하겠습니다.",
            },
        ]
        full_text = "\n".join(f"[{seg['speaker']}] {seg['text']}" for seg in segments)
        return {
            "metadata": {
                "audio_file": str(audio_path),
                "model": f"{DEFAULT_MODEL} (mock/dry-run)",
                "segments_count": len(segments),
            },
            "segments": segments,
            "full_transcript": full_text,
        }


# ==============================================================================
# 5. Output Formatting & Pipeline Bundle
# ==============================================================================

def format_meeting_input_markdown(
    transcription_result: Dict[str, Any],
    aligned_segments: List[Dict[str, Any]],
    parsed_notes: List[Dict[str, Any]],
    context_cards: List[Dict[str, str]],
    custom_vocab: List[str],
    project_hint: Optional[str] = None,
    memo_raw: Optional[str] = None,
) -> str:
    """meeting-minutes-pipeline 입력용 마크다운 번들을 생성합니다.

    결함 2 최소 수정: 원본 메모 전문(`memo_raw`)을 `## [사용자 자유 메모
    원문]` 섹션에 그대로 삽입한다 (파싱 결과와 별개, 유실 금지).
    """
    meta = transcription_result.get("metadata", {})
    audio_file = meta.get("audio_file", "unknown")
    model = meta.get("model", DEFAULT_MODEL)

    lines = [
        f"# 회의 원시 전사록 및 통합 컨텍스트",
        f"",
        f"- **오디오 파일**: `{audio_file}`",
        f"- **전사 엔진**: `{model}`",
        f"- **세그먼트 수**: {len(aligned_segments)}개",
        f"- **notes.txt 시간 매핑**: {len(parsed_notes)}건 (화면 입력 메모는 아래 세션 선택 자료에 별도 표시)",
        f"- **적용 어휘 사전**: {len(custom_vocab)}개 등록",
    ]
    if project_hint:
        lines.append(f"- **연계 프로젝트**: `{project_hint}`")
    tail = meta.get("trailing_silence") if isinstance(meta, dict) else None
    if isinstance(tail, dict) and tail.get("from"):
        lines.append(
            f"- **꼬리 무음**: `{tail['from']}` 이후는 소리가 거의 없어 전사하지 않음 "
            f"(마지막 발화 끝 `{tail.get('speech_end', tail['from'])}`)"
        )
    cleanup = meta.get("audio_cleanup") if isinstance(meta, dict) else None
    if isinstance(cleanup, dict) and cleanup.get("used_cleaned"):
        lines.append(
            f"- **소리 정리**: 원본은 그대로 두고 정리본(`{cleanup.get('cleaned_file', '')}`)으로 전사함"
        )
    sound_issues = meta.get("recording_issues") if isinstance(meta, dict) else None
    if isinstance(sound_issues, list):
        for issue in sound_issues:
            if isinstance(issue, dict) and issue.get("label"):
                lines.append(f"- **소리 문제**: {issue['label']}")

    # 0. 사용자 자유 메모 원문 (파싱 결과와 별개로 전문 보존 — 유실 금지)
    if memo_raw and memo_raw.strip():
        lines.extend([
            f"",
            f"## [사용자 자유 메모 원문]",
            f"",
            memo_raw.rstrip(),
            f"",
        ])

    # 1. Real-time Notes
    if parsed_notes:
        lines.extend([
            f"",
            f"## [실시간 타임스탬프 메모]",
            f"",
        ])
        for n in parsed_notes:
            if n.get("seconds") is None or not n.get("time_formatted"):
                lines.append(f"- {n['note']}")
            else:
                lines.append(f"- `[{n['time_formatted']}]` {n['note']}")

    # 2. Injected search context
    if context_cards:
        lines.extend([
            f"",
            f"## [지식 검색 연계 맥락]",
            f"",
        ])
        for c in context_cards:
            raw_title = c.get("title", "")
            path = c.get("path", "")
            is_entity = (
                c.get("is_entity")
                or path.startswith("entities/")
                or "/entities/" in path
            )
            if is_entity and "(엔티티 정본)" not in raw_title:
                card_title = f"{raw_title} (엔티티 정본)"
            else:
                card_title = raw_title
            lines.append(f"### {card_title} (`{path}`)")
            if c.get("snippet"):
                lines.append(f"{c['snippet']}")
            lines.append("")

    # 3. Aligned Segments (The Core Transcript)
    lines.extend([
        f"## [상세 전사 세그먼트]",
        f"",
    ])
    for seg in aligned_segments:
        spk = seg.get("speaker", "spk_1")
        start = seg.get("start", "00:00:00")
        end = seg.get("end", "00:00:00")
        text = seg.get("text", "")
        notes = seg.get("matched_notes", [])

        lines.append(f"**[{spk}] {start} ~ {end}**")
        if notes:
            for note in notes:
                lines.append(f"> 📌 *실시간 메모*: {note}")
        lines.append(f"{text}")
        lines.append("")

    return "\n".join(lines)


def _format_transcript_hhmmss(seconds: float) -> str:
    """Transcript download timestamp: always HH:MM:SS (e.g. [00:02:15])."""
    try:
        total = max(0, int(round(float(seconds))))
    except (TypeError, ValueError, OverflowError):
        total = 0
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def _format_srt_timestamp(seconds: float) -> str:
    """SRT cue timestamp: HH:MM:SS,mmm."""
    try:
        total_ms = max(0, int(round(float(seconds) * 1000)))
    except (TypeError, ValueError, OverflowError):
        total_ms = 0
    h, rem = divmod(total_ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_transcript_text(
    segments: List[Dict[str, Any]],
    speaker_names: Optional[Dict[str, str]] = None,
) -> str:
    """Stored segments -> timestamped plain text, one line per segment.

    `[HH:MM:SS] speaker: text`. Empty-text segments are skipped; the result
    is pure formatting of already-stored data. When `speaker_names`
    (`{spk_N: real name}`) is given, mapped labels are shown as real names.
    """
    from .speaker_names import resolve_speaker_name
    lines = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start_sec = parse_offset_to_seconds(seg.get("start_sec", seg.get("start", 0.0)))
        speaker = str(seg.get("speaker") or "spk_1").strip() or "spk_1"
        if speaker_names:
            speaker = resolve_speaker_name(speaker, speaker_names)
        lines.append(f"[{_format_transcript_hhmmss(start_sec)}] {speaker}: {text}")
    return "\n".join(lines) + ("\n" if lines else "")


def format_transcript_srt(
    segments: List[Dict[str, Any]],
    speaker_names: Optional[Dict[str, str]] = None,
) -> str:
    """Stored segments -> SRT subtitles, one cue per segment."""
    from .speaker_names import resolve_speaker_name
    blocks = []
    index = 0
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start_sec = parse_offset_to_seconds(seg.get("start_sec", seg.get("start", 0.0)))
        end_sec = parse_offset_to_seconds(
            seg.get("end_sec", seg.get("end", seg.get("start_sec", start_sec))))
        if end_sec <= start_sec:
            end_sec = start_sec + 1.0
        speaker = str(seg.get("speaker") or "spk_1").strip() or "spk_1"
        if speaker_names:
            speaker = resolve_speaker_name(speaker, speaker_names)
        index += 1
        blocks.append(
            f"{index}\n"
            f"{_format_srt_timestamp(start_sec)} --> {_format_srt_timestamp(end_sec)}\n"
            f"{speaker}: {text}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")



# ==============================================================================
# 5b. 장문 오디오 청크 분할 전사 (단일 호출 출력 한계로 말미가 잘리는 회귀 방지)
# ==============================================================================
# 긴 음성을 한 번에 전사하면 문장 중간에서 끊길 수 있다.
# 임계 초과 오디오는 ffmpeg으로 나누어 전사한 뒤 타임스탬프를 오프셋 보정해 합친다.
# 청크마다 화자 라벨이 1부터 다시 매겨지므로 청크 경계의 화자 동일성은 보장하지
# 않는다. metadata.chunks에 경계와 청크별 finishReason을 남겨 검증한다.

# gemini-transcribe-1 화자분리 15분 캡 여유: 청크 14분(840초), 임계 15분(900초).
CHUNK_THRESHOLD_SEC = 900.0
CHUNK_SECONDS = 840.0
TRANSCRIBE_CHUNK_CONCURRENCY = 3
TRANSCRIBE_CHUNK_CONCURRENCY_MAX = 6

# generateContent 응답 대기 한도. 2026-09-21까지 300초였고, 장문 단일 호출이
# 이 선을 넘나들며 TimeoutError(종료코드 1)를 냈다. 분할이 정상화된 뒤로는
# 청크 하나가 이 시간을 넘길 일이 없으므로 여유를 두되 재시도로 받친다.
GENERATE_TIMEOUT_SEC = 600

# 길이를 끝내 못 잰 오디오를 잘라 나갈 때의 안전 상한 (840초 × 32 ≈ 7.5시간, 8시간 단일 상한 내).
MAX_UNKNOWN_DURATION_CHUNKS = 32


def get_audio_duration_sec(audio_path: Path | str) -> Optional[float]:
    """ffprobe으로 오디오 전체 길이를 잰다. 실패하면 None."""
    try:
        proc = media_process.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(audio_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        return max(0.0, float(proc.stdout.strip().splitlines()[0]))
    except (ValueError, IndexError):
        return None


def measure_audio_duration_sec(
    audio_path: Path | str, *, timeout: float = 1800
) -> Optional[float]:
    """헤더에 길이가 없는 파일을 실제 디코딩해 길이를 잰다. 실패하면 None.

    포털이 브라우저에서 받아 이어붙인 webm은 컨테이너에 길이가 없어
    `get_audio_duration_sec`가 None을 돌려준다. 그 None이 "짧은 파일"과 똑같이
    취급되면 분할이 통째로 건너뛰어지고, 긴 녹음이 단일 호출로 나가 타임아웃
    또는 MAX_TOKENS 잘림을 낸다.
    """
    try:
        proc = media_process.run(
            ["ffmpeg", "-nostats", "-v", "error", "-progress", "pipe:1",
             "-i", str(audio_path), "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout,
        )
    except Exception:
        return None
    best = 0.0
    for line in (proc.stdout or "").splitlines():
        if line.startswith("out_time_us="):
            try:
                best = max(best, float(line.split("=", 1)[1]) / 1_000_000.0)
            except ValueError:
                continue
    return best if best > 0 else None


def resolve_audio_duration_sec(audio_path: Path | str) -> Optional[float]:
    """컨테이너 헤더 → 디코딩 스캔 순으로 길이를 확정한다. 둘 다 실패하면 None."""
    duration = get_audio_duration_sec(audio_path)
    if duration and duration > 0:
        return duration
    return measure_audio_duration_sec(audio_path)


def _encode_chunk(audio_p: Path, start: float, chunk_seconds: float, out: Path) -> "subprocess.CompletedProcess":
    """청크 하나를 잘라 aac로 인코딩한다. 최종 분할과 녹음 중 선전사가 같은 명령을 쓴다.

    선전사 저장분을 최종 실행이 재사용하는 근거가 "같은 구간이면 같은 바이트"이므로
    이 명령을 두 곳에서 따로 적지 않는다.
    """
    return media_process.run(
        ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}",
         "-t", f"{chunk_seconds:.3f}", "-i", str(audio_p),
         "-c:a", "aac", str(out)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600,
    )


def split_audio_chunks(
    audio_path: Path | str, chunk_seconds: float = CHUNK_SECONDS,
    tmp_dir: Optional[Path | str] = None,
    known_duration_sec: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """오디오를 chunk_seconds 길이로 나누고 [(파일, 시작 오프셋)] 목록을 돌려준다.

    길이를 끝내 재지 못해도 원본을 통째로 돌려주지 않는다. 그 폴백이 곧 단일
    호출이고, 단일 호출이 이 함수가 막으려던 잘림·타임아웃의 원인이기 때문이다.
    길이 미상일 때는 내용이 빈 청크가 나올 때까지 잘라 나간다.
    """
    audio_p = Path(audio_path)
    duration = known_duration_sec if (known_duration_sec or 0) > 0 else resolve_audio_duration_sec(audio_p)
    unknown_duration = not duration or duration <= 0
    workdir = Path(tmp_dir) if tmp_dir else make_private_folder(audio_p, ".ax-transcribe-chunks-")
    workdir.mkdir(parents=True, exist_ok=True)
    chunks: List[Dict[str, Any]] = []
    start = 0.0
    index = 0
    try:
        while unknown_duration or start < duration:
            # 2026-09-14 결함 수정: 재인코딩 코덱이 aac이므로 통도 .m4a로 통일한다.
            # 원본 확장자(.webm 등)를 그대로 쓰면 AAC를 WebM 통에 담으려다 실패한다.
            out = workdir / f"chunk_{index:02d}.m4a"
            proc = _encode_chunk(audio_p, start, chunk_seconds, out)
            if proc.returncode != 0 or not out.exists():
                if unknown_duration and chunks:
                    break
                raise RuntimeError(f"오디오 분할 실패 (청크 {index}): {proc.stderr[-500:]}")
            if unknown_duration and chunks:
                # 끝을 지나면 ffmpeg은 성공하되 내용 없는 파일을 남긴다.
                tail_dur = get_audio_duration_sec(out) or 0.0
                if tail_dur < 1.0 or out.stat().st_size < 2048:
                    try:
                        out.unlink()
                    except OSError:
                        pass
                    break
            chunks.append({"path": out, "offset_sec": start})
            start += chunk_seconds
            index += 1
            if unknown_duration and index > MAX_UNKNOWN_DURATION_CHUNKS:
                raise RuntimeError(
                    f"길이 미상 오디오 분할이 {MAX_UNKNOWN_DURATION_CHUNKS}청크를 넘었습니다: {audio_p}"
                )
        if not chunks:
            raise RuntimeError(f"오디오를 한 청크도 만들지 못했습니다: {audio_p}")
    except BaseException:
        if not tmp_dir:
            shutil.rmtree(workdir, ignore_errors=True)
        raise
    return chunks


def offset_segments(segments: List[Dict[str, Any]], offset_sec: float) -> List[Dict[str, Any]]:
    """청크 상대 타임스탬프를 전체 오디오 기준으로 옮긴다."""
    moved: List[Dict[str, Any]] = []
    for seg in segments:
        item = dict(seg)
        start = parse_offset_to_seconds(seg.get("start_sec", seg.get("start", 0.0))) + offset_sec
        end = parse_offset_to_seconds(seg.get("end_sec", seg.get("end", start))) + offset_sec
        item["start_sec"] = round(start, 3)
        item["end_sec"] = round(end, 3)
        item["start"] = format_seconds_to_time(start)
        item["end"] = format_seconds_to_time(end)
        words = item.get("words")
        if isinstance(words, list):
            shifted_words = []
            for word in words:
                if not isinstance(word, dict):
                    continue
                entry = dict(word)
                if "start_sec" in entry:
                    entry["start_sec"] = round(parse_offset_to_seconds(entry["start_sec"]) + offset_sec, 3)
                if "end_sec" in entry:
                    entry["end_sec"] = round(parse_offset_to_seconds(entry["end_sec"]) + offset_sec, 3)
                shifted_words.append(entry)
            item["words"] = shifted_words
        moved.append(item)
    return moved


def merge_chunk_segments(chunk_results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """청크별 세그먼트를 시간순으로 합치고 완전 중복을 제거한다."""
    merged: List[Dict[str, Any]] = []
    seen = set()
    for chunk in chunk_results:
        for seg in offset_segments(chunk.get("segments", []), chunk.get("offset_sec", 0.0)):
            key = (seg.get("speaker"), seg.get("start_sec"), seg.get("text"))
            if key in seen:
                continue
            seen.add(key)
            merged.append(seg)
    merged.sort(key=lambda s: (s.get("start_sec", 0.0), s.get("end_sec", 0.0)))
    return merged


# ------------------------------------------------------------------------------
# 받아 적기 엔진 'llm'
# ------------------------------------------------------------------------------
# gemini-3.5-transcribe는 8분 조각에서 말소리가 이어지는 일부 언어 구간을 통째로
# 건너뛸 수 있고, 범용 모델은 같은 구간을 받아 적는다.
# gemini-3.8-flash는 일부 음성 구간을 blockReason=OTHER로 거듭 차단해
# 쓰지 않는다. 첫 모델이 차단되면 다음 모델로 넘어간다.
# 3.5-flash도 같은 8분 조각에 대해 빈 줄 하나만 내고 STOP, MALFORMED_RESPONSE,
# 정상을 번갈아 낼 수 있다. 빈 응답·형식 오류도 차단처럼 재시도한다.
# 건너뛰기는 조각 길이 문제다: 같은 구간을 1분 조각으로 자르면 정상 분량, 2분이면
# 다시 빠졌다. audioTranscriptionConfig 설정은 실제로 적용됐다(단어 시각·화자 응답
# 확인). 범용 모델의 시각은 「분:초」 추정치이고 화자 이름표는 조각마다 달라진다.
LLM_TRANSCRIBE_MODELS = ("gemini-3.6-flash", "gemini-3.1-pro-preview")
LLM_BLOCK_RETRIES_PER_MODEL = 3


class TranscribeBlockedError(RuntimeError):
    """모델이 응답 없이 요청을 차단했거나 쓸 수 없는 응답을 냈다. 재시도 대상."""


class TranscribeEmptyError(TranscribeBlockedError):
    """정상 종료했지만 받아 적은 발화가 하나도 없다."""


def build_llm_transcribe_prompt(languages: Optional[List[str]] = None,
                                custom_vocabulary: Optional[List[str]] = None) -> str:
    names = [LLM_LANGUAGE_NAMES.get(code, code) for code in (languages or ["ko"])]
    lines = [
        "이 회의 녹음을 들리는 그대로 받아 적으세요.",
        f"회의 언어: {', '.join(names)}. 각 발화는 말한 언어 그대로 적고 번역하지 마세요.",
        "요약하거나 생략하지 말고 모든 발화를 적으세요. 알아들을 수 없는 부분은 [불명확]으로 "
        "표시하고 추측해 채우지 마세요.",
        "각 줄은 [mm:ss] 화자: 발화 형식으로 쓰고, 시각은 이 파일 시작 기준입니다. "
        "화자 이름을 모르면 화자1, 화자2처럼 번호로 구분하세요.",
    ]
    if custom_vocabulary:
        lines.append(f"참고 용어(들릴 때만 이 표기로): {', '.join(custom_vocabulary[:300])}")
    return "\n".join(lines)


_LLM_LINE = re.compile(r"^\s*\[(?:(\d+):)?(\d{1,3}):(\d{2})\]\s*(.*)$")


def parse_llm_transcript(text: str, duration_sec: Optional[float] = None) -> List[Dict[str, Any]]:
    """「[mm:ss] 화자: 발화」 줄을 세그먼트로 바꾼다. 끝 시각은 다음 줄 시작."""
    rows: List[Tuple[float, str, str]] = []
    for line in (text or "").splitlines():
        m = _LLM_LINE.match(line)
        if not m:
            if line.strip() and rows:
                sec, spk, body = rows[-1]
                rows[-1] = (sec, spk, f"{body} {line.strip()}")
            continue
        sec = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        rest = m.group(4).strip()
        speaker, sep, body = rest.partition(":")
        if not sep or len(speaker) > 40:
            speaker, body = "화자", rest
        body = body.strip()
        if body:
            rows.append((float(sec), speaker.strip(), body))
    segments: List[Dict[str, Any]] = []
    for i, (sec, spk, body) in enumerate(rows):
        end = rows[i + 1][0] if i + 1 < len(rows) else (duration_sec or sec)
        end = max(end, sec)
        segments.append({
            "speaker": spk,
            "start": GeminiTranscribeClient._format_hhmmss(sec),
            "end": GeminiTranscribeClient._format_hhmmss(end),
            "start_sec": sec,
            "end_sec": float(end),
            "text": body,
        })
    return segments


def _transcribe_llm_chunk(client: "GeminiTranscribeClient", chunk_path: Path,
                          languages: Optional[List[str]],
                          custom_vocabulary: Optional[List[str]]) -> Dict[str, Any]:
    """차단·빈 응답이면 같은 모델로 다시, 그래도 안 되면 다음 모델로 넘어간다.

    끝까지 빈 응답만 왔다면 정말 말소리가 없는 조각(중간 휴식 등)일 수 있어
    빈 결과로 받되 기록을 남긴다. 차단으로 끝났으면 실패시킨다.
    """
    last: Optional[Exception] = None
    for model in LLM_TRANSCRIBE_MODELS:
        for attempt in range(LLM_BLOCK_RETRIES_PER_MODEL):
            try:
                return client.transcribe_llm(chunk_path, model=model, languages=languages,
                                             custom_vocabulary=custom_vocabulary)
            except TranscribeBlockedError as exc:
                last = exc
                sys.stderr.write(f"[받아 적기] {exc} — 다시 시도합니다\n")
                sys.stderr.flush()
    if isinstance(last, TranscribeEmptyError):
        sys.stderr.write(f"[받아 적기] 모든 시도가 빈 응답 — 말소리 없는 조각으로 보고 넘어갑니다: {chunk_path}\n")
        return {"segments": [], "metadata": {"finishReason": "STOP", "engine": "llm",
                                             "model": None, "empty_after_retries": True}}
    raise RuntimeError(f"받아 적기 모델이 모두 응답을 차단했습니다: {last}")


def _quota_retry_delay_seconds(err: Exception, default: float = 60.0, cap: float = 120.0) -> float:
    """429 오류 본문의 retryDelay(예: 'retryDelay\": \"52s\"')를 읽는다. 없으면 기본값."""
    try:
        match = re.search(r'retryDelay[\\"]+\s*:\s*[\\"]+(\d+)s', str(err))
        if match:
            return min(cap, max(1.0, float(match.group(1))))
    except (ValueError, AttributeError):
        pass
    return default


# 응답 대기 중 끊기거나 시간이 다 된 경우. 2026-09-21까지는 이 계열이
# 재시도 없이 그대로 전체 실패(종료코드 1)로 직행했다.
TRANSIENT_NETWORK_ERRORS = (
    TimeoutError,
    socket.timeout,
    urllib.error.URLError,
    http.client.HTTPException,
    ConnectionError,
)
NETWORK_RETRY_BACKOFF_SEC = (15.0, 45.0, 120.0)


def _transcribe_chunk_with_quota_retry(
    client: "GeminiTranscribeClient",
    chunk_path: Path,
    custom_vocabulary: Optional[List[str]],
    model: str,
    mode: str,
    max_retries: int,
    call=None,
    language_codes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """한 청크를 전사하되 429와 일시적 네트워크 오류는 기다렸다 재시도한다.

    call이 있으면 client.transcribe 대신 그것을 부른다(받아 적기 엔진).
    language_codes가 있으면 청크 호출 힌트로 넘긴다(#218 재전사). 없으면
    기존 기본값을 그대로 둔다.
    """
    attempt = 0
    net_attempt = 0
    while True:
        try:
            if call is not None:
                return call()
            return client.transcribe(
                chunk_path,
                custom_vocabulary=custom_vocabulary,
                model=model or DEFAULT_MODEL,
                mode=mode,
                dry_run=False,
                language_codes=language_codes,
            )
        except RuntimeError as exc:
            message = str(exc)
            code = re.search(r"^API 호출 실패 \((\d{3})", message)
            if isinstance(exc, FileNotReadyError) or (code and int(code.group(1)) >= 500):
                if net_attempt >= len(NETWORK_RETRY_BACKOFF_SEC):
                    raise
                wait = NETWORK_RETRY_BACKOFF_SEC[net_attempt]
                net_attempt += 1
            elif message.startswith("HTTP 429") and attempt < max_retries:
                attempt += 1
                wait = _quota_retry_delay_seconds(exc)
            else:
                raise
            sys.stderr.write(f"[청크 전사] 서비스 일시 오류 — {wait:.0f}초 후 재시도\n")
            sys.stderr.flush()
            time.sleep(wait)
        except TRANSIENT_NETWORK_ERRORS as exc:
            # URLError 계열에는 HTTPError도 들어온다(업로드 단계). 4xx는 기다려도
            # 달라지지 않으므로 재시도하지 않는다.
            if isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500:
                if exc.code != 429 or attempt >= max_retries:
                    raise
                attempt += 1
                wait = _quota_retry_delay_seconds(exc)
                sys.stderr.write(f"[청크 전사] 429 쿼터 초과 — {wait:.0f}초 후 재시도 ({attempt}/{max_retries})\n")
                sys.stderr.flush()
                time.sleep(wait)
                continue
            if net_attempt >= len(NETWORK_RETRY_BACKOFF_SEC):
                raise
            wait = NETWORK_RETRY_BACKOFF_SEC[net_attempt]
            net_attempt += 1
            sys.stderr.write(
                f"[청크 전사] 네트워크 오류({type(exc).__name__}: {exc}) — "
                f"{wait:.0f}초 후 재시도 ({net_attempt}/{len(NETWORK_RETRY_BACKOFF_SEC)})\n"
            )
            sys.stderr.flush()
            time.sleep(wait)


def _raise_for_truncated_result(res: Dict[str, Any], label: str) -> None:
    """응답이 명시적 비STOP 종료면 조용히 합치지 않고 실패시킨다.

    finishReason이 없으면(구 경로·모의 응답) 통과한다. 재시도는 호출부
    (`_transcribe_until_complete`)가 맡고, 여기서는 판정만 한다.
    2026-09-21까지 이 검사가 분할 경로에만 있어, 단일 호출이 MAX_TOKENS로
    잘려도 전사 성공으로 통과했다(2시간 11분 중 15분 52초까지만 실림).
    """
    meta = res.get("metadata")
    if not isinstance(meta, dict):
        return
    reason = meta.get("finishReason") or meta.get("finish_reason")
    if reason is not None and reason != "STOP":
        raise RuntimeError(f"{label} 전사 미완료 종료({reason}): 잘림 방지를 위해 실패 처리합니다.")


def _raise_for_truncated_chunk(res: Dict[str, Any], index: int) -> None:
    """분할 경로용 얇은 겉면 (기존 호출부·시험 유지)."""
    _raise_for_truncated_result(res, f"청크 {index}")


# 잘림(비STOP 종료) 때 같은 입력을 다시 부르는 횟수. 같은
# 청크가 한 번은 한 문장을 끝없이 반복하다 MAX_TOKENS로 끝나고,
# 바로 다음 호출은 STOP으로 끝날 수 있다. 반복 루프는 확률적이라 재호출로 풀린다.
# 세 번 연속 잘리면 입력 자체의 문제로 보고 크게 실패한다.
TRUNCATION_RETRIES = 2


def _transcribe_until_complete(call, label: str,
                               retries: int = TRUNCATION_RETRIES) -> Dict[str, Any]:
    """call()을 부르고, 결과가 잘렸으면 retries회까지 다시 부른다.

    마지막 시도도 잘리면 `_raise_for_truncated_result`의 예외를 그대로 낸다.
    """
    for attempt in range(retries + 1):
        res = call()
        meta = res.get("metadata") if isinstance(res, dict) else None
        reason = meta.get("finishReason") or meta.get("finish_reason") if isinstance(meta, dict) else None
        if reason is None or reason == "STOP" or attempt == retries:
            _raise_for_truncated_result(res, label)
            return res
        sys.stderr.write(
            f"[{label}] 전사가 끝까지 가지 못했습니다({reason}) — "
            f"같은 구간을 다시 전사합니다 ({attempt + 1}/{retries})\n"
        )
        sys.stderr.flush()
    raise AssertionError("unreachable")


def _write_chunk_progress(progress_file: str, done: int, total: int) -> None:
    """분할 전사 진행률을 사이드카 파일에 남긴다 (화면 채움형 링의 유일한 원천).

    호출부(recording_server)가 `AX_TRANSCRIBE_PROGRESS_FILE`을 준 실행에서만
    쓴다. 전사 자체를 방해하지 않도록 실패는 조용히 넘긴다.
    """
    if not progress_file or total <= 0:
        return
    try:
        import datetime as _dt
        payload = json.dumps(
            {"done": int(done), "total": int(total), "at": _dt.datetime.now().isoformat()},
            ensure_ascii=False,
        )
        atomic_write_text(progress_file, payload)
    except Exception:
        pass


# ------------------------------------------------------------------------------
# 꼬리 무음 청크 생략
# ------------------------------------------------------------------------------
# 긴 녹음 끝의 무음 조각을 그대로 보내면 모델이 헛말을 지어낼 수 있고, 작성기가
# 녹음 길이로 계산하는 종료 시각도 부풀려지므로 뺀다.
# 파일 끝에서부터 거꾸로 올라가며 소리가 거의 없는 청크만 뺀다. 중간 무음은
# 건드리지 않는다(쉬는 시간 뒤 회의가 이어질 수 있다). 청크 머리에 소리가
# 있으면 앞 청크에서 이어진 마무리 발언일 수 있으므로 남긴다.
# 평균 음량으로 가르지 않는다 — −43dB 청크가 안 걸려 끝에서부터 세는 판정이
# 깨졌다. silence_end는 닫혀 나오므로(끝≈길이도 꼬리) 소리 구간 초로 판단한다.
# 판별 실패·전부 무음이면 아무것도 빼지 않는다.
TAIL_SILENCE_NOISE_DB = -35.0
TAIL_SILENCE_MIN_DUR_SEC = 2.0
TAIL_SILENT_CHUNK_MAX_ACTIVE_SEC = 60.0
TAIL_SILENT_CHUNK_HEAD_SEC = 60.0
TAIL_SILENT_CHUNK_MAX_HEAD_ACTIVE_SEC = 20.0


def detect_silence_intervals(audio_path: Path | str) -> Optional[List[Tuple[float, Optional[float]]]]:
    """ffmpeg silencedetect로 무음 구간 [(시작, 끝|None)]을 돌려준다. 실패하면 None."""
    try:
        proc = media_process.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_path),
             "-af", f"silencedetect=noise={TAIL_SILENCE_NOISE_DB}dB:d={TAIL_SILENCE_MIN_DUR_SEC}",
             "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    intervals: List[Tuple[float, Optional[float]]] = []
    pending: Optional[float] = None
    for line in (proc.stderr or "").splitlines():
        m = re.search(r"silence_start:\s*(-?[0-9.]+)", line)
        if m:
            pending = max(0.0, float(m.group(1)))
            continue
        m = re.search(r"silence_end:\s*([0-9.]+)", line)
        if m and pending is not None:
            intervals.append((pending, float(m.group(1))))
            pending = None
    if pending is not None:
        intervals.append((pending, None))
    return intervals


def _active_seconds(silences: List[Tuple[float, Optional[float]]], start: float, end: float) -> float:
    """[start, end) 안에서 무음이 아닌 시간(초)."""
    silent = 0.0
    for s_start, s_end in silences:
        stop = end if s_end is None else s_end
        silent += max(0.0, min(end, stop) - max(start, s_start))
    return max(0.0, (end - start) - silent)


def find_trailing_silent_chunks(
    chunks: List[Dict[str, Any]],
    silences: List[Tuple[float, Optional[float]]],
    chunk_seconds: float = CHUNK_SECONDS,
    total_duration_sec: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """파일 끝에 이어진 무음 청크 목록. 모든 청크가 무음이면 판단을 포기하고 빈 목록."""
    found: List[Dict[str, Any]] = []
    for index in reversed(range(len(chunks))):
        start = float(chunks[index]["offset_sec"])
        end = start + chunk_seconds
        if total_duration_sec and total_duration_sec > start:
            end = min(end, total_duration_sec)
        active = _active_seconds(silences, start, end)
        head = _active_seconds(silences, start, min(end, start + TAIL_SILENT_CHUNK_HEAD_SEC))
        if active >= TAIL_SILENT_CHUNK_MAX_ACTIVE_SEC or head >= TAIL_SILENT_CHUNK_MAX_HEAD_ACTIVE_SEC:
            break
        found.append({"index": index, "offset_sec": start, "active_sec": round(active, 1)})
    if len(found) >= len(chunks):
        return []
    return list(reversed(found))


# ------------------------------------------------------------------------------
# 소리 없는 녹음 막기
# ------------------------------------------------------------------------------
# 마이크가 소리를 받지 못하면 처음부터 끝까지 디지털 무음이 녹음되고, 전사 엔진이
# 없는 대화를 지어낼 수 있다. 최대 음량이 이 값 이하면 아무 소리도 녹음되지 않은
# 것이므로 전사를 보내지 않는다. 조용한 회의도 최대 음량은 −40dB 위라 걸리지 않는다.
SILENT_AUDIO_MAX_DB = -80.0
SILENT_AUDIO_MESSAGE = "녹음 파일에 소리가 없습니다"


class SilentAudioError(RuntimeError):
    """녹음 전체가 무음이다. 다시 전사해도 같은 결과라 재시도하지 않는다."""

    safe_to_show = True


def detect_max_volume_db(audio_path: Path | str, head_sec: Optional[float] = None) -> Optional[float]:
    """ffmpeg volumedetect의 최대 음량(dB). head_sec이면 앞쪽만 잰다. 재지 못하면 None."""
    try:
        proc = media_process.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_path),
             *(["-t", f"{head_sec:.3f}"] if head_sec else []),
             "-af", "volumedetect", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    m = re.search(r"max_volume:\s*(-?[0-9.]+|-inf) dB", proc.stderr or "")
    if not m:
        return None
    return float("-inf") if m.group(1) == "-inf" else float(m.group(1))


AUDIO_DROPOUT_MIN_SEC = 60.0


def measure_audio_check(audio_path: Path | str) -> Optional[Dict[str, Any]]:
    """녹음 소리 검사: 최대 음량, 1분 넘게 소리가 아예 없는 구간, 실제로 받은 음성의 초. 재지 못하면 None.

    목록·노트가 「소리 없음」·「소리 끊김」을 띄우고, 작업이 무음 녹음의 전사·작성을 막는 근거다.
    받은 초(received_sec)는 디코딩한 표본 수로 잰다. 컨테이너 시각은 빈 구간을 건너뛰어도 늘어나므로
    녹음 공백(#554)을 가르는 근거로 쓰지 않는다.
    """
    try:
        proc = media_process.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_path),
             "-af", f"silencedetect=noise={SILENT_AUDIO_MAX_DB}dB:d={AUDIO_DROPOUT_MIN_SEC},volumedetect,"
             "astats=measure_perchannel=none",
             "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=1800,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    err = proc.stderr or ""
    m = re.search(r"max_volume:\s*(-?[0-9.]+|-inf) dB", err)
    if not m:
        return None
    peak = float("-inf") if m.group(1) == "-inf" else float(m.group(1))
    spans: List[List[Optional[float]]] = []
    for line in err.splitlines():
        s = re.search(r"silence_start:\s*(-?[0-9.]+)", line)
        if s:
            spans.append([round(max(0.0, float(s.group(1))), 1), None])
            continue
        e = re.search(r"silence_end:\s*([0-9.]+)", line)
        if e and spans and spans[-1][1] is None:
            spans[-1][1] = round(float(e.group(1)), 1)
    silent = peak <= SILENT_AUDIO_MAX_DB
    result: Dict[str, Any] = {"peak_db": None if peak == float("-inf") else round(peak, 1),
                              "silent": silent, "spans": [] if silent else spans}
    samples = re.findall(r"Number of samples:\s*(\d+)", err)
    rates = re.findall(r"Audio: [^\n]*?(\d+) Hz", err)
    if samples and rates and int(rates[-1]) > 0:
        result["received_sec"] = round(int(samples[-1]) / int(rates[-1]), 1)
    return result


def check_audio_has_sound(audio_path: Path | str) -> None:
    """녹음 전체가 무음이면 `SilentAudioError`. 재지 못하면 막지 않는다."""
    peak = detect_max_volume_db(audio_path)
    if peak is not None and peak <= SILENT_AUDIO_MAX_DB:
        shown = "−∞" if peak == float("-inf") else f"{peak:.0f}"
        raise SilentAudioError(f"{SILENT_AUDIO_MESSAGE}(최대 음량 {shown}dB)")


# ------------------------------------------------------------------------------
# 작은 소리·잡음·중간 긴 무음 감지와 정리본 재전사 (2026-10-14, #219)
# ------------------------------------------------------------------------------
# 배경 소음·팬 소리·울림에 목소리가 묻히거나 목소리 자체가 작으면 전사록이
# 엷어지거나 틀린다. 전사 전에 ffmpeg으로 재고, 정리한 사본을 한 번만 전사해
# 나아졌을 때만 쓴다. 원본은 그대로 둔다(잘라내기 사본과 같은 방식).
#  - 작음: ebur128 통합 LUFS가 말소리 수준(-30 LUFS)과 멀리 떨어지면 작음.
#    실측: 보통 크기 440Hz 톤 -21.8 LUFS, 0.05배 톤 -47.8 LUFS.
#  - 잡음: 말 사이 무음 구간의 바닥 소음이 -50dB 위면 잡음.
#    실측: 디지털 무음 구간 -91dB, 낮은 잡음 구간 -42.9dB.
#  - 긴 침묵: 회의 중간에 15초 이상 소리가 없는 구간. 시간 범위로 보고한다.
# 재지 못하면 조용히 건너뛴다(전사를 막지 않는다).
QUIET_LUFS_DB = -30.0
NOISY_FLOOR_DB = -50.0
NOISE_WINDOW_SEC = 0.5
NOISE_SPEECH_CONTRAST_DB = 6.0
LONG_SILENCE_MIN_SEC = 15.0
LONG_SILENCE_EDGE_SEC = 1.0


def measure_integrated_lufs(audio_path: Path | str) -> Optional[float]:
    """ffmpeg ebur128의 통합 음량(LUFS). 재지 못하면 None."""
    try:
        proc = media_process.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_path),
             "-filter_complex", "ebur128", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    matches = re.findall(r"Integrated loudness:\s*\n\s*I:\s*(-?[0-9.]+)", proc.stderr or "")
    if not matches:
        return None
    try:
        return float(matches[-1])
    except ValueError:
        return None


def measure_gap_noise_db(audio_path: Path | str, start_sec: float,
                         end_sec: float) -> Optional[float]:
    """[start, end) 구간의 평균 음량(dB, volumedetect mean_volume). 재지 못하면 None."""
    if end_sec <= start_sec:
        return None
    try:
        proc = media_process.run(
            ["ffmpeg", "-hide_banner", "-nostats",
             "-ss", f"{max(0.0, start_sec):.3f}", "-t", f"{end_sec - start_sec:.3f}",
             "-i", str(audio_path), "-af", "volumedetect", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=300,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    m = re.search(r"mean_volume:\s*(-?[0-9.]+|-inf) dB", proc.stderr or "")
    if not m:
        return None
    return float("-inf") if m.group(1) == "-inf" else float(m.group(1))


def measure_background_noise_db(audio_path: Path | str) -> Optional[float]:
    """Measure sustained lower-energy windows without a silence threshold."""
    try:
        proc = media_process.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_path),
             "-af", ("aresample=48000,asetnsamples=n=24000:p=0,"
                     "astats=metadata=1:reset=1,"
                     "ametadata=print:key=lavfi.astats.Overall.RMS_level"),
             "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    values = re.findall(r"lavfi\.astats\.Overall\.RMS_level=(-?[0-9.]+|-inf)",
                        proc.stderr or "")
    levels = [float(value) for value in values]
    if not levels or max(levels) == float("-inf"):
        return None
    threshold = max(levels) - NOISE_SPEECH_CONTRAST_DB
    floors: List[float] = []
    pause: List[float] = []
    for level in [*levels, max(levels)]:
        if level <= threshold:
            pause.append(level)
            continue
        if len(pause) * NOISE_WINDOW_SEC >= TAIL_SILENCE_MIN_DUR_SEC:
            # Discard half a second at each edge, including any final partial
            # frame, so speech transitions do not turn digital silence noisy.
            floors.append(max(pause[1:-1]))
        pause = []
    return max(floors) if floors else None


def detect_audio_quality(
    audio_path: Path | str,
    duration_sec: Optional[float] = None,
    silences: Optional[List[Tuple[float, Optional[float]]]] = None,
) -> Optional[Dict[str, Any]]:
    """전사 전 소리 상태 진단. 측정이 전부 실패하면 None.

    `{"lufs", "quiet", "noise_db", "noisy", "long_silences", "duration"}`.
    `long_silences`는 회의 중간 [(시작, 끝)]이며 꼬리 무음은 제외한다
    (꼬리는 `find_trailing_silent_chunks`가 따로 다룬다).
    """
    lufs = measure_integrated_lufs(audio_path)
    quiet = lufs is not None and lufs <= QUIET_LUFS_DB
    gaps = silences if silences is not None else detect_silence_intervals(audio_path)
    noise_db = measure_background_noise_db(audio_path)
    if lufs is None and gaps is None and noise_db is None:
        return None
    if gaps is None:
        gaps = []
    duration = duration_sec if (duration_sec or 0) > 0 else resolve_audio_duration_sec(audio_path)
    long_silences: List[Tuple[float, float]] = []
    if duration and duration > 0:
        for start, end in gaps:
            if end is None:
                continue
            if end - start < LONG_SILENCE_MIN_SEC:
                continue
            if end >= duration - LONG_SILENCE_EDGE_SEC:
                continue
            long_silences.append((round(start, 1), round(end, 1)))
    for start, end in gaps:
        if end is None or end - start < TAIL_SILENCE_MIN_DUR_SEC:
            continue
        floor = measure_gap_noise_db(audio_path, start + 0.5, end - 0.5)
        if floor is None:
            continue
        noise_db = floor if noise_db is None else max(noise_db, floor)
    return {
        "lufs": round(lufs, 1) if lufs is not None else None,
        "quiet": quiet,
        "noise_db": round(noise_db, 1) if noise_db not in (None, float("-inf")) else noise_db,
        # Pause duration does not imply quiet audio; use measured loudness.
        "noisy": not quiet and noise_db is not None and noise_db > NOISY_FLOOR_DB,
        "long_silences": long_silences,
        "duration": round(duration, 1) if duration else None,
    }


def build_cleanup_filter(quality: Optional[Dict[str, Any]]) -> Optional[str]:
    """소리 상태에 맞는 ffmpeg 정리 필터. 정리할 것이 없으면 None."""
    if not quality:
        return None
    parts: List[str] = []
    if quality.get("noisy"):
        parts.append("highpass=f=80")
        parts.append("afftdn=nf=-25")
    if quality.get("quiet"):
        parts.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    return ",".join(parts) if parts else None


def make_cleaned_audio_copy(audio_path: Path | str, dest_path: Path | str,
                            quality: Optional[Dict[str, Any]] = None) -> Optional[Path]:
    """정리 필터를 걸어 사본을 만든다. 원본은 건드리지 않는다. 실패하면 None."""
    src = Path(audio_path)
    dest = Path(dest_path)
    if src.resolve() == dest.resolve():
        return None
    filt = build_cleanup_filter(quality)
    if not filt:
        return None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with session_output(dest) as produced:
            proc = media_process.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(src),
                 "-af", filt, "-c:a", "aac", str(produced)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=1800,
            )
    except Exception:
        return None
    if proc.returncode != 0 or not dest.is_file():
        return None
    return dest


# ------------------------------------------------------------------------------
# 회의 언어 설정과 다른 말 감지·자동 재전사 (2026-10-14, #218)
# ------------------------------------------------------------------------------
# 전사 뒤 값싼 문자 분포 검사로 설정 언어와 다른 말을 가린다. 한 번만 다시
# 전사하고 나아졌을 때만 쓴다. 원본 음성·세션 언어 설정은 그대로 둔다.
LANGUAGE_MISMATCH_THRESHOLD = 0.5
LANGUAGE_MISMATCH_MIN_CHARS = 20

# ponytail: script heuristic, per-language models if it misfires.
_KOREAN_LANGUAGE_LABELS = {
    "ko": "한국어", "mn": "몽골어", "uz": "우즈베크어",
    "en": "영어", "ru": "러시아어", "kk": "카자흐어", "ky": "키르기스어",
    "tg": "타지크어", "zh": "중국어", "ja": "일본어", "vi": "베트남어",
    "th": "태국어", "id": "Bahasa Indonesia", "lo": "라오어", "km": "크메르어",
    "tr": "튀르키예어", "ar": "아랍어", "es": "스페인어", "fr": "프랑스어",
    "de": "독일어",
}

_SCRIPT_OF_CODE = {
    "ko": {"hangul"}, "mn": {"cyrillic"},
    "ru": {"cyrillic"}, "kk": {"cyrillic"}, "ky": {"cyrillic"}, "tg": {"cyrillic"},
    "en": {"latin"}, "vi": {"latin"}, "id": {"latin"}, "tr": {"latin"},
    "es": {"latin"}, "fr": {"latin"}, "de": {"latin"}, "uz": {"latin"},
    "zh": {"han"}, "ja": {"kana", "han"},
    "th": {"thai"}, "ar": {"arabic"}, "lo": {"lao"}, "km": {"khmer"},
}

_SCRIPT_OF_LANGUAGE = {
    "hangul": "ko", "cyrillic": "mn", "latin": "en",
    "han": "zh", "kana": "ja", "thai": "th",
    "arabic": "ar", "lao": "lo", "khmer": "km",
}


def _script_of_char(ch: str) -> Optional[str]:
    o = ord(ch)
    if 0xAC00 <= o <= 0xD7A3 or 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F:
        return "hangul"
    if 0x0041 <= o <= 0x005A or 0x0061 <= o <= 0x007A:
        return "latin"
    if 0x0400 <= o <= 0x052F:
        return "cyrillic"
    if 0x3040 <= o <= 0x30FF:
        return "kana"
    if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
        return "han"
    if 0x0E00 <= o <= 0x0E7F:
        return "thai"
    if 0x0600 <= o <= 0x06FF:
        return "arabic"
    if 0x0E80 <= o <= 0x0EFF:
        return "lao"
    if 0x1780 <= o <= 0x17FF:
        return "khmer"
    return None


def detect_language_mismatch(
    segments: List[Dict[str, Any]],
    setting_codes: List[str],
) -> Optional[Dict[str, Any]]:
    """설정 언어 문자 비중이 낮으면 detected 언어 후보를 돌려준다. 불분명하면 None."""
    wanted = set(c for c in (setting_codes or ["ko"]) if c)
    if not wanted:
        wanted = {"ko"}
    counts: Dict[str, int] = {}
    total = 0
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        for ch in str(seg.get("text") or ""):
            script = _script_of_char(ch)
            if script is None:
                continue
            counts[script] = counts.get(script, 0) + 1
            total += 1
    if total < LANGUAGE_MISMATCH_MIN_CHARS:
        return None
    expected_scripts = set()
    for code in wanted:
        expected_scripts |= _SCRIPT_OF_CODE.get(code, set())
    expected = sum(counts.get(s, 0) for s in expected_scripts)
    if expected / total >= LANGUAGE_MISMATCH_THRESHOLD:
        return None
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    detected: List[str] = []
    for script, n in ranked[:2]:
        if n / total < 0.15:
            break
        code = _SCRIPT_OF_LANGUAGE.get(script)
        if code and code not in detected:
            detected.append(code)
    if not detected:
        return None
    return {"detected": detected, "expected_share": round(expected / total, 3), "chars": total}


def _speech_coverage_sec(segments: List[Dict[str, Any]]) -> float:
    """말이 있는 구간의 시간 덮개(초). 겹치는 구간은 한 번만 센다."""
    intervals: List[Tuple[float, float]] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        if not str(seg.get("text") or "").strip():
            continue
        try:
            start = float(seg.get("start_sec"))
            end = float(seg.get("end_sec"))
        except (TypeError, ValueError):
            continue
        if end > start:
            intervals.append((start, end))
    intervals.sort()
    total = 0.0
    cur_start: Optional[float] = None
    cur_end = 0.0
    for start, end in intervals:
        if cur_start is None:
            cur_start, cur_end = start, end
        elif start <= cur_end:
            cur_end = max(cur_end, end)
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    if cur_start is not None:
        total += cur_end - cur_start
    return total


_SPEECH_COVERAGE_EPS = 1e-6


def transcript_is_better(new_segments: List[Dict[str, Any]],
                         old_segments: List[Dict[str, Any]]) -> bool:
    """덮은 말소리가 늘고 빈 구간이 늘지 않았으면 나아진 것이다. 덮개가
    같을 때만 글자 수로 가린다(시각 없는 옛 결과와도 견준다)."""
    def score(segs: List[Dict[str, Any]]) -> Tuple[int, int]:
        chars = 0
        empty = 0
        for seg in segs or []:
            if not isinstance(seg, dict):
                continue
            text = str(seg.get("text") or "").strip()
            if text:
                chars += len(text)
            else:
                empty += 1
        return chars, empty
    new_chars, new_empty = score(new_segments)
    old_chars, old_empty = score(old_segments)
    if new_empty > old_empty:
        return False
    new_cover = _speech_coverage_sec(new_segments)
    old_cover = _speech_coverage_sec(old_segments)
    if abs(new_cover - old_cover) > _SPEECH_COVERAGE_EPS:
        return new_cover > old_cover
    if new_chars > old_chars:
        return True
    return new_chars == old_chars and new_empty < old_empty


def build_language_mismatch_issue(
    setting_codes: List[str],
    detected_codes: List[str],
    used_retry: bool,
) -> Dict[str, Any]:
    """`recording_issues` 기록 한 건. 세션 언어는 건드리지 않는다."""
    import datetime
    def names(codes: List[str]) -> str:
        return "·".join(_KOREAN_LANGUAGE_LABELS.get(c, c) for c in codes)
    detail = (f"설정 {names(list(setting_codes or ['ko']))}, "
              f"실제 {names(list(detected_codes))}가 많음 → 자동 감지로 다시 전사함")
    return {
        "kind": "language_mismatch",
        "label": "언어 설정과 다른 말",
        "detail": detail,
        "ranges": [],
        "fallback": "자동 감지로 다시 전사함" if used_retry else "",
        "outcome": "fixed" if used_retry else "unresolved",
        "at": datetime.datetime.now().isoformat(),
    }


def _bcp47(codes: List[str]) -> List[str]:
    """전사 프롬프트용 BCP-47 우선순위. ko/en은 기존 기본값과 같은 표기를 쓴다."""
    out = []
    for code in codes or ["ko"]:
        out.append({"ko": "ko-KR", "en": "en-US"}.get(code, code))
    return out


def transcribe_with_language_fallback(
    initial_result: Dict[str, Any],
    retry_call,
    *,
    setting_codes: List[str],
    detected_codes: List[str],
) -> Dict[str, Any]:
    """한 번만 다시 전사해 나아졌을 때만 쓴다. 실패해도 원본을 버리지 않는다."""
    try:
        retried = retry_call()
    except Exception:
        return {"result": initial_result, "retried": True, "used_retry": False,
                "issue": build_language_mismatch_issue(setting_codes, detected_codes, False)}
    old_segs = (initial_result or {}).get("segments") or []
    new_segs = (retried or {}).get("segments") or []
    if transcript_is_better(new_segs, old_segs):
        return {"result": retried, "retried": True, "used_retry": True,
                "issue": build_language_mismatch_issue(setting_codes, detected_codes, True)}
    return {"result": initial_result, "retried": True, "used_retry": False,
            "issue": build_language_mismatch_issue(setting_codes, detected_codes, False)}


def build_audio_quality_issues(quality: Optional[Dict[str, Any]], *,
                              used_cleaned: bool = False,
                              tried_cleanup: bool = False) -> List[Dict[str, Any]]:
    """소리 진단을 `recording_issues` 기록([{kind, label, detail, ranges,
    fallback, outcome, at}])으로 바꾼다. outcome은 fixed(정리본 사용) ·
    partial(정리했으나 원본 유지) · unresolved(보고만)이다."""
    import datetime
    if not quality:
        return []
    issues: List[Dict[str, Any]] = []
    at = datetime.datetime.now().isoformat()
    if quality.get("quiet"):
        lufs = quality.get("lufs")
        heard = f"전체 음량 {lufs:.0f} LUFS로 말소리가 작음" if lufs is not None else "말소리가 작음"
        if used_cleaned:
            outcome, label = "fixed", "소리 작음 → 자동으로 키워 전사함"
            detail, fallback = heard + " — 정리본이 나아 그대로 전사", "loudnorm으로 키워 전사함"
        elif tried_cleanup:
            outcome, label = "partial", "소리 작음"
            detail, fallback = heard + " — 정리해도 나아지지 않아 원본 전사", ""
        else:
            outcome, label = "unresolved", "소리 작음"
            detail, fallback = heard, ""
        issues.append({"kind": "quiet_audio", "label": label, "detail": detail,
                       "ranges": [], "fallback": fallback, "outcome": outcome, "at": at})
    if quality.get("noisy"):
        floor = quality.get("noise_db")
        heard = f"말 사이 잡음 {floor:.0f}dB로 높음" if floor is not None else "말 사이 잡음이 높음"
        if used_cleaned:
            outcome, label = "fixed", "잡음 큼 → 잡음 줄여 전사함"
            detail, fallback = heard + " — 정리본이 나아 그대로 전사", "afftdn·highpass로 잡음 줄여 전사함"
        elif tried_cleanup:
            outcome, label = "partial", "잡음 큼"
            detail, fallback = heard + " — 정리해도 나아지지 않아 원본 전사", ""
        else:
            outcome, label = "unresolved", "잡음 큼"
            detail, fallback = heard, ""
        issues.append({"kind": "noisy_audio", "label": label, "detail": detail,
                       "ranges": [], "fallback": fallback, "outcome": outcome, "at": at})
    gaps = quality.get("long_silences") or []
    if gaps:
        ranges = [[format_seconds_to_time(s), format_seconds_to_time(e)] for s, e in gaps]
        if len(ranges) == 1:
            label = f"{ranges[0][0]}–{ranges[0][1]} 소리 없음"
        else:
            label = f"{ranges[0][0]}–{ranges[0][1]} 등 {len(ranges)}곳 소리 없음"
        detail = "말소리 없는 구간: " + ", ".join(f"{a}–{b}" for a, b in ranges)
        issues.append({"kind": "long_silence", "label": label, "detail": detail,
                       "ranges": ranges, "fallback": "", "outcome": "unresolved", "at": at})
    return issues


def _segment_start_sec(seg: Dict[str, Any]) -> float:
    raw = seg.get("start_sec")
    if raw is None:
        raw = seg.get("start", 0.0)
    return parse_offset_to_seconds(raw)


def _segments_in_window(
    segments: List[Dict[str, Any]],
    start_sec: float,
    end_sec: float,
    *,
    inclusive_end: bool = False,
) -> List[Dict[str, Any]]:
    matched: List[Dict[str, Any]] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        pos = _segment_start_sec(seg)
        if pos < start_sec:
            continue
        if pos < end_sec or (inclusive_end and pos <= end_sec):
            matched.append(seg)
    return matched


def _select_cleanup_probe_chunk(
    original: Optional[Dict[str, Any]],
    quality: Optional[Dict[str, Any]] = None,
    duration_sec: Optional[float] = None,
) -> Optional[Tuple[int, float, float, List[Dict[str, Any]]]]:
    total_dur = duration_sec if (duration_sec or 0) > 0 else (quality or {}).get("duration")
    if total_dur is not None and total_dur > 0 and total_dur <= CHUNK_THRESHOLD_SEC:
        return None
    chunks = ((original or {}).get("metadata") or {}).get("chunks") or []
    all_chunks = [
        c for c in chunks
        if isinstance(c, dict) and "index" in c and "offset_sec" in c
    ]
    all_chunks.sort(key=lambda c: (float(c["offset_sec"]), int(c["index"])))
    if sum(1 for c in all_chunks if not c.get("skipped")) < 2:
        return None
    stride = (
        float(all_chunks[1]["offset_sec"]) - float(all_chunks[0]["offset_sec"])
        if float(all_chunks[1]["offset_sec"]) > float(all_chunks[0]["offset_sec"])
        else CHUNK_SECONDS
    )
    orig_segs = (original or {}).get("segments") or []
    long_silences = (quality or {}).get("long_silences") or []
    candidates: List[Tuple[int, float, float, float, float, List[Dict[str, Any]]]] = []
    for pos, chunk in enumerate(all_chunks):
        if chunk.get("skipped"):
            continue
        idx = int(chunk["index"])
        offset = float(chunk["offset_sec"])
        is_last = pos == len(all_chunks) - 1
        if not is_last:
            chunk_len = max(0.0, float(all_chunks[pos + 1]["offset_sec"]) - offset)
        elif total_dur is not None and total_dur > offset:
            chunk_len = min(stride, float(total_dur) - offset)
        else:
            chunk_len = stride
        if chunk_len <= 0:
            continue
        end = offset + chunk_len
        win_segs = _segments_in_window(orig_segs, offset, end, inclusive_end=is_last)
        chars = sum(len(str(s.get("text") or "").strip()) for s in win_segs)
        active_sec = _active_seconds(long_silences, offset, end) if long_silences else chunk_len
        density = chars / max(active_sec, 1.0)
        candidates.append((idx, offset, chunk_len, active_sec, density, win_segs))
    if not candidates:
        return None
    max_len = max(c[2] for c in candidates)
    pool = [c for c in candidates if c[2] >= max_len * 0.25]
    non_silent = [c for c in pool if c[3] > 1.0]
    if non_silent:
        pool = non_silent
    chosen = min(pool, key=lambda c: (c[4], c[0]))
    return chosen[0], chosen[1], chosen[2], chosen[5]


def transcribe_with_audio_cleanup(
    audio_path: Path | str,
    transcribe_once,
    *,
    cleaned_dir: Optional[Path | str] = None,
    quality: Optional[Dict[str, Any]] = None,
    probe_chunk: Optional[Callable[[Path, int, float, float], Dict[str, Any]]] = None,
    transcribe_cleaned: Optional[Callable[[Path, Dict[int, Dict[str, Any]]], Dict[str, Any]]] = None,
    duration_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """원본 전사 후 필요하면 정리본을 한 번만 전사해 나은 쪽을 쓴다.

    `transcribe_once(path)`는 `{"segments": [...]}`를 돌려준다.
    다중 청크에서 `probe_chunk`가 주어지면 대표 청크 한 구간만 먼저 검증해
    개선될 때만 나머지 정리본 청크를 전사한다.
    """
    src = Path(audio_path)
    found = quality if quality is not None else detect_audio_quality(src)
    filt = build_cleanup_filter(found)
    if not filt:
        return {"result": transcribe_once(src), "quality": found,
                "issues": build_audio_quality_issues(found),
                "cleaned_path": None, "used_cleaned": False, "tried_cleanup": False}
    workdir = Path(cleaned_dir) if cleaned_dir else make_private_folder(src, ".ax-clean-audio-")
    cleaned = make_cleaned_audio_copy(src, workdir / f"{src.stem}.cleaned.m4a", found)
    if cleaned is None:
        if not cleaned_dir:
            shutil.rmtree(workdir, ignore_errors=True)
        return {"result": transcribe_once(src), "quality": found,
                "issues": build_audio_quality_issues(found, tried_cleanup=True),
                "cleaned_path": None, "used_cleaned": False, "tried_cleanup": True}
    original = transcribe_once(src)
    probe_meta: Dict[str, Any] = {}
    precomputed_chunks: Optional[Dict[int, Dict[str, Any]]] = None
    probe_choice = (
        _select_cleanup_probe_chunk(original, found, duration_sec)
        if probe_chunk is not None else None
    )
    if probe_choice is not None:
        probe_index, probe_offset, probe_len, orig_window_segs = probe_choice
        try:
            probe_res = probe_chunk(cleaned, probe_index, probe_offset, probe_len)
        except Exception as exc:
            return {"result": original, "quality": found,
                    "issues": build_audio_quality_issues(found, tried_cleanup=True),
                    "cleaned_path": cleaned, "used_cleaned": False, "tried_cleanup": True,
                    "probe_chunk_index": probe_index, "probe_used_cleaned": False,
                    "probe_only": True, "probe_error": str(exc)[:200]}
        probe_segs_offset = offset_segments((probe_res or {}).get("segments") or [], probe_offset)
        probe_better = transcript_is_better(probe_segs_offset, orig_window_segs)
        probe_meta = {
            "probe_chunk_index": probe_index,
            "probe_used_cleaned": probe_better,
            "probe_only": not probe_better,
        }
        if not probe_better:
            return {"result": original, "quality": found,
                    "issues": build_audio_quality_issues(found, used_cleaned=False, tried_cleanup=True),
                    "cleaned_path": cleaned, "used_cleaned": False, "tried_cleanup": True,
                    **probe_meta}
        precomputed_chunks = {
            probe_index: {**(probe_res or {}), "offset_sec": probe_offset}
        }
    try:
        if precomputed_chunks is not None and transcribe_cleaned is not None:
            retried = transcribe_cleaned(cleaned, precomputed_chunks)
        else:
            retried = transcribe_once(cleaned)
    except Exception:
        # 정리본 전사는 선택 개선이다. 실패해도 원본 결과를 버리지 않고
        # 정리 시도를 기록한 채 원본으로 전사를 마친다.
        return {"result": original, "quality": found,
                "issues": build_audio_quality_issues(found, tried_cleanup=True),
                "cleaned_path": cleaned, "used_cleaned": False, "tried_cleanup": True,
                **probe_meta}
    better = transcript_is_better((retried or {}).get("segments") or [],
                                  (original or {}).get("segments") or [])
    return {"result": retried if better else original, "quality": found,
            "issues": build_audio_quality_issues(found, used_cleaned=better, tried_cleanup=True),
            "cleaned_path": cleaned, "used_cleaned": better, "tried_cleanup": True,
            **probe_meta}


# ------------------------------------------------------------------------------
# 전사 분량 검사
# ------------------------------------------------------------------------------
# 전사가 "성공"해도 내용 대부분이 빠질 수 있고, 잘림 재시도로 STOP이 나온 결과도 희박할 수 있다.
DENSITY_MIN_PER_MIN = 150.0
DENSITY_WINDOW_MIN_PER_MIN = 60.0
DENSITY_WINDOW_SEC = 480.0
DENSITY_MIN_ACTIVE_MIN = 3.0


def _active_sec_between(silences: List[Tuple[float, Optional[float]]], a: float, b: float) -> float:
    quiet = 0.0
    for start, end in silences:
        end = b if end is None else end
        lo, hi = max(a, start), min(b, end)
        if hi > lo:
            quiet += hi - lo
    return max(0.0, (b - a) - quiet)


def transcript_density(segments: List[Dict[str, Any]], audio_path: Path | str,
                       duration_sec: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """말소리 1분당 전사 글자 수를 재고 기준 미달 여부를 판정한다.

    길이나 무음 구간을 못 재면 None(판정 보류)을 돌려준다.
    """
    given = duration_sec if (duration_sec or 0) > 0 else None
    # 길이를 받았으면 헤더만 본다(머리말 없는 webm의 전체 디코딩은 긴 녹음에서 느리다).
    measured = get_audio_duration_sec(audio_path) if given else resolve_audio_duration_sec(Path(audio_path))
    duration = given or measured
    if duration and measured and measured < duration:
        # 녹음 기록 길이가 음성보다 길면(끊긴 뒤 기다린 시간이 들어간 경우) 음성 끝 뒤를 「부족」으로 세지 않는다.
        duration = measured
    if not duration:
        return None
    silences = detect_silence_intervals(Path(audio_path))
    if silences is None:
        return None

    def chars_between(a: float, b: float) -> int:
        return sum(len(str(s.get("text") or "")) for s in segments
                   if a <= float(s.get("start_sec") or 0.0) < b)

    active_min = _active_sec_between(silences, 0.0, duration) / 60.0
    total = chars_between(0.0, duration + 1.0)
    result: Dict[str, Any] = {
        "active_min": round(active_min, 1),
        "chars": total,
        "per_min": round(total / active_min) if active_min > 0 else None,
        "windows": [],
        "low": False,
        "reasons": [],
    }
    if active_min < DENSITY_MIN_ACTIVE_MIN:
        # 말소리가 거의 없는 긴 녹음에 글이 있으면 들리지 않는 것을 지어낸 전사다.
        if duration >= DENSITY_MIN_ACTIVE_MIN * 60.0 and total > 0:
            result["low"] = True
            result["reasons"].append("no_speech")
        return result
    if total / active_min < DENSITY_MIN_PER_MIN:
        result["low"] = True
        result["reasons"].append("overall")
    start = 0.0
    while start < duration:
        end = min(duration, start + DENSITY_WINDOW_SEC)
        w_active = _active_sec_between(silences, start, end) / 60.0
        if w_active >= DENSITY_MIN_ACTIVE_MIN:
            w_chars = chars_between(start, end)
            per = w_chars / w_active
            window = {"start_sec": start, "end_sec": end, "active_min": round(w_active, 1),
                      "chars": w_chars, "per_min": round(per)}
            result["windows"].append(window)
            if per < DENSITY_WINDOW_MIN_PER_MIN:
                window["low"] = True
                result["low"] = True
                if "window" not in result["reasons"]:
                    result["reasons"].append("window")
        start += DENSITY_WINDOW_SEC
    return result


# ------------------------------------------------------------------------------
# 청크 결과 중간 저장 (2026-09-22)
# ------------------------------------------------------------------------------
# 09-22 새벽 실행이 17청크 중 5청크를 마친 뒤 제한시간으로 끝나, 재실행이 유료
# 호출 5회를 처음부터 다시 했다. 청크를 마칠 때마다 결과를 세션 폴더에 남기고,
# 같은 음성·모델·분할 조건의 재실행이면 그 청크를 다시 부르지 않는다. 전사
# 번들을 다 쓰면 지운다. 어휘 사전은 야간 위키 갱신으로 매번 조금씩 달라지므로
# 판정 열쇠에 넣지 않는다(넣으면 이어받기가 사실상 작동하지 않는다).
CHECKPOINT_DIRNAME = ".transcribe_chunks"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _checkpoint_key(audio_p: Path, model: str, mode: str, chunk_seconds: float) -> str:
    # 어휘 사전은 열쇠에 넣지 않는다. 야간 위키 갱신으로 달라져 이어받기가 안 된다.
    raw = f"{_file_sha256(audio_p)}|{model or DEFAULT_MODEL}|{mode}|{chunk_seconds:.3f}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _checkpoint_mode(engine: str, mode: str, languages: Optional[List[str]]) -> str:
    return mode if engine == "transcribe" else f"llm:{mode}:{','.join(sorted(set(languages or ['ko'])))}"


# ------------------------------------------------------------------------------
# 녹음 중 선전사 저장소 (2026-10-14)
# ------------------------------------------------------------------------------
# 회의록을 녹음이 끝난 뒤 몇 분 안에 내려고, 녹음 중에 다 찬 청크를 미리 받아 적는다.
# 위 이어받기 저장소는 열쇠가 "음성 파일 통째의 해시"라 자라는 파일에서는 쓸 수 없고
# (그리고 다른 열쇠 폴더를 지운다), 그래서 따로 둔다. 여기 열쇠는 "실제로 모델에 보낸
# 청크 바이트"의 해시다. 최종 실행이 같은 구간을 같은 명령(_encode_chunk)으로 잘라
# 바이트가 같으면 재사용하고, 다르면 그냥 못 찾은 것(한 번 더 호출)일 뿐 틀린 전사가
# 나가지 않는다. 어휘 사전(전사 엔진만)과 회의 언어(받아 적기 엔진)가 달라지면 열쇠가
# 달라져 최종 실행이 그 청크를 다시 받아 적는다. 제목은 전사 호출에 들어가지 않는다.
PRETRANSCRIBE_DIRNAME = ".pretranscribe"
# 이 모듈이 녹음 중 선전사(PretranscribeWorker)와 저장소·열쇠 계약을 지킨다는 표시.
# 호스트가 다른 전사 모듈을 끼우면 이 이름이 없을 때 일꾼은 돌지 않는다.
PRETRANSCRIBE_COMPATIBLE = True


def _vocab_digest(vocab: Optional[List[str]]) -> str:
    return hashlib.sha256("\n".join(vocab or []).encode("utf-8")).hexdigest()[:16]


def _pretranscribe_key(chunk_path: Path, index: int, offset_sec: float, chunk_seconds: float,
                       model: str, engine: str, mode: str, languages: Optional[List[str]],
                       vocab: Optional[List[str]]) -> str:
    # 받아 적기 엔진은 어휘를 모델에 넘기지 않으므로 열쇠에도 넣지 않는다.
    vocab_part = _vocab_digest(vocab) if engine == "transcribe" else "-"
    raw = (f"{_file_sha256(chunk_path)}|{index}|{offset_sec:.3f}|{chunk_seconds:.3f}|"
           f"{model or DEFAULT_MODEL}|{engine}|{_checkpoint_mode(engine, mode, languages)}|{vocab_part}")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _load_pretranscribed(pre_dir: Optional[Path | str], key: str, offset_sec: float) -> Optional[Dict[str, Any]]:
    if not pre_dir:
        return None
    return _load_chunk_checkpoint(Path(pre_dir), key, offset_sec)


def _prepare_checkpoint_dir(root: Optional[Path | str], key: str) -> Optional[Path]:
    """이번 열쇠의 저장 폴더를 만들고, 다른 음성·조건의 옛 저장분은 지운다."""
    if not root:
        return None
    base = Path(root)
    try:
        require_session_folders(base / "entry", create=True)
        base.mkdir(parents=True, exist_ok=True)
        for child in base.iterdir():
            if child.name == key:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()
        target = base / key
        target.mkdir(exist_ok=True)
        return target
    except OSError:
        return None


def _load_chunk_checkpoint(ckpt_dir: Optional[Path], index: "int | str", offset_sec: float) -> Optional[Dict[str, Any]]:
    if ckpt_dir is None:
        return None
    try:
        name = f"chunk_{index:02d}.json" if isinstance(index, int) else f"{index}.json"
        data = json.loads(read_session_text(ckpt_dir / name, encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or abs(float(data.get("offset_sec", -1)) - offset_sec) > 0.01:
        return None
    reason = data.get("finishReason")
    if reason is not None and reason != "STOP":
        return None
    if not isinstance(data.get("segments"), list):
        return None
    return data


def _save_chunk_checkpoint(ckpt_dir: Optional[Path], index: "int | str", offset_sec: float,
                           segments: List[Dict[str, Any]], finish_reason: Any) -> None:
    """저장 실패는 전사를 막지 않는다 (이어받기만 못 할 뿐)."""
    if ckpt_dir is None:
        return
    try:
        target = ckpt_dir / (f"chunk_{index:02d}.json" if isinstance(index, int) else f"{index}.json")
        atomic_write_text(target, json.dumps({
            "offset_sec": offset_sec,
            "finishReason": finish_reason,
            "segments": segments,
        }, ensure_ascii=False))
    except OSError:
        pass


def clear_chunk_checkpoints(root: Optional[Path | str]) -> None:
    if root:
        shutil.rmtree(Path(root), ignore_errors=True)


def pretranscribe_chunk(
    client: "GeminiTranscribeClient",
    audio_path: Path | str,
    index: int,
    pre_dir: Path | str,
    custom_vocabulary: Optional[List[str]] = None,
    model: str = "",
    mode: str = "diarized",
    engine: str = "transcribe",
    languages: Optional[List[str]] = None,
    max_retries_per_chunk: int = 6,
) -> str:
    """자라는 녹음에서 index번째 청크를 잘라 받아 적고 선전사 저장소에 남긴다.

    최종 분할과 같은 경계(index × CHUNK_SECONDS)·같은 인코딩 명령을 쓴다. 이미 있으면
    부르지 않는다. 돌려주는 값: "new"(새로 받아 적음) | "exists"(이미 있음) |
    "short"(청크가 아직 다 안 참).
    """
    audio_p = Path(audio_path)
    offset = index * CHUNK_SECONDS
    workdir = make_private_folder(audio_p, ".ax-pretranscribe-")
    try:
        out = workdir / f"chunk_{index:02d}.m4a"
        proc = _encode_chunk(audio_p, offset, CHUNK_SECONDS, out)
        if proc.returncode != 0 or not out.exists():
            raise RuntimeError(f"선전사 청크 분할 실패 (청크 {index}): {proc.stderr[-300:]}")
        got = get_audio_duration_sec(out) or 0.0
        if got < CHUNK_SECONDS - 0.5:
            return "short"  # 오디오가 늦게 쌓였다. 다음에 다시 본다.
        key = _pretranscribe_key(out, index, offset, CHUNK_SECONDS, model, engine, mode,
                                 languages, custom_vocabulary)
        target = Path(pre_dir)
        target.mkdir(parents=True, exist_ok=True)
        if _load_pretranscribed(target, key, offset) is not None:
            return "exists"
        llm_call = None
        if engine == "llm":
            llm_call = lambda: _transcribe_llm_chunk(client, out, languages, None)  # noqa: E731
        res = _transcribe_until_complete(
            lambda: _transcribe_chunk_with_quota_retry(
                client, out, custom_vocabulary, model, mode, max_retries_per_chunk, call=llm_call),
            f"선전사 청크 {index}",
        )
        meta = res.get("metadata", {}) if isinstance(res.get("metadata"), dict) else {}
        reason = meta.get("finishReason") or meta.get("finish_reason")
        _save_chunk_checkpoint(target, key, offset, res.get("segments", []), reason)
        return "new"
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# 받아 적기 엔진은 같은 입력에 가끔 거의 빈 결과를 STOP으로 낼 수 있고, 긴 조각의
# 글이 시각 하나에 몰리면 화면에서 구간이 건너뛴 것처럼 보인다.
REFINE_PIECE_SEC = 120.0
REFINE_MIN_ACTIVE_SEC = 60.0
REFINE_LUMP_FRACTION = 0.5
REFINE_SPARSE_GAIN = 1.2
REFINE_LUMP_KEEP = 0.8
REFINE_LUMP_MIN_CHARS = 600

SuspectReason = Literal["sparse", "lumped"]


class RefineRecord(TypedDict, total=False):
    reason: SuspectReason
    chars_before: int
    chars_after: int
    piece_sec: float
    outcome: Literal["used_refined", "kept_original"]
    error: str


REFINE_RECOVERABLE = (RuntimeError, OSError, subprocess.SubprocessError, http.client.HTTPException)


def _segments_chars(segments: List[Dict[str, Any]]) -> int:
    return sum(len(str(s.get("text") or "")) for s in segments)


def suspect_chunk_reason(segments: List[Dict[str, Any]], active_sec: float,
                         chunk_sec: float) -> Optional[SuspectReason]:
    if active_sec < REFINE_MIN_ACTIVE_SEC:
        return None
    if _segments_chars(segments) / (active_sec / 60.0) < DENSITY_MIN_PER_MIN:
        return "sparse"
    for seg in segments:
        span = float(seg.get("end_sec") or 0.0) - float(seg.get("start_sec") or 0.0)
        if span >= chunk_sec * REFINE_LUMP_FRACTION and len(str(seg.get("text") or "")) > REFINE_LUMP_MIN_CHARS:
            return "lumped"
    return None


def refine_suspect_chunk(
    chunk_path: Path | str, segments: List[Dict[str, Any]], active_sec: float,
    transcribe_piece: Callable[[Path], Dict[str, Any]], piece_sec: float = REFINE_PIECE_SEC,
) -> Tuple[List[Dict[str, Any]], Optional[RefineRecord]]:
    path = Path(chunk_path)
    duration = get_audio_duration_sec(path) or CHUNK_SECONDS
    reason = suspect_chunk_reason(segments, active_sec, duration)
    if reason is None:
        return segments, None
    before = _segments_chars(segments)
    record: RefineRecord = {"reason": reason, "chars_before": before, "piece_sec": piece_sec}
    workdir = make_private_folder(path, ".ax-refine-")
    try:
        pieces: List[Dict[str, Any]] = []
        start, index = 0.0, 0
        while start < duration - 0.5:
            out = workdir / f"piece_{index:02d}.m4a"
            proc = _encode_chunk(path, start, piece_sec, out)
            if proc.returncode != 0 or not out.exists():
                raise RuntimeError(f"재분할 실패 (조각 {index}): {external_failure_sentence(proc.stderr)}")
            res = transcribe_piece(out)
            pieces.append({"segments": res.get("segments", []), "offset_sec": start})
            start += piece_sec
            index += 1
        refined = merge_chunk_segments(pieces)
    except REFINE_RECOVERABLE as exc:
        record.update(outcome="kept_original", error=public_error(exc))
        return segments, record
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    after = _segments_chars(refined)
    record["chars_after"] = after
    take = after > before * REFINE_SPARSE_GAIN if reason == "sparse" else after >= before * REFINE_LUMP_KEEP
    record["outcome"] = "used_refined" if take else "kept_original"
    return (refined if take else segments), record


def _refine_chunk_result(client, chunk, index, segments, silences, engine, languages,
                         custom_vocabulary, model, mode, max_retries, language_codes):
    offset = float(chunk["offset_sec"])
    length = get_audio_duration_sec(chunk["path"]) or CHUNK_SECONDS
    active = (_active_seconds(silences, offset, offset + length)
              if silences is not None else length)

    def piece(path: Path) -> Dict[str, Any]:
        llm_call = None
        if engine == "llm":
            llm_call = lambda: _transcribe_llm_chunk(client, path, languages, None)  # noqa: E731
        return _transcribe_until_complete(
            lambda: _transcribe_chunk_with_quota_retry(
                client, path, custom_vocabulary, model, mode, max_retries,
                call=llm_call, language_codes=language_codes),
            f"청크 {index} 재전사")

    return refine_suspect_chunk(chunk["path"], segments, active, piece)


def _transcribe_single_chunk(
    client: "GeminiTranscribeClient",
    chunk_path: Path,
    index: int,
    *,
    custom_vocabulary: Optional[List[str]] = None,
    model: str = "",
    mode: str = "diarized",
    max_retries_per_chunk: int = 6,
    engine: str = "transcribe",
    languages: Optional[List[str]] = None,
    language_codes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    llm_call = None
    if engine == "llm":
        # 어휘 목록은 넘기지 않는다: 지시문에
        # 용어를 늘어놓으면 들리지 않은 용어를 끼워 넣을 위험이 있다.
        llm_call = (lambda p=chunk_path: _transcribe_llm_chunk(client, p, languages, None))
    res = _transcribe_until_complete(
        lambda: _transcribe_chunk_with_quota_retry(
            client, chunk_path, custom_vocabulary, model, mode,
            max_retries_per_chunk, call=llm_call,
            language_codes=language_codes,
        ),
        f"청크 {index}",
    )
    meta = res.get("metadata", {}) if isinstance(res.get("metadata"), dict) else {}
    reason = meta.get("finishReason") or meta.get("finish_reason")
    return {
        "segments": res.get("segments", []),
        "finishReason": reason,
        "metadata": meta,
    }


def _build_chunk_receipt(
    index: int,
    offset_sec: float,
    segments: List[Dict[str, Any]],
    reason: Any,
    *,
    engine: str,
    metadata: Optional[Dict[str, Any]] = None,
    refine: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    receipt: Dict[str, Any] = {
        "index": index,
        "offset_sec": offset_sec,
        "segments": len(segments),
        "finishReason": reason,
    }
    if engine == "llm" and metadata is not None:
        receipt["model"] = metadata.get("model")
        if metadata.get("empty_after_retries"):
            receipt["empty_after_retries"] = True
    if refine:
        receipt["refined"] = refine
    return receipt


def _resolve_chunk_concurrency(
    max_workers: Optional[int] = None,
    *,
    default: int = 1,
) -> int:
    if max_workers is not None:
        workers = int(max_workers)
    else:
        raw = (os.environ.get("AX_TRANSCRIBE_CONCURRENCY") or "").strip()
        try:
            workers = int(raw) if raw else default
        except ValueError:
            workers = default
    return max(1, min(TRANSCRIBE_CHUNK_CONCURRENCY_MAX, workers))


def transcribe_chunked(
    client: "GeminiTranscribeClient",
    audio_path: Path | str,
    custom_vocabulary: Optional[List[str]] = None,
    model: str = "",
    mode: str = "diarized",
    max_retries_per_chunk: int = 6,
    known_duration_sec: Optional[float] = None,
    checkpoint_dir: Optional[Path | str] = None,
    engine: str = "transcribe",
    languages: Optional[List[str]] = None,
    precache_dir: Optional[Path | str] = None,
    language_codes: Optional[List[str]] = None,
    precomputed_chunks: Optional[Dict[int, Dict[str, Any]]] = None,
    max_workers: Optional[int] = None,
) -> Dict[str, Any]:
    """긴 오디오를 청크로 나누어 전사하고 transcribe()와 같은 형태로 합친다.

    engine="llm"이면 청크마다 범용 모델 받아 적기(`_transcribe_llm_chunk`)를 쓴다.
    language_codes가 있으면 transcribe 엔진의 청크 호출마다 힌트로 넘긴다
    (#218 재전사). 없으면 기존 기본값을 그대로 둔다.

    청크 호출 사이에는 분당 쿼터가 찰 수 있다. 429 응답의 retryDelay를
    존중해 같은 청크만 한정 재시도한다(최대 max_retries_per_chunk회).
    transcribe() 본체의 즉시 중단 원칙은 그대로 둔다.
    """
    audio_p = Path(audio_path)
    precomputed = precomputed_chunks or {}
    chunks = split_audio_chunks(audio_p, chunk_seconds=CHUNK_SECONDS,
                                known_duration_sec=known_duration_sec)
    chunk_results: List[Dict[str, Any]] = []
    receipts: List[Dict[str, Any]] = []
    silences = detect_silence_intervals(audio_p) if len(chunks) > 1 else None
    tail_silent = (
        find_trailing_silent_chunks(chunks, silences, CHUNK_SECONDS, known_duration_sec)
        if silences is not None else []
    )
    tail_silent = [item for item in tail_silent if item["index"] not in precomputed]
    skipped = {item["index"]: item for item in tail_silent}
    work = [(i, c) for i, c in enumerate(chunks) if i not in skipped]
    ckpt_dir: Optional[Path] = None
    if checkpoint_dir:
        try:
            ckpt_dir = _prepare_checkpoint_dir(
                checkpoint_dir, _checkpoint_key(
                    audio_p, model, _checkpoint_mode(engine, mode, languages),
                    CHUNK_SECONDS))
        except OSError:
            ckpt_dir = None
    # 분할 진행률 사이드카(계획 §3.2). 환경변수가 없으면 아무것도 쓰지 않는다.
    progress_file = os.environ.get("AX_TRANSCRIBE_PROGRESS_FILE") or ""
    _write_chunk_progress(progress_file, 0, len(work))
    workers = _resolve_chunk_concurrency(max_workers)
    done = 0
    progress_lock = threading.Lock()
    abort_event = threading.Event()

    def _advance_progress() -> None:
        nonlocal done
        with progress_lock:
            done += 1
            _write_chunk_progress(progress_file, done, len(work))

    def _run_chunk(index: int, chunk: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        if abort_event.is_set():
            return {"segments": [], "offset_sec": chunk["offset_sec"]}, {"index": index, "aborted": True}
        try:
            pre_chunk = precomputed.get(index)
            if (pre_chunk is not None
                    and abs(float(pre_chunk.get("offset_sec", chunk["offset_sec"])) - chunk["offset_sec"]) <= 0.01):
                segments = list(pre_chunk.get("segments") or [])
                reason = pre_chunk.get("finishReason")
                segments, refine = _refine_chunk_result(
                    client, chunk, index, segments, silences, engine, languages,
                    custom_vocabulary, model, mode, max_retries_per_chunk, language_codes)
                receipt = _build_chunk_receipt(
                    index, chunk["offset_sec"], segments, reason,
                    engine=engine, metadata=pre_chunk.get("metadata") or {}, refine=refine,
                )
                receipt["from_probe"] = True
                _advance_progress()
                return {"segments": segments, "offset_sec": chunk["offset_sec"]}, receipt
            cached = _load_chunk_checkpoint(ckpt_dir, index, chunk["offset_sec"])
            from_pre = False
            if cached is None and precache_dir:
                # 녹음 중 선전사 저장분: 보낼 청크 바이트가 같을 때만 쓴다.
                try:
                    cached = _load_pretranscribed(precache_dir, _pretranscribe_key(
                        Path(chunk["path"]), index, chunk["offset_sec"], CHUNK_SECONDS,
                        model, engine, mode, languages, custom_vocabulary), chunk["offset_sec"])
                except OSError:
                    cached = None
                from_pre = cached is not None
            refine: Optional[Dict[str, Any]] = None
            chunk_meta: Optional[Dict[str, Any]] = None
            if cached is not None:
                segments = cached["segments"]
                reason = cached.get("finishReason")
                if from_pre:
                    segments, refine = _refine_chunk_result(
                        client, chunk, index, segments, silences, engine, languages,
                        custom_vocabulary, model, mode, max_retries_per_chunk, language_codes)
            else:
                chunk_out = _transcribe_single_chunk(
                    client,
                    chunk["path"],
                    index,
                    custom_vocabulary=custom_vocabulary,
                    model=model,
                    mode=mode,
                    max_retries_per_chunk=max_retries_per_chunk,
                    engine=engine,
                    languages=languages,
                    language_codes=language_codes,
                )
                segments = chunk_out["segments"]
                reason = chunk_out["finishReason"]
                chunk_meta = chunk_out["metadata"]
                segments, refine = _refine_chunk_result(
                    client, chunk, index, segments, silences, engine, languages,
                    custom_vocabulary, model, mode, max_retries_per_chunk, language_codes)
                _save_chunk_checkpoint(ckpt_dir, index, chunk["offset_sec"], segments, reason)
            receipt = _build_chunk_receipt(
                index, chunk["offset_sec"], segments, reason,
                engine=engine, metadata=chunk_meta, refine=refine,
            )
            if cached is not None:
                receipt["from_pretranscribe" if from_pre else "from_checkpoint"] = True
            _advance_progress()
            return {"segments": segments, "offset_sec": chunk["offset_sec"]}, receipt
        except BaseException:
            abort_event.set()
            raise

    resumed = 0
    pre_hits: List[int] = []
    results: List[Optional[Tuple[Dict[str, Any], Dict[str, Any]]]] = [None] * len(work)
    try:
        if workers <= 1 or len(work) <= 1:
            for pos, (index, chunk) in enumerate(work):
                results[pos] = _run_chunk(index, chunk)
        else:
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(work)))
            future_to_pos: Dict[concurrent.futures.Future[Tuple[Dict[str, Any], Dict[str, Any]]], int] = {}
            try:
                future_to_pos = {
                    executor.submit(_run_chunk, index, chunk): pos
                    for pos, (index, chunk) in enumerate(work)
                }
                for future in concurrent.futures.as_completed(future_to_pos):
                    pos = future_to_pos[future]
                    chunk_res, receipt = future.result()
                    if receipt.get("aborted"):
                        continue
                    results[pos] = (chunk_res, receipt)
            except BaseException:
                abort_event.set()
                for future in future_to_pos:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
                raise
            else:
                executor.shutdown(wait=True)
        for pos in range(len(work)):
            item = results[pos]
            if item is None:
                continue
            chunk_res, receipt = item
            chunk_results.append(chunk_res)
            receipts.append(receipt)
            if receipt.get("from_checkpoint"):
                resumed += 1
            elif receipt.get("from_pretranscribe"):
                pre_hits.append(receipt["index"])
        for item in tail_silent:
            receipts.append({
                "index": item["index"],
                "offset_sec": item["offset_sec"],
                "segments": 0,
                "finishReason": None,
                "skipped": "trailing_silence",
                "active_sec": item["active_sec"],
            })
    finally:
        for chunk in chunks:
            if Path(chunk["path"]) != audio_p:
                try:
                    Path(chunk["path"]).unlink()
                except OSError:
                    pass
        try:
            workdir = Path(chunks[0]["path"]).parent
            if workdir.name.lstrip(".").startswith("ax-transcribe-chunks-"):
                workdir.rmdir()
        except (OSError, IndexError):
            pass
    merged = merge_chunk_segments(chunk_results)
    metadata: Dict[str, Any] = {
        "audio_file": str(audio_p),
        "model": model or DEFAULT_MODEL,
        "segments_count": len(merged),
        "chunked": True,
        "engine": engine,
        "chunks": receipts,
        "speaker_continuity": "청크마다 화자 라벨이 1부터 다시 매겨지므로 경계 화자 동일성은 미보장",
    }
    if resumed:
        metadata["chunks_from_checkpoint"] = resumed
    if pre_hits:
        metadata["chunks_from_pretranscribe"] = len(pre_hits)
    if tail_silent:
        silence_from = float(tail_silent[0]["offset_sec"])
        ends = [float(s.get("end_sec", 0.0)) for s in merged if isinstance(s.get("end_sec"), (int, float))]
        speech_end = min(max(ends), silence_from) if ends else silence_from
        metadata["trailing_silence"] = {
            "from_sec": round(silence_from, 3),
            "from": format_seconds_to_time(silence_from),
            "speech_end_sec": round(speech_end, 3),
            "speech_end": format_seconds_to_time(speech_end),
            "skipped_chunks": [item["index"] for item in tail_silent],
            "total_duration_sec": round(known_duration_sec, 3) if known_duration_sec else None,
        }
    return {
        "metadata": metadata,
        "segments": merged,
        "full_transcript": "\n".join(s.get("text", "") for s in merged if s.get("text")),
    }


WHISPER_PART_SEC = 240
LOCAL_RECEIPT_ENGINES = ("whisper", "whisper-cli", "gemini")


def receipt_engine_matches(engine: str, expected: str) -> bool:
    return engine == expected or engine in LOCAL_RECEIPT_ENGINES


class LocalTranscriptionError(RuntimeError):
    def __init__(self, stage, returncode=None, detail=""):
        super().__init__(stage if returncode is None else f"{stage} exit {returncode}")
        self.stage = stage
        self.returncode = returncode
        self.detail = detail


def _stderr_detail(raw):
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    lines = [sanitize_detail(line.strip()) for line in text.splitlines() if line.strip()]
    tail = " | ".join(lines[-5:])
    return sanitize_detail(tail)


def whisper_language(selection):
    code = clean_meeting_language(selection)
    return code if code and "-" not in code and code != "ky" else "auto"


def _run_tool(stage, command, language, should_cancel):
    if should_cancel and should_cancel():
        raise InterruptedError
    cancelling = {"should_cancel": should_cancel} if should_cancel else {}
    proc = media_process.run(command, check=False, timeout=3600, **cancelling,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        detail = _stderr_detail(proc.stderr)
        log.warning("local transcribe failed: stage=%s returncode=%s language=%s detail=%s",
                    stage, proc.returncode, language, detail)
        raise LocalTranscriptionError(stage, returncode=proc.returncode, detail=detail)


def _to_wav(audio, work, language, should_cancel):
    wav = Path(work) / "input.wav"
    _run_tool("ffmpeg", ["ffmpeg", "-nostdin",
                         "-i", audio, "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav],
              language, should_cancel)
    return wav


def transcribe_whisper(audio, model, language, should_cancel=None, *,
                       part_sec=None, progress_file=""):
    with tempfile.TemporaryDirectory() as work:
        wav = _to_wav(audio, work, language, should_cancel)
        parts = list(_wav_parts(wav, part_sec)) if part_sec else [(0, wav)]
        segments = []
        _write_chunk_progress(progress_file, 0, len(parts))
        for done, (offset, part) in enumerate(parts, 1):
            output = part.with_name(f"speech-{offset}")
            _run_tool("whisper-cli",
                      ["whisper-cli", "-m", model, "-l", language, "-mc", "0", "-f", part, "-oj", "-of", output],
                      language, should_cancel)
            data = json.loads(read_session_text(output.with_suffix(".json"), encoding="utf-8"))
            segments += [{"start_sec": offset + row["offsets"]["from"] / 1000,
                          "end_sec": offset + row["offsets"]["to"] / 1000, "text": row["text"].strip()}
                         for row in data["transcription"] if row["text"].strip()
                         and not re.fullmatch(r"\[.*?\]|\(.*?\)", row["text"].strip())]
            _write_chunk_progress(progress_file, done, len(parts))
        return segments


def _wav_parts(wav, seconds):
    with wave.open(str(wav), "rb") as source:
        rate = source.getframerate()
        offset = 0
        while frames := source.readframes(rate * seconds):
            part = wav.with_name(f"part-{offset}.wav")
            with wave.open(str(part), "wb") as out:
                out.setparams(source.getparams())
                out.writeframes(frames)
            yield offset, part
            offset += seconds


def run_transcription_pipeline(
    audio_path: Path | str,
    notes_path: Optional[Path | str] = None,
    project: Optional[str] = None,
    query: Optional[str] = None,
    model: str = DEFAULT_MODEL,
    mode: str = "diarized",
    output_md: Optional[Path | str] = None,
    output_json: Optional[Path | str] = None,
    dry_run: bool = False,
    with_context: bool = False,
    engine: str = "transcribe",
    languages: Optional[List[str]] = None,
    enable_audio_cleanup: bool = True,
    max_workers: Optional[int] = None,
) -> Dict[str, Any]:
    """오디오 전사, Custom Vocab 추출, 메모 정합, 지식 검색 맥락 주입, 마크다운 번들 생성을 원스톱으로 수행합니다.

    `[지식 검색 연계 맥락]` 절은 기본으로 넣지 않는다 — 자동
    추출 후보가 이 회의와 무관할 수 있어 작성 에이전트의 1c 맥락 조사를
    대신하지 못하게 한다. `--with-context`를 줄 때만 기존 동작(조회·삽입)을
    한다.

    작은 소리·잡음은 전사 전에 재고 정리 사본을 한 번만 전사해 나을 때만
    쓴다(#219, `enable_audio_cleanup=False`로 끈다). 원본은 그대로 둔다.
    """
    audio_p = Path(audio_path)
    if not audio_p.exists() and not dry_run:
        raise FileNotFoundError(f"오디오 파일을 찾을 수 없습니다: {audio_p}")

    # 1. Custom Vocabulary 추출
    vocabulary_error = None
    try:
        custom_vocab = [] if engine == "whisper" else extract_custom_vocabulary(project_hint=project, limit=1000)
    except Exception:
        custom_vocab = []
        vocabulary_error = "단어집을 불러오지 못해 표기 힌트 없이 전사했습니다."

    if vocabulary_error:
        sys.stderr.write("[context] " + vocabulary_error + "\n")

    # 2. 실시간 타임스탬프 메모 파싱
    parsed_notes = []
    memo_raw_text: Optional[str] = None
    if notes_path and Path(notes_path).exists():
        memo_raw_text = read_session_text(Path(notes_path), encoding="utf-8")
        parsed_notes = parse_timestamped_notes(memo_raw_text)

    # 3. 지식 검색 맥락 조회 및 엔티티 정본 병합
    # 기본은 조회하지 않는다. --with-context를 줄 때만 기존 동작을 한다.
    context_cards = []
    ctx_query = query or project
    if with_context and ctx_query:
        context_cards = fetch_meeting_context(ctx_query, top_k=4)

    # 엔티티 정본 맥락 조회 및 병합 (path 기준 중복 제거, 최대 3건)
    # 검색 카드에 이미 같은 entities/ 경로가 있으면 스니펫 품질이 높은 엔티티 카드로 교체한다
    entity_cards = (
        fetch_entity_context(query=ctx_query or "", project_hint=project, top_k=3 + len(context_cards))
        if with_context else []
    )
    if entity_cards:
        existing_paths = {c.get("path") for c in context_cards}
        added_entities = 0
        for ec in entity_cards:
            p = ec.get("path")
            if not p:
                continue
            if p in existing_paths:
                for idx, old in enumerate(context_cards):
                    if old.get("path") == p:
                        context_cards[idx] = ec
                        break
                continue
            existing_paths.add(p)
            context_cards.append(ec)
            added_entities += 1
            if added_entities >= 3:
                break

    # 4. 오디오 전사 실행 (임계 초과 장문은 청크 분할 — 말미 잘림 방지)
    if not dry_run:
        check_audio_has_sound(audio_p)
    from .fake_models import transcribe_client_if_fake
    client = transcribe_client_if_fake(GeminiTranscribeClient)
    # 2026-09-21 결함 수정: 길이를 못 읽으면(포털 webm은 헤더에 길이가 없다)
    # 예전에는 "짧은 파일"로 보고 단일 호출로 보냈다. 판단을 뒤집어, 길이가
    # 확정되지 않으면 분할한다. 분할은 짧은 파일에서도 안전(청크 1개)하지만
    # 단일 호출은 장문에서 타임아웃·잘림으로 곧장 이어지기 때문이다.
    audio_duration = None if dry_run else resolve_audio_duration_sec(audio_p)
    # 청크 중간 저장은 결과 JSON 옆(세션 폴더)에 둔다. 결과 경로가 없으면 하지 않는다.
    checkpoint_root = (Path(output_json).parent / CHECKPOINT_DIRNAME) if output_json else None
    precache_root = (Path(output_json).parent / PRETRANSCRIBE_DIRNAME) if output_json else None
    # 받아 적기 엔진은 짧은 녹음도 분할 경로로 보낸다(차단·잘림 재시도가 거기 있다).
    base_languages = list(languages) if languages else ["ko"]
    def _run_once(target: Path | str, ckpt_dir: Optional[Path | str],
                  run_languages: Optional[List[str]] = None,
                  precomputed_chunks: Optional[Dict[int, Dict[str, Any]]] = None) -> Dict[str, Any]:
        run_languages = list(run_languages) if run_languages is not None else base_languages
        if engine == "whisper" and not dry_run:
            rows = transcribe_whisper(
                target, model, whisper_language("-".join(run_languages)), part_sec=WHISPER_PART_SEC,
                progress_file=os.environ.get("AX_TRANSCRIBE_PROGRESS_FILE") or "")
            segments = merge_chunk_segments(
                [{"segments": [{"speaker": "spk_1", **row} for row in rows], "offset_sec": 0.0}])
            return {"metadata": {"audio_file": str(target), "model": "whisper-cli", "engine": engine,
                                 "segments_count": len(segments)},
                    "segments": segments, "full_transcript": "\n".join(s["text"] for s in segments)}
        if not dry_run and (engine == "llm" or audio_duration is None
                            or audio_duration > CHUNK_THRESHOLD_SEC):
            if engine == "llm":
                print(f"   받아 적기 엔진(회의 언어: {','.join(run_languages or ['ko'])}) — 청크 분할로 처리합니다.")
            elif audio_duration is None:
                print("   오디오 길이를 확정하지 못했습니다 — 안전하게 청크 분할 전사로 처리합니다.")
            else:
                print(f"   장문 오디오({audio_duration:.0f}초) — 청크 분할 전사로 처리합니다.")
            chunked_kwargs: Dict[str, Any] = {
                "custom_vocabulary": custom_vocab,
                "model": model,
                "mode": mode,
                "known_duration_sec": audio_duration,
                "checkpoint_dir": ckpt_dir,
                "engine": engine,
                "languages": run_languages,                # 미리 적어 둔 청크는 원본 소리에만 맞는다(정리본은 쓰지 않음).
                "precache_dir": precache_root if ckpt_dir is not None else None,
                # 언어 재전사 힌트(감지된 말+설정). 첫 전사는 기존 기본값 그대로 둔다.
                "language_codes": _bcp47(run_languages) if run_languages != base_languages else None,
            }
            if precomputed_chunks is not None:
                chunked_kwargs["precomputed_chunks"] = precomputed_chunks
            if max_workers is not None:
                chunked_kwargs["max_workers"] = max_workers
            return transcribe_chunked(client, target, **chunked_kwargs)

        def _single_call() -> Dict[str, Any]:
            extra: Dict[str, Any] = {}
            if run_languages != base_languages:
                # 언어 재전사 힌트(감지된 말+설정). 첫 전사는 기존 기본값 그대로 둔다.
                extra["language_codes"] = _bcp47(run_languages)
            return client.transcribe(
                Path(target),
                custom_vocabulary=custom_vocab,
                model=model,
                mode=mode,
                dry_run=dry_run,
                **extra,
            )
        return _single_call() if dry_run else _transcribe_until_complete(
            lambda: _transcribe_chunk_with_quota_retry(client, Path(target), custom_vocab, model, mode,
                                                       6, call=_single_call), "단일 호출")

    # 언어 설정과 다른 말이면 같은 엔진으로 한 번만 다시 전사한다(#218).
    # 감지된 말+설정을 힌트로 주고 나아졌을 때만 쓴다. 소리 정리(#219)와
    # 합쳐 두 번 다시 전사하지 않는다: 말이 다르면 정리를 건너뛴다.
    setting_codes = base_languages
    transcribed_language = "-".join(setting_codes)

    def _maybe_language_retry(initial_res: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], List[str]]]:
        """Mismatch면 재전사 결과와 힌트 언어. 불분명하면 None."""
        if dry_run or engine == "whisper":
            return None
        mismatch = detect_language_mismatch(
            initial_res.get("segments") or [], setting_codes)
        if mismatch is None:
            return None
        detected = list(mismatch["detected"])
        retry_codes = [c for c in LANGUAGE_NAMES if c in set(setting_codes) | set(detected)]
        wrapped_lang = transcribe_with_language_fallback(
            initial_res,
            lambda: _run_once(audio_p, None, retry_codes),
            setting_codes=setting_codes, detected_codes=detected)
        return wrapped_lang, retry_codes

    def _apply_language_retry(trans_res: Dict[str, Any],
                              prior_issues: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[Dict[str, Any]], str]:
        decided = _maybe_language_retry(trans_res)
        if decided is None:
            return trans_res, prior_issues, transcribed_language
        wrapped_lang, retry_codes = decided
        lang = "-".join(retry_codes) if wrapped_lang["used_retry"] else transcribed_language
        return wrapped_lang["result"], [*prior_issues, wrapped_lang["issue"]], lang

    # 작은 소리·잡음이면 정리 사본을 한 번만 전사해 나을 때만 쓴다(#219).
    # 정리본 전사는 체크포인트를 쓰지 않는다 — 원본 패스의 이어받기를 지우지 않게.
    audio_cleanup: Optional[Dict[str, Any]] = None
    recording_issues: List[Dict[str, Any]] = []
    if dry_run or not enable_audio_cleanup or engine == "whisper":
        trans_res = _run_once(audio_p, checkpoint_root)
        trans_res, recording_issues, transcribed_language = _apply_language_retry(
            trans_res, recording_issues)
    else:
        quality = detect_audio_quality(audio_p, audio_duration)
        if build_cleanup_filter(quality):
            initial_res = _run_once(audio_p, checkpoint_root)
            decided = _maybe_language_retry(initial_res)
            if decided is not None:
                wrapped_lang, retry_codes = decided
                trans_res = wrapped_lang["result"]
                # 정리는 건너뛰고 소리 상태는 보고만 한다.
                recording_issues = [*build_audio_quality_issues(quality), wrapped_lang["issue"]]
                if wrapped_lang["used_retry"]:
                    transcribed_language = "-".join(retry_codes)
            else:
                cleaned_home = Path(output_json).parent if output_json else None

                def _once_for_cleanup(p: Path | str) -> Dict[str, Any]:
                    # 원본은 위에서 이미 전사했으니 재사용하고 정리본만 전사한다.
                    # 정리 사본은 해시가 달라 열쇠가 겹치지 않지만, 원본
                    # 체크포인트를 지우지 않게 아예 다른 호출로 둔다.
                    if Path(p) == Path(audio_p):
                        return initial_res
                    return _run_once(p, None)

                def _probe_cleaned_chunk(
                    cleaned_audio: Path, chunk_index: int, offset_sec: float, chunk_len: float,
                ) -> Dict[str, Any]:
                    probe_dir = make_private_folder(cleaned_audio, ".ax-clean-probe-")
                    try:
                        probe_file = probe_dir / f"chunk_{chunk_index:02d}.m4a"
                        proc = _encode_chunk(cleaned_audio, offset_sec, chunk_len, probe_file)
                        if proc.returncode != 0 or not probe_file.is_file():
                            raise RuntimeError(
                                f"정리본 샘플 청크 분할 실패 (청크 {chunk_index}): {external_failure_sentence(proc.stderr)}"
                            )
                        return _transcribe_single_chunk(
                            client,
                            probe_file,
                            chunk_index,
                            custom_vocabulary=custom_vocab,
                            model=model,
                            mode=mode,
                            engine=engine,
                            languages=base_languages,
                            language_codes=None,
                        )
                    finally:
                        shutil.rmtree(probe_dir, ignore_errors=True)

                def _cleaned_with_probe(
                    cleaned_audio: Path, precomputed: Dict[int, Dict[str, Any]],
                ) -> Dict[str, Any]:
                    return _run_once(cleaned_audio, None, precomputed_chunks=precomputed)

                wrapped = transcribe_with_audio_cleanup(
                    audio_p, _once_for_cleanup,
                    cleaned_dir=cleaned_home, quality=quality,
                    probe_chunk=_probe_cleaned_chunk,
                    transcribe_cleaned=_cleaned_with_probe,
                    duration_sec=audio_duration)
                trans_res = wrapped["result"]
                cleaned_path = wrapped["cleaned_path"]
                audio_cleanup = {
                    "filter": build_cleanup_filter(quality),
                    "cleaned_file": str(cleaned_path) if cleaned_path is not None else None,
                    "used_cleaned": wrapped["used_cleaned"],
                    "lufs": (quality or {}).get("lufs"),
                    "noise_db": (quality or {}).get("noise_db"),
                }
                if wrapped.get("probe_chunk_index") is not None:
                    audio_cleanup["probe_chunk_index"] = wrapped["probe_chunk_index"]
                    audio_cleanup["probe_used_cleaned"] = wrapped["probe_used_cleaned"]
                    audio_cleanup["probe_only"] = wrapped["probe_only"]
                    if wrapped.get("probe_error"):
                        audio_cleanup["probe_error"] = wrapped["probe_error"]
                recording_issues = wrapped["issues"]
                if wrapped["used_cleaned"] and cleaned_path is not None:
                    print(f"   소리 정리본으로 전사합니다: {Path(cleaned_path).name}")
        else:
            trans_res = _run_once(audio_p, checkpoint_root)
            recording_issues = build_audio_quality_issues(quality)
            trans_res, recording_issues, transcribed_language = _apply_language_retry(
                trans_res, recording_issues)
    try:
        meta = trans_res.get("metadata")
        if isinstance(meta, dict):
            if audio_cleanup is not None:
                meta["audio_cleanup"] = audio_cleanup
            meta["recording_issues"] = recording_issues
            meta["transcribed_language"] = transcribed_language
    except Exception:
        pass

    # 5. 메모와 세그먼트 시간대 정합
    aligned_segs = align_notes_with_segments(trans_res.get("segments", []), parsed_notes)

    # 6. 마크다운 번들 생성
    md_content = format_meeting_input_markdown(
        transcription_result=trans_res,
        aligned_segments=aligned_segs,
        parsed_notes=parsed_notes,
        context_cards=context_cards,
        custom_vocab=custom_vocab,
        project_hint=project,
        memo_raw=memo_raw_text,
    )

    out_md_path: Optional[Path] = None
    if output_md:
        out_md_path = Path(output_md)
        out_md_path.parent.mkdir(parents=True, exist_ok=True)
        write_session_text(out_md_path, md_content, encoding="utf-8")

    out_json_path: Optional[Path] = None
    bundle_data = {
        "metadata": trans_res.get("metadata", {}),
        "segments": aligned_segs,
        "notes": parsed_notes,
        "context": context_cards,
        "custom_vocabulary_count": len(custom_vocab),
    }
    if output_json:
        out_json_path = Path(output_json)
        out_json_path.parent.mkdir(parents=True, exist_ok=True)
        write_session_text(out_json_path, json.dumps(bundle_data, ensure_ascii=False, indent=2), encoding="utf-8")
        if not dry_run:
            clear_chunk_checkpoints(checkpoint_root)
            clear_chunk_checkpoints(precache_root)

    return {
        "markdown": md_content,
        "bundle_data": bundle_data,
        "transcription_result": trans_res,
        "aligned_segments": aligned_segs,
        "parsed_notes": parsed_notes,
        "context_cards": context_cards,
        "custom_vocabulary": custom_vocab,
        "output_md": str(out_md_path) if out_md_path else None,
        "output_json": str(out_json_path) if out_json_path else None,
    }


# ==============================================================================
# 6. CLI Runner
# ==============================================================================

def _exit_so_temporary_audio_is_removed(signum, _frame):
    sys.exit(128 + signum)


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Transcribe 1 & Meeting Automation CLI")
    subparsers = parser.add_subparsers(dest="command", help="실행 모드")

    # Subcommand: vocab
    v_parser = subparsers.add_parser("vocab", help="Custom Vocabulary 추출")
    v_parser.add_argument("--project", help="연계 프로젝트명 힌트 (예: NIDF)")
    v_parser.add_argument("--limit", type=int, default=1000, help="최대 어휘 수 (기본: 1000)")
    v_parser.add_argument("--out", help="출력 JSON 파일 경로")

    # Subcommand: parse-notes
    n_parser = subparsers.add_parser("parse-notes", help="타임스탬프 메모 파싱")
    n_parser.add_argument("--notes", required=True, help="메모 텍스트 파일 경로")

    # Subcommand: context
    c_parser = subparsers.add_parser("context", help="지식 검색 맥락 조회")
    c_parser.add_argument("--query", required=True, help="검색 질의어")
    c_parser.add_argument("--top-k", type=int, default=4, help="상위 문서 수")

    # Subcommand: transcribe (End-to-End Pipeline)
    t_parser = subparsers.add_parser("transcribe", help="오디오 전사 및 회의 파이프라인 번들 생성")
    t_parser.add_argument("--audio", required=True, help="오디오 파일 경로")
    t_parser.add_argument("--notes", help="타임스탬프 메모 파일 경로")
    t_parser.add_argument("--project", help="연계 프로젝트명 힌트")
    t_parser.add_argument("--query", help="지식 검색 질의어 (생략 시 project 사용)")
    t_parser.add_argument("--model", default=DEFAULT_MODEL, help=f"모델명 (기본: {DEFAULT_MODEL})")
    t_parser.add_argument(
        "--mode",
        default="diarized",
        choices=["diarized", "vocab"],
        help="전사 모드 ('diarized' [기본]: Mode B 화자분리+단어타임스탬프, 'vocab': Mode A 어휘힌트)"
    )
    t_parser.add_argument("--output-md", help="출력 마크다운 경로")
    t_parser.add_argument("--output-json", help="출력 JSON 경로")
    t_parser.add_argument("--dry-run", action="store_true", help="API 호출 없이 모의 전사 실행")
    t_parser.add_argument(
        "--engine", choices=("transcribe", "llm", "whisper"), default="transcribe",
        help="transcribe: 전사 전용 모델(기본) / llm: 범용 모델 받아 적기(몽골어 섞인 회의) / "
             "whisper: 이 PC의 whisper-cli (--model에 모델 파일 경로)")
    t_parser.add_argument("--languages", default="", help="회의 언어 코드 쉼표 목록 (예: ko,mn)")
    t_parser.add_argument(
        "--with-context",
        action="store_true",
        help="지식 검색 연계 맥락을 번들에 함께 넣는다 (기본은 넣지 않음)",
    )
    t_parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help=f"청크 병렬 전사 동시성 (1~{TRANSCRIBE_CHUNK_CONCURRENCY_MAX}, 기본: {TRANSCRIBE_CHUNK_CONCURRENCY})",
    )

    args = parser.parse_args()

    if args.command == "vocab":
        vocab = extract_custom_vocabulary(project_hint=args.project, limit=args.limit)
        print(f"추출된 Custom Vocabulary 수: {len(vocab)}개")
        if args.out:
            Path(args.out).write_text(json.dumps(vocab, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"저장 완료: {args.out}")
        else:
            for v in vocab[:30]:
                print(f"  - {v}")
            if len(vocab) > 30:
                print(f"  ... 외 {len(vocab) - 30}개")
        return 0

    elif args.command == "parse-notes":
        content = Path(args.notes).read_text(encoding="utf-8")
        parsed = parse_timestamped_notes(content)
        print(f"파싱된 메모 수: {len(parsed)}개")
        for p in parsed:
            print(f"  [{p['time_formatted']}] {p['note']}")
        return 0

    elif args.command == "context":
        ctx = fetch_meeting_context(args.query, top_k=args.top_k)
        print(f"검색된 위키 맥락 수: {len(ctx)}건")
        for c in ctx:
            print(f"\n[{c['title']}] ({c['path']})")
            print(f"  {c['snippet'][:150]}...")
        return 0

    elif args.command == "transcribe":
        if args.engine == "whisper" and args.model == DEFAULT_MODEL:
            parser.error("--engine whisper는 --model에 whisper 모델 파일 경로가 필요합니다.")
        if args.engine == "whisper":
            signal.signal(signal.SIGTERM, _exit_so_temporary_audio_is_removed)
        audio_p = Path(args.audio)
        if not audio_p.exists() and not args.dry_run:
            sys.stderr.write(f"오디오 파일을 찾을 수 없습니다: {audio_p}\n")
            return 1

        print(f"1. Custom Vocabulary 추출 중... (프로젝트 힌트: {args.project})")
        print(f"2. 실시간 타임스탬프 메모 파싱 중: {args.notes}")
        ctx_query = args.query or args.project
        if ctx_query and args.with_context:
            print(f"3. 지식 검색 맥락 조회 중: '{ctx_query}'")
        engine_label = ("받아 적기 " + "/".join(LLM_TRANSCRIBE_MODELS) if args.engine == "llm"
                        else "whisper-cli" if args.engine == "whisper" else args.model)
        print(f"4. 오디오 전사 실행 중 (엔진: {engine_label}, 모드: {args.mode})...")
        print("5. 타임스탬프 메모와 발화 세그먼트 시간대 정합 중...")

        try:
            res = run_transcription_pipeline(
                audio_path=audio_p,
                notes_path=args.notes,
                project=args.project,
                query=args.query,
                model=args.model,
                mode=args.mode,
                output_md=args.output_md,
                output_json=args.output_json,
                dry_run=args.dry_run,
                with_context=args.with_context,
                engine=args.engine,
                languages=[c for c in args.languages.split(",") if c.strip()] or None,
                max_workers=_resolve_chunk_concurrency(
                    args.concurrency,
                    default=TRANSCRIBE_CHUNK_CONCURRENCY,
                ),
            )
        except SilentAudioError as exc:
            print(f"❌ {exc}.")
            return 3
        except LocalTranscriptionError as exc:
            print(f"❌ 전사 실패: {exc}. {exc.detail}")
            return 1

        print(f"   -> {len(res['custom_vocabulary'])}개 고유 엔티티·용어 확보")
        print(f"   -> {len(res['parsed_notes'])}건 메모 파싱 완료")
        if ctx_query:
            print(f"   -> {len(res['context_cards'])}건 관련 정본 문서 확보")
        print(f"   -> {len(res['transcription_result'].get('segments', []))}개 발화 세그먼트 전사 완료")

        if args.output_md:
            print(f"✅ 회의록 파이프라인 입력 마크다운 저장: {res['output_md']}")
        else:
            print("\n--- [결과 마크다운 미리보기] ---")
            print(res["markdown"][:1500])
            print("...\n------------------------------")

        if args.output_json:
            print(f"✅ 구조화 JSON 데이터 저장: {res['output_json']}")

        return 0

    else:
        parser.print_help()
        return 1


if __name__ == "__main__":
    sys.exit(main())
