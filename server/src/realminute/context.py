"""realminute.context — 회의록 작성기의 맥락 공급자 계약과 단어집 저장소.

회의록 쪽은 이 모듈의 계약만 안다: 검색(`SearchProvider`), 프로젝트 레지스트리
(`ProjectRegistry`), 주간계획(`WeeklyPlanProvider`), 어휘(`VocabularyProvider`). 실제 구현은
공급자 등록부에 이름으로 꽂는다. 호스트(예: 자체 위키·검색기를 가진 배포)는 시작할 때
`register_*`·`set_*`·`configure_cli`로 자기 구현을 등록하고 기본값을 바꾼다. 아무것도 등록하지
않으면 검색·프로젝트·주간계획은 꺼져 있고(`none`), 어휘는 단어집 저장소(`glossary`)만 읽는다.

환경변수(이름은 호환을 위해 유지): `MINUTES_SEARCH_PROVIDER`, `MINUTES_PROJECT_REGISTRY`,
`MINUTES_VOCAB_PROVIDER`, `MINUTES_GLOSSARY_DIR`, `MINUTES_USER_GLOSSARY`.

CLI: `python3 -m realminute.context search "<질의>" [--top N]`, `project list`,
`project resolve "<id>"`, `weekly-plan <YYYY-MM-DD> [--text]`, `glossary <sub> …`.
stdout에 JSON 한 줄(`schema`/`provider`/`query`/`root`/`hits`/`status`)을 쓴다. 정상 0건은
종료코드 0, 검색 실패는 `status: error`와 종료코드 1, 인자 오류는 stderr 사용법 + 종료코드 2다.
계약의 핵심은 `hits[].path`(공급자 루트 기준 상대경로)이고, `root`는 호스트가 알려 줄 때만 채우는
열람 편의용 절대경로다.

단어집 하위 명령: `list [--all]`, `hints "<프로젝트>" [--top N]`, `terms "<프로젝트>" [--top N]`,
`seed`, `lint`, `learn <json파일> [--source learned|user|manual]`, `bridge <전사파일>`,
`diff <이전.md> <이후.md> --session <세션id> [--origin user_edit|review] [--dry-run]`,
`user-import [<파일>]`. stdout에 JSON 한 줄(`schema: "ax-minutes-glossary/1"`)을 쓴다. 전사
어휘(`terms`)는 확정 항목의 표준어와 정규 별칭만 나가고, 작성·검토 힌트(`hints`)는 전사
오류형까지 편다.

표준 라이브러리만 쓴다. 작성 에이전트가 이 CLI를 어느 python3로 부르든 돌아야 한다.
"""
from __future__ import annotations

import datetime
import csv
import difflib
import hashlib
import io
import json
import logging
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Protocol

try:
    import fcntl
except ImportError:  # Windows 등 flock이 없는 환경
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:  # POSIX 등 msvcrt가 없는 환경
    msvcrt = None  # type: ignore[assignment]

from realminute import search_scope
from realminute.fields import is_whole_number
from .fileio import atomic_write_bytes, read_session_bytes

__all__ = [
    # 계약
    "SearchHit", "SearchProvider", "SearchBackendError", "NullSearchProvider",
    "ProjectRef", "ProjectContext", "ProjectRegistry", "NullProjectRegistry",
    "WeeklyPlanDoc", "WeeklyPlanProvider", "NullWeeklyPlanProvider", "ChainedWeeklyPlanProvider",
    "VocabularyProvider", "NullVocabularyProvider",
    "CONTEXT_SCHEMA", "PROJECT_SCHEMA", "WEEKLY_PLAN_SCHEMA",
    # 등록부
    "register_search_provider", "register_project_registry", "register_vocabulary_provider",
    "set_weekly_plan_resolver", "set_glossary_dir_default", "configure_cli",
    "resolve_search_provider", "resolve_project_registry", "resolve_weekly_plan_provider",
    "resolve_vocabulary_provider", "resolve_glossary_dir", "default_data_home",
    # 단어집
    "GLOSSARY_KINDS", "GLOSSARY_SOURCES", "GLOSSARY_STATUSES", "SOURCE_RANK", "GLOSSARY_SCHEMA",
    "GLOSSARY_KIND_EN_TO_KO", "normalize_glossary_kind",
    "GLOSSARY_FILE", "GLOSSARY_SEED_STATE", "GLOSSARY_LINT_REPORT", "GLOSSARY_CAP",
    "GLOSSARY_STALE_DAYS", "USER_GLOSSARY_ENV", "USER_GLOSSARY_STATE_KEY",
    "Scope", "GLOSSARY_LEARNED_FILE", "GLOSSARY_SCOPED_MARK",
    "strict_terms", "strict_hints", "strict_bridge",
    "SUBSTITUTION_MAX_TOKENS", "SUBSTITUTION_MAX_CHARS",
    "entry_id", "GlossaryEntry", "GlossarySeeder", "GlossaryStore", "GlossaryVocabularyProvider",
    "extract_term_substitutions", "substitutions_to_entries", "parse_user_glossary",
    # 주간계획 문서
    "extract_pptx_text", "weekly_plan_markdown", "weekly_plan_markdown_from_wiki",
    # CLI
    "main",
]

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SearchHit:
    path: str   # 공급자 루트 기준 상대경로
    title: str
    score: float


class SearchProvider(Protocol):
    name: str

    def search(self, query: str, top_k: int = 4) -> list[SearchHit]:
        ...


class SearchBackendError(Exception):
    def __init__(self, code: str, exit_code: int | None = None):
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code


class NullSearchProvider:
    name = "none"

    def search(self, query: str, top_k: int = 4) -> list[SearchHit]:
        return []


CONTEXT_SCHEMA = "ax-minutes-context/1"
PROJECT_SCHEMA = "ax-minutes-project/1"
WEEKLY_PLAN_SCHEMA = "ax-minutes-weekly-plan/1"

HITS_FETCHED_BEFORE_SCOPE = 50
CLI_PROG = "python3 -m realminute.context"
_USAGE_TAILS = (
    'search "<질의>" [--top N]',
    'project list',
    'project resolve "<id>"',
    'weekly-plan <YYYY-MM-DD> [--text]',
    'glossary {list [--all]|hints "<프로젝트>" [--top N]|terms "<프로젝트>" [--top N]|seed|lint|learn <json파일> [--source learned|user|manual]|bridge <전사파일>|diff <이전.md> <이후.md> --session <세션id> [--origin user_edit|review] [--dry-run]|user-import [<파일>]}',
)


def _usage_lines(prog: str) -> tuple[str, ...]:
    return tuple(f"사용법: {prog} {tail}" for tail in _USAGE_TAILS)


USAGE_LINES = _usage_lines(CLI_PROG)
USAGE = "\n".join(USAGE_LINES)


# ==============================================================================
# 회의록 맥락 공급자 계약
# ==============================================================================

@dataclass(frozen=True)
class ProjectRef:
    id: str
    label: str


@dataclass(frozen=True)
class ProjectContext:
    id: str
    label: str
    home_doc: str          # 기준 문서 절대경로. 없으면 ""
    docs_dir: str          # 같은 프로젝트 문서 폴더 절대경로. 없으면 ""
    prior_minutes: tuple[str, ...]   # 이전 회의록 절대경로, 최신순 최대 10개
    past_minutes_total: int | None = None
    reference_documents_total: int | None = None
    truncated: bool = False


class ProjectRegistry(Protocol):
    name: str

    def list(self) -> list[ProjectRef]: ...

    def resolve(self, project_id: str) -> ProjectContext | None: ...


@dataclass(frozen=True)
class WeeklyPlanDoc:
    path: str          # 문서 절대경로
    doc_date: str      # 파일명에서 읽은 작성일 YYYY-MM-DD
    match: str         # "week"(회의 주차 문서) | "latest_before"(회의일 직전 최신)
    source: str = "pptx"  # "wiki"(위키에 적재된 문서) | "pptx"(원본 파일)
    week_start: str = ""  # 문서가 가리키는 주차의 월요일 YYYY-MM-DD(라벨 "N월 M주" 기준, 없으면 작성일의 주)


class WeeklyPlanProvider(Protocol):
    name: str

    def find(self, meeting_date: datetime.date) -> WeeklyPlanDoc | None: ...


class VocabularyProvider(Protocol):
    name: str

    def terms(self, project_hint: str = "", limit: int = 1000) -> list[str]: ...

    def hints(self, project_hint: str = "", limit: int = 40) -> list[dict]: ...

    def learn(self, entries: list, source: str = "learned") -> dict: ...


class NullProjectRegistry:
    name = "none"

    def list(self) -> list[ProjectRef]:
        return []

    def resolve(self, project_id: str) -> ProjectContext | None:
        return None


class NullWeeklyPlanProvider:
    name = "none"

    def find(self, meeting_date: datetime.date) -> WeeklyPlanDoc | None:
        return None


class ChainedWeeklyPlanProvider:
    """여러 주간계획 공급자를 위키 우선 사슬로 잇는다. `name = "chain"`.

    `find` 규칙: 순서대로 각 공급자를 부어 `match == "week"`인 첫
    결과를 돌려준다. 어느 공급자도 `week`가 없으면 순서대로 첫
    non-None 결과(`latest_before`)를 돌려준다. 전부 None이면 None.
    공급자 예외는 삼키고 다음으로 넘어간다.
    """

    name = "chain"

    def __init__(self, providers: list[WeeklyPlanProvider]):
        self.providers = list(providers)

    def find(self, meeting_date: datetime.date) -> WeeklyPlanDoc | None:
        first_other: WeeklyPlanDoc | None = None
        for provider in self.providers:
            try:
                doc = provider.find(meeting_date)
            except Exception as e:
                log.debug("ChainedWeeklyPlanProvider 다음 공급자로: %s", e)
                continue
            if doc is None:
                continue
            if doc.match == "week":
                return doc
            if first_other is None:
                first_other = doc
        return first_other


class NullVocabularyProvider:
    name = "none"

    def terms(self, project_hint: str = "", limit: int = 1000, strict: bool = False) -> list[str]:
        return []

    def hints(self, project_hint: str = "", limit: int = 40, strict: bool = False) -> list[dict]:
        return []

    def bridge(self, text: str, limit: int = 20, strict: bool = False) -> list[dict]:
        return []

    def lookup_terms(self, project_hint: str = "", limit: int = 1000) -> list[str]:
        return []

    def lookup_hints(self, project_hint: str = "", limit: int = 40) -> list[dict]:
        return []

    def lookup_bridge(self, text: str, limit: int = 20) -> list[dict]:
        return []

    def learn(self, entries: list, source: str = "learned") -> dict:
        return {"added": 0, "merged": 0, "kept": 0}


# ==============================================================================
# 공급자 등록부
#
# 호스트가 자기 구현을 이름으로 꽂는 자리다. 공장 함수는 (env, repo_root)를 받아 공급자를
# 돌려준다. 환경변수 값이 비어 있으면 그 자리의 기본 이름을 쓴다. 이름은 소문자로 맞춘다.
# ==============================================================================

ProviderFactory = Callable[[Mapping[str, str], "Path | None"], object]


class _Slot:
    def __init__(self, label: str, env_key: str, default: str):
        self.label = label
        self.env_key = env_key
        self.default = default
        self.factories: dict[str, ProviderFactory] = {}

    def register(self, name: str, factory: ProviderFactory, *, default: bool = False) -> None:
        key = (name or "").strip().lower()
        if not key:
            raise ValueError(f"{self.label} 이름이 비어 있다")
        self.factories[key] = factory
        if default:
            self.default = key

    def resolve(self, env: Mapping[str, str] | None, repo_root: Path | None):
        source = os.environ if env is None else env
        raw = source.get(self.env_key, "")
        name = (raw or "").strip().lower() or self.default
        factory = self.factories.get(name)
        if factory is None:
            allowed = ", ".join(self.factories)
            raise ValueError(f"알 수 없는 {self.label}: {raw!r} (허용: {allowed})")
        return factory(source, repo_root)


_SEARCH = _Slot("검색 공급자", "MINUTES_SEARCH_PROVIDER", "none")
_PROJECTS = _Slot("프로젝트 레지스트리", "MINUTES_PROJECT_REGISTRY", "none")
_VOCABULARY = _Slot("어휘 공급자", "MINUTES_VOCAB_PROVIDER", "glossary")
_weekly_plan_resolver: Callable[[Mapping[str, str]], "WeeklyPlanProvider"] | None = None
_glossary_dir_default: Callable[[Mapping[str, str]], Path] | None = None
_cli_root_resolver: Callable[[str], str] | None = None


def register_search_provider(name: str, factory: ProviderFactory, *, default: bool = False) -> None:
    """검색 공급자를 `MINUTES_SEARCH_PROVIDER=<name>`으로 고를 수 있게 등록한다."""
    _SEARCH.register(name, factory, default=default)


def register_project_registry(name: str, factory: ProviderFactory, *, default: bool = False) -> None:
    """프로젝트 레지스트리를 `MINUTES_PROJECT_REGISTRY=<name>`으로 고를 수 있게 등록한다."""
    _PROJECTS.register(name, factory, default=default)


def register_vocabulary_provider(name: str, factory: ProviderFactory, *, default: bool = False) -> None:
    """어휘 공급자를 `MINUTES_VOCAB_PROVIDER=<name>`으로 고를 수 있게 등록한다."""
    _VOCABULARY.register(name, factory, default=default)


def set_weekly_plan_resolver(resolver: Callable[[Mapping[str, str]], "WeeklyPlanProvider"] | None) -> None:
    """주간계획 공급자를 고르는 함수. 없으면 `NullWeeklyPlanProvider`. 설정 오류는 ValueError로 알린다."""
    global _weekly_plan_resolver
    _weekly_plan_resolver = resolver


def set_glossary_dir_default(resolver: Callable[[Mapping[str, str]], Path] | None) -> None:
    """`MINUTES_GLOSSARY_DIR`이 없을 때 쓸 단어집 폴더."""
    global _glossary_dir_default
    _glossary_dir_default = resolver


def configure_cli(*, prog: str | None = None, root: Callable[[str], str] | None = None) -> None:
    """CLI 사용법에 찍을 실행 이름과, 검색 결과 `root`를 채울 함수(공급자 이름 → 절대경로)."""
    global CLI_PROG, USAGE_LINES, USAGE, _cli_root_resolver
    if prog:
        CLI_PROG = prog
        USAGE_LINES = _usage_lines(prog)
        USAGE = "\n".join(USAGE_LINES)
    if root is not None:
        _cli_root_resolver = root


def resolve_search_provider(
    env: Mapping[str, str] | None = None,
    *,
    repo_root: Path | None = None,
) -> SearchProvider:
    return _SEARCH.resolve(env, repo_root)


def resolve_project_registry(
    env: Mapping[str, str] | None = None,
    *,
    repo_root: Path | None = None,
) -> ProjectRegistry:
    return _PROJECTS.resolve(env, repo_root)


def resolve_weekly_plan_provider(
    env: Mapping[str, str] | None = None,
) -> WeeklyPlanProvider:
    source = os.environ if env is None else env
    if _weekly_plan_resolver is None:
        return NullWeeklyPlanProvider()
    return _weekly_plan_resolver(source)


def resolve_vocabulary_provider(
    env: Mapping[str, str] | None = None,
    *,
    repo_root: Path | None = None,
) -> VocabularyProvider:
    return _VOCABULARY.resolve(env, repo_root)


def default_data_home(env: Mapping[str, str] | None = None) -> Path:
    """RealMinute 데이터 기본 폴더: `$XDG_DATA_HOME/realminute`(없으면 `~/.local/share/realminute`)."""
    source = os.environ if env is None else env
    raw = (source.get("XDG_DATA_HOME") or "").strip()
    return (Path(raw) if raw else Path.home() / ".local" / "share") / "realminute"


