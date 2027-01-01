from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from . import fileio

STARTUP_TIMEOUT_SECONDS = 10.0
CALL_TIMEOUT_SECONDS = 35.0
MAX_HITS = 4
MAX_GROUPS = 6
HITS_PER_GROUP = 2
GROUPED_SEARCH_LIMIT = 50  # the exchange spec's ceiling
MAX_GROUP_CHARS = 80
MAX_QUERY_CHARS = 200
READ_TOOLS = frozenset({"search", "open_document", "find_by_date"})
WRITE_TOOLS = frozenset({"publish_minutes", "vocabulary_learn"})
CONNECTION_FAILED_MESSAGE = "연결 실패"
SERVER_NAME = "realminute"
_BOOTSTRAP = ("import sys; sys.path.append(sys.argv.pop(1)); "
              "from realminute.source_tools import main; sys.exit(main())")

# The connector names a code only: a sentence of its own could carry a document name or an instruction.
SEARCH_WARNINGS = {
    "indexing": "뜻 검색 색인을 만드는 중이라 단어 검색으로 찾았습니다.",
    "semantic_unavailable": "뜻 검색을 지금 쓸 수 없어 단어 검색으로 찾았습니다.",
    "source_unreachable": "자료 폴더를 열 수 없어 이번 검색에 사용하지 않았습니다. 설정에서 폴더를 다시 골라 주세요.",
}

_PLACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

class UpstreamError(RuntimeError):
    pass


@dataclass(frozen=True)
class Ticket:
    place: str
    expires_at: float
    command: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class RunStats:
    search_count: int = 0
    documents_seen: set[str] = field(default_factory=set)
    connection_failed: bool = False
    warnings: set[str] = field(default_factory=set)


class UpstreamSource(Protocol):
    @property
    def supports_find_by_date(self) -> bool: ...

    async def search(self, query: str, limit: int = MAX_HITS,
                     per_group: int | None = None) -> list[dict[str, Any]]: ...

    async def get_document(self, doc_id: str) -> dict[str, Any]: ...

    async def find_context_by_date(self, date: str) -> list[dict[str, Any]]: ...


def warning_codes(payload: dict[str, Any]) -> list[str]:
    code = payload.get("warning")
    return [code] if isinstance(code, str) and code in SEARCH_WARNINGS else []


def validate_place(place: str) -> str:
    if not isinstance(place, str) or not _PLACE_RE.match(place) or ".." in place:
        raise ValueError("invalid place")
    return place


