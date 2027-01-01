#!/usr/bin/env python3
"""#610: Home.md 없이 확인된 docs_dir/prior_minutes가 지시문에 남는다."""
from __future__ import annotations

from types import SimpleNamespace

import realminute.context as minutes_context
import realminute.job as minutes_job


def _patch_registry(monkeypatch, ctx):
    monkeypatch.delenv("MINUTES_HOSTED_MODE", raising=False)
    monkeypatch.setattr(
        minutes_context,
        "resolve_project_registry",
        lambda *a, **k: SimpleNamespace(resolve=lambda _pid: ctx),
    )


def test_home_missing_keeps_docs_dir_and_prior(monkeypatch):
    ctx = minutes_context.ProjectContext(
        id="alpha",
        label="alpha",
        home_doc="",
        docs_dir="/kb/projects/alpha",
        prior_minutes=("/kb/meetings/2026-09-14_minutes.md",),
    )
    _patch_registry(monkeypatch, ctx)
    clause = minutes_job.project_clause_for(
        {"project_source": "fixed", "project_id": "alpha"}
    )
    assert "미확인" not in clause
    assert "/kb/projects/alpha" in clause
    assert "/kb/meetings/2026-09-14_minutes.md" in clause


def test_home_missing_prior_only(monkeypatch):
    ctx = minutes_context.ProjectContext(
        id="alpha",
        label="alpha",
        home_doc="",
        docs_dir="",
        prior_minutes=("/kb/meetings/2026-09-14_minutes.md",),
    )
    _patch_registry(monkeypatch, ctx)
    clause = minutes_job.project_clause_for(
        {"project_source": "fixed", "project_id": "alpha"}
    )
    assert "미확인" not in clause
    assert "/kb/meetings/2026-09-14_minutes.md" in clause


def test_home_missing_docs_dir_only(monkeypatch):
    ctx = minutes_context.ProjectContext(
        id="alpha",
        label="alpha",
        home_doc="",
        docs_dir="/kb/projects/alpha",
        prior_minutes=(),
    )
    _patch_registry(monkeypatch, ctx)
    clause = minutes_job.project_clause_for(
        {"project_source": "fixed", "project_id": "alpha"}
    )
    assert "미확인" not in clause
    assert "/kb/projects/alpha" in clause


def test_home_present_unchanged(monkeypatch):
    ctx = minutes_context.ProjectContext(
        id="alpha",
        label="alpha",
        home_doc="/kb/projects/alpha/Home.md",
        docs_dir="/kb/projects/alpha",
        prior_minutes=("/kb/meetings/2026-09-14_minutes.md",),
    )
    _patch_registry(monkeypatch, ctx)
    clause = minutes_job.project_clause_for(
        {"project_source": "fixed", "project_id": "alpha"}
    )
    assert "프로젝트 기준 문서: /kb/projects/alpha/Home.md" in clause
    assert "/kb/meetings/2026-09-14_minutes.md" in clause


def test_nothing_resolved_stays_unconfirmed(monkeypatch):
    ctx = minutes_context.ProjectContext(
        id="alpha", label="alpha", home_doc="", docs_dir="", prior_minutes=()
    )
    _patch_registry(monkeypatch, ctx)
    clause = minutes_job.project_clause_for(
        {"project_source": "fixed", "project_id": "alpha"}
    )
    assert "미확인" in clause
