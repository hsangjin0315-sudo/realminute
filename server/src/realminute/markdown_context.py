"""realminute.markdown_context — 기존 Markdown adapter의 검색·프로젝트 읽기 연결.

선택 설치다. 이 모듈 자체는 표준 라이브러리만 쓴다. 실제 adapter
(`realminute-connect`의 `MarkdownFolderAdapter`)는 공급자를 만들 때
늦게 가져온다. 패키지가 없으면 공급자 공장에서 `ValueError`가 나간다.
CLI와 라이브러리는 같은 환경변수 등록 경로를 쓴다.

설정: `MINUTES_SEARCH_PROVIDER=markdown`,
`MINUTES_PROJECT_REGISTRY=markdown`, `MINUTES_MARKDOWN_ROOT`(폴더 하나).
읽기는 `read_only=True`이며 학습·발행 함수는 부르지 않는다.
"""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from realminute.fields import is_whole_number

# `context`는 가져오지 않는다. `python3 -m realminute.context`로 뛸 때
# 실행 모듈(`__main__`)과 `realminute.context`가 따로 생기는데,
# 위에서 가져오면 등록이 엉뚱한 쪽에 꽂힌다. 필요한 이름은
# `register_markdown_providers`가 받은 모듈에서 늦게 읽는다.

MARKDOWN_PROVIDER_NAME = "markdown"
MARKDOWN_ROOT_ENV = "MINUTES_MARKDOWN_ROOT"
HOME_CANDIDATES = ("Home.md", "index.md", "README.md")
MAX_PRIOR_MINUTES = 10

__all__ = [
    "MARKDOWN_PROVIDER_NAME",
    "MARKDOWN_ROOT_ENV",
    "HOME_CANDIDATES",
    "MAX_PRIOR_MINUTES",
    "MarkdownSearchProvider",
    "MarkdownProjectRegistry",
    "resolve_markdown_root",
    "register_markdown_providers",
]


def resolve_markdown_root(env: Mapping[str, str]) -> Path:
    """`MINUTES_MARKDOWN_ROOT` 하나를 확인하고 해석된 절대경로로 돌려준다.

    비어 있거나 폴더가 아니면 `ValueError`다. 찾는 동작은 하지 않는다.
    """
    raw = str(env.get(MARKDOWN_ROOT_ENV, "") or "").strip()
    if not raw:
        raise ValueError(f"{MARKDOWN_ROOT_ENV}이 비어 있다")
    root = Path(raw)
    if not root.is_dir():
        raise ValueError(f"{MARKDOWN_ROOT_ENV} 폴더가 없다: {raw}")
    return root.resolve()


def _build_adapter(root: Path):
    """실제 adapter를 늦게 가져와 읽기 전용으로 만든다(시험에서 갈아끼우는 지점)."""
    try:
        from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter
    except ImportError as exc:
        raise ValueError(
            "realminute-connect가 설치되지 않았다 (선택 설치: fixtures 아님)"
        ) from exc
    return MarkdownFolderAdapter(str(root), read_only=True)


def _is_not_found(exc: BaseException) -> bool:
    """커넥터의 예상된 없음 오류인지 본다. 늦게 가져와 표준 라이브러리만을 유지한다."""
    try:
        from realminute_connect.adapter import NotFound
    except ImportError:
        return isinstance(exc, LookupError)
    return isinstance(exc, NotFound)


def _inside_abs(root: Path, rel: str) -> str | None:
    """루트 상대 id를 루트 안 절대경로로 바꾼다. 밖이면 None.

    adapter id는 루트 상대경로다. 이 변환은 Markdown 구현에만 쓴다.
    절대경로·`..`·루트 밖 해석(symlink 탈출 포함)은 버린다.
    """
    text = (rel or "").strip()
    if not text:
        return None
    posix = PurePosixPath(text)
    if posix.is_absolute() or ".." in posix.parts:
        return None
    try:
        resolved = (root / text).resolve()
        resolved.relative_to(root)
    except (ValueError, OSError):
        return None
    return str(resolved)


class MarkdownSearchProvider:
    """`search(query, limit=top_k)`의 id·title·score를 `SearchHit`로 바꾼다."""

    name = MARKDOWN_PROVIDER_NAME

    def __init__(self, root: Path, hit_cls: Any = None):
        self._root = root
        self._hit_cls = hit_cls
        self._adapter = _build_adapter(root)

    def search(self, query: str, top_k: int = 4) -> list:
        result = self._adapter.search(query, limit=top_k)
        hits: list = []
        for hit in result.get("hits", []):
            rel = str(hit.get("id") or "")
            if _inside_abs(self._root, rel) is None:
                continue
            hits.append(
                self._hit_cls(
                    path=rel,
                    title=str(hit.get("title") or ""),
                    score=float(hit.get("score") or 0.0),
                )
            )
        return hits


