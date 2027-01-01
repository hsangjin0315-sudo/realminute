"""Turn an adapter into an MCP server, and the `realminute-connect` command.

    realminute-connect markdown <folder> [--read-only]     serve a Markdown folder over stdio
    realminute-connect convert <folder> <copy folder>      Markdown copies of HWP, HWPX, PDF and DOCX files
"""
from __future__ import annotations

import argparse
import inspect
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from .adapter import InvalidInput, NotFound
from .spec import OPTIONAL_TOOLS, REQUIRED_TOOLS, SPEC_VERSION, TOOL_DESCRIPTIONS


def _call(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except (NotFound, InvalidInput) as exc:
        raise ToolError(str(exc)) from None


def build_server(adapter: Any, name: str = "realminute-connect", *, selected_folder: bool = False) -> FastMCP:
    """Register one MCP tool per spec operation the adapter implements."""
    missing = [t for t in REQUIRED_TOOLS if not callable(getattr(adapter, t, None))]
    if missing:
        raise TypeError(f"adapter is missing required operations: {', '.join(missing)}")
    mcp = FastMCP(name, instructions=f"RealMinute exchange spec v{SPEC_VERSION}. "
                                     "Document ids are opaque; resolve them with get_document.",
                  log_level="WARNING")
    has = {t: callable(getattr(adapter, t, None)) for t in OPTIONAL_TOOLS}

    if "per_group" in inspect.signature(adapter.search).parameters:
        @mcp.tool(description=TOOL_DESCRIPTIONS["search"])
        def search(query: str, limit: int = 8, project_id: str | None = None,
                   per_group: int | None = None) -> dict[str, Any]:
            return _call(adapter.search, query, limit=limit, project_id=project_id, per_group=per_group)
    else:
        @mcp.tool(description=TOOL_DESCRIPTIONS["search"])
        def search(query: str, limit: int = 8, project_id: str | None = None) -> dict[str, Any]:
            return _call(adapter.search, query, limit=limit, project_id=project_id)

    @mcp.tool(description=TOOL_DESCRIPTIONS["get_document"])
    def get_document(id: str) -> dict[str, Any]:
        return _call(adapter.get_document, id)

    @mcp.tool(description=TOOL_DESCRIPTIONS["list_projects"])
    def list_projects() -> dict[str, Any]:
        return _call(adapter.list_projects)

    @mcp.tool(description=TOOL_DESCRIPTIONS["get_project"])
    def get_project(id: str) -> dict[str, Any]:
        return _call(adapter.get_project, id)

    if has["find_context_by_date"]:
        @mcp.tool(description=TOOL_DESCRIPTIONS["find_context_by_date"])
        def find_context_by_date(date: str, kind: str | None = None) -> dict[str, Any]:
            return _call(adapter.find_context_by_date, date, kind=kind)

    if has["vocabulary"] and not selected_folder:
        @mcp.tool(description=TOOL_DESCRIPTIONS["vocabulary"])
        def vocabulary(project_id: str | None = None, limit: int = 500,
                       include_misheard: bool = False) -> dict[str, Any]:
            return _call(adapter.vocabulary, project_id=project_id, limit=limit, include_misheard=include_misheard)

    if has["vocabulary_learn"]:
        @mcp.tool(description=TOOL_DESCRIPTIONS["vocabulary_learn"])
        def vocabulary_learn(entries: list[dict[str, Any]], source: str = "learned") -> dict[str, Any]:
            return _call(adapter.vocabulary_learn, entries, source=source)

    if has["publish_minutes"]:
        @mcp.tool(description=TOOL_DESCRIPTIONS["publish_minutes"])
        def publish_minutes(title: str, content: str, date: str, project_id: str | None = None,
                            metadata: dict[str, Any] | None = None) -> dict[str, Any]:
            return _call(adapter.publish_minutes, title, content, date, project_id=project_id, metadata=metadata)

    return mcp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="realminute-connect", description="Serve a knowledge base over MCP (stdio).")
    sub = ap.add_subparsers(dest="adapter", required=True)
    md = sub.add_parser("markdown", help="a folder of Markdown files")
    md.add_argument("root")
    md.add_argument("--read-only", action="store_true", help="do not expose vocabulary_learn / publish_minutes")
    md.add_argument("--glossary-dir", default=None,
                    help="공유 용어집 폴더(기본: 회의록 엔진과 같은 위치)")
    md.add_argument("--index", default=None,
                    help="뜻 검색 색인과 모델 서버 접속 정보가 있는 폴더(앱이 만듭니다). 여기서는 읽기만 합니다")
    md.add_argument("--selected-folder", nargs=2, metavar=("SETTINGS", "SELECTION"))
    cv = sub.add_parser("convert", help="Markdown copies of a folder of documents (needs kordoc)")
    cv.add_argument("source", help="원본 폴더(읽기만 합니다)")
    cv.add_argument("copy", help="사본 폴더(앱 저장 폴더 안)")
    cv.add_argument("--app-data", action="append", default=[],
                    help="앱 저장 폴더. 녹음 폴더가 따로 있으면 그것까지 모두, 여러 번 적습니다"
                         "(REALMINUTE_DATA_DIR·MINUTES_RECORDINGS_DIR 도 씁니다)")
    cv.add_argument("--kordoc", default=os.environ.get("KORDOC_BIN", "kordoc"), help="kordoc 실행 파일이나 cli.js")
    pg = sub.add_parser("postgres", help="a read-only PostgreSQL reference schema")
    pg.add_argument("--service", required=True, help="name in the libpq connection service file")
    args = ap.parse_args(argv)

    if args.adapter == "convert":
        from .convert import run

        return run(args.source, args.copy, args.app_data, args.kordoc)
    if args.adapter == "markdown":
        from .adapters.markdown_folder import MarkdownFolderAdapter
        from .selected_folder import SelectedFolder
        semantic = None
        if args.index:
            from .semantic import LlamaServer, SemanticIndex, read_endpoint

            semantic = SemanticIndex(Path(args.index) / "index", LlamaServer(lambda: read_endpoint(args.index)))
        selected = None
        if args.selected_folder:
            settings, selection = args.selected_folder
            selected = SelectedFolder(Path(args.root), Path(settings), selection)
        adapter = MarkdownFolderAdapter(args.root, read_only=args.read_only,
                                        glossary_dir=args.glossary_dir, semantic=semantic, selection=selected)
    else:
        try:
            from .adapters.postgres import PostgresAdapter
        except ModuleNotFoundError as exc:
            if exc.name != "psycopg":
                raise
            pg.error("install realminute-connect with the postgres extra")
        adapter = PostgresAdapter(args.service)
    build_server(adapter, selected_folder=args.adapter == "markdown" and bool(args.selected_folder)).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
