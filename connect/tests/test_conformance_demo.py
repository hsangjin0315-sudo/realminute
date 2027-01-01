"""The Markdown adapter must pass the conformance checks over a real stdio MCP connection,
using a scratch copy of the synthetic demo knowledge base."""
from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path

import pytest

from realminute_connect.conformance import run_against_command

import os
from unittest.mock import patch

import realminute_connect.conformance as conformance_module

DEMO = Path(__file__).resolve().parents[2] / "demo" / "brain"
CONNECT_SRC = Path(__file__).resolve().parents[1] / "src"


def _run_with_fake_stdio(monkeypatch, command):
    captured = {}

    class DummyStdio:
        def __init__(self, params):
            captured["params"] = params

        async def __aenter__(self):
            return ("r", "w")

        async def __aexit__(self, *args):
            return False

    class DummySession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def initialize(self):
            return None

    async def fake_checks(session, allow_write=False):
        return []

    with patch.object(conformance_module, "stdio_client", side_effect=lambda params: DummyStdio(params)), patch.object(conformance_module, "ClientSession", DummySession), patch.object(conformance_module, "run_checks", side_effect=fake_checks):
        asyncio.run(conformance_module.run_against_command(command))
    return captured["params"]


def test_conformance_child_env_carries_pythonpath_only(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/tmp/rmh-source-only")
    monkeypatch.setenv("RMH_SENTINEL_XYZ", "must-not-cross")
    params = _run_with_fake_stdio(monkeypatch, [sys.executable, "-m", "x"])
    assert params.env == {"PYTHONPATH": "/tmp/rmh-source-only"}


def test_conformance_absent_pythonpath_keeps_sdk_default(monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("RMH_SENTINEL_XYZ", "must-not-cross")
    params = _run_with_fake_stdio(monkeypatch, [sys.executable, "-m", "x"])
    assert params.env is None


def test_conformance_empty_pythonpath_keeps_sdk_default(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setenv("RMH_SENTINEL_XYZ", "must-not-cross")
    params = _run_with_fake_stdio(monkeypatch, [sys.executable, "-m", "x"])
    assert params.env is None


def test_markdown_adapter_conforms_with_source_only_pythonpath(tmp_path, monkeypatch):
    root = tmp_path / "brain"
    shutil.copytree(DEMO, root)
    monkeypatch.setenv("PYTHONPATH", str(CONNECT_SRC))
    command = [sys.executable, "-m", "realminute_connect.server", "markdown", str(root)]
    command.extend(["--glossary-dir", str(tmp_path / "glossary")])
    checks = asyncio.run(run_against_command(command, allow_write=True))
    failed = [(c.name, c.detail) for c in checks if c.status == "fail"]
    assert not failed, failed
    assert not [c for c in checks if c.status == "skip"]


def test_markdown_adapter_conforms(tmp_path):
    root = tmp_path / "brain"
    shutil.copytree(DEMO, root)
    command = [sys.executable, "-m", "realminute_connect.server", "markdown", str(root)]
    command.extend(["--glossary-dir", str(tmp_path / "glossary")])
    checks = asyncio.run(run_against_command(command, allow_write=True))
    failed = [(c.name, c.detail) for c in checks if c.status == "fail"]
    assert not failed, failed
    assert not [c for c in checks if c.status == "skip"]


@pytest.mark.parametrize("title, expected_status", [("Synthetic project", "skip"), ("합성 사업", "pass")])
def test_hangul_search_reports_whether_it_ran(tmp_path, title, expected_status):
    root = tmp_path / "brain"
    project = root / "projects" / "synthetic-project"
    project.mkdir(parents=True)
    (project / "Home.md").write_text(f"# {title}\n", encoding="utf-8")
    command = [sys.executable, "-m", "realminute_connect.server", "markdown", str(root),
               "--read-only", "--glossary-dir", str(tmp_path / "glossary")]
    checks = asyncio.run(run_against_command(command))
    check = next(c for c in checks if c.name == "Korean words match with particles attached")
    assert check.status == expected_status, check


def test_markdown_read_only_omits_writes_even_when_checks_are_enabled(tmp_path):
    root = tmp_path / "brain"
    glossary = tmp_path / "glossary"
    shutil.copytree(DEMO, root)
    before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    command = [sys.executable, "-m", "realminute_connect.server", "markdown", str(root),
               "--read-only", "--glossary-dir", str(glossary)]

    checks = asyncio.run(run_against_command(command, allow_write=True))

    assert not [(check.name, check.detail) for check in checks if check.status == "fail"]
    assert {check.name: check.detail for check in checks if check.status == "skip"} == {
        "vocabulary_learn round-trips": "tool not offered",
        "publish_minutes round-trips": "tool not offered",
    }
    assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    assert not glossary.exists()


def test_conformance_exercises_vocabulary_learn_without_read_tool(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(CONNECT_SRC))
    command = [sys.executable, "-c", """
from realminute_connect.adapter import InvalidInput, NotFound
from realminute_connect.server import build_server

class LearnOnlyAdapter:
    def list_projects(self):
        return {"projects": []}

    def get_project(self, id):
        raise NotFound(id)

    def get_document(self, id):
        raise NotFound(id)

    def search(self, query, limit=8, project_id=None):
        if limit < 0 or not query.strip():
            raise InvalidInput("invalid search")
        if project_id is not None:
            raise NotFound(project_id)
        return {"hits": []}

    def vocabulary_learn(self, entries, source="learned"):
        return {"accepted": True, "rejected": []}

build_server(LearnOnlyAdapter()).run("stdio")
"""]

    checks = asyncio.run(run_against_command(command, allow_write=True))

    assert [(check.name, check.detail) for check in checks if check.status == "fail"] == [
        ("vocabulary_learn round-trips", "vocabulary_learn did not accept exactly one entry"),
    ]