class MarkdownProjectRegistry:
    """목록의 id·name을 `ProjectRef`로, 프로젝트 읽기를 `ProjectContext`로 바꾼다."""

    name = MARKDOWN_PROVIDER_NAME

    def __init__(self, root: Path, ctx: Any = None):
        self._root = root
        self._ctx = ctx
        self._adapter = _build_adapter(root)

    def list(self) -> list:
        result = self._adapter.list_projects()
        refs: list = []
        for item in result.get("projects", []):
            pid = str(item.get("id") or "")
            if not pid:
                continue
            refs.append(
                self._ctx.ProjectRef(id=pid, label=str(item.get("name") or pid))
            )
        return refs

    def resolve(self, project_id: str):
        pid = (project_id or "").strip()
        if not pid:
            return None
        try:
            project = self._adapter.get_project(pid)
        except Exception as exc:
            # 없는 프로젝트의 NotFound만 None으로 취급한다.
            # 그 밖의 백엔드 실패는 그대로 올려 CLI가 status error·종료코드 1로 알린다.
            if _is_not_found(exc):
                return None
            raise
        refs = [str(r) for r in project.get("reference_documents", []) or []]
        home_names = {c.lower() for c in HOME_CANDIDATES}
        projects_dir = str(
            getattr(self._adapter, "projects_dir", "projects") or "projects"
        )
        home_parent = PurePosixPath(projects_dir) / pid
        home_rel = next(
            (
                r
                for r in refs
                if PurePosixPath(r).parent == home_parent
                and PurePosixPath(r).name.lower() in home_names
            ),
            "",
        )
        home_doc = _inside_abs(self._root, home_rel) or ""
        docs_dir = _inside_abs(self._root, f"{projects_dir}/{pid}") or ""
        if docs_dir and not Path(docs_dir).is_dir():
            docs_dir = ""
        prior: list[str] = []
        for rel in project.get("past_minutes", []) or []:
            if len(prior) >= MAX_PRIOR_MINUTES:
                break
            abs_path = _inside_abs(self._root, str(rel))
            if abs_path is not None:
                prior.append(abs_path)
        past_raw = project.get("past_minutes_total")
        past_total = past_raw if is_whole_number(past_raw) else len(prior)
        refs_raw = project.get("reference_documents", []) or []
        ref_raw = project.get("reference_documents_total")
        ref_total = ref_raw if is_whole_number(ref_raw) else len(refs_raw)
        truncated = bool(project.get("truncated", False)) or past_total > len(prior)
        return self._ctx.ProjectContext(
            id=str(project.get("id") or pid),
            label=str(project.get("name") or pid),
            home_doc=home_doc,
            docs_dir=docs_dir,
            prior_minutes=tuple(prior),
            past_minutes_total=past_total,
            reference_documents_total=ref_total,
            truncated=truncated,
        )

def _search_factory(ctx: Any, env: Mapping[str, str], repo_root: Path | None):
    return MarkdownSearchProvider(resolve_markdown_root(env), hit_cls=ctx.SearchHit)


def _project_factory(ctx: Any, env: Mapping[str, str], repo_root: Path | None):
    return MarkdownProjectRegistry(resolve_markdown_root(env), ctx=ctx)


def _cli_root(provider_name: str) -> str:
    """검색 JSON의 `root`: markdown일 때만 설정된 단일 루트, 나머지는 빈 문자열."""
    if (provider_name or "").strip().lower() != MARKDOWN_PROVIDER_NAME:
        return ""
    raw = (os.environ.get(MARKDOWN_ROOT_ENV) or "").strip()
    if not raw:
        return ""
    root = Path(raw)
    return str(root.resolve()) if root.is_dir() else ""


def register_markdown_providers(ctx: Any) -> None:
    """`markdown` 검색·프로젝트 공급자와 CLI root 풀이를 등록한다.

    `ctx`는 등록할 `context` 모듈 자체다. `python3 -m` 실행에서는
    `__main__` 인스턴스를 넘겨야 한다. 모듈 안에서 가져오면
    엉뚱한 복사본에 등록될 수 있다.
    """
    ctx.register_search_provider(
        MARKDOWN_PROVIDER_NAME,
        lambda env, repo_root: _search_factory(ctx, env, repo_root),
    )
    ctx.register_project_registry(
        MARKDOWN_PROVIDER_NAME,
        lambda env, repo_root: _project_factory(ctx, env, repo_root),
    )
    ctx.configure_cli(root=_cli_root)