def resolve_glossary_dir(env: Mapping[str, str] | None = None) -> Path:
    """단어집 저장소 폴더. `MINUTES_GLOSSARY_DIR`, 호스트 기본값, `default_data_home()/glossary` 순.
    폴더는 `GlossaryStore`가 쓸 때 만든다(여기서는 만들지 않는다)."""
    source = os.environ if env is None else env
    raw = (source.get("MINUTES_GLOSSARY_DIR") or "").strip()
    if raw:
        return Path(raw)
    if _glossary_dir_default is not None:
        return Path(_glossary_dir_default(source))
    return default_data_home(source) / "glossary"


_SEARCH.register("none", lambda env, root: NullSearchProvider())
_PROJECTS.register("none", lambda env, root: NullProjectRegistry())
_VOCABULARY.register(
    "glossary",
    # 씨앗 없이 저장소만 읽는다.
    lambda env, root: GlossaryVocabularyProvider(GlossaryStore(resolve_glossary_dir(env)), seeder=None),
)
_VOCABULARY.register("none", lambda env, root: NullVocabularyProvider())


# 선택 설치인 Markdown 읽기 연결. 같은 패키지의 작은 모듈에 두고 여기서만
# 등록한다. 기본 stdlib 동작·none·glossary 계약은 그대로 둔다.
# 실행 중인 이 모듈을 직접 넘긴다: `python3 -m` 실행에서는 `__main__`과
# `realminute.context`가 따로 생기므로 모듈 안에서 가져오면 안 된다.
try:
    from . import markdown_context as _markdown_context
except ImportError:
    _markdown_context = None  # type: ignore[assignment]

if _markdown_context is not None:
    _markdown_context.register_markdown_providers(sys.modules[__name__])
    del _markdown_context


# ==============================================================================
# 회의록 단어집 저장소
#
# 회사 고유 어휘의 유일한 자리다. 씨앗(위키·캐시·연락처)·사용 중 학습·사용자
# 단어집이 모두 여기로 모이고, 전사 어휘·작성 힌트·검토 대조가 여기서만 읽는다.
# 설계 §3의 `variants`는 여기서 `aliases`(정규 별칭: 약칭·영문·공식 이칭 —
# 전사 어휘에도 나간다)와 `misheard`(전사 오류형·발음 표기 — 힌트에만 나간다)로
# 나눈다. 전사기에 오류형을 가르칠 이유가 없기 때문이다(설계 §6).
# ==============================================================================

GLOSSARY_KINDS = ("인물", "기관", "국가·지역", "사업", "용어")
# 단일 단어집(#310)의 저장용 종류 이름은 한글이다. 커넥터의 영문 종류(spec.py)는
# 입력에서만 받아 여기로 옮긴다. 기존 glossary.jsonl 줄은 그대로 둔다.
GLOSSARY_KIND_EN_TO_KO = {
    "person": "인물",
    "organization": "기관",
    "place": "국가·지역",
    "project": "사업",
    "term": "용어",
}


def normalize_glossary_kind(kind) -> str:
    """입력 종류 → 저장용 한글 종류. 한글은 그대로, 영문은 옮긴다.
    모르는 값은 (깎은 뒤) 그대로 돌려준다 — 저장소는 종류를 검증하지 않는다."""
    text = str(kind or "").strip()
    if text in GLOSSARY_KINDS:
        return text
    lowered = text.lower()
    for en, ko in GLOSSARY_KIND_EN_TO_KO.items():
        if lowered == en:
            return ko
    return text
GLOSSARY_SOURCES = ("seed", "learned", "user", "manual")
GLOSSARY_STATUSES = ("confirmed", "tentative", "retired")
SOURCE_RANK = {"seed": 1, "learned": 2, "manual": 3, "user": 4}

GLOSSARY_SCHEMA = "ax-minutes-glossary/1"
GLOSSARY_FILE = "glossary.jsonl"
GLOSSARY_SEED_STATE = "seed-state.json"
GLOSSARY_LINT_REPORT = "lint-report.json"
GLOSSARY_LEARNED_FILE = "learned.jsonl"
GLOSSARY_SCOPED_MARK = "scoped"
_DELETED_STATE_KEY = "deleted"
GLOSSARY_CAP = 5000
GLOSSARY_STALE_DAYS = 180

# 사용자 단어집 파일(3단계 3차 출처). 제품 설정 자리에 둔 파일을 최우선 출처 user로 반영한다.
USER_GLOSSARY_ENV = "MINUTES_USER_GLOSSARY"
USER_GLOSSARY_STATE_KEY = "user_glossary"


def entry_id(canonical: str, kind: str) -> str:
    """안정 식별자. 같은 표준어라도 종류가 다르면 다른 항목이다."""
    base = f"{kind}|{(canonical or '').strip().lower()}"
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]


