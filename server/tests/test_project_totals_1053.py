from __future__ import annotations

import json
from types import SimpleNamespace

from realminute import context
from realminute import markdown_context as md


class _FakeAdapter:
    projects_dir = "projects"

    def __init__(self, project):
        self._project = project

    def list_projects(self):
        return {"projects": []}

    def get_project(self, pid):
        return dict(self._project)


def _registry(tmp_path, monkeypatch, project):
    (tmp_path / "projects" / "alpha").mkdir(parents=True, exist_ok=True)
    fake = _FakeAdapter(project)
    monkeypatch.setattr(md, "_build_adapter", lambda root: fake)
    return context.resolve_project_registry(
        {"MINUTES_PROJECT_REGISTRY": "markdown", md.MARKDOWN_ROOT_ENV: str(tmp_path)}
    )


def _capped_project():
    minutes = [f"meetings/{day:02d}.md" for day in range(13)]
    return {
        "id": "alpha",
        "name": "alpha",
        "reference_documents": ["projects/alpha/Home.md"],
        "past_minutes": minutes,
        "reference_documents_total": 1,
        "past_minutes_total": 13,
        "truncated": True,
    }


def test_resolve_keeps_totals_when_minutes_capped(tmp_path, monkeypatch):
    ctx = _registry(tmp_path, monkeypatch, _capped_project()).resolve("alpha")
    assert len(ctx.prior_minutes) == 10
    assert ctx.past_minutes_total == 13
    assert ctx.truncated is True
    assert ctx.reference_documents_total == 1


def test_resolve_reports_no_cut_when_minutes_fit(tmp_path, monkeypatch):
    project = _capped_project()
    project["past_minutes"] = ["meetings/01.md", "meetings/02.md"]
    project["past_minutes_total"] = 2
    project["truncated"] = False
    ctx = _registry(tmp_path, monkeypatch, project).resolve("alpha")
    assert len(ctx.prior_minutes) == 2
    assert ctx.past_minutes_total == 2
    assert ctx.truncated is False


def test_resolve_without_totals_falls_back_to_list(tmp_path, monkeypatch):
    project = {
        "id": "alpha",
        "name": "alpha",
        "reference_documents": ["projects/alpha/Home.md"],
        "past_minutes": ["meetings/01.md", "meetings/02.md"],
    }
    ctx = _registry(tmp_path, monkeypatch, project).resolve("alpha")
    assert len(ctx.prior_minutes) == 2
    assert ctx.past_minutes_total == 2
    assert ctx.truncated is False


def test_cli_resolve_reports_totals_when_minutes_capped(
    tmp_path, monkeypatch, capsys
):
    slots = (context._SEARCH, context._PROJECTS, context._VOCABULARY)
    saved = [(dict(s.factories), s.default) for s in slots]
    hooks = (
        context._weekly_plan_resolver,
        context._glossary_dir_default,
        context._cli_root_resolver,
    )
    prog = context.CLI_PROG
    try:
        _registry(tmp_path, monkeypatch, _capped_project())
        monkeypatch.setenv("MINUTES_PROJECT_REGISTRY", "markdown")
        monkeypatch.setenv(md.MARKDOWN_ROOT_ENV, str(tmp_path))
        assert context.main(["project", "resolve", "alpha"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert len(out["project"]["prior_minutes"]) == 10
        assert out["project"]["past_minutes_total"] == 13
        assert out["project"]["truncated"] is True
        assert out["project"]["reference_documents_total"] == 1
    finally:
        for slot, (factories, default) in zip(slots, saved):
            slot.factories.clear()
            slot.factories.update(factories)
            slot.default = default
        context.set_weekly_plan_resolver(hooks[0])
        context.set_glossary_dir_default(hooks[1])
        context._cli_root_resolver = hooks[2]
        context.configure_cli(prog=prog)


def test_cli_resolve_with_legacy_context_stays_consistent(monkeypatch, capsys):
    slots = (context._SEARCH, context._PROJECTS, context._VOCABULARY)
    saved = [(dict(s.factories), s.default) for s in slots]
    prog = context.CLI_PROG
    try:
        legacy = SimpleNamespace(
            id="alpha",
            label="alpha",
            home_doc="",
            docs_dir="/kb/projects/alpha",
            prior_minutes=("/kb/a.md", "/kb/b.md"),
        )

        class _LegacyRegistry:
            name = "legacy"

            def resolve(self, pid):
                return legacy

        context.register_project_registry(
            "legacy", lambda env, root: _LegacyRegistry()
        )
        monkeypatch.setenv("MINUTES_PROJECT_REGISTRY", "legacy")
        assert context.main(["project", "resolve", "alpha"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["project"]["prior_minutes"] == ["/kb/a.md", "/kb/b.md"]
        assert out["project"]["past_minutes_total"] == 2
        assert out["project"]["truncated"] is False
    finally:
        for slot, (factories, default) in zip(slots, saved):
            slot.factories.clear()
            slot.factories.update(factories)
            slot.default = default
        context.configure_cli(prog=prog)
