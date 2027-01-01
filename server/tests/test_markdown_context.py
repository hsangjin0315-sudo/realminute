"""realminute.markdown_context 시험: Markdown 읽기 연결의 계약과 경계.

모델·네트워크를 부르지 않는다. adapter는 가짜로 갈아끼우고,
경로는 임시 폴더로만 확인한다.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from realminute import context
from realminute import markdown_context as md

try:
    from realminute_connect.adapter import NotFound
except ImportError:  # 선택 설치가 없을 때는 같은 계열로 대신한다
    NotFound = LookupError


@pytest.fixture
def registry_snapshot():
    """등록부는 모듈 전역 상태다. 시험이 바꾼 것을 되돌린다."""
    slots = (context._SEARCH, context._PROJECTS, context._VOCABULARY)
    saved = [(dict(s.factories), s.default) for s in slots]
    hooks = (context._weekly_plan_resolver, context._glossary_dir_default, context._cli_root_resolver)
    prog = context.CLI_PROG
    yield
    for slot, (factories, default) in zip(slots, saved):
        slot.factories.clear()
        slot.factories.update(factories)
        slot.default = default
    context.set_weekly_plan_resolver(hooks[0])
    context.set_glossary_dir_default(hooks[1])
    context._cli_root_resolver = hooks[2]
    context.configure_cli(prog=prog)


class _FakeAdapter:
    """검색·프로젝트 읽기만 답한다. 쓰기 호출은 센다(연결은 0회여야 한다)."""

    projects_dir = "projects"

    def __init__(self, hits=None, projects=None, project=None, exc=None, known=None):
        self._hits = hits if hits is not None else []
        self._projects = projects if projects is not None else []
        self._project = project
        self._exc = exc
        self._known = known
        self.search_calls: list = []
        self.learn_calls = 0
        self.publish_calls = 0

    def search(self, query, limit=8):
        self.search_calls.append((query, limit))
        return {"hits": list(self._hits)[:limit]}

    def list_projects(self):
        return {"projects": list(self._projects)}

    def get_project(self, pid):
        if self._exc is not None:
            raise self._exc
        if self._known is not None and pid not in self._known:
            raise NotFound(f"unknown project: {pid}")
        return dict(self._project or {})

    def vocabulary_learn(self, *args, **kwargs):
        self.learn_calls += 1
        return {"accepted": 0, "rejected": []}

    def publish_minutes(self, *args, **kwargs):
        self.publish_calls += 1
        return {"id": "x"}


def _use_fake(monkeypatch, fake):
    monkeypatch.setattr(md, "_build_adapter", lambda root: fake)


def test_markdown_registered_and_defaults_kept():
    assert "markdown" in context._SEARCH.factories
    assert "markdown" in context._PROJECTS.factories
    assert context.resolve_search_provider({}).name == "none"
    assert context.resolve_project_registry({}).name == "none"


def test_search_maps_fields_and_limit(tmp_path, monkeypatch):
    fake = _FakeAdapter(
        hits=[
            {"id": "meetings/a.md", "title": "가 회의록", "score": 3.5, "source": "minutes"},
            {"id": "meetings/b.md", "title": "나 회의록", "score": 1.5, "source": "minutes"},
        ]
    )
    _use_fake(monkeypatch, fake)
    provider = context.resolve_search_provider(
        {"MINUTES_SEARCH_PROVIDER": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    assert provider.name == "markdown"
    hits = provider.search("회의록", top_k=1)
    assert fake.search_calls == [("회의록", 1)]
    assert hits == [context.SearchHit(path="meetings/a.md", title="가 회의록", score=3.5)]


def test_search_drops_escaping_ids(tmp_path, monkeypatch):
    fake = _FakeAdapter(
        hits=[
            {"id": "../evil.md", "title": "밖", "score": 9.0},
            {"id": "/etc/passwd", "title": "절대", "score": 8.0},
            {"id": "meetings/ok.md", "title": "안", "score": 1.0},
        ]
    )
    _use_fake(monkeypatch, fake)
    provider = context.resolve_search_provider(
        {"MINUTES_SEARCH_PROVIDER": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    assert [h.path for h in provider.search("q")] == ["meetings/ok.md"]


def test_search_config_errors(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match=md.MARKDOWN_ROOT_ENV):
        context.resolve_search_provider({"MINUTES_SEARCH_PROVIDER": "markdown"})
    with pytest.raises(ValueError, match="폴더가 없다"):
        context.resolve_search_provider(
            {
                "MINUTES_SEARCH_PROVIDER": "markdown",
                md.MARKDOWN_ROOT_ENV: str(tmp_path / "없음"),
            }
        )
    monkeypatch.setitem(sys.modules, "realminute_connect", None)
    for _mod in [m for m in list(sys.modules) if m.startswith("realminute_connect.")]:
        monkeypatch.setitem(sys.modules, _mod, None)
    with pytest.raises(ValueError, match="realminute-connect"):
        context.resolve_search_provider(
            {"MINUTES_SEARCH_PROVIDER": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
        )


def test_project_list_maps_refs(tmp_path, monkeypatch):
    fake = _FakeAdapter(
        projects=[{"id": "alpha", "name": "갑 사업"}, {"id": "beta", "name": "을 사업"}]
    )
    _use_fake(monkeypatch, fake)
    registry = context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    assert registry.name == "markdown"
    assert registry.list() == [
        context.ProjectRef(id="alpha", label="갑 사업"),
        context.ProjectRef(id="beta", label="을 사업"),
    ]


def _project_payload(minutes):
    return {
        "id": "alpha",
        "name": "갑 사업",
        "reference_documents": [
            "projects/alpha/Home.md",
            "projects/alpha/plan.md",
        ],
        "past_minutes": minutes,
    }


def test_project_resolve_home_docs_prior(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    minutes = [f"meetings/2026-03-{day:02d}.md" for day in range(12, 0, -1)]
    fake = _FakeAdapter(project=_project_payload(minutes))
    _use_fake(monkeypatch, fake)
    registry = context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    ctx = registry.resolve("alpha")
    assert ctx is not None
    assert ctx.id == "alpha" and ctx.label == "갑 사업"
    assert ctx.home_doc == str((tmp_path.resolve() / "projects" / "alpha" / "Home.md"))
    assert ctx.docs_dir == str((tmp_path.resolve() / "projects" / "alpha"))
    assert len(ctx.prior_minutes) == 10  # 최신순 최대 10개
    assert ctx.prior_minutes[0].endswith("2026-03-12.md")
    assert all(p.startswith(str(tmp_path.resolve())) for p in ctx.prior_minutes)


def test_project_resolve_without_home_is_empty(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    payload = _project_payload(["meetings/a.md"])
    payload["reference_documents"] = ["projects/alpha/plan.md"]
    fake = _FakeAdapter(project=payload)
    _use_fake(monkeypatch, fake)
    registry = context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    ctx = registry.resolve("alpha")
    assert ctx is not None and ctx.home_doc == ""


def test_project_resolve_home_case_insensitive(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    payload = _project_payload(["meetings/a.md"])
    payload["reference_documents"] = ["projects/alpha/home.md"]
    fake = _FakeAdapter(project=payload)
    _use_fake(monkeypatch, fake)
    registry = context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    ctx = registry.resolve("alpha")
    assert ctx is not None
    assert ctx.home_doc == str((tmp_path.resolve() / "projects" / "alpha" / "home.md"))


def test_project_resolve_nested_home_is_not_home(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    payload = _project_payload(["meetings/a.md"])
    payload["reference_documents"] = [
        "projects/alpha/notes/Home.md",
        "projects/alpha/plan.md",
    ]
    fake = _FakeAdapter(project=payload)
    _use_fake(monkeypatch, fake)
    registry = context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    ctx = registry.resolve("alpha")
    assert ctx is not None
    assert ctx.home_doc == ""
    payload["reference_documents"] = [
        "projects/alpha/notes/Home.md",
        "projects/beta/Home.md",
        "projects/alpha/Home.md",
    ]
    ctx = registry.resolve("alpha")
    assert ctx is not None
    assert ctx.home_doc == str((tmp_path.resolve() / "projects" / "alpha" / "Home.md"))


def test_project_resolve_missing_and_escaping(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    payload = _project_payload(["../evil.md", "meetings/ok.md"])
    fake = _FakeAdapter(project=payload, known={"alpha"})
    _use_fake(monkeypatch, fake)
    registry = context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    assert registry.resolve("nope") is None  # 없는 프로젝트는 None
    assert [Path(p).name for p in registry.resolve("alpha").prior_minutes] == ["ok.md"]


def test_project_resolve_not_found_exc_is_none(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    fake = _FakeAdapter(exc=NotFound("unknown project: nope"))
    _use_fake(monkeypatch, fake)
    registry = context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    assert registry.resolve("nope") is None


def test_project_resolve_unexpected_failure_propagates(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    fake = _FakeAdapter(exc=RuntimeError("backend down"))
    _use_fake(monkeypatch, fake)
    registry = context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )
    with pytest.raises(RuntimeError, match="backend down"):
        registry.resolve("alpha")


def test_cli_project_resolve_backend_failure_is_error(
    tmp_path, monkeypatch, registry_snapshot, capsys
):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    _use_fake(monkeypatch, _FakeAdapter(exc=RuntimeError("backend down")))
    monkeypatch.setenv("MINUTES_PROJECT_REGISTRY", "markdown")
    monkeypatch.setenv(md.MARKDOWN_ROOT_ENV, str(tmp_path))
    assert context.main(["project", "resolve", "alpha"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "error" and out["project"] is None
    assert out["error_code"] == "internal_error"


def test_connection_never_writes(tmp_path, monkeypatch):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    fake = _FakeAdapter(
        hits=[{"id": "meetings/a.md", "title": "가", "score": 1.0}],
        projects=[{"id": "alpha", "name": "갑"}],
        project=_project_payload(["meetings/a.md"]),
    )
    _use_fake(monkeypatch, fake)
    env = {
        "MINUTES_SEARCH_PROVIDER": "markdown",
        "MINUTES_PROJECT_REGISTRY": "markdown",
        md.MARKDOWN_ROOT_ENV: str(tmp_path),
    }
    context.resolve_search_provider(env).search("가")
    context.resolve_project_registry(env).list()
    context.resolve_project_registry(env).resolve("alpha")
    assert fake.learn_calls == 0 and fake.publish_calls == 0


def test_cli_root_only_for_markdown(tmp_path, monkeypatch, registry_snapshot, capsys):
    monkeypatch.setenv(md.MARKDOWN_ROOT_ENV, str(tmp_path))
    assert md._cli_root("markdown") == str(tmp_path.resolve())
    assert md._cli_root("other") == ""
    monkeypatch.delenv(md.MARKDOWN_ROOT_ENV)
    assert md._cli_root("markdown") == ""


def test_cli_search_error_contract(tmp_path, monkeypatch, registry_snapshot, capsys):
    monkeypatch.delenv("MINUTES_SEARCH_PROVIDER", raising=False)
    monkeypatch.delenv(md.MARKDOWN_ROOT_ENV, raising=False)
    assert context.main(["search", "질의"]) == 0  # 기본 none: disabled
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "disabled" and out["hits"] == []
    monkeypatch.setenv("MINUTES_SEARCH_PROVIDER", "markdown")
    assert context.main(["search", "질의"]) == 2  # root 누락: 설정 오류
