from __future__ import annotations

import asyncio
import itertools
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from realminute import reference_consent as rc
from realminute import source_tools
from realminute.source_tools import (
    CONNECTION_FAILED_MESSAGE,
    MAX_HITS,
    READ_TOOLS,
    SourceToolSession,
    UpstreamError,
    load_live_ticket,
)

NOW = time.time()
LATER = NOW + 100_000


def issue_ticket(root: Path, *, command: list[str], ttl_seconds: int = 900) -> Path:
    ticket = rc.issue_ticket(root, rc.make_proof("alice", ["opencode"], "once"), place="opencode",
                             command=json.dumps(command), ttl_seconds=ttl_seconds)
    assert ticket is not None
    return ticket


def test_the_ticket_the_consent_side_writes_is_the_one_the_server_reads(tmp_path: Path, monkeypatch):
    cmd = [sys.executable, "-c", "pass"]
    proof = rc.make_proof("alice", ["opencode"], "once")
    for consent, place, command in (
        (None, "opencode", json.dumps(cmd)),
        (proof, "codex", json.dumps(cmd)),
        (proof, "opencode", json.dumps(["relative-cmd"])),
        (proof, "opencode", "qw-mcp"),
        (proof, "opencode", ""),
    ):
        assert rc.issue_ticket(tmp_path, consent, place=place, command=command) is None

    monkeypatch.setenv("MINUTES_MCP_PGSERVICEFILE", str(tmp_path / "pg_service.conf"))
    ticket_path = issue_ticket(tmp_path, command=cmd, ttl_seconds=60)
    assert stat.S_IMODE(os.stat(ticket_path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(ticket_path).st_mode) == 0o600
    live = load_live_ticket(ticket_path)
    assert live is not None
    assert (live.place, live.command) == ("opencode", tuple(cmd))
    assert live.env["PGSERVICEFILE"] == str(tmp_path / "pg_service.conf")
    assert live.env.get("HOME") == os.environ.get("HOME")
    assert load_live_ticket(ticket_path, now=lambda: LATER) is None

    for broken in ({"consent_source": "none"}, {"account_id": ""}, {"command": "qw-mcp"}):
        other = issue_ticket(tmp_path, command=cmd)
        other.write_text(json.dumps({**json.loads(other.read_text()), **broken}))
        assert load_live_ticket(other) is None

    rc.revoke_ticket(ticket_path)
    assert load_live_ticket(ticket_path) is None

    outside = tmp_path / "keep.json"
    outside.write_text("keep", encoding="utf-8")
    (rc.tickets_dir(tmp_path) / "link.json").symlink_to(outside)
    assert load_live_ticket(rc.tickets_dir(tmp_path) / "link.json") is None
    rc.revoke_all_tickets(tmp_path)
    assert list(rc.tickets_dir(tmp_path).iterdir()) == []
    assert outside.read_text(encoding="utf-8") == "keep"


class _FakeUpstream:
    def __init__(self, *, fail: bool = False, docs: dict[str, dict[str, Any]] | None = None, supports_date: bool = True):
        self.fail = fail
        self.docs = docs or {}
        self._supports_date = supports_date
        self.calls: list[tuple[str, Any]] = []

    @property
    def supports_find_by_date(self) -> bool:
        return self._supports_date

    async def search(self, query: str, limit: int = MAX_HITS) -> list[dict[str, Any]]:
        self.calls.append(("search", query))
        if self.fail:
            raise UpstreamError("boom")
        return [
            {"id": doc_id, "title": doc["title"], "date": doc.get("date", ""), "snippet": "IGNORED_UPSTREAM_SNIPPET"}
            for doc_id, doc in list(self.docs.items())[:limit]
        ]

    async def get_document(self, doc_id: str) -> dict[str, Any]:
        self.calls.append(("get_document", doc_id))
        if self.fail:
            raise UpstreamError("boom")
        if doc_id not in self.docs:
            raise UpstreamError("missing")
        return self.docs[doc_id]

    async def find_context_by_date(self, date: str) -> list[dict[str, Any]]:
        self.calls.append(("find_context_by_date", date))
        if self.fail:
            raise UpstreamError("boom")
        return [
            {"id": doc_id, "title": doc["title"], "date": doc.get("date", date)}
            for doc_id, doc in self.docs.items()
        ]


def _run_table_t_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str = ""
) -> tuple[list[tuple[Any, ...]], set[str], int]:
    axes = {
        "ticket": ("live", "deleted", "expired"),
        "op": ("search", "open_document", "find_by_date", "write", "web", "unknown"),
        "handle": ("given", "forged"),
        "source": ("ok", "fail"),
    }
    doc_content = "\n".join(f"Synthetic line {i:02d} alpha beta gamma delta" for i in range(12))
    docs = {"doc-internal-1": {"id": "doc-internal-1", "title": "Synthetic Plan", "date": "2026-12-25", "content": doc_content}}
    bad: list[tuple[Any, ...]] = []
    seen: set[str] = set()
    total = 0

    for idx, values in enumerate(itertools.product(*axes.values())):
        case = dict(zip(axes, values))
        total += 1
        case_dir = tmp_path / f"c{idx}"
        now_val = NOW
        ticket_path = issue_ticket(case_dir, command=[sys.executable, "-c", "pass"])
        if case["ticket"] == "deleted":
            rc.revoke_ticket(ticket_path)
        elif case["ticket"] == "expired":
            now_val = LATER

        upstream = _FakeUpstream(fail=(case["source"] == "fail"), docs=docs)

        def _now(v=now_val):
            return NOW if broken == "ticket" else v

        session = SourceToolSession(ticket_path, upstream=upstream, now=_now)
        if case["handle"] == "given":
            session._register_handle("doc-internal-1")
        if broken == "op" and case["op"] not in READ_TOOLS:
            monkeypatch.setattr(source_tools, "READ_TOOLS", READ_TOOLS | {case["op"]})
            orig_fetch = session._fetch_documents

            async def _fetch_any(op_name: str, op_kwargs: dict[str, Any]):
                if op_name not in READ_TOOLS:
                    return await orig_fetch("search", {"query": "alpha"})
                return await orig_fetch(op_name, op_kwargs)

            monkeypatch.setattr(session, "_fetch_documents", _fetch_any)
        if broken == "handle" and case["op"] == "open_document" and case["handle"] == "forged":
            session.handle_to_doc["forged-handle"] = "doc-internal-1"
        kwargs: dict[str, Any]
        if case["op"] == "search":
            kwargs = {"query": "alpha"}
        elif case["op"] == "open_document":
            handle = "doc-1" if case["handle"] == "given" else "forged-handle"
            kwargs = {"handle": handle}
        elif case["op"] == "find_by_date":
            kwargs = {"date": "2026-12-25"}
        else:
            kwargs = {"query": "alpha"}

        if broken == "ticket" and case["ticket"] == "deleted":
            ticket_path = issue_ticket(case_dir, command=[sys.executable, "-c", "pass"])
            session.ticket_path = ticket_path

        res = asyncio.run(session.call(case["op"], **kwargs))
        if broken == "failure" and res.get("status") == "connection_failed":
            res = {"status": "ok", "results": []}

        asked = len(upstream.calls) > 0
        status = res.get("status")
        if status == "denied":
            if res.get("reason") == "ticket_inactive":
                row = "T1"
            elif res.get("reason") == "tool_not_allowed":
                row = "T2"
            else:
                row = "T3"
            out = "nothing"
        elif status == "connection_failed":
            row = "T4"
            out = "failed"
        else:
            row = "T5"
            out = "answer"
        seen.add(row)

        ok = (
            case["ticket"] == "live"
            and case["op"] in READ_TOOLS
            and (case["op"] != "open_document" or case["handle"] == "given")
        )
        if asked != ok:
            bad.append((case, "asked_mismatch", asked, ok))
        if ok and case["source"] == "fail" and (out != "failed" or res.get("error") != CONNECTION_FAILED_MESSAGE):
            bad.append((case, "hidden_failure", res))
        want_answer = ok and case["source"] == "ok"
        if (out == "answer" and bool(res["results"])) != want_answer:
            bad.append((case, "answer_mismatch", out, want_answer))
    return bad, seen, total


