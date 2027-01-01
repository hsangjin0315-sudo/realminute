from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from realminute import reference_consent as rc
from realminute.source_tools import (
    HITS_PER_GROUP,
    MAX_GROUPS,
    MAX_HITS,
    McpUpstreamClient,
    SourceToolSession,
    build_mcp_server,
)


def _ticket(root: Path) -> Path:
    return rc.issue_ticket(root, rc.make_proof("alice", ["opencode"], "once"), place="opencode",
                           command=json.dumps([sys.executable, "-c", "pass"]))


def _description(session) -> str:
    tools = asyncio.run(build_mcp_server(session).list_tools())
    return next(tool.description for tool in tools if tool.name == "search")


class _Source:
    supports_find_by_date = False

    def __init__(self, grouped: bool):
        if grouped:
            self.supports_groups = True

    async def search(self, query, limit=MAX_HITS, per_group=None):
        return [{"id": f"g{g}/{n}", "title": "t", "snippet": "s", "group": f"g{g}"}
                for n in range(5) for g in range(9)][:limit]


def test_grouped_results_have_a_fixed_ceiling(tmp_path):
    session = SourceToolSession(_ticket(tmp_path), upstream=_Source(True))
    results = asyncio.run(session.call("search", query="q"))["results"]
    groups = [hit["group"] for hit in results]
    assert len(results) == MAX_GROUPS * HITS_PER_GROUP == 12
    assert len(set(groups)) == MAX_GROUPS and max(map(groups.count, groups)) == HITS_PER_GROUP
    assert "up to 12 hits" in _description(session)


def test_a_server_without_groups_keeps_four_hits(tmp_path):
    session = SourceToolSession(_ticket(tmp_path), upstream=_Source(False))
    results = asyncio.run(session.call("search", query="q"))["results"]
    assert len(results) == MAX_HITS == 4 and "group" not in results[0]
    assert "up to 4 hits" in _description(session)


def test_one_folder_still_gets_four_hits(tmp_path):
    class _OneFolder(_Source):
        async def search(self, query, limit=MAX_HITS, per_group=None):
            return [{"id": f"d{n}", "title": "t", "snippet": "s"} for n in range(per_group)]

    session = SourceToolSession(_ticket(tmp_path), upstream=_OneFolder(True))
    assert len(asyncio.run(session.call("search", query="q"))["results"]) == MAX_HITS


def test_the_markdown_folder_server_is_asked_per_folder(tmp_path):
    for folder in ("meetings", "knowledge", "projects/alpha"):
        (tmp_path / "wiki" / folder).mkdir(parents=True)
        for n in range(3):
            (tmp_path / "wiki" / folder / f"{n}.md").write_text("synthetic sensor note", encoding="utf-8")
    command = [sys.executable, "-m", "realminute_connect.server", "markdown", str(tmp_path / "wiki"),
               "--read-only", "--glossary-dir", str(tmp_path / "glossary")]

    async def ask():
        async with McpUpstreamClient(command, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}) as client:
            assert client.supports_groups
            session = SourceToolSession(_ticket(tmp_path / "root"), upstream=client)
            return (await session.call("search", query="sensor"))["results"]

    results = asyncio.run(ask())
    assert sorted(hit["group"] for hit in results) == sorted(["knowledge", "meetings", "projects/alpha"] * 2)