def validate_command(command: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    if (
        not isinstance(command, (list, tuple))
        or not command
        or not all(isinstance(arg, str) and arg for arg in command)
        or not Path(command[0]).is_absolute()
    ):
        raise ValueError("absolute command required")
    return tuple(command)


def _validate_env(env: dict[str, str] | None) -> dict[str, str]:
    if env is None:
        return {}
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise ValueError("invalid env")
    service_file = env.get("PGSERVICEFILE")
    if service_file and not Path(service_file).is_absolute():
        raise ValueError("absolute service file required")
    return dict(env)


def server_command(ticket_path: Path) -> list[str]:
    source = str(Path(__file__).resolve().parents[1])
    return [sys.executable, "-I", "-c", _BOOTSTRAP, source, "--ticket", str(ticket_path)]


def stats_path(ticket_path: Path) -> Path:
    return Path(ticket_path).with_suffix(".stats")


def load_live_ticket(ticket_path: Path, *, now: Callable[[], float] = time.time) -> Ticket | None:
    from .reference_consent import ticket_is_authorized

    path = Path(ticket_path)
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        place = validate_place(raw.get("place", ""))
        command = validate_command(raw.get("command", []))
        env = _validate_env(raw.get("env"))
        expires_at = float(raw["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if float(now()) >= expires_at or not ticket_is_authorized(path.parent.parent, raw):
        return None
    return Ticket(place=place, expires_at=expires_at, command=command, env=env)


def _unwrap_tool_result(result: Any) -> dict[str, Any]:
    from mcp import types

    if result is None or result.isError:
        raise UpstreamError("upstream tool error")
    payload = result.structuredContent
    if payload is None and len(result.content) == 1 and isinstance(result.content[0], types.TextContent):
        try:
            payload = json.loads(result.content[0].text)
        except json.JSONDecodeError as exc:
            raise UpstreamError("invalid upstream json") from exc
    if isinstance(payload, dict) and set(payload) == {"result"}:
        payload = payload["result"]
    if not isinstance(payload, dict):
        raise UpstreamError("invalid upstream payload")
    return payload


class McpUpstreamClient:
    def __init__(
        self,
        command: tuple[str, ...] | list[str],
        *,
        env: dict[str, str] | None = None,
        startup_timeout: float = STARTUP_TIMEOUT_SECONDS,
        call_timeout: float = CALL_TIMEOUT_SECONDS,
    ):
        self.command = list(validate_command(command))
        self.env = _validate_env(env)
        self.startup_timeout = startup_timeout
        self.call_timeout = call_timeout
        self._stack: AsyncExitStack | None = None
        self._session: Any = None
        self._supports_find_by_date = False
        self._supports_groups = False
        self.last_warnings: list[str] = []

    @property
    def supports_groups(self) -> bool:
        return self._supports_groups

    @property
    def supports_find_by_date(self) -> bool:
        return self._supports_find_by_date

    async def __aenter__(self) -> "McpUpstreamClient":
        from anyio import fail_after
        from mcp import ClientSession, StdioServerParameters, types
        from mcp.client.stdio import stdio_client

        command = list(self.command)
        if sys.platform == "linux":
            guard = Path(__file__).with_name("mcp_stdio_guard.py").resolve()
            command = [sys.executable, "-I", str(guard), *command]
        params = StdioServerParameters(command=command[0], args=command[1:], env=self.env or None)
        self._stack = AsyncExitStack()
        try:
            errlog = subprocess.DEVNULL
            read, write = await self._stack.enter_async_context(stdio_client(params, errlog=errlog))
            session = await self._stack.enter_async_context(ClientSession(read, write))
            with fail_after(self.startup_timeout):
                await session.initialize()
                page = await session.list_tools()
                listed = list(page.tools)
                while page.nextCursor and not WRITE_TOOLS.intersection(tool.name for tool in listed):
                    page = await session.list_tools(params=types.PaginatedRequestParams(cursor=page.nextCursor))
                    listed.extend(page.tools)
                tools = {tool.name for tool in listed}
            if "search" not in tools or "get_document" not in tools or tools.intersection(WRITE_TOOLS):
                raise UpstreamError("read-only search and get_document required")
            self._session = session
            self._supports_find_by_date = "find_context_by_date" in tools
            self._supports_groups = any(
                tool.name == "search" and "per_group" in (tool.inputSchema.get("properties") or {})
                for tool in listed)
            return self
        except BaseException as exc:
            await self._stack.aclose()
            self._stack = None
            self._session = None
            if isinstance(exc, UpstreamError):
                raise
            raise UpstreamError("upstream startup failed") from exc

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None
            self._session = None

    async def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from anyio import fail_after

        if self._session is None:
            raise UpstreamError("upstream not connected")
        try:
            with fail_after(self.call_timeout):
                result = await self._session.call_tool(name, arguments)
            return _unwrap_tool_result(result)
        except UpstreamError:
            raise
        except Exception as exc:
            raise UpstreamError("upstream call failed") from exc

    async def search(self, query: str, limit: int = MAX_HITS,
                     per_group: int | None = None) -> list[dict[str, Any]]:
        arguments: dict[str, Any] = {"query": query, "limit": limit}
        if per_group is not None:
            arguments["per_group"] = per_group
        payload = await self._call("search", arguments)
        self.last_warnings = warning_codes(payload)
        hits = payload.get("hits")
        if not isinstance(hits, list):
            raise UpstreamError("invalid search response")
        return [hit for hit in hits[:limit] if isinstance(hit, dict)]

    async def get_document(self, doc_id: str) -> dict[str, Any]:
        payload = await self._call("get_document", {"id": doc_id})
        if not isinstance(payload.get("content"), str):
            raise UpstreamError("invalid document response")
        return payload

    async def find_context_by_date(self, date: str) -> list[dict[str, Any]]:
        payload = await self._call("find_context_by_date", {"date": date})
        self.last_warnings = warning_codes(payload)
        docs = payload.get("documents")
        if not isinstance(docs, list):
            raise UpstreamError("invalid date context response")
        return [doc for doc in docs if isinstance(doc, dict)]


def _group_name(hit: dict[str, Any]) -> str:
    return str(hit.get("group") or "")[:MAX_GROUP_CHARS]


def _best_groups(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    taken: dict[str, int] = {}
    kept: list[int] = []
    for index, hit in enumerate(hits):
        name = _group_name(hit)
        if (name not in taken and len(taken) >= MAX_GROUPS) or taken.get(name, 0) >= HITS_PER_GROUP:
            continue
        taken[name] = taken.get(name, 0) + 1
        kept.append(index)
    spare = [index for index in range(len(hits)) if index not in kept]
    kept += spare[:max(0, MAX_HITS - len(kept))]
    return [hits[index] for index in sorted(kept)]


def _document_id(entry: dict[str, Any]) -> str:
    doc_id = entry.get("id")
    if not isinstance(doc_id, str) or not doc_id:
        raise UpstreamError("missing document id")
    return doc_id


class SourceToolSession:
    def __init__(
        self,
        ticket_path: Path,
        *,
        upstream: UpstreamSource | None,
        now: Callable[[], float] = time.time,
    ):
        self.ticket_path = Path(ticket_path)
        self.upstream = upstream
        self.now = now
        self.handle_to_doc: dict[str, str] = {}
        self.doc_to_handle: dict[str, str] = {}
        self.stats = RunStats()

    def _register_handle(self, doc_id: str) -> str:
        existing = self.doc_to_handle.get(doc_id)
        if existing is not None:
            return existing
        handle = f"doc-{len(self.handle_to_doc) + 1}"
        self.handle_to_doc[handle] = doc_id
        self.doc_to_handle[doc_id] = handle
        return handle

    async def _fetch_documents(self, op: str, kwargs: dict[str, Any]) -> list[dict[str, Any]]:
        assert self.upstream is not None
        if op == "search":
            query = str(kwargs.get("query", "")).strip()[:MAX_QUERY_CHARS]
            self.stats.search_count += 1
            grouped = getattr(self.upstream, "supports_groups", False)
            if grouped:
                hits = _best_groups(await self.upstream.search(
                    query, limit=GROUPED_SEARCH_LIMIT, per_group=MAX_HITS))
            else:
                hits = (await self.upstream.search(query, limit=MAX_HITS))[:MAX_HITS]
            return [{
                "id": _document_id(hit),
                "title": str(hit.get("title") or ""),
                "snippet": str(hit.get("snippet") or ""),
                **({"group": _group_name(hit)} if grouped and _group_name(hit) else {}),
            } for hit in hits]

        if op == "open_document":
            doc_id = self.handle_to_doc[str(kwargs.get("handle", ""))]
            doc = await self.upstream.get_document(doc_id)
            return [{
                "id": doc_id,
                "title": str(doc.get("title") or ""),
                "date": str(doc.get("date") or ""),
                "content": doc["content"],
            }]

        if op == "find_by_date":
            date = str(kwargs.get("date", "")).strip()[:32]
            self.stats.search_count += 1
            return [{
                "id": _document_id(entry),
                "title": str(entry.get("title") or ""),
                "date": str(entry.get("date") or date),
            } for entry in await self.upstream.find_context_by_date(date)]

        return []

    def _save_stats(self) -> None:
        payload = {"searches": self.stats.search_count, "documents": len(self.stats.documents_seen),
                   "connection_failed": self.stats.connection_failed}
        if self.stats.warnings:
            payload["warnings"] = sorted(self.stats.warnings)
        try:
            fileio.atomic_write_bytes(stats_path(self.ticket_path), json.dumps(payload).encode("utf-8"),
                                      refuse_symlink=True)
        except (OSError, ValueError):
            pass

    async def call(self, op: str, **kwargs: Any) -> dict[str, Any]:
        result = await self._answer(op, **kwargs)
        if result.get("reason") != "ticket_inactive":
            self._save_stats()
        return result

    async def _answer(self, op: str, **kwargs: Any) -> dict[str, Any]:
        if load_live_ticket(self.ticket_path, now=self.now) is None:
            return {"status": "denied", "reason": "ticket_inactive"}
        if op not in READ_TOOLS:
            return {"status": "denied", "reason": "tool_not_allowed"}
        if op == "open_document":
            handle = kwargs.get("handle")
            if not isinstance(handle, str) or handle not in self.handle_to_doc:
                return {"status": "denied", "reason": "unknown_handle"}
        if self.upstream is None:
            self.stats.connection_failed = True
            return {"status": "connection_failed", "error": CONNECTION_FAILED_MESSAGE}
        if op == "find_by_date" and not self.upstream.supports_find_by_date:
            return {"status": "denied", "reason": "unsupported"}

        warnings: list[str] = []
        try:
            docs: list[dict[str, Any]] | None = await self._fetch_documents(op, kwargs)
            if op in ("search", "find_by_date"):
                warnings = list(getattr(self.upstream, "last_warnings", ()))
        except (UpstreamError, TimeoutError, OSError):
            self.stats.connection_failed = True
            docs = None

        results = [
            {"handle": self._register_handle(doc["id"]), **{k: v for k, v in doc.items() if k != "id"}}
            for doc in docs or []
        ]

        if load_live_ticket(self.ticket_path, now=self.now) is None:
            return {"status": "denied", "reason": "ticket_inactive"}
        if docs is None:
            return {"status": "connection_failed", "error": CONNECTION_FAILED_MESSAGE}
        self.stats.documents_seen.update(doc["id"] for doc in docs)
        self.stats.warnings.update(warnings)
        said = {"warnings": [SEARCH_WARNINGS[code] for code in warnings]} if warnings else {}
        return {"status": "ok", "results": results, **said}


def build_mcp_server(session: SourceToolSession) -> Any:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    server = FastMCP("realminute-source-tools", log_level="WARNING")
    reading = ToolAnnotations(readOnlyHint=True)

    hits = (f"up to {MAX_GROUPS * HITS_PER_GROUP} hits (the {MAX_GROUPS} best-matching folders, "
            f"{HITS_PER_GROUP} from each, or {MAX_HITS} in all when fewer folders match)"
            if getattr(session.upstream, "supports_groups", False) else f"up to {MAX_HITS} hits")

    @server.tool(annotations=reading,
                 description=f"Search reference documents. Returns {hits} with opaque handles, titles and snippets.")
    async def search(query: str) -> dict[str, Any]:
        return await session.call("search", query=query)

    @server.tool(annotations=reading, description="Read the whole document for a handle returned in this run.")
    async def open_document(handle: str) -> dict[str, Any]:
        return await session.call("open_document", handle=handle)

    if session.upstream is not None and session.upstream.supports_find_by_date:
        @server.tool(annotations=reading, description="Find reference documents for the week of a date (YYYY-MM-DD).")
        async def find_by_date(date: str) -> dict[str, Any]:
            return await session.call("find_by_date", date=date)

    return server


async def serve_stdio(ticket_path: Path) -> int:
    ticket = load_live_ticket(ticket_path)
    async with AsyncExitStack() as stack:
        upstream: McpUpstreamClient | None = None
        if ticket is not None:
            try:
                upstream = await stack.enter_async_context(
                    McpUpstreamClient(ticket.command, env=ticket.env)
                )
            except UpstreamError:
                upstream = None
        session = SourceToolSession(ticket_path, upstream=upstream)
        server = build_mcp_server(session)
        await server.run_stdio_async()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="realminute-source-tools")
    parser.add_argument("--ticket", required=True)
    args = parser.parse_args(argv)
    return asyncio.run(serve_stdio(Path(args.ticket)))


if __name__ == "__main__":
    raise SystemExit(main())