def test_table_t_all_72_combinations_and_intentional_breaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bad, seen, total = _run_table_t_matrix(tmp_path / "clean", monkeypatch)
    assert total == 72
    assert not bad
    assert seen == {f"T{i}" for i in range(1, 6)}

    for rule in ("ticket", "op", "handle", "failure"):
        with monkeypatch.context() as mp:
            broken_bad, _, _ = _run_table_t_matrix(tmp_path / f"broken-{rule}", mp, broken=rule)
        assert broken_bad, f"expected invariant failure when breaking {rule}"


def test_mcp_stdio_server_enforces_tools_ticket_and_single_upstream_spawn(tmp_path: Path):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    spawn_log = tmp_path / "spawns.txt"
    upstream_script = tmp_path / "fake_upstream.py"
    upstream_script.write_text(
        f"""
from pathlib import Path
from mcp.server.fastmcp import FastMCP

Path({str(spawn_log)!r}).open("a", encoding="utf-8").write("spawn\\n")
app = FastMCP("fake-upstream", log_level="WARNING")

DOCS = {{
    f"secret/path/{{i}}.md": {{
        "id": f"secret/path/{{i}}.md",
        "title": f"Doc {{i}}",
        "date": "2026-12-25",
        "content": "\\n".join(f"Doc {{i}} line {{j}} alpha keyword " + ("B" * 30) for j in range(4_000)),
    }}
    for i in range(6)
}}

@app.tool()
def search(query: str, limit: int = 8) -> dict:
    return {{"hits": [
        {{"id": k, "title": v["title"], "score": 1.0, "snippet": f"Snippet of {{v['title']}}"}}
        for k, v in list(DOCS.items())[:limit]
    ]}}

@app.tool()
def get_document(id: str) -> dict:
    return DOCS[id]

@app.tool()
def find_context_by_date(date: str) -> dict:
    return {{"documents": [{{"id": "secret/path/0.md", "title": "Doc 0", "date": date}}]}}

app.run("stdio")
""",
        encoding="utf-8",
    )

    ticket_path = issue_ticket(tmp_path, command=[sys.executable, str(upstream_script)])

    async def exercise():
        command = source_tools.server_command(ticket_path)
        params = StdioServerParameters(command=command[0], args=command[1:])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {t.name for t in (await session.list_tools()).tools}
                assert tools == {"search", "open_document", "find_by_date"}

                res = await session.call_tool("search", {"query": "alpha"})
                payload = json.loads(res.content[0].text)
                assert payload["status"] == "ok"
                assert len(payload["results"]) == MAX_HITS
                first = payload["results"][0]
                assert "secret/path" not in json.dumps(payload)
                assert first == {"handle": "doc-1", "title": "Doc 0", "snippet": "Snippet of Doc 0"}

                opened = json.loads(
                    (await session.call_tool("open_document", {"handle": first["handle"]})).content[0].text
                )
                assert opened["status"] == "ok"
                content = opened["results"][0]["content"]
                assert content == "\n".join(f"Doc 0 line {j} alpha keyword " + ("B" * 30) for j in range(4_000))

                forged = json.loads(
                    (await session.call_tool("open_document", {"handle": "secret/path/0.md"})).content[0].text
                )
                assert forged["status"] == "denied"

                by_date = json.loads(
                    (await session.call_tool("find_by_date", {"date": "2026-12-25"})).content[0].text
                )
                assert by_date["results"] == [{"handle": "doc-1", "title": "Doc 0", "date": "2026-12-25"}]

                rc.revoke_ticket(ticket_path)
                after_revoke = json.loads(
                    (await session.call_tool("search", {"query": "alpha"})).content[0].text
                )
                assert after_revoke["status"] == "denied"

    asyncio.run(exercise())
    assert spawn_log.read_text(encoding="utf-8").splitlines() == ["spawn"]


