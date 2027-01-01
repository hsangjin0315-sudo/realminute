"""Conformance checks for RealMinute exchange-spec adapters, run over a real MCP connection.

    python -m realminute_connect.conformance [--allow-write] -- <server command> [args ...]

The server is started over stdio and exercised only through MCP, exactly as a minutes
writer would use it. Write checks (vocabulary_learn, publish_minutes) run only with
--allow-write — point them at a scratch copy of your knowledge base.
Exit code 0 when every check passes or is skipped, 1 otherwise.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .spec import (
    MAX_DOCUMENT_CHARS,
    MAX_PAST_MINUTES,
    MAX_REFERENCE_DOCUMENTS,
    MAX_SEARCH_LIMIT,
    MAX_SNIPPET_CHARS,
    OPTIONAL_TOOLS,
    REQUIRED_TOOLS,
)

_VOCAB_KINDS = {"person", "organization", "project", "place", "term"}
_HANGUL_RUN = re.compile(r"[가-힣]{2,}")


@dataclass
class Check:
    name: str
    status: str   # "pass" | "fail" | "skip"
    detail: str = ""


class _Fail(Exception):
    pass


class _Skip(Exception):
    pass


def _expect(cond: bool, msg: str) -> None:
    if not cond:
        raise _Fail(msg)


def _string(value: Any, field: str) -> None:
    _expect(isinstance(value, str) and bool(value.strip()), f"{field} must be a non-empty string")


def _string_list(value: Any, field: str) -> None:
    _expect(isinstance(value, list), f"{field} is not a list")
    for item in value:
        _string(item, field)


def _date(value: Any) -> date:
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise _Fail("date must be YYYY-MM-DD") from None
    _expect(day.isoformat() == value, "date must be YYYY-MM-DD")
    return day


class _Client:
    def __init__(self, session: ClientSession) -> None:
        self.session = session

    async def call(self, tool: str, **args: Any) -> dict[str, Any]:
        res = await self.session.call_tool(tool, {k: v for k, v in args.items() if v is not None})
        if res.isError:
            text = " ".join(getattr(c, "text", "") for c in res.content)
            raise _Fail(f"{tool} returned an error: {text[:200]}")
        if res.structuredContent is not None:
            data = res.structuredContent
            # FastMCP wraps non-object return types as {"result": ...}
            data = data["result"] if set(data) == {"result"} and isinstance(data["result"], dict) else data
        else:
            data = json.loads(res.content[0].text)
        _expect(isinstance(data, dict), f"{tool} did not return a JSON object")
        return data

    async def call_error(self, tool: str, **args: Any) -> bool:
        res = await self.session.call_tool(tool, args)
        return bool(res.isError)

    async def document(self, doc_id: str) -> dict[str, Any]:
        doc = await self.call("get_document", id=doc_id)
        _expect(doc.get("id") == doc_id, "get_document returned another id")
        _string(doc.get("title"), "document title")
        content = doc.get("content")
        _expect(isinstance(content, str), "document without Markdown content")
        _expect(len(content) <= MAX_DOCUMENT_CHARS, "document longer than the spec limit")
        if "date" in doc:
            _date(doc["date"])
        if "source" in doc:
            _expect(isinstance(doc["source"], str), "document source is not a string")
        if "metadata" in doc:
            _expect(isinstance(doc["metadata"], dict), "document metadata is not an object")
        return doc


async def run_checks(session: ClientSession, allow_write: bool = False) -> list[Check]:
    c = _Client(session)
    checks: list[Check] = []

    async def check(name: str, fn) -> None:
        try:
            detail = await fn()
            checks.append(Check(name, "pass", detail or ""))
        except _Skip as exc:
            checks.append(Check(name, "skip", str(exc)))
        except _Fail as exc:
            checks.append(Check(name, "fail", str(exc)))
        except Exception as exc:  # an unexpected crash is a failure, not a harness error
            checks.append(Check(name, "fail", f"{type(exc).__name__}: {exc}"[:300]))

    page = await session.list_tools()
    tools = {tool.name: tool for tool in page.tools}
    while page.nextCursor is not None:
        page = await session.list_tools(cursor=page.nextCursor)
        tools.update((tool.name, tool) for tool in page.tools)
    state: dict[str, Any] = {}

    async def tools_listed():
        missing = [t for t in REQUIRED_TOOLS if t not in tools]
        _expect(not missing, f"missing required tools: {missing}")
        for name in (*REQUIRED_TOOLS, *OPTIONAL_TOOLS):
            if name in tools:
                _expect(tools[name].inputSchema.get("type") == "object", f"{name} has no object input schema")
        optional = [t for t in OPTIONAL_TOOLS if t in tools]
        return f"optional tools: {', '.join(optional) or 'none'}"
    await check("tools are listed with input schemas", tools_listed)

    async def projects_shape():
        data = await c.call("list_projects")
        _expect(isinstance(data.get("projects"), list), "projects is not a list")
        ids = set()
        for p in data["projects"]:
            _string(p.get("id"), "project id")
            _string(p.get("name"), "project name")
            _expect(p["id"] not in ids, "duplicate project id")
            ids.add(p["id"])
            if "status" in p:
                _expect(isinstance(p["status"], str), "project status is not a string")
        state["projects"] = data["projects"]
        return f"{len(data['projects'])} projects"
    await check("list_projects returns ids and names", projects_shape)

    async def project_detail():
        projects = state.get("projects") or []
        if not projects:
            raise _Skip("no projects to inspect")
        sampled = 0
        for p in projects[:3]:
            data = await c.call("get_project", id=p["id"])
            _expect(data.get("id") == p["id"], "get_project returned another id")
            _expect(data.get("name") == p["name"], "get_project returned another project name")
            if "summary" in data:
                _expect(isinstance(data["summary"], str), "project summary is not a string")
            counts = {}
            for field, cap in (("reference_documents", MAX_REFERENCE_DOCUMENTS), ("past_minutes", MAX_PAST_MINUTES)):
                ids = data.get(field)
                _string_list(ids, field)
                _expect(len(ids) <= cap, f"{field} exceeded its limit")
                total_key = f"{field}_total"
                if total_key in data:
                    total = data[total_key]
                    _expect(type(total) is int and total >= len(ids), f"{total_key} is below the returned count or invalid")
                    counts[field] = total > len(ids)
                dates = []
                for doc_id in ids[:3]:
                    doc = await c.document(doc_id)
                    if field == "past_minutes" and "date" in doc:
                        dates.append(doc["date"])
                    sampled += 1
                _expect(dates == sorted(dates, reverse=True), "past_minutes is not newest first")
            if "truncated" in data:
                truncated = data["truncated"]
                _expect(type(truncated) is bool, "truncated must be a boolean")
                if any(counts.values()) or len(counts) == 2:
                    _expect(truncated == any(counts.values()), "truncated disagrees with project totals")
        return f"{sampled} referenced documents resolved"
    await check("get_project lists resolvable documents", project_detail)

    async def unknown_ids():
        _expect(await c.call_error("get_document", id=f"no-such-document-{uuid.uuid4().hex}"),
                "get_document on an unknown id did not return an error")
        _expect(await c.call_error("get_project", id=f"no-such-project-{uuid.uuid4().hex}"),
                "get_project on an unknown id did not return an error")
        _expect(await c.call_error("search", query="meeting", project_id=f"no-such-project-{uuid.uuid4().hex}"),
                "search accepted an unknown project id")
    await check("unknown ids are tool errors", unknown_ids)

    async def invalid_search():
        _expect(await c.call_error("search", query=" "), "a blank query was accepted")
        _expect(await c.call_error("search", query="meeting", limit=-1), "a negative search limit was accepted")
    await check("invalid search input is a tool error", invalid_search)

    def probe_query() -> str:
        names = [p["name"] for p in state.get("projects") or []]
        return names[0] if names else "meeting"

    async def search_shape():
        query = probe_query()
        data = await c.call("search", query=query, limit=5)
        hits = data.get("hits")
        _expect(isinstance(hits, list), "hits is not a list")
        _expect(len(hits) <= 5, "search exceeded its limit")
        if not hits and not state.get("projects"):
            raise _Skip("no projects or matching documents for the probe")
        _expect(bool(hits), "the fixture needs a document searchable by its first project name")
        scores = []
        for h in hits:
            _string(h.get("id"), "hit id")
            _string(h.get("title"), "hit title")
            _expect(isinstance(h.get("snippet"), str), "hit without snippet")
            if "source" in h:
                _expect(isinstance(h["source"], str), "hit source is not a string")
            if "project_id" in h:
                _string(h["project_id"], "hit project id")
            score = h.get("score")
            _expect(type(score) in (int, float) and math.isfinite(score), "hit score must be a finite number")
            _expect(len(h["snippet"]) <= MAX_SNIPPET_CHARS, "snippet longer than the spec limit")
            scores.append(score)
            await c.document(h["id"])
        _expect(scores == sorted(scores, reverse=True), "hits are not sorted by score")
        state["query"] = query
        return f"{len(hits)} hits for {query!r}"
    await check("search returns resolvable, sorted hits", search_shape)

    async def search_groups():
        if "per_group" not in (tools["search"].inputSchema.get("properties") or {}):
            raise _Skip("per_group not offered")
        q = state.get("query") or probe_query()
        data = await c.call("search", query=q, limit=MAX_SEARCH_LIMIT, per_group=1)
        hits = data.get("hits")
        _expect(isinstance(hits, list) and len(hits) <= MAX_SEARCH_LIMIT, "grouped search exceeded its limit")
        groups = [h.get("group") or "" for h in hits]
        _expect(all(isinstance(g, str) for g in groups), "hit group is not a string")
        _expect(len(groups) == len(set(groups)), "per_group=1 returned two hits of one group")
        scores = [h.get("score") for h in hits]
        _expect(scores == sorted(scores, reverse=True), "grouped hits are not sorted by score")
        for h in hits:
            await c.document(h["id"])
        _expect(await c.call_error("search", query=q, per_group=0), "per_group=0 was accepted")
        return f"{len(hits)} groups"
    await check("grouped search keeps the per-group cap", search_groups)

    async def search_limits():
        q = state.get("query") or probe_query()
        zero = await c.call("search", query=q, limit=0)
        _expect(zero.get("hits") == [], "limit=0 did not return an empty hits list")
        one = await c.call("search", query=q, limit=1)
        _expect(len(one["hits"]) <= 1, "limit=1 returned more than one hit")
        many = await c.call("search", query=q, limit=MAX_SEARCH_LIMIT + 100)
        _expect(len(many["hits"]) <= MAX_SEARCH_LIMIT, "search exceeded MAX_SEARCH_LIMIT")
        projects = state.get("projects") or []
        if projects:
            project_id = projects[0]["id"]
            scoped = await c.call("search", query=q, limit=5, project_id=project_id)
            _expect(isinstance(scoped.get("hits"), list) and len(scoped["hits"]) <= 5,
                    "project search exceeded its limit or did not return hits")
            _expect(all(hit.get("project_id", project_id) == project_id for hit in scoped["hits"]),
                    "project search returned a hit for another project")
    await check("search respects limit", search_limits)

    async def search_nothing():
        data = await c.call("search", query=f"zqxj{uuid.uuid4().hex}", limit=5)
        _expect(data.get("hits") == [], "a nonsense query returned hits")
    await check("a query with no match returns no hits (not an error)", search_nothing)

    async def search_stable():
        q = state.get("query") or probe_query()
        a = [h["id"] for h in (await c.call("search", query=q, limit=10))["hits"]]
        b = [h["id"] for h in (await c.call("search", query=q, limit=10))["hits"]]
        _expect(a == b, "the same query returned a different order")
    await check("search is deterministic", search_stable)

    async def hangul_search():
        names = [p["name"] for p in state.get("projects") or []]
        runs = [m.group(0) for n in names for m in _HANGUL_RUN.finditer(n)]
        if not runs:
            raise _Skip("no Korean project names")
        word = max(runs, key=len)
        data = await c.call("search", query=f"{word}에서", limit=10)   # with a particle attached
        _expect(data["hits"], f"no hits for {word!r} with a particle attached")
        return f"found {len(data['hits'])} hits for {word}에서"
    await check("Korean words match with particles attached", hangul_search)

    if "find_context_by_date" in tools:
        async def context_by_date():
            monday = date(2026, 1, 5)
            data = await c.call("find_context_by_date", date=monday.isoformat())
            _expect(isinstance(data.get("documents"), list), "documents is not a list")
            for entry in data["documents"]:
                _string(entry.get("id"), "context document id")
                _string(entry.get("title"), "context document title")
                day = _date(entry.get("date"))
                _expect(0 <= (day - monday).days < 7, "context document is outside the requested week")
                if "kind" in entry:
                    _string(entry["kind"], "context document kind")
            for entry in data["documents"][:3]:
                await c.document(entry["id"])
            filtered = await c.call("find_context_by_date", date=monday.isoformat(), kind="minutes")
            _expect(isinstance(filtered.get("documents"), list), "filtered documents is not a list")
            _expect(all(entry.get("kind", "minutes") == "minutes" for entry in filtered["documents"]),
                    "date context did not honor the kind filter")
            _expect({entry["id"] for entry in data["documents"] if entry.get("kind") == "minutes"}
                    <= {entry["id"] for entry in filtered["documents"]},
                    "date context dropped minutes when filtering")
            _expect(await c.call_error("find_context_by_date", date="2026-13-45"), "an invalid date was accepted")
            boundary = await c.call("find_context_by_date", date="9999-12-31")
            _expect(isinstance(boundary.get("documents"), list), "date context did not handle the last calendar week")
        await check("find_context_by_date returns dated documents", context_by_date)
    else:
        checks.append(Check("find_context_by_date returns dated documents", "skip", "tool not offered"))

    if "vocabulary" in tools:
        async def vocab_shape():
            data = await c.call("vocabulary", limit=50, include_misheard=True)
            entries = data.get("entries")
            _expect(isinstance(entries, list), "entries is not a list")
            _expect(len(entries) <= 50, "vocabulary exceeded its limit")
            for e in entries:
                _string(e.get("canonical"), "canonical spelling")
                _expect(e.get("kind") in _VOCAB_KINDS, f"entry with unknown kind: {e.get('kind')}")
                for field in ("aliases", "misheard", "project_ids"):
                    if field in e:
                        _string_list(e[field], field)
            plain = await c.call("vocabulary", limit=50, include_misheard=False)
            _expect(isinstance(plain.get("entries"), list) and len(plain["entries"]) <= 50,
                    "vocabulary without misheard exceeded its limit or did not return entries")
            _expect(all(not e.get("misheard") for e in plain["entries"]), "misheard returned without include_misheard")
            zero = await c.call("vocabulary", limit=0)
            _expect(zero.get("entries") == [], "limit=0 did not return an empty entries list")
            _expect(await c.call_error("vocabulary", limit=-1), "a negative vocabulary limit was accepted")
            _expect(await c.call_error("vocabulary", project_id=f"no-such-project-{uuid.uuid4().hex}"),
                    "vocabulary accepted an unknown project id")
            return f"{len(entries)} entries"
        await check("vocabulary entries are well-formed", vocab_shape)
    else:
        checks.append(Check("vocabulary entries are well-formed", "skip", "tool not offered"))

    marker = f"conformance-{uuid.uuid4().hex[:12]}"
    if allow_write and "vocabulary_learn" in tools:
        async def learn_roundtrip():
            canonical = f"Testterm {marker}"
            misheard = f"test-term {marker}"
            res = await c.call("vocabulary_learn", entries=[
                {"canonical": canonical, "kind": "term", "misheard": [misheard]},
                {"canonical": "Invalid test term", "kind": "spaceship"},
            ])
            _expect(type(res.get("accepted")) is int and res["accepted"] == 1,
                    "vocabulary_learn did not accept exactly one entry")
            rejected = res.get("rejected")
            _expect(isinstance(rejected, list) and len(rejected) == 1, "expected one rejected entry")
            _expect(rejected[0].get("canonical") == "Invalid test term", "vocabulary_learn rejected another entry")
            _string(rejected[0].get("reason"), "vocabulary rejection reason")
            if "vocabulary" not in tools:
                return "acceptance and rejection verified (read tool not offered)"
            data = await c.call("vocabulary", limit=100000, include_misheard=True)
            found = [e for e in data["entries"] if e["canonical"] == canonical]
            _expect(any(misheard in e.get("misheard", []) for e in found), "learned entry not returned")
        await check("vocabulary_learn round-trips", learn_roundtrip)
    else:
        checks.append(Check("vocabulary_learn round-trips", "skip",
                            "needs --allow-write" if "vocabulary_learn" in tools else "tool not offered"))

    if allow_write and "publish_minutes" in tools:
        async def publish_roundtrip():
            title = f"Conformance check {marker}"
            content = f"# Conformance check\n\nDecision recorded under {marker}.\n"
            _expect(await c.call_error("publish_minutes", title=title, content=content, date="2026-13-45"),
                    "publish accepted an invalid date")
            projects = state.get("projects") or []
            project_id = projects[0]["id"] if projects else None
            res = await c.call("publish_minutes", title=title, content=content, date="2026-01-05",
                               project_id=project_id)
            doc_id = res.get("id")
            _string(doc_id, "published document id")
            doc = await c.document(doc_id)
            _expect(marker in doc["content"], "published content not returned by get_document")
            hits = (await c.call("search", query=marker, limit=5, project_id=project_id))["hits"]
            _expect(any(h["id"] == doc_id for h in hits), "published minutes not found by search")
        await check("publish_minutes round-trips", publish_roundtrip)
    else:
        checks.append(Check("publish_minutes round-trips", "skip",
                            "needs --allow-write" if "publish_minutes" in tools else "tool not offered"))
    return checks


async def run_against_command(command: list[str], allow_write: bool = False) -> list[Check]:
    env: dict[str, str] | None = None
    pythonpath = os.environ.get("PYTHONPATH")
    if pythonpath:
        env = {"PYTHONPATH": pythonpath}
    params = StdioServerParameters(command=command[0], args=command[1:], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await run_checks(session, allow_write=allow_write)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m realminute_connect.conformance")
    ap.add_argument("--allow-write", action="store_true", help="also test vocabulary_learn and publish_minutes")
    ap.add_argument("command", nargs=argparse.REMAINDER, help="-- <server command> [args ...]")
    args = ap.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        ap.error("give the server command after --")
    checks = asyncio.run(run_against_command(command, allow_write=args.allow_write))
    width = max(len(ch.name) for ch in checks)
    for ch in checks:
        print(f"{ch.status.upper():4}  {ch.name.ljust(width)}  {ch.detail}")
    failed = [ch for ch in checks if ch.status == "fail"]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed or skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