@dataclass
class GlossaryEntry:
    canonical: str            # 표준어(문서에 쓰는 표기)
    kind: str                 # GLOSSARY_KINDS 중 하나
    aliases: list = field(default_factory=list)   # 정규 별칭 — 전사 어휘에도 나간다
    misheard: list = field(default_factory=list)  # 전사 오류형 — 힌트에만 나간다
    projects: list = field(default_factory=list)  # 관련 프로젝트 식별자(빈 목록 = 공통)
    source: str = "seed"
    status: str = "confirmed"
    evidence: dict = field(default_factory=dict)
    weight: float = 0.0
    created_at: str = ""      # ISO 8601
    updated_at: str = ""
    last_used_at: str = ""

    @property
    def id(self) -> str:
        return entry_id(self.canonical, self.kind)

    def to_dict(self) -> dict:
        return {
            "canonical": self.canonical,
            "kind": self.kind,
            "aliases": list(self.aliases or []),
            "misheard": list(self.misheard or []),
            "projects": list(self.projects or []),
            "source": self.source,
            "status": self.status,
            "evidence": dict(self.evidence or {}),
            "weight": self.weight,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_used_at": self.last_used_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "GlossaryEntry":
        """모르는 필드는 무시, 빠진 필드는 기본값."""
        if not isinstance(d, dict):
            raise ValueError(f"단어집 항목은 dict이어야 한다: {d!r}")
        def _str_list(v) -> list:
            if not isinstance(v, list):
                return []
            return [str(x) for x in v if isinstance(x, (str, int, float))]
        try:
            weight = float(d.get("weight", 0.0) or 0.0)
        except (TypeError, ValueError):
            weight = 0.0
        ev = d.get("evidence")
        return cls(
            canonical=str(d.get("canonical", "") or ""),
            kind=normalize_glossary_kind(d.get("kind", "")),
            aliases=_str_list(d.get("aliases")),
            misheard=_str_list(d.get("misheard")),
            projects=_str_list(d.get("projects")),
            source=str(d.get("source", "") or "seed"),
            status=str(d.get("status", "") or "confirmed"),
            evidence=dict(ev) if isinstance(ev, dict) else {},
            weight=weight,
            created_at=str(d.get("created_at", "") or ""),
            updated_at=str(d.get("updated_at", "") or ""),
            last_used_at=str(d.get("last_used_at", "") or ""),
        )


class GlossarySeeder(Protocol):
    name: str

    def fingerprint(self) -> str: ...   # 씨앗 출처가 바뀌었는지 판단할 문자열

    def seed(self) -> list[GlossaryEntry]: ...


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _coerce_now(now=None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if isinstance(now, datetime.datetime):
        return now if now.tzinfo is not None else now.replace(tzinfo=datetime.timezone.utc)
    if isinstance(now, str) and now.strip():
        try:
            parsed = datetime.datetime.fromisoformat(now.strip())
        except ValueError:
            return datetime.datetime.now(datetime.timezone.utc)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.timezone.utc)
    return datetime.datetime.now(datetime.timezone.utc)


def _parse_iso(raw: str) -> datetime.datetime | None:
    try:
        parsed = datetime.datetime.fromisoformat((raw or "").strip())
    except (ValueError, AttributeError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.timezone.utc)


def _merge_variants(base: list, extra: list, canonical: str) -> list:
    """별칭 합집합. 소문자 기준 중복 제거, 먼저 있던 표기 유지,
    `canonical`과 같은 것은 뺀다."""
    canon = (canonical or "").strip().lower()
    out: list = []
    seen: set = set()
    for raw in list(base or []) + list(extra or []):
        text = str(raw or "").strip()
        if not text:
            continue
        key = text.lower()
        if key == canon or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _name_key(name) -> str:
    return str(name or "").strip().lower()


def _match_rename_target(
    slots: list[GlossaryEntry], incoming: GlossaryEntry
) -> GlossaryEntry | None:
    """id가 다를 때 같은 실체의 표준어 변경인지 찾는다. 같은 kind 안에서
    들어온 `canonical`이 기존 별칭에 있거나 기존 `canonical`이 들어온 별칭에
    있으면 첫 항목을 돌려준다. 없으면 None."""
    inc_canon = (incoming.canonical or "").strip().lower()
    inc_aliases = {
        str(a or "").strip().lower() for a in incoming.aliases or []
    } - {""}
    for entry in slots:
        if entry.kind != incoming.kind:
            continue
        entry_aliases = {
            str(a or "").strip().lower() for a in entry.aliases or []
        } - {""}
        entry_canon = (entry.canonical or "").strip().lower()
        if (inc_canon and inc_canon in entry_aliases) or (
            entry_canon and entry_canon in inc_aliases
        ):
            return entry
    return None


# ==============================================================================
# 수정본 표기 학습 3단계: 두 본문의 낱말 치환 쌍 추출 (순수 함수, 파일 열람 없음)
# ==============================================================================

SUBSTITUTION_MAX_TOKENS = 3      # 한쪽이 이보다 길면 문장 재작성으로 보고 버린다
SUBSTITUTION_MAX_CHARS = 24

# 한글·영문·숫자로 시작하는 덩어리, 중점·마침표·슬래시·하이픈·괄호 내부 허용.
# 마크다운 기호(`|`, `#`, `-`, `*`, `>`)는 토큰 시작이 될 수 없어 자연히 빠진다.
# 지시 원안의 문자집합에 `()`를 더했다: md 표의 `가나다(주)`형 표기 변이를
# 낱말 치환으로 잡기 위해서다(원안대로면 괄호가 토큰을 쪼개 삽입(insert)으로만
# 보여 쌍이 나오지 않는다).
_TOKEN_RE = re.compile(r"[가-힣A-Za-z0-9][가-힣A-Za-z0-9·./\-()]*")
_NUMERIC_ONLY_RE = re.compile(r"[0-9.·/\-]+")

# 조사: 한쪽 어미만 다른 것은 표기 변이가 아니라 조사 차이로 보고 버린다.
# 긴 것부터 대조한다(`으로`가 `로`보다 먼저).
_PARTICLE_SUFFIXES = ("으로", "는", "를", "의", "가", "이", "은", "에", "도", "와", "과", "로")


def _strip_one_particle(text: str) -> str:
    """끝에 조사 하나가 붙어 있으면 뗀다. 없거나 어근이 남지 않으면 그대로."""
    for suffix in _PARTICLE_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _drop_substitution(variant: str, canonical: str) -> bool:
    """치환 후보를 버릴 조건. 문장 재작성·숫자·기호·조사 차이는 표기가 아니다."""
    variant = (variant or "").strip()
    canonical = (canonical or "").strip()
    if not variant or not canonical:
        return True
    if len(variant) > SUBSTITUTION_MAX_CHARS or len(canonical) > SUBSTITUTION_MAX_CHARS:
        return True
    if variant.lower() == canonical.lower():
        return True
    if _NUMERIC_ONLY_RE.fullmatch(variant) or _NUMERIC_ONLY_RE.fullmatch(canonical):
        return True
    if _strip_one_particle(variant).lower() == _strip_one_particle(canonical).lower():
        return True
    return False


# Editor learning requires positive name/term evidence as well as similar spelling.
# Predicate exclusions alone also admit adverbs and other ordinary wording edits.
_USER_EDIT_PREDICATE_TAILS = (
    "합니다", "됩니다", "입니다",
    "한다", "된다", "한다", "했다", "됐다", "있다", "없다", "같다",
    "해요", "돼요", "예요", "이에요",
    "했음", "했음", "됨", "됐음", "함",
)
_USER_EDIT_SINGLE_TAILS = ("다", "요", "음", "임")
_USER_EDIT_ADVERB_TAILS = ("히", "하게", "적으로")
_USER_EDIT_SURNAMES = frozenset(
    "김이박최정강조윤장임한오서신권황안송전홍유고문양손배백허남심노하곽성차주우구민류"
    "나진지엄채원천방공현함변염여추도소석선설마길연위표명기반왕금옥육인맹제모탁국어은편용"
)
_USER_EDIT_NAME_SUFFIXES = (
    "(주)", "공단", "협회", "재단", "연구원", "연구소", "대학교", "주식회사", "국",
)
_USER_EDIT_PERSON_ROLES = frozenset({
    "본부장", "팀장", "부장", "과장", "차장", "실장", "대리", "사원",
    "대표", "이사", "사장", "부사장", "회장", "위원장", "교수",
})


def _ends_with_any(text: str, tails) -> str:
    """tails 중 text가 그보다 길게 끝나는 첫 꼬리를 돌려준다. 없으면 ""."""
    for tail in tails:
        if len(text) > len(tail) and text.endswith(tail):
            return tail
    return ""


def is_name_like_correction(
    variant: str, canonical: str, *, known: list[GlossaryEntry] | None = None,
) -> bool:
    """Accept close spellings with a name marker or a confirmed glossary target.

    Unknown prose is skipped even if it is short or shares some letters. This
    deliberately misses ambiguous terms rather than learning style preferences.
    """
    variant = (variant or "").strip()
    canonical = (canonical or "").strip()
    if _drop_substitution(variant, canonical):
        return False
    if max(len(variant.split()), len(canonical.split())) > SUBSTITUTION_MAX_TOKENS:
        return False
    v_last = variant.split()[-1]
    c_last = canonical.split()[-1]
    if _ends_with_any(v_last, _USER_EDIT_PREDICATE_TAILS):
        return False
    if _ends_with_any(c_last, _USER_EDIT_PREDICATE_TAILS):
        return False
    if (_ends_with_any(v_last, _USER_EDIT_ADVERB_TAILS)
            or _ends_with_any(c_last, _USER_EDIT_ADVERB_TAILS)):
        return False
    v_single = _ends_with_any(v_last, _USER_EDIT_SINGLE_TAILS)
    if v_single and v_single == _ends_with_any(c_last, _USER_EDIT_SINGLE_TAILS):
        return False
    # Require at least two shared characters and two thirds of the spelling.
    matcher = difflib.SequenceMatcher(None, variant.lower(), canonical.lower(), autojunk=False)
    if sum(block.size for block in matcher.get_matching_blocks()) < 2 or matcher.ratio() < 2 / 3:
        return False
    for entry in known or []:
        if entry.status == "confirmed" and canonical.lower() in {
            str(term).strip().lower() for term in [entry.canonical] + list(entry.aliases or [])
        }:
            return True
    if " " in variant or " " in canonical:
        return False
    if (re.fullmatch(r"[가-힣]{3}", variant) and re.fullmatch(r"[가-힣]{3}", canonical)
            and variant[0] in _USER_EDIT_SURNAMES and canonical[0] in _USER_EDIT_SURNAMES):
        return True
    if re.fullmatch(r"[A-Z][A-Z0-9.\-]{1,23}", canonical):
        return True
    return bool(_ends_with_any(canonical, _USER_EDIT_NAME_SUFFIXES))


def _is_automatic_user_edit_correction(
    variant: str, canonical: str, *, known: list[GlossaryEntry] | None,
    before_neighbors: tuple[str, str], after_neighbors: tuple[str, str],
) -> bool:
    """Require occurrence-local person evidence for surname-only candidates.

    The standalone helper checks lexical candidacy. Automatic learning also
    needs an unchanged adjacent role at this replacement in both aligned lines,
    unless the target already has confirmed or explicit term-marker evidence.
    """
    if not is_name_like_correction(variant, canonical, known=known):
        return False
    for entry in known or []:
        if entry.status == "confirmed" and canonical.lower() in {
            str(term).strip().lower() for term in [entry.canonical] + list(entry.aliases or [])
        }:
            return True
    if (re.fullmatch(r"[A-Z][A-Z0-9.\-]{1,23}", canonical)
            or _ends_with_any(canonical, _USER_EDIT_NAME_SUFFIXES)):
        return True
    return any(
        before == after and before in _USER_EDIT_PERSON_ROLES
        for before, after in zip(before_neighbors, after_neighbors)
    )


def extract_term_substitutions(
    before_text: str, after_text: str, *, require_name_context: bool = False,
    known: list[GlossaryEntry] | None = None,
) -> list[dict]:
    """두 본문(md)의 낱말 치환 쌍을 뽑는다. 문장 재작성·숫자·기호·표 구분선은 버린다.
    반환: [{"variant": "이전 표기", "canonical": "이후 표기", "count": n}] — count 내림차순, 같은 count는 variant 순.

    Automatic editor learning opts into require_name_context; the default raw
    substitutions and their counts remain unchanged.
    """
    before_lines = (before_text or "").splitlines()
    after_lines = (after_text or "").splitlines()
    counts: dict[tuple[str, str], int] = {}
    try:
        line_matcher = difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False)
    except Exception:
        return []
    for tag, i1, i2, j1, j2 in line_matcher.get_opcodes():
        if tag != "replace":
            continue
        # 줄 수가 다르면 앞에서부터 짝짓고 남는 줄은 버린다.
        pairs = min(i2 - i1, j2 - j1)
        for k in range(pairs):
            # 문장 끝 마침표·중점 등이 토큰에 붙으면(`출장.`) 표기가 아닌 꼬리가 학습된다 — 뗀다.
            before_tokens = [t.rstrip(".·/-") for t in _TOKEN_RE.findall(before_lines[i1 + k])]
            after_tokens = [t.rstrip(".·/-") for t in _TOKEN_RE.findall(after_lines[j1 + k])]
            if not before_tokens or not after_tokens:
                continue
            try:
                tok_matcher = difflib.SequenceMatcher(
                    None, before_tokens, after_tokens, autojunk=False
                )
            except Exception:
                continue
            for tok_tag, ti1, ti2, tj1, tj2 in tok_matcher.get_opcodes():
                if tok_tag != "replace":
                    continue
                if not (1 <= ti2 - ti1 <= SUBSTITUTION_MAX_TOKENS):
                    continue
                if not (1 <= tj2 - tj1 <= SUBSTITUTION_MAX_TOKENS):
                    continue
                variant = " ".join(before_tokens[ti1:ti2])
                canonical = " ".join(after_tokens[tj1:tj2])
                if _drop_substitution(variant, canonical):
                    continue
                if require_name_context and not _is_automatic_user_edit_correction(
                    variant, canonical, known=known,
                    before_neighbors=(
                        before_tokens[ti1 - 1] if ti1 else "",
                        before_tokens[ti2] if ti2 < len(before_tokens) else "",
                    ),
                    after_neighbors=(
                        after_tokens[tj1 - 1] if tj1 else "",
                        after_tokens[tj2] if tj2 < len(after_tokens) else "",
                    ),
                ):
                    continue
                key = (variant, canonical)
                counts[key] = counts.get(key, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
    return [{"variant": v, "canonical": c, "count": n} for (v, c), n in ranked]


def substitutions_to_entries(pairs: list[dict], *, session_id: str, origin: str,
                             evidence_extra: dict | None = None,
                             known: list[GlossaryEntry] | None = None) -> list[GlossaryEntry]:
    """치환 쌍 → tentative 항목. canonical=이후 표기, misheard=[이전 표기], kind는 known에 같은
    canonical(소문자 비교)이 있으면 그 kind, 없으면 '용어'. status=tentative, weight=count,
    evidence={"session": session_id, "origin": origin, **evidence_extra}."""
    # known: 표준어·별칭(소문자) → kind. 확정 항목의 표준어·별칭 집합은 '버릴 이전 표기'
    # 판정에도 쓴다 — 이전 표기가 이미 확정된 표준어·별칭이면(검토가 `ABC→발주처`처럼
    # 정식 표기를 일반어로 바꿔 쓴 것) 표기 변이가 아니라 문장 수정이므로 학습하지 않는다.
    kind_by_term: dict[str, str] = {}
    confirmed_terms: set[str] = set()
    for entry in known or []:
        try:
            terms = [entry.canonical] + list(entry.aliases or [])
            kind = entry.kind
            status = entry.status
        except AttributeError:
            continue
        for term in terms:
            key = str(term or "").strip().lower()
            if not key:
                continue
            if key not in kind_by_term:
                kind_by_term[key] = kind
            if status == "confirmed":
                confirmed_terms.add(key)
    out: list[GlossaryEntry] = []
    for pair in pairs or []:
        if not isinstance(pair, dict):
            continue
        variant = str(pair.get("variant") or "").strip()
        canonical = str(pair.get("canonical") or "").strip()
        if not variant or not canonical:
            continue
        if variant.lower() in confirmed_terms:
            continue
        try:
            count = int(pair.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        evidence = {"session": session_id, "origin": origin}
        if isinstance(evidence_extra, dict):
            evidence.update(evidence_extra)
        out.append(
            GlossaryEntry(
                canonical=canonical,
                kind=kind_by_term.get(canonical.lower(), "용어"),
                # diff에서 나온 이전 표기는 전사기에 가르칠 어휘가 아니라 힌트용 오류형이다.
                # tentative는 어차피 terms()에 안 나간다.
                misheard=[variant],
                status="tentative",
                weight=float(count or 0),
                evidence=evidence,
            )
        )
    return out


def _attach_session_lists(evidence: dict) -> None:
    """evidence.session이 있으면 sessions/user_edit_sessions 목록을 만든다(제자리 수정).

    sessions는 모든 출처의 세션을, user_edit_sessions는 user_edit만 모은다."""
    if not isinstance(evidence, dict):
        return
    sess = evidence.get("session")
    if not isinstance(sess, str) or not sess.strip():
        return
    sess = sess.strip()
    evidence["sessions"] = [sess]
    if evidence.get("origin") == "user_edit":
        evidence["user_edit_sessions"] = [sess]


def _accumulate_session_lists(old_evidence: dict, incoming_evidence: dict) -> None:
    """병합된 evidence에 incoming의 session을 누적한다(제자리 수정).

    `{**old, **incoming}` 병합이 목록을 덮어쓰므로 병합 뒤에 다시 세팅한다."""
    if not isinstance(old_evidence, dict) or not isinstance(incoming_evidence, dict):
        return
    sess = incoming_evidence.get("session")
    if not isinstance(sess, str) or not sess.strip():
        return
    sess = sess.strip()
    sessions = old_evidence.get("sessions")
    if not isinstance(sessions, list):
        sessions = []
    sessions = [s for s in sessions if isinstance(s, str)]
    if sess not in sessions:
        sessions.append(sess)
    old_evidence["sessions"] = sessions
    if incoming_evidence.get("origin") == "user_edit":
        user_sessions = old_evidence.get("user_edit_sessions")
        if not isinstance(user_sessions, list):
            user_sessions = []
        user_sessions = [s for s in user_sessions if isinstance(s, str)]
        if sess not in user_sessions:
            user_sessions.append(sess)
        old_evidence["user_edit_sessions"] = user_sessions


def _accumulate_variant_sessions(evidence: dict, variants: list, sess: str) -> None:
    """변이별 user_edit 세션 지도(`variant_sessions`)에 sess를 쌓는다(제자리 수정).

    같은 표준어를 두고 서로 다른 이전 표기가 와도 항목 단위 세션 목록은
    둘을 구분하지 못한다(#309: 홍길동→홍길순과 홍길수→홍길순이 합쳐져
    확정되던 문제). 쌍 단위 승격은 이 지도를 본다."""

    if not isinstance(evidence, dict):
        return
    sess = sess.strip() if isinstance(sess, str) and sess.strip() else ""
    if not sess:
        return
    vmap = evidence.get("variant_sessions")
    if not isinstance(vmap, dict):
        vmap = {}
        evidence["variant_sessions"] = vmap
    for raw in variants or []:
        text = str(raw or "").strip()
        if not text:
            continue
        rec = vmap.get(text)
        if not isinstance(rec, list):
            rec = []
        rec = [s for s in rec if isinstance(s, str)]
        if sess not in rec:
            rec.append(sess)
        vmap[text] = rec


def _prepare_variant_sessions(old: GlossaryEntry) -> None:
    """Migrate and sanitize pair evidence before merging any incoming fields.

    Legacy human sessions belong to a pair only when there is a single old
    variant. With multiple variants their attribution is unknown. An empty map
    marks that migration has happened, so later edits cannot reassign history.
    Existing maps are intersected with human sessions to exclude model evidence
    written by earlier versions.
    """
    evidence = old.evidence
    human_sessions = evidence.get("user_edit_sessions")
    human_sessions = list(dict.fromkeys(
        s.strip() for s in human_sessions if isinstance(s, str) and s.strip()
    )) if isinstance(human_sessions, list) else []
    variants = _merge_variants(old.aliases, old.misheard, old.canonical)
    vmap = evidence.get("variant_sessions")
    if isinstance(vmap, dict):
        evidence["variant_sessions"] = {
            variant: list(dict.fromkeys(
                s.strip() for s in vmap[variant]
                if isinstance(s, str) and s.strip() in human_sessions
            ))
            for variant in variants if isinstance(vmap.get(variant), list)
        }
    else:
        evidence["variant_sessions"] = (
            {variants[0]: human_sessions} if len(variants) == 1 and human_sessions else {}
        )


def _variant_pair_confirmed(old: GlossaryEntry) -> bool:
    """어떤 한 변이라도 user_edit 2개 이상 세션에서 왔으면 True."""
    evidence = old.evidence if isinstance(old.evidence, dict) else {}
    vmap = evidence.get("variant_sessions")
    if not isinstance(vmap, dict):
        return False
    for sessions in vmap.values():
        if isinstance(sessions, list) and len({s for s in sessions if isinstance(s, str) and s.strip()}) >= 2:
            return True
    return False


def _promote_pair_variants(old: GlossaryEntry) -> None:
    """Keep repeated pairs on promotion and stage other variants separately."""

    evidence = old.evidence if isinstance(old.evidence, dict) else {}
    vmap = evidence.get("variant_sessions")
    if not isinstance(vmap, dict) or not vmap:
        return
    qualified = set()
    for variant, sessions in vmap.items():
        if isinstance(sessions, list) and len({s for s in sessions if isinstance(s, str) and s.strip()}) >= 2:
            qualified.add(str(variant or "").strip().lower())
    if not qualified:
        return
    kept_aliases = [a for a in old.aliases or [] if str(a or "").strip().lower() in qualified]
    kept_misheard = [m for m in old.misheard or [] if str(m or "").strip().lower() in qualified]
    if len(kept_aliases) + len(kept_misheard) == len(list(old.aliases or []) + list(old.misheard or [])):
        return
    dropped = [t for t in list(old.aliases or []) + list(old.misheard or [])
               if str(t or "").strip().lower() not in qualified]
    old.aliases = kept_aliases
    old.misheard = kept_misheard
    pending = evidence.get("pending_variants")
    if not isinstance(pending, dict):
        pending = {}
    for text in dropped:
        text = str(text or "").strip()
        if not text:
            continue
        rec = pending.get(text)
        if not isinstance(rec, dict):
            rec = {"sessions": [], "user_edit_sessions": [], "origin": "user_edit"}
        for key in ("sessions", "user_edit_sessions"):
            lst = rec.get(key)
            if not isinstance(lst, list):
                lst = []
            for s in vmap.get(text, []) or []:
                if isinstance(s, str) and s not in lst:
                    lst.append(s)
            rec[key] = [x for x in lst if isinstance(x, str)]
        pending[text] = rec
    if pending:
        evidence["pending_variants"] = pending


def _stage_pending_variants(old: GlossaryEntry, incoming: GlossaryEntry) -> None:
    """미확정 유입이 **확정** 항목에 닿았을 때: 변이를 바로 합치지 않고 `evidence.pending_variants`에
    세션과 함께 쌓아 둔다(제자리 수정). 같은 변이가 user_edit 세션 2개 이상에서 오면 그때 `misheard`로 올린다.

    왜: 검토·수정본 diff의 이전 표기(`출장`→`예비타당성조사`)를 확정 항목의 오류형으로 바로 합치면
    확정 힌트에 문장 수정이 오기로 섞여 나간다. 확정 항목은 사람이 두 번 고친 것만 받는다."""
    if not isinstance(old.evidence, dict):
        old.evidence = {}
    evidence_in = incoming.evidence if isinstance(incoming.evidence, dict) else {}
    origin = str(evidence_in.get("origin") or "")
    sess = evidence_in.get("session")
    sess = sess.strip() if isinstance(sess, str) and sess.strip() else ""
    pending = old.evidence.get("pending_variants")
    if not isinstance(pending, dict):
        pending = {}
    canon = (old.canonical or "").strip().lower()
    present = {str(v or "").strip().lower() for v in list(old.aliases or []) + list(old.misheard or [])}
    for raw in list(incoming.aliases or []) + list(incoming.misheard or []):
        text = str(raw or "").strip()
        key = text.lower()
        if not text or key == canon or key in present:
            continue
        rec = pending.get(text)
        if not isinstance(rec, dict):
            rec = {"sessions": [], "user_edit_sessions": [], "origin": origin}
        for list_key, wanted in (("sessions", True), ("user_edit_sessions", origin == "user_edit")):
            lst = rec.get(list_key)
            if not isinstance(lst, list):
                lst = []
            lst = [x for x in lst if isinstance(x, str)]
            if wanted and sess and sess not in lst:
                lst.append(sess)
            rec[list_key] = lst
        if len(rec["user_edit_sessions"]) >= 2:
            old.misheard = _merge_variants(old.misheard, [text], old.canonical)
            pending.pop(text, None)
            present.add(key)
        else:
            pending[text] = rec
    if pending:
        old.evidence["pending_variants"] = pending
    else:
        old.evidence.pop("pending_variants", None)


# ==============================================================================
# 사용자 단어집 파일 파서 (3단계 3차 출처, 순수 함수, 파일 열람 없음)
# ==============================================================================

_USER_COL_CANONICAL = {"표준어", "canonical"}
_USER_COL_KIND = {"종류", "kind"}
_USER_COL_ALIASES = {"별칭", "aliases"}
_USER_COL_MISHEARD = {"오기", "변이", "misheard"}
_USER_COL_PROJECTS = {"프로젝트", "projects"}
_MD_SEPARATOR_RE = re.compile(r":?-+:?")
_MULTI_SPLIT_CSV_RE = re.compile(r"[·;|]")
_MULTI_SPLIT_MD_RE = re.compile(r"[·;]")


def _normalize_column_name(name: str) -> str:
    """열 이름 정규화. 대소문자·공백을 무시한다."""
    return re.sub(r"\s+", "", str(name or "")).lower()


def _split_multi_value(raw: str, *, md_table: bool) -> list[str]:
    """여러 값 나누기. md 표에서는 '·' ';'만, CSV에서는 '|'도 나눈다."""
    pattern = _MULTI_SPLIT_MD_RE if md_table else _MULTI_SPLIT_CSV_RE
    return [part.strip() for part in pattern.split(raw or "") if part.strip()]


def _split_md_row(line: str) -> list[str]:
    """md 표 한 줄을 셀로 나눈다."""
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _is_md_separator(cells: list[str]) -> bool:
    """구분선(`| --- | --- |`)인지. 데이터 행이면 False."""
    if not cells:
        return False
    return all(bool(cell) and _MD_SEPARATOR_RE.fullmatch(cell) for cell in cells)


def _user_glossary_entry(canonical: str, kind: str, aliases: list[str],
                         misheard: list[str], projects: list[str],
                         *, path_label: str, row: int) -> GlossaryEntry:
    """사용자 파일 한 행 → confirmed 항목. kind가 허용 밖이면 '용어'."""
    canon = (canonical or "").strip()
    clean_kind = normalize_glossary_kind(kind)
    if clean_kind not in GLOSSARY_KINDS:
        clean_kind = "용어"
    canon_key = canon.lower()

    def _clean(values: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for value in values or []:
            text = str(value or "").strip()
            if not text or text.lower() == canon_key or text.lower() in seen:
                continue
            seen.add(text.lower())
            out.append(text)
        return out

    return GlossaryEntry(
        canonical=canon,
        kind=clean_kind,
        aliases=_clean(aliases),
        misheard=_clean(misheard),
        projects=_clean(projects),
        source="user",
        status="confirmed",
        evidence={"file": path_label, "row": row},
        weight=100.0,
    )


def _is_md_table_header(lines: list[str], header_idx: int) -> bool:
    """GFM pipe-table header? Leading-'|' keeps old behaviour; without it
    require the '---' delimiter row so CSV with a '|' in an extra column stays CSV."""
    header = lines[header_idx].strip()
    if "|" not in header:
        return False
    if header.startswith("|"):
        return True
    for line in lines[header_idx + 1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "|" not in stripped:
            return False
        return _is_md_separator(_split_md_row(stripped))
    return False


def parse_user_glossary(text: str, *, path_label: str = "") -> list[GlossaryEntry]:
    """CSV 또는 md 표. 첫 줄이 머리글. 열 이름(대소문자·공백 무시):
    표준어|canonical(필수), 종류|kind(없으면 '용어', 허용 밖이면 '용어'), 별칭|aliases, 오기|변이|misheard,
    프로젝트|projects. 여러 값은 '·' ';' '|'(md 표에서는 '·' ';'만) 로 나눈다.
    source=user, status=confirmed, weight=100, evidence={"file": path_label, "row": n}."""
    if not isinstance(text, str) or not text.strip():
        return []
    body = text[1:] if text.startswith("﻿") else text
    lines = body.splitlines()
    header_idx: int | None = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        header_idx = i
        break
    if header_idx is None:
        return []
    if _is_md_table_header(lines, header_idx):
        return _parse_user_glossary_md(lines, header_idx, path_label)
    return _parse_user_glossary_csv(lines, header_idx, path_label)


def _column_roles(header: list[str]) -> dict[str, int] | None:
    """머리글 셀 → 역할 위치. 표준어 열이 없으면 None."""
    roles: dict[str, int] = {}
    for i, cell in enumerate(header):
        name = _normalize_column_name(cell)
        if name in _USER_COL_CANONICAL and "canonical" not in roles:
            roles["canonical"] = i
        elif name in _USER_COL_KIND and "kind" not in roles:
            roles["kind"] = i
        elif name in _USER_COL_ALIASES and "aliases" not in roles:
            roles["aliases"] = i
        elif name in _USER_COL_MISHEARD and "misheard" not in roles:
            roles["misheard"] = i
        elif name in _USER_COL_PROJECTS and "projects" not in roles:
            roles["projects"] = i
    if "canonical" not in roles:
        return None
    return roles


def _parse_user_glossary_md(lines: list[str], header_idx: int, path_label: str) -> list[GlossaryEntry]:
    """md 표 파서. 두 번째 줄의 `---` 구분선은 건너뛴다."""
    header = _split_md_row(lines[header_idx])
    roles = _column_roles(header)
    if roles is None:
        return []
    out: list[GlossaryEntry] = []
    for lineno, line in enumerate(lines[header_idx + 1:], start=header_idx + 2):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "|" not in stripped:
            continue
        cells = _split_md_row(line)
        if _is_md_separator(cells):
            continue

        def _cell(role: str) -> str:
            idx = roles.get(role, -1)
            return cells[idx] if 0 <= idx < len(cells) else ""

        canonical = _cell("canonical")
        if not canonical.strip():
            continue
        out.append(
            _user_glossary_entry(
                canonical,
                _cell("kind"),
                _split_multi_value(_cell("aliases"), md_table=True),
                _split_multi_value(_cell("misheard"), md_table=True),
                _split_multi_value(_cell("projects"), md_table=True),
                path_label=path_label,
                row=lineno,
            )
        )
    return out


def _parse_user_glossary_csv(lines: list[str], header_idx: int, path_label: str) -> list[GlossaryEntry]:
    """CSV 파서. 주석 줄(`#`)은 건너뛴다."""
    numbered: list[tuple[int, str]] = []
    for i, line in enumerate(lines[header_idx:], start=header_idx + 1):
        if line.strip().startswith("#"):
            continue
        numbered.append((i, line))
    if not numbered:
        return []
    try:
        rows = list(csv.reader([text for _, text in numbered]))
    except (csv.Error, ValueError):
        return []
    if not rows:
        return []
    roles = _column_roles([str(cell or "") for cell in rows[0]])
    if roles is None:
        return []
    out: list[GlossaryEntry] = []
    for (lineno, _), row in zip(numbered, rows):
        if lineno == header_idx + 1:
            continue  # 머리글
        cells = [str(cell or "") for cell in row]
        if not any(cell.strip() for cell in cells):
            continue

        def _cell(role: str) -> str:
            idx = roles.get(role, -1)
            return cells[idx] if 0 <= idx < len(cells) else ""

        canonical = _cell("canonical")
        if not canonical.strip():
            continue
        out.append(
            _user_glossary_entry(
                canonical,
                _cell("kind"),
                _split_multi_value(_cell("aliases"), md_table=False),
                _split_multi_value(_cell("misheard"), md_table=False),
                _split_multi_value(_cell("projects"), md_table=False),
                path_label=path_label,
                row=lineno,
            )
        )
    return out


@dataclass(frozen=True)
class Scope:
    """층은 `company`, `dept:<그룹>`, `user:<계정>`."""

    read: tuple[str, ...] = ("company",)   # 낮은 층부터
    write: str | None = "company"          # None = 배우지 않음


def _check_layer(layer: str) -> str:
    kind, _, name = str(layer).partition(":")
    if layer == "company" or (kind in ("dept", "user") and name):
        return layer
    raise ValueError(f"알 수 없는 단어집 층: {layer!r}")


def _digest(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _record_id(entry: GlossaryEntry, layer: str) -> str:
    ev = entry.evidence
    return _digest([
        ev.get("session") or layer, ev.get("version"), ev.get("origin"), ev.get("note"),
        entry.canonical, entry.kind, sorted(entry.aliases), sorted(entry.misheard), entry.status,
    ])


def _ids_to_block(old: GlossaryEntry) -> set[str]:
    ids = {old.id} | {entry_id(alias, old.kind) for alias in old.aliases}
    sessions = [old.evidence.get("session"), *(old.evidence.get("sessions") or [])]
    return ids | {f"{i}@{session}" for i in ids for session in sessions if session}


class _Slots:
    def __init__(self, entries: list):
        self.all: list[GlossaryEntry] = []
        self.by_id: dict[str, GlossaryEntry] = {}
        self._aliases: dict[tuple[str, str], set[int]] = {}
        self._canonicals: dict[tuple[str, str], set[int]] = {}
        self._positions: dict[int, int] = {}
        for entry in entries:
            self.add(entry)

    def add(self, entry: GlossaryEntry) -> None:
        self._positions[id(entry)] = len(self.all)
        self.all.append(entry)
        self.by_id[entry.id] = entry
        self.index(entry)

    def index(self, entry: GlossaryEntry) -> None:
        position = self._positions[id(entry)]
        self._canonicals.setdefault((entry.kind, _name_key(entry.canonical)), set()).add(position)
        for alias in entry.aliases:
            self._aliases.setdefault((entry.kind, _name_key(alias)), set()).add(position)

    def rename_target(self, incoming: GlossaryEntry) -> GlossaryEntry | None:
        found = set(self._aliases.get((incoming.kind, _name_key(incoming.canonical)), ()))
        for alias in incoming.aliases:
            found |= self._canonicals.get((incoming.kind, _name_key(alias)), set())
        return _match_rename_target([self.all[i] for i in sorted(found)], incoming)


def _merge_into(
    slots: _Slots, incoming: GlossaryEntry, source: str, now: str
) -> tuple[str, GlossaryEntry]:
    new_rank = SOURCE_RANK.get(source, 0)
    incoming.source = source
    is_tentative_in = (incoming.status == "tentative")
    old_key = incoming.id
    old = slots.by_id.get(old_key)
    if old is None:
        old = slots.rename_target(incoming)
        if old is not None:
            old_key = old.id
    if old is None:
        if not incoming.created_at:
            incoming.created_at = now
        incoming.updated_at = now
        incoming.aliases = _merge_variants([], incoming.aliases, incoming.canonical)
        incoming.misheard = _merge_variants([], incoming.misheard, incoming.canonical)
        # 새 항목으로 들어올 때도 evidence.session이 있으면 같은 목록을 만든다.
        _attach_session_lists(incoming.evidence)
        if incoming.status == "tentative":
            # Pair evidence is produced here, never imported from a model.
            incoming.evidence.pop("variant_sessions", None)
            if incoming.evidence.get("origin") == "user_edit":
                _accumulate_variant_sessions(
                    incoming.evidence,
                    list(incoming.aliases or []) + list(incoming.misheard or []),
                    incoming.evidence.get("session"),
                )
        slots.add(incoming)
        return "added", incoming
    if is_tentative_in and old.status == "confirmed":
        # 미확정 유입은 확정 항목의 어떤 필드도 바로 바꾸지 못한다. 변이는 보류 칸에
        # 쌓고(사람이 두 세션에서 고치면 승격), 표준어·종류·출처·evidence 원본은 그대로.
        _stage_pending_variants(old, incoming)
        old.updated_at = max(old.updated_at, now)
        return "merged", old
    pair_sessions = None
    if old.status == "tentative":
        _prepare_variant_sessions(old)
        pair_sessions = old.evidence["variant_sessions"]
    old_rank = SOURCE_RANK.get(old.source, 0)
    outcome = "kept"
    if new_rank >= old_rank:
        if not is_tentative_in:
            # 출처 우선순위: 들어온 값이 이기면 필드를 바꾼다. 표준어가 바뀌면 옛 표준어는
            # 별칭으로 남긴다(잃으면 다음 씨앗이 옛 표기를 새 항목으로 다시 만든다).
            prev_canonical = old.canonical
            old.canonical = incoming.canonical
            old.kind = incoming.kind
            if (prev_canonical or "").strip().lower() != (incoming.canonical or "").strip().lower():
                old.aliases = _merge_variants(old.aliases, [prev_canonical], old.canonical)
            old.source = source
        # 왜: 미확정은 이름을 못 바꾼다. 검토 실행기가 `NIDF→니드에프`처럼 거꾸로
        # 고친 것이 `learned(2) ≥ seed(1)`로 확정 표기를 덮어쓰면 씨앗이 배운
        # 교정을 잃는다. 변이·프로젝트·evidence 합집합만 아래에서 합친다.
        outcome = "merged"
    # 프로젝트 꼬리표는 출처와 무관하게 합집합이다(학습 항목이 씨앗의 꼬리표를 지우지 않게).
    for proj in incoming.projects or []:
        if proj and proj not in old.projects:
            old.projects.append(proj)
    old.aliases = _merge_variants(old.aliases, incoming.aliases, old.canonical)
    old.misheard = _merge_variants(old.misheard, incoming.misheard, old.canonical)
    try:
        old.weight = max(float(old.weight or 0.0), float(incoming.weight or 0.0))
    except (TypeError, ValueError):
        pass
    old.evidence = {**(old.evidence or {}), **(incoming.evidence or {})}
    if pair_sessions is not None:
        old.evidence["variant_sessions"] = pair_sessions
    _accumulate_session_lists(old.evidence, incoming.evidence or {})
    if incoming.status == "confirmed" and old.status in ("tentative", "retired"):
        old.status = "confirmed"
    elif (
        incoming.status == "retired"
        and old.status != "retired"
        and new_rank >= old_rank
    ):
        old.status = "retired"
    # 들어온 tentative는 기존 confirmed를 내리지 못한다.
    # 승격: 같은 쌍(변이·표준어)이 user_edit 서로 다른 2개 이상 세션에서
    # 왔으면 confirmed로 올린다. 항목 단위 세션 목록은 서로 다른 이전
    # 표기를 구분하지 못한다(홍길동→홍길순과 홍길수→홍길순이 합쳐져
    # 확정되던 문제). 왜: 설계 §5-② "같은 쌍이 두 세션에서 나오면
    # confirmed"는 사용자가 고친 것에만 해당한다. 검토 실행기는 같은
    # 실수를 반복할 수 있으므로 origin == "review" 유입은 몇 번 와도
    # 승격하지 않는다.
    if old.status == "tentative" and (incoming.evidence or {}).get("origin") == "user_edit":
        incoming_evidence = incoming.evidence if isinstance(incoming.evidence, dict) else {}
        # A rename match does not make an observation of the old target.
        if incoming.canonical.strip().lower() == old.canonical.strip().lower():
            _accumulate_variant_sessions(
                old.evidence,
                list(incoming.aliases or []) + list(incoming.misheard or []),
                incoming_evidence.get("session"),
            )
        if _variant_pair_confirmed(old):
            _promote_pair_variants(old)
            old.status = "confirmed"
        elif not old.aliases and not old.misheard:
            # Canonical-only observations have no pair to attribute.
            user_sessions = old.evidence.get("user_edit_sessions")
            if isinstance(user_sessions, list) and len([s for s in user_sessions if isinstance(s, str)]) >= 2:
                old.status = "confirmed"
    old.updated_at = max(old.updated_at, now)
    if old_key != old.id:
        slots.by_id.pop(old_key, None)
        slots.by_id[old.id] = old
    slots.index(old)
    return outcome, old


def _apply_lint(entries: list, now_dt: datetime.datetime) -> tuple[list[dict], int, int]:
    by_id: dict[str, GlossaryEntry] = {e.id: e for e in entries}
    # 충돌: 같은 kind 안에서 한 표기가 둘 이상의 canonical을 가리키면 관련
    # 항목을 전부 tentative로 내린다. 단 user·manual은 내리지 않고, 미확정
    # 항목의 별칭 때문에 사용자가 확인한 확정 항목(씨앗, 사용자, 답변·수정부
    # 학습)도 내리지 않는다(#192). 확정끼리의 충돌은 예전대로 양쪽을 내린다.
    variant_to_ids: dict[tuple[str, str], set[str]] = {}
    for entry in entries:
        if entry.status == "retired":
            continue
        for variant in list(entry.aliases or []) + list(entry.misheard or []):
            text = str(variant or "").strip().lower()
            if text:
                variant_to_ids.setdefault((entry.kind, text), set()).add(entry.id)
    conflicts: list[dict] = []
    for (kind, variant), ids in sorted(variant_to_ids.items()):
        canonicals = sorted({by_id[i].canonical for i in ids if i in by_id})
        if len(canonicals) > 1:
            conflicts.append({"variant": variant, "canonicals": canonicals})
            members = [by_id[i] for i in ids if i in by_id]
            tentative_involved = any(m.status == "tentative" for m in members)
            from .glossary_bridge import confirmed_by_user
            for i in ids:
                entry = by_id.get(i)
                if entry is not None and entry.source not in ("user", "manual"):
                    if (tentative_involved and entry.status == "confirmed"
                            and (entry.source == "seed"
                                 or confirmed_by_user(entry))):
                        continue
                    entry.status = "tentative"
    # 낡음: learned·tentative가 180일 동안 쓰이지 않았으면 retired.
    cutoff = now_dt - datetime.timedelta(days=GLOSSARY_STALE_DAYS)
    retired_stale = 0
    for entry in entries:
        if entry.source == "learned" and entry.status == "tentative":
            ref = _parse_iso(entry.last_used_at or entry.updated_at)
            if ref is not None and ref < cutoff:
                entry.status = "retired"
                retired_stale += 1
    # 상한: retired 제외 5000 초과분은 tentative를 weight 오름차순으로 retired.
    retired_cap = 0
    living = [e for e in entries if e.status != "retired"]
    overflow = len(living) - GLOSSARY_CAP
    if overflow > 0:
        for entry in sorted(
            (e for e in living if e.status == "tentative"),
            key=lambda e: (float(e.weight or 0.0), e.canonical or "", e.id),
        ):
            if overflow <= 0:
                break
            entry.status = "retired"
            retired_cap += 1
            overflow -= 1
    return conflicts, retired_stale, retired_cap


def _shown_in_hints(entry: GlossaryEntry) -> bool:
    return entry.status != "retired" and not (
        entry.status == "tentative" and (entry.evidence or {}).get("origin") == "user_edit"
    )


def _drop_contested(grouped: list[list[GlossaryEntry]]) -> None:
    claimed: dict[str, set[str]] = {}
    for entries in reversed(grouped):
        for entry in entries:
            name = entry.canonical.strip().lower()
            for attr in ("aliases", "misheard"):
                setattr(entry, attr, [
                    v for v in getattr(entry, attr)
                    if name in claimed.get(v.strip().lower(), {name})
                ])
        for entry in entries:
            if not _shown_in_hints(entry):
                continue
            for v in entry.aliases + entry.misheard:
                claimed.setdefault(v.strip().lower(), set()).add(entry.canonical.strip().lower())


def _merge_layers(
    base: list[GlossaryEntry], lines: list[dict], layers: tuple[str, ...]
) -> list[GlossaryEntry]:
    grouped = [
        [
            (GlossaryEntry.from_dict(line["entry"]), bool(line.get("base")))
            for line in lines if line["layer"] == layer
        ]
        for layer in layers
    ]
    _drop_contested([
        (base if layer == "company" else []) + [e for e, _ in entries]
        for layer, entries in zip(layers, grouped)
    ])
    slots = _Slots(base)
    for layer, entries in zip(layers, grouped):
        for entry, from_base in entries:
            note = entry.evidence.get("note")
            if from_base and entry.id not in slots.by_id and slots.rename_target(entry) is None:
                slots.add(entry)
                continue
            _, target = _merge_into(slots, entry, entry.source, entry.updated_at)
            if layer != "company" and note:
                target.evidence["note"] = note
    _apply_lint(slots.all, _coerce_now())
    return slots.all


def _shown_to(viewer: search_scope.Scope, entry: GlossaryEntry) -> bool:
    evidence = entry.evidence
    sessions = [evidence.get("session")]
    for key in ("sessions", "user_edit_sessions"):
        if isinstance(evidence.get(key), list):
            sessions.extend(evidence[key])
    return viewer.shows_word(entry.projects, entry.source, {str(sid) for sid in sessions if sid})


def vocabulary_for(provider, viewer: search_scope.Scope | None):
    if viewer is None or not isinstance(provider, GlossaryVocabularyProvider):
        return provider
    store = provider.store
    return GlossaryVocabularyProvider(GlossaryStore(store.dir, store.scope, viewer))


class GlossaryStore:
    """단어집 저장소 하나. `dir/glossary.jsonl`(한 줄 한 항목),
    `dir/learned.jsonl`, `dir/seed-state.json`, `dir/lint-report.json`."""
    def __init__(self, store_dir: Path, scope: Scope = Scope(), viewer: search_scope.Scope | None = None):
        self.dir = Path(store_dir)
        self.scope = scope
        self.viewer = viewer

    def _lock(self):
        """쓰기 잠금. 읽고-고치고-쓰기 사이를 잠금으로 묶는다.

        잠금을 잡지 못하면 OSError를 내고 호출자는 쓰지 않고 중단한다(#192):
        잠금 없이 쓰고 덮어쓰면 동시 쓰기가 항목을 잃는다. fcntl이 없으면
        msvcrt로 잠그고, 둘 다 없으면 바로 OSError다.
        ponytail: 저장소당 잠금 파일 한 개.
        """
        self.dir.mkdir(parents=True, exist_ok=True)
        handle = open(self.dir / "glossary.lock", "a+b")
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                raise OSError("파일 잠금을 지원하지 않는 환경이라 단어집 쓰기를 중단한다")
        except Exception:
            try:
                handle.close()
            except OSError:
                pass
            raise
        return handle

    @staticmethod
    def _unlock(handle) -> None:
        if handle is None:
            return
        try:
            if fcntl is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            elif msvcrt is not None:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            try:
                handle.close()
            except OSError:
                pass

    def _path(self, name: str) -> Path:
        return self.dir / name

    def _load_complete(
        self, include_retired: bool = False
    ) -> tuple[list[GlossaryEntry], list[bytes]]:
        """저장소 전체를 읽는다. 파일이 없으면 빈 결과를 돌려준다.

        읽기에 실패하면 예외를 그대로 내보내고, 해석할 수 없는 줄은
        원본 바이트 그대로 모아 돌려준다. 호출자는 원본을 바꾸기 전에
        이 결과를 확인한다."""
        path = self._path(GLOSSARY_FILE)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return [], []
        out: list[GlossaryEntry] = []
        kept: list[bytes] = []
        for lineno, line in enumerate(raw.split(b"\n"), start=1):
            if not line.strip():
                continue
            try:
                entry = GlossaryEntry.from_dict(json.loads(line.decode("utf-8")))
            except ValueError as exc:
                sys.stderr.write(f"[glossary] 깨진 줄 보관: {path}:{lineno}: {exc}\n")
                kept.append(bytes(line))
                continue
            if not include_retired and entry.status == "retired":
                continue
            out.append(entry)
        return out, kept

    def _read_learned(self) -> tuple[list[dict], list[bytes]]:
        path = self._path(GLOSSARY_LEARNED_FILE)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return [], []
        lines: list[dict] = []
        kept: list[bytes] = []
        for lineno, blob in enumerate(raw.split(b"\n"), start=1):
            if not blob.strip():
                continue
            try:
                line = json.loads(blob.decode("utf-8"))
                if not (isinstance(line, dict) and isinstance(line.get("rid"), str)
                        and isinstance(line.get("entry"), dict)):
                    raise ValueError("줄 모양이 다릅니다")
                _check_layer(line.get("layer"))
            except ValueError as exc:
                sys.stderr.write(f"[glossary] 깨진 줄 보관: {path}:{lineno}: {exc}\n")
                kept.append(bytes(blob))
                continue
            lines.append(line)
        return lines, kept

    def _save_learned(self, lines: list[dict], raw_lines: list[bytes]) -> None:
        payload = b"".join(
            json.dumps(line, ensure_ascii=False).encode("utf-8") + b"\n" for line in lines
        ) + b"".join(blob + b"\n" for blob in raw_lines)
        atomic_write_bytes(self._path(GLOSSARY_LEARNED_FILE), payload, keep_mode=True)

    def _readable(self, lines: list[dict], layers) -> list[dict]:
        scoped = self._path(GLOSSARY_SCOPED_MARK).exists()
        return [
            line for line in lines
            if line["layer"] in layers and not (scoped and line.get("unscoped"))
        ]

    def _merged(self, include_retired: bool, strict: bool) -> list[GlossaryEntry]:
        base = self._load_complete(include_retired=True)[0] if "company" in self.scope.read else []
        try:
            lines = self._readable(self._read_learned()[0], self.scope.read)
        except OSError as exc:
            if strict:
                raise
            sys.stderr.write(f"[glossary] 배운 기록을 읽지 못했습니다: {exc}\n")
            lines = []
        if self.viewer is not None:
            base = [e for e in base if _shown_to(self.viewer, e)]
            lines = [line for line in lines if _shown_to(self.viewer, GlossaryEntry.from_dict(line["entry"]))]
        if lines:
            base = _merge_layers(base, lines, self.scope.read)
        if self.viewer is not None:
            for e in base:
                e.projects = [tag for tag in e.projects if self.viewer.shows_project_name(tag)]
        return [e for e in base if include_retired or e.status != "retired"]

    def load_base(self, include_retired: bool = False) -> list[GlossaryEntry]:
        """기본 파일(`glossary.jsonl`)만."""
        try:
            entries, _kept = self._load_complete(include_retired=include_retired)
        except OSError:
            return []
        return entries

    def load(self, include_retired: bool = False) -> list[GlossaryEntry]:
        """`scope.read` 층을 합친 결과. 파일 없으면 빈 목록. 깨진 줄은 건너뛰고 stderr 한 줄."""
        try:
            return self._merged(include_retired, strict=False)
        except OSError as exc:
            sys.stderr.write(
                f"[glossary] 저장소를 읽지 못했습니다: {self._path(GLOSSARY_FILE)}: {exc}\n"
            )
            return []

    def load_strict(self, include_retired: bool = False) -> list[GlossaryEntry]:
        """읽기에 실패하면 예외를 내보내는 조회. 쓰기 없는 상태 확인에 쓴다."""
        return self._merged(include_retired, strict=True)

    def _save(
        self, entries: list[GlossaryEntry], raw_lines: Iterable[bytes | str] = ()
    ) -> None:
        """원자적 저장. 항목 순서는 `kind, canonical` 정렬."""
        ordered = sorted(entries, key=lambda e: (e.kind or "", e.canonical or ""))
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = b"".join(
            json.dumps(entry.to_dict(), ensure_ascii=False).encode("utf-8") + b"\n"
            for entry in ordered
        )
        for line in raw_lines or ():
            blob = line if isinstance(line, bytes) else str(line).encode("utf-8")
            payload += bytes(blob) + b"\n"
        atomic_write_bytes(self._path(GLOSSARY_FILE), payload, keep_mode=True)

    def upsert(self, entries: list[GlossaryEntry], source: str) -> dict:
        """`entries` 각각의 `source`를 인자 `source`로 강제하고 병합한다.

        병합 키는 id(`canonical`+`kind`)이며, 표준어 변경(같은 실체의 새 표기)도
        따라가도록 같은 kind 안에서 들어온 `canonical`이 기존 별칭에 있거나
        기존 `canonical`이 들어온 별칭에 있을 때도 같은 항목으로 합친다.
        별칭끼리만 겹치고 표준어가 서로 다르면 합치지 않고 `lint()`의 충돌로 넘긴다.
        지운 항목은 `source="manual"`일 때만 되살린다.
        """
        if source not in SOURCE_RANK:
            raise ValueError(f"알 수 없는 단어집 출처: {source!r} (허용: {', '.join(GLOSSARY_SOURCES)})")
        handle = self._lock()
        try:
            return self._upsert_entries(entries, source)
        finally:
            self._unlock(handle)

    def _upsert_entries(self, entries: list[GlossaryEntry], source: str) -> dict:
        """upsert 본문. 읽고-고치고-쓰기가 한 잠금 안에 들도록 분리했다."""
        now = _now_iso()
        base, raw_lines = self._load_complete(include_retired=True)
        slots = _Slots(base)
        deleted = self._deleted_ids()
        revived: set[str] = set()
        counts = {"added": 0, "merged": 0, "kept": 0}
        for raw in entries or []:
            # 모듈이 `__main__`으로 실행되거나 두 경로로 불려 오면 호출자가 든 GlossaryEntry와
            # 클래스가 다를 수 있다. isinstance 대신
            # dict로 정규화해 받는다(같은 클래스여도 사본을 만들어 호출자 객체를 건드리지 않는다).
            incoming = GlossaryEntry.from_dict(raw if isinstance(raw, dict) else raw.to_dict())
            if incoming.id in deleted:
                if source != "manual":
                    counts["kept"] += 1
                    continue
                revived.add(incoming.id)
            counts[_merge_into(slots, incoming, source, now)[0]] += 1
        self._save(slots.all, raw_lines)
        if revived:
            self._set_deleted_locked({i for i in deleted if i.partition("@")[0] not in revived})
        return counts


    def record(self, entries: list) -> dict:
        """`scope.write` 층에 한 줄씩 쌓는다. 같은 것과 지운 것은 다시 안 쌓는다."""
        counts = {"added": 0, "merged": 0, "kept": 0}
        layer = self.scope.write
        if layer is None:
            counts["kept"] = len(entries or [])
            return counts
        _check_layer(layer)
        handle = self._lock()
        try:
            self._require_readable_base()
            lines, raw_lines = self._read_learned()
            seen = self._deleted_ids() | {line["rid"] for line in lines}
            scoped = self._path(GLOSSARY_SCOPED_MARK).exists()
            now = _now_iso()
            for raw in entries or []:
                entry = GlossaryEntry.from_dict(raw if isinstance(raw, dict) else raw.to_dict())
                entry.source = "learned"
                entry.created_at = entry.created_at or now
                entry.updated_at = now
                rid = _record_id(entry, layer)
                if rid in seen or f"{entry.id}@{entry.evidence.get('session')}" in seen:
                    counts["kept"] += 1
                    continue
                seen.add(rid)
                line = {"rid": rid, "layer": layer, "entry": entry.to_dict()}
                if not scoped:
                    line["unscoped"] = True
                lines.append(line)
                counts["added"] += 1
            if counts["added"]:
                self._save_learned(lines, raw_lines)
        finally:
            self._unlock(handle)
        return counts

    def _require_readable_base(self) -> None:
        self._load_complete()

    def records(self, layers) -> list[dict]:
        """기본 파일 항목(`base`)의 `rid`는 항목 id다."""
        out = []
        if "company" in layers:
            out = [
                {"rid": e.id, "layer": "company", "entry": e.to_dict(), "history": [], "base": True}
                for e in self._load_complete(include_retired=True)[0]
            ]
        out += [
            {"rid": line["rid"], "layer": line["layer"], "entry": line["entry"],
             "history": [h for h in line.get("history", []) if h["layer"] in layers],
             "base": False}
            for line in self._readable(self._read_learned()[0], layers)
        ]
        return out

    def change_record(
        self, rid: str, *, layer: str | None = None, entry: GlossaryEntry | None = None
    ) -> bool:
        """고치기·옮기기. 이전 값은 줄의 `history`에 남는다. 대상이 없으면 False.

        기본 파일 항목은 줄로 옮긴 뒤 기본 파일에서 뺀다. 중간에 실패하면 둘 다 남고,
        같은 호출을 다시 하면 끝난다."""
        if layer is not None:
            _check_layer(layer)
        handle = self._lock()
        try:
            base, base_raw = self._load_complete(include_retired=True)
            lines, raw_lines = self._read_learned()
            old = next((e for e in base if e.id == rid), None)
            if old is not None:
                content = {**old.to_dict(), "updated_at": "", "last_used_at": ""}
                rid = "b" + _digest(content)
            line = next((x for x in lines if x["rid"] == rid), None)
            if line is None:
                if old is None:
                    return False
                line = {"rid": rid, "layer": "company", "entry": old.to_dict(), "base": True}
                lines.append(line)
            now = _now_iso()
            new_layer = layer or line["layer"]
            new_entry = line["entry"]
            if entry is not None:
                edited = GlossaryEntry.from_dict(entry.to_dict())
                edited.source = "manual"
                edited.created_at = new_entry.get("created_at") or now
                edited.updated_at = new_entry.get("updated_at") or now
                edited.last_used_at = new_entry.get("last_used_at") or ""
                if edited.to_dict() != new_entry:
                    edited.updated_at = now
                    new_entry = edited.to_dict()
            if (new_layer, new_entry) != (line["layer"], line["entry"]):
                line.setdefault("history", []).append(
                    {"layer": line["layer"], "entry": line["entry"], "at": now})
                line["layer"], line["entry"] = new_layer, new_entry
            if layer is not None:
                line.pop("unscoped", None)
            self._save_learned(lines, raw_lines)
            if old is not None:
                self._drop_base(old, base, base_raw)
            return True
        finally:
            self._unlock(handle)

    def delete_record(self, rid: str) -> None:
        """줄이나 기본 파일 항목을 실제로 지운다. 없으면 아무것도 안 한다."""
        handle = self._lock()
        try:
            base, base_raw = self._load_complete(include_retired=True)
            lines, raw_lines = self._read_learned()
            old = next((e for e in base if e.id == rid), None)
            if old is not None:
                self._drop_base(old, base, base_raw)
            elif any(line["rid"] == rid for line in lines):
                self._set_deleted_locked(self._deleted_ids() | {rid})
                self._save_learned([x for x in lines if x["rid"] != rid], raw_lines)
        finally:
            self._unlock(handle)

    def _drop_base(self, old: GlossaryEntry, base: list, base_raw: list) -> None:
        self._set_deleted_locked(self._deleted_ids() | _ids_to_block(old))
        self._save([e for e in base if e is not old], base_raw)

    def rescope(self, layer_of: Callable[[str], str | None]) -> int:
        """`unscoped` 줄만 회의 id로 다시 판정한다. None이면 그대로 둔다."""
        handle = self._lock()
        try:
            lines, raw_lines = self._read_learned()
            moved = 0
            for line in lines:
                if not line.get("unscoped"):
                    continue
                evidence = GlossaryEntry.from_dict(line["entry"]).evidence
                layer = layer_of(str(evidence.get("session") or ""))
                if layer is None:
                    continue
                if _check_layer(layer) != line["layer"]:
                    line.setdefault("history", []).append(
                        {"layer": line["layer"], "entry": line["entry"], "at": _now_iso()})
                    line["layer"] = layer
                    for earlier in line["history"]:
                        earlier["layer"] = layer
                del line["unscoped"]
                moved += 1
            if moved:
                self._save_learned(lines, raw_lines)
            return moved
        finally:
            self._unlock(handle)

    def lint(self, now=None) -> dict:
        """충돌→tentative, 낡음→retired, 상한→tentative부터 retired. retired는 지우지 않는다."""
        handle = self._lock()
        try:
            return self._lint_entries(now)
        finally:
            self._unlock(handle)

    def _lint_entries(self, now=None) -> dict:
        """lint 본문. 읽고-고치고-쓰기가 한 잠금 안에 들도록 분리했다."""
        now_dt = _coerce_now(now)
        entries, raw_lines = self._load_complete(include_retired=True)
        conflicts, retired_stale, retired_cap = _apply_lint(entries, now_dt)
        self._save(entries, raw_lines)
        report = {
            "total": len(entries),
            "active": sum(1 for e in entries if e.status != "retired"),
            "conflicts": conflicts,
            "retired_stale": retired_stale,
            "retired_cap": retired_cap,
            "ran_at": now_dt.isoformat(),
        }
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._path(GLOSSARY_LINT_REPORT).write_text(
                json.dumps(report, ensure_ascii=False), encoding="utf-8"
            )
        except OSError as exc:
            sys.stderr.write(f"[glossary] 린트 보고서를 쓰지 못했습니다: {exc}\n")
        return report

    def touch_used(self, ids: list[str], now=None) -> None:
        """`last_used_at` 갱신. 1단계에서는 `terms()`·`hints()`가 돌려준 항목에 대해 부른다."""
        handle = self._lock()
        try:
            self._touch_used_entries(ids, now)
        finally:
            self._unlock(handle)

    def _touch_used_entries(self, ids: list[str], now=None) -> None:
        """touch_used 본문. 읽고-고치고-쓰기가 한 잠금 안에 들도록 분리했다."""
        wanted = {str(i) for i in ids or []}
        if not wanted:
            return
        stamp = _coerce_now(now).isoformat()
        entries, raw_lines = self._load_complete(include_retired=True)
        changed = False
        for entry in entries:
            if entry.id in wanted and entry.last_used_at != stamp:
                entry.last_used_at = stamp
                changed = True
        if changed:
            self._save(entries, raw_lines)
        lines, raw_learned = self._read_learned()
        changed = False
        for line in self._readable(lines, self.scope.read):
            if GlossaryEntry.from_dict(line["entry"]).id in wanted:
                line["entry"]["last_used_at"] = stamp
                changed = True
        if changed:
            self._save_learned(lines, raw_learned)

    def _state_for_write(self) -> dict:
        try:
            state = json.loads(self._path(GLOSSARY_SEED_STATE).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def _deleted_ids(self) -> set[str]:
        return set(self._state_for_write().get(_DELETED_STATE_KEY) or [])

    def _set_deleted_locked(self, ids: set[str]) -> None:
        self._write_state_file({**self._state_for_write(), _DELETED_STATE_KEY: sorted(ids)})

    def read_seed_state(self) -> dict:
        try:
            raw = self._path(GLOSSARY_SEED_STATE).read_text(encoding="utf-8")
        except (FileNotFoundError, OSError):
            return {}
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return {}
        return obj if isinstance(obj, dict) else {}

    def write_seed_state(self, fingerprint: str, seeder_name: str) -> None:
        handle = self._lock()
        try:
            state = self._state_for_write()
            state.update(
                {
                    "fingerprint": fingerprint,
                    "seeded_at": _now_iso(),
                    "seeder": seeder_name,
                }
            )
            self._write_state_file(state)
        finally:
            self._unlock(handle)

    def _write_state_file(self, state: dict) -> None:
        """seed-state.json 원자적 저장."""
        atomic_write_bytes(
            self._path(GLOSSARY_SEED_STATE),
            json.dumps(state, ensure_ascii=False).encode("utf-8"),
            keep_mode=True,
        )

    def read_user_glossary_state(self) -> dict:
        """사용자 단어집 파일 상태(`user_glossary` 키). 없으면 빈 dict."""
        state = self.read_seed_state()
        sub = state.get(USER_GLOSSARY_STATE_KEY)
        return dict(sub) if isinstance(sub, dict) else {}

    def write_user_glossary_state(self, fingerprint: str, path: str) -> None:
        """사용자 단어집 파일 상태 기록. 씨앗 상태 필드는 지우지 않게 병합 저장한다."""
        handle = self._lock()
        try:
            state = self._state_for_write()
            state[USER_GLOSSARY_STATE_KEY] = {
                "fingerprint": fingerprint,
                "path": str(path),
                "at": _now_iso(),
            }
            self._write_state_file(state)
        finally:
            self._unlock(handle)


def _user_glossary_fingerprint(path_str: str) -> str | None:
    """사용자 단어집 파일 지문. 파일이 없으면 None."""
    try:
        stat = Path(path_str).stat()
    except OSError:
        return None
    return f"{path_str}:{stat.st_mtime_ns}:{stat.st_size}"


class GlossaryVocabularyProvider:
    """단어집 저장소 하나만 읽는 어휘 공급자. `name = "glossary"`."""

    name = "glossary"

    def __init__(self, store: GlossaryStore, seeder: GlossarySeeder | None = None):
        self.store = store
        self.seeder = seeder

    def ensure_seeded(self) -> None:
        """씨앗 출처가 바뀌었거나 저장소가 비어 있을 때만 upsert→lint."""
        if self.seeder is not None:
            try:
                fingerprint = self.seeder.fingerprint()
                state = self.store.read_seed_state()
                if self.store.load_base(include_retired=True) and state.get("fingerprint") == fingerprint:
                    pass
                else:
                    self.store.upsert(self.seeder.seed(), "seed")
                    self.store.lint()
                    self.store.write_seed_state(fingerprint, getattr(self.seeder, "name", ""))
            except Exception as exc:
                # 전사를 막지 않는다.
                sys.stderr.write(f"[glossary] 씨앗 갱신 실패: {exc}\n")
        # 사용자 파일은 씨앗 뒤에 반영한다(사용자 파일이 씨앗을 덮게).
        # 씨앗 어댑터가 없는 공급자(glossary 모드)에서도 사용자 파일은 반영돼야
        # 하므로 이 호출은 위 return과 무관하게 실행한다.
        try:
            self.ensure_user_glossary()
        except Exception as exc:
            sys.stderr.write(f"[glossary] 사용자 단어집 반영 실패: {exc}\n")

    def ensure_user_glossary(self, env=None) -> None:
        """`MINUTES_USER_GLOSSARY` 파일을 최우선 출처 user로 반영한다.

        env가 비어 있거나 파일이 없으면 아무것도 안 한다. 지문이 상태 기록과
        같으면 건너뛴다. 실패는 stderr 한 줄, 예외 없음. 사용자 파일에서 항목이
        지워진 경우는 이번에 다루지 않는다(저장소에 남는다).
        """
        source = os.environ if env is None else env
        try:
            raw = (source.get(USER_GLOSSARY_ENV) or "").strip()
        except Exception:
            return
        if not raw:
            return
        fingerprint = _user_glossary_fingerprint(raw)
        if fingerprint is None:
            return
        try:
            state = self.store.read_user_glossary_state()
        except Exception:
            return
        if state.get("fingerprint") == fingerprint:
            return
        try:
            text = Path(raw).read_text(encoding="utf-8")
        except OSError as exc:
            sys.stderr.write(f"[glossary] 사용자 단어집을 읽지 못했습니다: {raw}: {exc}\n")
            return
        try:
            entries = parse_user_glossary(text, path_label=raw)
        except Exception as exc:
            sys.stderr.write(f"[glossary] 사용자 단어집 해석 실패: {raw}: {exc}\n")
            return
        try:
            self.store.upsert(entries, "user")
            self.store.lint()
            self.store.write_user_glossary_state(fingerprint, raw)
        except Exception as exc:
            sys.stderr.write(f"[glossary] 사용자 단어집 반영 실패: {exc}\n")

    @staticmethod
    def _project_matched(entry: GlossaryEntry, hint: str) -> bool:
        if not hint:
            return True
        for raw in entry.projects or []:
            tag = (raw or "").strip().lower()
            if not tag:
                continue
            if hint in tag or tag in hint:
                return True
        return False

    def terms(self, project_hint: str = "", limit: int = 1000, *, strict: bool = False) -> list[str]:
        """전사 어휘. confirmed 항목의 canonical과 aliases만(misheard 제외).

        `strict=True`면 씨앗·사용자 반영·lint·`last_used_at` 갱신을 모두 건너뛰고
        저장소를 그대로 읽는다."""
        if not strict:
            self.ensure_seeded()
        try:
            entries = [e for e in self.store.load() if e.status == "confirmed"]
        except Exception:
            return []
        hint = (project_hint or "").strip().lower()
        entries.sort(
            key=lambda e: (
                0 if self._project_matched(e, hint) else 1,
                -(float(e.weight or 0.0)),
                e.canonical or "",
            )
        )
        try:
            top = max(0, int(limit))
        except (TypeError, ValueError):
            top = 1000
        out: list[str] = []
        seen: set[str] = set()
        used_ids: list[str] = []
        for entry in entries:
            for cand in [entry.canonical] + list(entry.aliases or []):
                text = str(cand or "").strip()
                if len(text) < 2:
                    continue
                key = text.lower()
                if key in seen:
                    continue
                seen.add(key)
                out.append(text)
                used_ids.append(entry.id)
                if len(out) >= top:
                    break
            if len(out) >= top:
                break
        if not strict:
            try:
                self.store.touch_used(used_ids)
            except Exception:
                pass
        return out

    def lookup_terms(self, project_hint: str = "", limit: int = 1000) -> list[str]:
        """쓰기 없는 전사 어휘 조회. `terms(..., strict=True)`와 같다."""
        return self.terms(project_hint, limit, strict=True)

    def hints(self, project_hint: str = "", limit: int = 40, *, strict: bool = False) -> list[dict]:
        """작성·검토용 표기 힌트. retired 제외. misheard는 출처 불문, aliases는 seed 출처를 뺀다.

        `strict=True`면 씨앗·사용자 반영·lint·`last_used_at` 갱신을 모두 건너뛴다."""
        if not strict:
            self.ensure_seeded()
        try:
            entries = self.store.load(include_retired=True)
        except Exception:
            return []
        hint = (project_hint or "").strip().lower()
        # 사람 수정본 diff에서 온 미확정 항목(origin user_edit)은 표기 변이인지 문장 수정인지
        # 기계가 가릴 수 없다 — 두 세션에서 같은 쌍이 나와 확정되기 전에는 힌트에 내보내지 않는다.
        # 모델이 표기라고 적어 낸 미확정(origin review)은 `(미확정)` 꼬리표로 나간다.
        entries = [e for e in entries if _shown_in_hints(e)]
        # 순서는 terms()와 같되 misheard가 있는 항목을 앞에 두고(힌트의 목적이 전사 오류
        # 교정이므로), 확정을 미확정보다 앞에 둔다(상한에 걸릴 때 미확정부터 빠지게).
        entries.sort(
            key=lambda e: (
                0 if (e.misheard or []) else 1,
                0 if self._project_matched(e, hint) else 1,
                0 if e.status == "confirmed" else 1,
                -(float(e.weight or 0.0)),
                e.canonical or "",
            )
        )
        try:
            top = max(0, int(limit))
        except (TypeError, ValueError):
            top = 40
        from .glossary_bridge import entry_note

        out: list[dict] = []
        used_ids: list[str] = []
        for entry in entries:
            # 씨앗(seed)의 aliases는 그래프 사전의 검색 동의어(예: 누수→무수수량,
            # 옌청→중국)라 표기 규칙이 아니다 — 전사 어휘(terms)에는 쓰되 힌트에서는
            # 뺀다. 힌트에 나가는 별칭은 학습·사용자·수동 출처뿐이고 misheard는 출처 불문.
            variants = list(entry.misheard or [])
            if entry.source != "seed":
                variants = list(entry.aliases or []) + variants
            for variant in variants:
                text = str(variant or "").strip()
                if not text:
                    continue
                out.append(
                    {
                        "variant": text,
                        "canonical": entry.canonical,
                        "kind": entry.kind,
                        "status": entry.status,
                        "projects": list(entry.projects or []),
                        "note": entry_note(entry),  # 답변에 나온 소속·직함(학습·사용자 항목만)
                    }
                )
                used_ids.append(entry.id)
                if len(out) >= top:
                    break
            if len(out) >= top:
                break
        if not strict:
            try:
                self.store.touch_used(used_ids)
            except Exception:
                pass
        return out

    def lookup_hints(self, project_hint: str = "", limit: int = 40) -> list[dict]:
        """쓰기 없는 표기 힌트 조회. `hints(..., strict=True)`와 같다."""
        return self.hints(project_hint, limit, strict=True)

    def bridge(self, text: str, limit: int = 20, *, strict: bool = False) -> list[dict]:
        """전사 본문의 해외 인명·기관명 표기를 단어집 영문 표준어와 발음으로 대조한 후보.

        한글 음차("솜차이")와 틀린 영문 철자("Buntavi")를 단어집 항목(Somchai Keomany,
        Bounthavy Sisouphanh)에 잇는다. 씨앗 별칭을 힌트로 내보내지 않는 원칙과는 별개다 —
        이 회의 전사에 실제로 나온 표기와 그 표준어만 나간다. 실패는 빈 목록.
        `strict=True`면 씨앗·사용자 반영을 건너뛰고 저장소를 그대로 읽는다.
        """
        if not strict:
            self.ensure_seeded()
        from .glossary_bridge import bridge_matches

        try:
            return bridge_matches(text or "", self.store.load(), limit)
        except Exception as exc:
            sys.stderr.write(f"[glossary] 단어집 대조 실패: {exc}\n")
            return []

    def lookup_bridge(self, text: str, limit: int = 20) -> list[dict]:
        """쓰기 없는 단어집 대조. `bridge(..., strict=True)`와 같다."""
        return self.bridge(text, limit, strict=True)

    def learn(self, entries: list, source: str = "learned") -> dict:
        """학습 유입. `learned`는 배운 기록에 쌓고, 나머지 출처는 upsert 뒤 lint."""
        if source == "learned":
            return self.store.record(entries)
        report = self.store.upsert(entries, source)
        lint_report = self.store.lint()
        return {**report, "lint": lint_report}


def _strict_lookup(provider, method: str, *args):
    """쓰기 없는 조회를 시도한다. strict를 모르는 외부 공급자는 기존 호출로 둔다."""
    lookup = getattr(provider, "lookup_" + method, None)
    if callable(lookup):
        return lookup(*args)
    func = getattr(provider, method)
    try:
        return func(*args, strict=True)
    except TypeError:
        return func(*args)


def strict_terms(provider, project_hint: str = "", limit: int = 1000):
    """어휘 공급자의 쓰기 없는 전사 어휘 조회."""
    return _strict_lookup(provider, "terms", project_hint, limit)


def strict_hints(provider, project_hint: str = "", limit: int = 40):
    """어휘 공급자의 쓰기 없는 표기 힌트 조회."""
    return _strict_lookup(provider, "hints", project_hint, limit)


def strict_bridge(provider, text: str, limit: int = 20):
    """어휘 공급자의 쓰기 없는 단어집 대조."""
    bridge = getattr(provider, "bridge", None)
    if bridge is None:
        lookup = getattr(provider, "lookup_bridge", None)
        if callable(lookup):
            return lookup(text, limit)
        return []
    lookup = getattr(provider, "lookup_bridge", None)
    if callable(lookup):
        return lookup(text, limit)
    try:
        return bridge(text, limit, strict=True)
    except TypeError:
        return bridge(text, limit)


_DRAWINGML_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_DRAWINGML_STRICT_NS = "http://purl.oclc.org/ooxml/drawingml/main"
_DRAWINGML_P_TAGS = frozenset(
    f"{{{ns}}}p" for ns in (_DRAWINGML_NS, _DRAWINGML_STRICT_NS)
)
_DRAWINGML_T_TAGS = frozenset(
    f"{{{ns}}}t" for ns in (_DRAWINGML_NS, _DRAWINGML_STRICT_NS)
)


def _zip_source(path: Path):
    if Path(path).parts[-3:-1] == ("inputs", "attachments"):
        return io.BytesIO(read_session_bytes(path))
    return path


def extract_pptx_text(path: Path) -> list[tuple[int, str]]:
    """pptx(zip) 안 `ppt/slides/slide<N>.xml`의 `<a:t>` 텍스트를 슬라이드 번호순으로 모은다.

    한 슬라이드의 텍스트는 줄바꿈으로 잇는다. `<a:p>` 경계는 줄바꿈,
    같은 문단 안 `<a:r>`는 공백 없이 붙인다. zip이 아니거나 슬라이드가
    없으면 `[]`. `<a:t>` 추출은 ElementTree로만 한다(정규식 금지).
    transitional과 strict drawingml 네임스페이스를 모두 본다.
    """
    try:
        with zipfile.ZipFile(_zip_source(path)) as zf:
            names = zf.namelist()
            slides: list[tuple[int, str]] = []
            prefix, suffix = "ppt/slides/slide", ".xml"
            for entry in names:
                if not entry.startswith(prefix) or not entry.endswith(suffix):
                    continue
                num = entry[len(prefix):-len(suffix)]
                if not num or not num.isdigit():
                    continue
                try:
                    data = zf.read(entry)
                except Exception:
                    continue
                try:
                    root = ET.fromstring(data)
                except ET.ParseError:
                    slides.append((int(num), ""))
                    continue
                paras: list[str] = []
                for para in root.iter():
                    if para.tag not in _DRAWINGML_P_TAGS:
                        continue
                    runs = [
                        (t.text or "")
                        for t in para.iter()
                        if t.tag in _DRAWINGML_T_TAGS
                    ]
                    paras.append("".join(runs))
                slides.append((int(num), "\n".join(paras)))
    except Exception:
        return []
    slides.sort(key=lambda item: item[0])
    return slides


def _xml_paragraph_text(data: bytes) -> list[str]:
    """XML 한 조각에서 문단(`p`)마다 글자(`t`)를 이어 붙인다. 이름공간과 무관하게 지역 이름으로 본다.

    표 칸처럼 문단 안에 든 문단은 따로 한 줄이 되고, 바깥 문단에 다시 섞이지 않는다.
    """
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    paras: list[str] = []

    def local(el: ET.Element) -> str:
        return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""

    def walk(el: ET.Element, buf: list[str] | None) -> None:
        name = local(el)
        if name in ("del", "moveFrom", "delText"):
            return
        if name == "p":
            own: list[str] = []
            for child in el:
                walk(child, own)
            text = "".join(own)
            if text.strip():
                paras.append(text)
            return
        if name == "t" and buf is not None:
            buf.append(el.text or "")
        for child in el:
            walk(child, buf)
            if name == "t" and buf is not None and child.tail:
                buf.append(child.tail)

    walk(root, None)
    return paras


def extract_office_text(path: Path) -> str:
    """첨부한 한글(.hwpx)·워드(.docx)·파워포인트(.pptx) 문서의 글자만 뽑는다(#220).

    작성 모델의 read 도구는 이진 파일을 읽지 못한다(「Cannot read binary file」). 서식·그림은 버리고
    문단 순서대로 줄바꿈으로 잇는다. docx는 본문에 이어 각주·미주·댓글·머리글·바닥글의 글자를
    잇는다. 모르는 형식·깨진 파일·글자가 없으면 빈 문자열.
    """
    suffix = path.suffix.lower()
    if suffix == ".pptx":
        return "\n\n".join(f"[슬라이드 {n}]\n{text}" for n, text in extract_pptx_text(path) if text.strip())
    try:
        with zipfile.ZipFile(_zip_source(path)) as zf:
            if suffix == ".hwpx":
                def order(name: str) -> int:
                    digits = "".join(ch for ch in name.rsplit("/", 1)[-1] if ch.isdigit())
                    return int(digits) if digits else 0
                parts = sorted((n for n in zf.namelist()
                                if n.startswith("Contents/section") and n.endswith(".xml")), key=order)
            elif suffix == ".docx":
                names = set(zf.namelist())
                parts = [n for n in ("word/document.xml",) if n in names]
                for extra in ("word/footnotes.xml", "word/endnotes.xml", "word/comments.xml"):
                    if extra in names:
                        parts.append(extra)
                parts.extend(sorted(
                    n for n in names
                    if (n.startswith("word/header") or n.startswith("word/footer"))
                    and n.endswith(".xml")
                ))
            else:
                return ""
            paras: list[str] = []
            for name in parts:
                try:
                    data = zf.read(name)
                except KeyError:
                    continue
                paras.extend(_xml_paragraph_text(data))
    except Exception:
        return ""
    return "\n".join(paras)


def weekly_plan_markdown(doc: WeeklyPlanDoc, slides: list[tuple[int, str]]) -> str:
    """주간계획 문서를 회의록 붙임용 마크다운으로 옮긴다. 슬라이드 텍스트는 다듬지 않는다."""
    match_label = "회의 주차" if doc.match == "week" else "직전 최신"
    lines = [
        "# 주간계획 문서",
        "",
        f"- 원본: {doc.path}",
        f"- 작성일: {doc.doc_date}",
        f"- 매칭: {match_label}",
        "",
    ]
    for num, text in slides:
        lines.append(f"## 슬라이드 {num}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def _strip_wiki_frontmatter(body_text: str) -> str:
    """위키 본문 앞의 프론트매터(`---` 블록)만 뗀다. 없으면 그대로."""
    if body_text.startswith("\ufeff"):
        body_text = body_text.lstrip("\ufeff")
    lines = body_text.splitlines()
    if not lines or lines[0].strip() != "---":
        return body_text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "\n".join(lines[i + 1:])
    return body_text


def weekly_plan_markdown_from_wiki(doc: WeeklyPlanDoc, body_text: str) -> str:
    """야간 ingest 위키 문서를 회의록 붙임용 마크다운으로 옮긴다.

    pptx용 `weekly_plan_markdown`과 머리말만 다르고, 위키 본문은
    프론트매터(`---` 블록)만 떼고 그대로 붙인다. `> 원본:` 줄은
    원본 pptx 추적용이므로 남긴다.
    """
    match_label = "회의 주차" if doc.match == "week" else "직전 최신"
    body = _strip_wiki_frontmatter(body_text or "")
    lines = [
        "# 주간계획 문서",
        "",
        "- 출처: 위키(야간 ingest)",
        f"- 문서: {doc.path}",
        f"- 작성일: {doc.doc_date}",
        f"- 매칭: {match_label}",
        "",
    ]
    if body.strip():
        lines.append(body.strip("\n"))
    return "\n".join(lines).rstrip("\n") + "\n"


_WIKI_UTF32_BOMS = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
_WIKI_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def _wiki_utf16_text_score(text: str) -> float | None:
    if not text or "\x00" in text or "\n" not in text:
        return None
    for ch in text:
        if ch in ("\t", "\n", "\r"):
            continue
        if ord(ch) < 0x20:
            return None
    common = 0
    for ch in text:
        o = ord(ch)
        if (
            ch in ("\t", "\n", "\r")
            or 0x20 <= o <= 0x7E
            or 0xAC00 <= o <= 0xD7A3
            or 0x1100 <= o <= 0x11FF
            or 0x3130 <= o <= 0x318F
            or 0x2018 <= o <= 0x201F
            or 0x3000 <= o <= 0x303F
            or 0xFF00 <= o <= 0xFFEF
        ):
            common += 1
    ratio = common / len(text)
    if ratio < 0.7:
        return None
    return ratio


def _wiki_decode_utf16_without_bom(raw: bytes) -> str | None:
    if len(raw) < 4 or len(raw) % 2 != 0:
        return None
    even_nul = raw[::2].count(b"\x00")
    odd_nul = raw[1::2].count(b"\x00")
    if even_nul == 0 and odd_nul == 0:
        return None
    first = "utf-16-le" if odd_nul >= even_nul else "utf-16-be"
    second = "utf-16-be" if first == "utf-16-le" else "utf-16-le"
    scored: list[tuple[float, str]] = []
    for enc in (first, second):
        try:
            text = raw.decode(enc)
        except (UnicodeDecodeError, ValueError):
            continue
        score = _wiki_utf16_text_score(text)
        if score is not None:
            scored.append((score, text))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) == 2 and scored[0][0] == scored[1][0] and scored[0][1] != scored[1][1]:
        return None
    return scored[0][1]


def _read_wiki_body(path: Path) -> str:
    raw = Path(path).read_bytes()
    if raw.startswith(_WIKI_UTF32_BOMS):
        return raw.decode("utf-32")
    if raw.startswith(_WIKI_UTF16_BOMS):
        return raw.decode("utf-16")
    text: str | None = None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None
    if text is not None and b"\x00" not in raw:
        return text
    if b"\x00" in raw:
        decoded = _wiki_decode_utf16_without_bom(raw)
        if decoded is not None:
            return decoded
        raise UnicodeDecodeError("utf-8", raw, 0, max(0, len(raw) - 1), "unknown encoding")
    return raw.decode("cp949")


def _clamp_top(raw: object) -> int:
    try:
        top = int(str(raw))
    except (TypeError, ValueError):
        return 4
    return max(1, min(20, top))


def _cli_root(provider_name: str) -> str:
    """열람 편의용 공급자 루트 절대경로. 호스트가 알려 주지 않거나 실패하면 빈 문자열."""
    if _cli_root_resolver is None or provider_name == "none":
        return ""
    try:
        return str(_cli_root_resolver(provider_name) or "")
    except Exception:
        return ""


COPIES_ENV = "MINUTES_DOCUMENT_COPIES"


def _readable_path(path: str) -> str:
    try:
        copies = json.loads(Path(os.environ[COPIES_ENV]).read_text(encoding="utf-8"))
    except (KeyError, OSError, ValueError):
        return path
    named = Path(path)
    for folder in (named, *named.parents):
        if str(folder) in copies:
            return str(Path(copies[str(folder)]) / named.relative_to(folder))
    return path


def _probe_vocabulary(provider, project_hint: str):
    """상태 확인용 단어집 조회. 저장소를 온전히 읽을 수 없으면 예외를 내보낸다."""
    load_strict = getattr(getattr(provider, "store", None), "load_strict", None)
    if callable(load_strict):
        load_strict()
    return strict_hints(provider, project_hint, 1)


def context_source_status(project: str = "", project_id: str = "", query: str = "", meeting_date: str | None = None) -> dict:
    """Read-only availability snapshot; failures never manufacture an empty successful source."""
    sources = {}
    checks = [
        ("search", resolve_search_provider, lambda provider: provider.search(query or project or "회의 기록", top_k=1)),
        ("projects", resolve_project_registry, lambda provider: provider.resolve(project_id) if project_id else provider.list()),
        ("vocabulary", resolve_vocabulary_provider, lambda provider: _probe_vocabulary(provider, project)),
    ]
    if meeting_date:
        checks.append(("weekly_plan", resolve_weekly_plan_provider,
                       lambda provider: provider.find(datetime.date.fromisoformat(meeting_date))))
    for key, resolve, inspect in checks:
        try:
            provider = resolve()
            name = getattr(provider, "name", "")
            if not name:
                raise ValueError("Provider has no identity")
            if name == "none":
                sources[key] = {"status": "disabled"}
                continue
            value = inspect(provider)
            sources[key] = ({"status": "error", "error_code": "project_missing"}
                            if key == "projects" and project_id and value is None else {"status": "ok"})
        except ValueError:
            sources[key] = {"status": "error", "error_code": "configuration_error"}
        except SearchBackendError as exc:
            sources[key] = {"status": "error", "error_code": exc.code}
        except Exception:
            sources[key] = {"status": "error", "error_code": "backend_error"}
    return sources


def main(argv: list[str]) -> int:
    """검색·프로젝트·주간계획 CLI. stdout에 JSON 한 줄. 정상 0, 백엔드 실패는 status error와 종료코드 1, 인자 오류는 stderr 한 줄 + 2."""
    if not argv:
        print(USAGE_LINES[0], file=sys.stderr)
        return 2
    scope = None
    if argv[0] == search_scope.OPTION:
        if len(argv) < 3:
            print(USAGE_LINES[0], file=sys.stderr)
            return 2
        scope, argv = search_scope.read(Path(argv[1])), argv[2:]
    elif os.environ.get(search_scope.ENV_NAME):
        scope = search_scope.read(Path(os.environ[search_scope.ENV_NAME]))
    cmd = str(argv[0])
    if cmd == "search":
        return _main_search(argv[1:], scope)
    if cmd == "project":
        return _main_project(argv[1:], scope)
    if cmd == "weekly-plan":
        return _main_weekly_plan(argv[1:])
    if cmd == "glossary":
        return _main_glossary(argv[1:], scope)
    print(USAGE_LINES[0], file=sys.stderr)
    return 2


def _main_search(argv: list[str], scope: search_scope.Scope | None = None) -> int:
    """`search "<질의>" [--top N]`을 실행하고 stdout에 JSON 한 줄을 쓴다."""
    if len(argv) < 1 or not str(argv[0]).strip():
        print(USAGE_LINES[0], file=sys.stderr)
        return 2
    query = str(argv[0])
    top = 4
    rest = argv[1:]
    if rest:
        if len(rest) != 2 or rest[0] != "--top":
            print(USAGE_LINES[0], file=sys.stderr)
            return 2
        try:
            int(str(rest[1]))
        except (TypeError, ValueError):
            print(USAGE_LINES[0], file=sys.stderr)
            return 2
        top = _clamp_top(rest[1])
    try:
        provider = resolve_search_provider()
    except ValueError:
        print(json.dumps({"schema": CONTEXT_SCHEMA, "status": "error", "error_code": "configuration_error"}))
        return 2
    error = None
    try:
        hits = provider.search(query, top_k=top if scope is None else HITS_FETCHED_BEFORE_SCOPE)
        if scope is not None:
            hits = [hit for hit in hits if scope.shows(hit.path)][:top]
    except SearchBackendError as exc:
        hits, error = [], exc
    except Exception:
        hits, error = [], SearchBackendError("internal_error")
    payload = {
        "schema": CONTEXT_SCHEMA,
        "provider": provider.name,
        "query": query,
        "root": _readable_path(_cli_root(provider.name)),
        "status": "error" if error else "disabled" if provider.name == "none" else "ok",
        "hits": [
            {"path": h.path, "title": h.title, "score": h.score} for h in hits
        ],
    }
    if error:
        payload["error_code"] = error.code
        if error.exit_code is not None:
            payload["exit_code"] = error.exit_code
    print(json.dumps(payload, ensure_ascii=False))
    return 1 if error else 0


def _main_project(argv: list[str], scope: search_scope.Scope | None = None) -> int:
    """`project list` / `project resolve "<id>"`. stdout에 JSON 한 줄. 백엔드 실패는 status error와 종료코드 1."""
    if len(argv) == 1 and argv[0] == "list":
        try:
            registry = resolve_project_registry()
        except ValueError:
            print(json.dumps({"schema": PROJECT_SCHEMA, "status": "error", "error_code": "configuration_error"}))
            return 2
        error = None
        try:
            items = [ref for ref in registry.list() if scope is None or scope.shows_project(ref.id)]
        except SearchBackendError as exc:
            items, error = [], exc
        except Exception:
            items, error = [], SearchBackendError("internal_error")
        payload = {
            "schema": PROJECT_SCHEMA,
            "registry": registry.name,
            "status": "error" if error else "disabled" if registry.name == "none" else "ok",
            "projects": [{"id": r.id, "label": r.label} for r in items],
        }
        if error:
            payload["error_code"] = error.code
            if error.exit_code is not None:
                payload["exit_code"] = error.exit_code
        print(json.dumps(payload, ensure_ascii=False))
        return 1 if error else 0
    if len(argv) == 2 and argv[0] == "resolve" and str(argv[1]).strip():
        try:
            registry = resolve_project_registry()
        except ValueError:
            print(json.dumps({"schema": PROJECT_SCHEMA, "status": "error", "error_code": "configuration_error"}))
            return 2
        error = None
        try:
            ctx = registry.resolve(str(argv[1]))
            if ctx is not None and scope is not None and not scope.shows_project(ctx.id):
                ctx = None
        except SearchBackendError as exc:
            ctx, error = None, exc
        except Exception:
            ctx, error = None, SearchBackendError("internal_error")
        prior = [] if ctx is None else [
            path for path in ctx.prior_minutes if scope is None or scope.shows_file(path)]
        past_total = getattr(ctx, "past_minutes_total", None) if ctx is not None else None
        if not is_whole_number(past_total):
            past_total = len(prior)
        ref_total = getattr(ctx, "reference_documents_total", None) if ctx is not None else None
        if not is_whole_number(ref_total):
            ref_total = None
        truncated = (
            bool(getattr(ctx, "truncated", False)) or past_total > len(prior)
        ) if ctx is not None else False
        payload = {
            "schema": PROJECT_SCHEMA,
            "registry": registry.name,
            "status": "error" if error else "disabled" if registry.name == "none" else "ok",
            "project": (
                {
                    "id": ctx.id,
                    "label": ctx.label,
                    "home_doc": _readable_path(ctx.home_doc) if scope is None or scope.shows_file(ctx.home_doc) else "",
                    "docs_dir": _readable_path(ctx.docs_dir),
                    "prior_minutes": [_readable_path(path) for path in prior],
                    "past_minutes_total": past_total,
                    "reference_documents_total": ref_total,
                    "truncated": truncated,
                }
                if ctx is not None
                else None
            ),
        }
        if error:
            payload["error_code"] = error.code
            if error.exit_code is not None:
                payload["exit_code"] = error.exit_code
        print(json.dumps(payload, ensure_ascii=False))
        return 1 if error else 0
    line = USAGE_LINES[2] if argv and argv[0] == "resolve" else USAGE_LINES[1]
    print(line, file=sys.stderr)
    return 2


def _main_weekly_plan(argv: list[str]) -> int:
    """`weekly-plan <YYYY-MM-DD> [--text]`. stdout에 JSON 한 줄."""
    if len(argv) < 1 or len(argv) > 2:
        print(USAGE_LINES[3], file=sys.stderr)
        return 2
    try:
        meeting_date = datetime.date.fromisoformat(str(argv[0]))
    except ValueError:
        print(USAGE_LINES[3], file=sys.stderr)
        return 2
    want_text = False
    if len(argv) == 2:
        if argv[1] != "--text":
            print(USAGE_LINES[3], file=sys.stderr)
            return 2
        want_text = True
    try:
        provider = resolve_weekly_plan_provider()
    except ValueError:
        print(json.dumps({"schema": WEEKLY_PLAN_SCHEMA, "status": "error", "error_code": "configuration_error"}))
        return 2
    error = None
    try:
        doc = provider.find(meeting_date)
    except SearchBackendError as exc:
        doc, error = None, exc.code
    except Exception:
        doc, error = None, "backend_error"
    payload = {
        "schema": WEEKLY_PLAN_SCHEMA,
        "provider": provider.name,
        "status": "error" if error else "disabled" if provider.name == "none" else "ok",
        **({"error_code": error} if error else {}),
        "meeting_date": meeting_date.isoformat(),
        "doc": (
            {"path": _readable_path(doc.path), "doc_date": doc.doc_date, "match": doc.match,
             "source": getattr(doc, "source", "pptx")}
            if doc is not None
            else None
        ),
    }
    if want_text and doc is not None and error is None:
        try:
            if getattr(doc, "source", "pptx") == "wiki":
                body_text = _read_wiki_body(Path(doc.path))
                payload["markdown"] = weekly_plan_markdown_from_wiki(doc, body_text)
            else:
                slides = extract_pptx_text(Path(doc.path))
                if not slides or not any(
                    str(text or "").strip() for _, text in slides
                ):
                    # extract_pptx_text swallows file/archive errors into []:
                    # a missing or corrupt PPTX must not read as header-only ok.
                    payload["status"] = "error"
                    payload["error_code"] = "backend_error"
                    error = "backend_error"
                else:
                    payload["markdown"] = weekly_plan_markdown(doc, slides)
        except (OSError, UnicodeDecodeError):
            payload["status"] = "error"
            payload["error_code"] = "backend_error"
            payload.pop("markdown", None)
            error = "backend_error"
    print(json.dumps(payload, ensure_ascii=False))
    return 1 if error else 0


def _clamp_glossary_top(raw: object, default: int) -> int | None:
    try:
        top = int(str(raw))
    except (TypeError, ValueError):
        return None
    return max(1, min(200, top))


def _main_glossary(argv: list[str], scope: search_scope.Scope | None = None) -> int:
    """`glossary <sub> …`. stdout에 JSON 한 줄, 종료코드 0. 인자 오류는 stderr + 2."""
    usage = USAGE_LINES[4]
    if not argv:
        print(usage, file=sys.stderr)
        return 2
    sub = str(argv[0])
    rest = argv[1:]
    try:
        provider = resolve_vocabulary_provider()
    except ValueError:
        print(json.dumps({"schema": GLOSSARY_SCHEMA, "status": "error", "error_code": "configuration_error"}))
        return 2
    if sub in ("list", "hints", "terms", "bridge"):
        provider = vocabulary_for(provider, scope)
    if isinstance(provider, GlossaryVocabularyProvider):
        store = provider.store
    else:
        store = GlossaryStore(resolve_glossary_dir(os.environ), viewer=scope if sub == "list" else None)
    if sub == "list":
        if rest not in ([], ["--all"]):
            print(usage, file=sys.stderr)
            return 2
        entries = store.load(include_retired=(rest == ["--all"]))
        print(
            json.dumps(
                {
                    "schema": GLOSSARY_SCHEMA,
                    "dir": str(store.dir),
                    "count": len(entries),
                    "entries": [e.to_dict() for e in entries],
                },
                ensure_ascii=False,
            )
        )
        return 0
    if sub in ("hints", "terms"):
        if len(rest) < 1 or not str(rest[0]).strip():
            print(usage, file=sys.stderr)
            return 2
        project = str(rest[0])
        top = 40
        tail = rest[1:]
        if tail:
            if len(tail) != 2 or tail[0] != "--top":
                print(usage, file=sys.stderr)
                return 2
            clamped = _clamp_glossary_top(tail[1], 40)
            if clamped is None:
                print(usage, file=sys.stderr)
                return 2
            top = clamped
        error = None
        try:
            if sub == "hints":
                items = strict_hints(provider, project, top)
            else:
                items = strict_terms(provider, project, top)
        except SearchBackendError as exc:
            items, error = [], exc.code
        except Exception:
            items, error = [], "backend_error"
        key = "hints" if sub == "hints" else "terms"
        print(
            json.dumps(
                {
                    "schema": GLOSSARY_SCHEMA,
                    "provider": provider.name,
                    "status": "error" if error else "disabled" if provider.name == "none" else "ok",
                    **({"error_code": error} if error else {}),
                    "project": project,
                    key: items,
                },
                ensure_ascii=False,
            )
        )
        return 1 if error else 0
    if sub == "bridge":
        # 전사 파일 하나를 단어집과 발음 대조한다(작성 지시문의 '단어집 대조' 줄과 같은 결과).
        if len(rest) != 1:
            print(usage, file=sys.stderr)
            return 2
        try:
            text = Path(rest[0]).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"[glossary] 파일을 읽지 못했습니다: {exc}", file=sys.stderr)
            return 2
        items = strict_bridge(provider, text) if hasattr(provider, "bridge") or hasattr(provider, "lookup_bridge") else []
        print(json.dumps({"schema": GLOSSARY_SCHEMA, "provider": provider.name, "bridge": items}, ensure_ascii=False))
        return 0
    if sub == "seed":
        if rest:
            print(usage, file=sys.stderr)
            return 2
        seeder = getattr(provider, "seeder", None)
        if seeder is None:
            sys.stderr.write("[glossary] 씨앗 어댑터가 없어 seed를 돌릴 수 없습니다.\n")
            return 2
        try:
            report = store.upsert(seeder.seed(), "seed")
            lint_report = store.lint()
            store.write_seed_state(seeder.fingerprint(), getattr(seeder, "name", ""))
        except Exception as exc:
            sys.stderr.write(f"[glossary] 씨앗 갱신 실패: {exc}\n")
            return 1
        print(
            json.dumps(
                {
                    "schema": GLOSSARY_SCHEMA,
                    "seeder": getattr(seeder, "name", ""),
                    "report": report,
                    "lint": lint_report,
                },
                ensure_ascii=False,
            )
        )
        return 0
    if sub == "lint":
        if rest:
            print(usage, file=sys.stderr)
            return 2
        print(
            json.dumps(
                {"schema": GLOSSARY_SCHEMA, "lint": store.lint()}, ensure_ascii=False
            )
        )
        return 0
    if sub == "learn":
        if len(rest) < 1 or len(rest) > 3:
            print(usage, file=sys.stderr)
            return 2
        json_path = Path(rest[0])
        source = "learned"
        tail = rest[1:]
        if tail:
            if len(tail) != 2 or tail[0] != "--source" or tail[1] not in (
                "learned", "user", "manual",
            ):
                print(usage, file=sys.stderr)
                return 2
            source = tail[1]
        try:
            raw_items = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            sys.stderr.write(f"[glossary] 학습 파일을 읽지 못했습니다: {json_path}: {exc}\n")
            return 2
        if not isinstance(raw_items, list):
            sys.stderr.write(f"[glossary] 학습 파일은 [to_dict…] 배열이어야 합니다: {json_path}\n")
            return 2
        try:
            incoming = [GlossaryEntry.from_dict(d) for d in raw_items]
        except ValueError as exc:
            sys.stderr.write(f"[glossary] 학습 항목이 잘못됐습니다: {exc}\n")
            return 2
        report = store.upsert(incoming, source)
        lint_report = store.lint()
        print(
            json.dumps(
                {"schema": GLOSSARY_SCHEMA, "report": {**report, "lint": lint_report}},
                ensure_ascii=False,
            )
        )
        return 0
    if sub == "diff":
        return _main_glossary_diff(rest, store, usage)
    if sub == "user-import":
        return _main_glossary_user_import(rest, store, usage)
    print(usage, file=sys.stderr)
    return 2


def _main_glossary_diff(rest: list[str], store: GlossaryStore, usage: str) -> int:
    """`glossary diff <이전.md> <이후.md> --session <세션id> [--origin user_edit|review] [--dry-run]`."""
    positional: list[str] = []
    session_id: str | None = None
    origin = "user_edit"
    dry_run = False
    i = 0
    while i < len(rest):
        token = str(rest[i])
        if token == "--session" and i + 1 < len(rest):
            session_id = str(rest[i + 1])
            i += 2
        elif token == "--origin" and i + 1 < len(rest):
            origin = str(rest[i + 1])
            i += 2
        elif token == "--dry-run":
            dry_run = True
            i += 1
        elif token.startswith("--"):
            print(usage, file=sys.stderr)
            return 2
        else:
            positional.append(token)
            i += 1
    if len(positional) != 2 or not (session_id or "").strip():
        print(usage, file=sys.stderr)
        return 2
    if origin not in ("user_edit", "review"):
        print(usage, file=sys.stderr)
        return 2
    try:
        before_text = Path(positional[0]).read_text(encoding="utf-8")
        after_text = Path(positional[1]).read_text(encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"[glossary] 수정본을 읽지 못했습니다: {exc}\n")
        return 1
    pairs = extract_term_substitutions(before_text, after_text)
    try:
        known = store.load()
    except Exception:
        known = []
    entries = substitutions_to_entries(
        pairs, session_id=session_id.strip(), origin=origin, known=known
    )
    if dry_run:
        print(
            json.dumps(
                {
                    "schema": GLOSSARY_SCHEMA,
                    "pairs": pairs,
                    "report": {"learned": 0, "dry_run": True},
                },
                ensure_ascii=False,
            )
        )
        return 0
    report = store.upsert(entries, "learned")
    lint_report = store.lint()
    print(
        json.dumps(
            {
                "schema": GLOSSARY_SCHEMA,
                "pairs": pairs,
                "report": {**report, "lint": lint_report},
            },
            ensure_ascii=False,
        )
    )
    return 0


def _main_glossary_user_import(rest: list[str], store: GlossaryStore, usage: str) -> int:
    """`glossary user-import [<파일>]`. 없으면 `MINUTES_USER_GLOSSARY`."""
    if len(rest) > 1:
        print(usage, file=sys.stderr)
        return 2
    env_raw = (os.environ.get(USER_GLOSSARY_ENV) or "").strip()
    file_arg = str(rest[0]) if rest else env_raw
    if not file_arg.strip():
        print(usage, file=sys.stderr)
        return 2
    try:
        text = Path(file_arg).read_text(encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"[glossary] 사용자 단어집을 읽지 못했습니다: {file_arg}: {exc}\n")
        return 1
    entries = parse_user_glossary(text, path_label=file_arg)
    if not entries:
        sys.stderr.write(
            f"[glossary] 사용자 단어집에서 항목을 찾지 못했습니다(머리글에 표준어 열이 있는지 확인): {file_arg}\n"
        )
    report = store.upsert(entries, "user")
    lint_report = store.lint()
    # 상태 기록은 파일 경로가 env와 같을 때만 한다.
    try:
        same = bool(env_raw) and os.path.abspath(file_arg) == os.path.abspath(env_raw)
    except Exception:
        same = False
    if same:
        fingerprint = _user_glossary_fingerprint(env_raw)
        if fingerprint is not None:
            try:
                store.write_user_glossary_state(fingerprint, env_raw)
            except Exception as exc:
                sys.stderr.write(f"[glossary] 사용자 단어집 상태 기록 실패: {exc}\n")
    print(
        json.dumps(
            {
                "schema": GLOSSARY_SCHEMA,
                "path": file_arg,
                "report": {**report, "lint": lint_report},
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