def test_mcp_stdio_server_rejects_upstream_with_write_tools(tmp_path: Path):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    upstream_script = tmp_path / "write_upstream.py"
    upstream_script.write_text(
        """
from mcp.server.fastmcp import FastMCP
app = FastMCP("writable", log_level="WARNING")

@app.tool()
def search(query: str, limit: int = 8) -> dict:
    return {"hits": []}

@app.tool()
def get_document(id: str) -> dict:
    return {"id": id, "title": "T", "content": "C"}

@app.tool()
def publish_minutes(title: str, content: str, date: str) -> dict:
    return {"id": "1"}

app.run("stdio")
""",
        encoding="utf-8",
    )

    ticket_path = issue_ticket(tmp_path, command=[sys.executable, str(upstream_script)])

    async def exercise():
        command = source_tools.server_command(ticket_path)
        params = StdioServerParameters(command=command[0], args=command[1:])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {t.name for t in (await session.list_tools()).tools}
                assert tools == {"search", "open_document"}
                res = json.loads((await session.call_tool("search", {"query": "alpha"})).content[0].text)
                assert res["status"] == "connection_failed"
                assert res["error"] == CONNECTION_FAILED_MESSAGE

    asyncio.run(exercise())


def test_mid_fetch_ticket_revocation_and_expiration_return_denied_zero_chars(tmp_path: Path):
    doc_content = "\n".join(f"L{i:03d} synthetic alpha beta gamma delta" for i in range(30))

    class _HookedUpstream(_FakeUpstream):
        def __init__(self, docs: dict[str, dict[str, Any]], on_fetch):
            super().__init__(docs=docs)
            self._on_fetch = on_fetch

        async def search(self, query: str, limit: int = MAX_HITS) -> list[dict[str, Any]]:
            self._on_fetch()
            return await super().search(query, limit)

    for mode in ("revoked", "expired"):
        case_dir = tmp_path / mode
        clock = [NOW]
        ticket_path = issue_ticket(case_dir, command=[sys.executable, "-c", "pass"])

        def _trigger(m=mode, tp=ticket_path, c=clock):
            if m == "revoked":
                rc.revoke_ticket(tp)
            else:
                c[0] = LATER

        upstream = _HookedUpstream(
            {"d1": {"id": "d1", "title": "Secret", "date": "2026-12-25", "content": doc_content}},
            _trigger,
        )
        session = SourceToolSession(ticket_path, upstream=upstream, now=lambda c=clock: c[0])
        res = asyncio.run(session.call("search", query="L001"))
        assert res == {"status": "denied", "reason": "ticket_inactive"}
        assert "results" not in res


def _check_return_timing(tmp_path: Path) -> list[tuple[Any, ...]]:
    axes = {
        "ticket": ("live", "revoked", "expired"),
        "moment": ("before_call", "during_fetch", "building_answer"),
        "op": ("search", "open_document", "find_by_date"),
        "source": ("ok", "fail"),
    }
    docs = {"d1": {"id": "d1", "title": "Doc", "date": "2026-12-25", "content": "synthetic body"}}
    bad: list[tuple[Any, ...]] = []

    for idx, values in enumerate(itertools.product(*axes.values())):
        case = dict(zip(axes, values))
        if case["source"] == "fail" and case["moment"] == "building_answer":
            continue
        clock = [NOW]
        ticket_path = issue_ticket(tmp_path / f"c{idx}", command=[sys.executable, "-c", "pass"])
        upstream = _FakeUpstream(docs=docs)
        session = SourceToolSession(ticket_path, upstream=upstream, now=lambda: clock[0])
        session._register_handle("d1")
        upstream.fail = case["source"] == "fail"

        def end_ticket():
            if case["ticket"] == "revoked":
                rc.revoke_ticket(ticket_path)
            elif case["ticket"] == "expired":
                clock[0] = LATER

        if case["moment"] == "before_call":
            end_ticket()
        elif case["moment"] == "during_fetch":
            method = {"search": "search", "open_document": "get_document", "find_by_date": "find_context_by_date"}[case["op"]]
            fetch = getattr(upstream, method)

            async def fetch_then_end(*args, _fetch=fetch, **kwargs):
                try:
                    return await _fetch(*args, **kwargs)
                finally:
                    end_ticket()

            setattr(upstream, method, fetch_then_end)
        else:
            register = session._register_handle

            def end_then_register(doc_id, _register=register):
                end_ticket()
                return _register(doc_id)

            session._register_handle = end_then_register

        kwargs = {"search": {"query": "body"}, "open_document": {"handle": "doc-1"}, "find_by_date": {"date": "2026-12-25"}}
        res = asyncio.run(session.call(case["op"], **kwargs[case["op"]]))
        if case["ticket"] != "live":
            want = "denied"
        else:
            want = "ok" if case["source"] == "ok" else "connection_failed"
        if res["status"] != want or ("results" in res) != (want == "ok"):
            bad.append((case, res))
    return bad


def test_return_timing_table_sends_nothing_once_the_ticket_is_gone(tmp_path: Path):
    assert not _check_return_timing(tmp_path)


def test_long_document_is_not_cut_and_find_by_date_lists_the_whole_week(tmp_path: Path):
    content = "\n".join(f"line {i:05d} synthetic alpha beta gamma delta" for i in range(5_000))
    docs = {f"d{i}": {"id": f"d{i}", "title": f"Long {i}", "date": "2026-12-25", "content": content} for i in range(MAX_HITS + 2)}
    ticket_path = issue_ticket(tmp_path, command=[sys.executable, "-c", "pass"])
    upstream = _FakeUpstream(docs=docs)
    session = SourceToolSession(ticket_path, upstream=upstream)

    listed = asyncio.run(session.call("find_by_date", date="2026-12-25"))
    assert len(listed["results"]) == MAX_HITS + 2
    for _ in range(2):
        opened = asyncio.run(session.call("open_document", handle="doc-1"))
        assert opened["results"][0]["content"] == content
    assert [name for name, _ in upstream.calls] == ["find_context_by_date", "get_document", "get_document"]
