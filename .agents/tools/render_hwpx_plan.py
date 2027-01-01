"""Generic render planning helpers for Markdown-to-HWPX template rendering.

This module stops short of editing HWPX XML. It turns Markdown and a template
inventory into an explicit plan that a renderer can execute deterministically.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any


from render_hwpx_template import (
    is_table_start,
    normalize_text,
    parse_table_block,
    strip_inline_markdown,
)


@dataclass
class MarkdownBlock:
    id: int
    kind: str
    text: str = ""
    level: int | None = None
    list_depth: int = 0
    headers: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    table_merges: list[dict[str, int]] = field(default_factory=list)
    image_src: str = ""


@dataclass
class TextTarget:
    source_block: int
    transforms: list[str] = field(default_factory=lambda: ["preserve"])


@dataclass
class RenderStep:
    source_block: int
    kind: str
    prototype: str
    text: str = ""
    transforms: list[str] = field(default_factory=lambda: ["preserve"])
    table_headers: list[str] = field(default_factory=list)
    table_rows: list[list[str]] = field(default_factory=list)
    table_merges: list[dict[str, int]] = field(default_factory=list)
    page_break: bool = False
    prototype_id: str = ""
    caption_text: str = ""
    caption_side: str = ""
    image_src: str = ""


@dataclass
class BlockingIssue:
    severity: str
    source: str
    problem: str
    details: str
    suggested_user_actions: list[str]


@dataclass
class RenderPlan:
    status: str
    title: TextTarget | None
    subtitle: TextTarget | None
    steps: list[RenderStep]
    blocking_issues: list[BlockingIssue] = field(default_factory=list)
    warnings: list[BlockingIssue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


def parse_markdown_blocks(markdown: str) -> list[MarkdownBlock]:
    lines = markdown.splitlines()
    blocks: list[MarkdownBlock] = []
    index = 0

    def next_id() -> int:
        return len(blocks)

    def parse_merge(item: str) -> dict[str, int]:
        match = re.fullmatch(
            r"\{\s*row\s*:\s*(\d+)\s*,\s*col\s*:\s*(\d+)\s*,\s*rowspan\s*:\s*(\d+)\s*,\s*colspan\s*:\s*(\d+)\s*\}",
            item.strip(),
        )
        if not match:
            raise ValueError(f"invalid table merge declaration: {item}")
        row, col, rowspan, colspan = (int(value) for value in match.groups())
        if rowspan < 1 or colspan < 1:
            raise ValueError(f"table merge spans must be positive: {item}")
        return {"row": row, "col": col, "rowspan": rowspan, "colspan": colspan}

    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or stripped == "---":
            index += 1
            continue

        if stripped == ":::hwpx-table":
            end = next((cursor for cursor in range(index + 1, len(lines)) if lines[cursor].strip() == ":::"), None)
            if end is None:
                raise ValueError("hwpx-table block has no closing :::")
            table_start = next((cursor for cursor in range(index + 1, end) if is_table_start(lines, cursor)), None)
            if table_start is None:
                raise ValueError("hwpx-table block has no Markdown table")
            table, _ = parse_table_block(lines, table_start)
            merge_start = next((cursor for cursor in range(table_start, end) if lines[cursor].strip() == "merge:"), None)
            merges = []
            if merge_start is not None:
                merges = [parse_merge(lines[cursor].strip()[1:].strip()) for cursor in range(merge_start + 1, end) if lines[cursor].strip().startswith("-")]
            blocks.append(MarkdownBlock(id=next_id(), kind="table", headers=table.headers, rows=table.rows, table_merges=merges))
            index = end + 1
            continue

        if is_table_start(lines, index):
            table, index = parse_table_block(lines, index)
            blocks.append(
                MarkdownBlock(
                    id=next_id(),
                    kind="table",
                    headers=table.headers,
                    rows=table.rows,
                )
            )
            continue

        heading = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if heading:
            level = len(heading.group(1))
            blocks.append(
                MarkdownBlock(
                    id=next_id(),
                    kind="heading",
                    level=level,
                    text=strip_inline_markdown(heading.group(2)),
                )
            )
            index += 1
            continue

        image = re.match(r"^!\[([^]]*)\]\(([^)]+)\)$", stripped)
        if image:
            blocks.append(
                MarkdownBlock(
                    id=next_id(),
                    kind="image",
                    text=strip_inline_markdown(image.group(1)),
                    image_src=image.group(2).strip(),
                )
            )
            index += 1
            continue

        bullet = re.match(r"^(\s*)-\s+(.+)$", raw)
        if bullet:
            leading_spaces = len(bullet.group(1).replace("\t", "  "))
            blocks.append(
                MarkdownBlock(
                    id=next_id(),
                    kind="list_item",
                    text=strip_inline_markdown(bullet.group(2)),
                    list_depth=max(0, leading_spaces // 2),
                )
            )
            index += 1
            continue

        blocks.append(MarkdownBlock(id=next_id(), kind="paragraph", text=strip_inline_markdown(stripped)))
        index += 1

    return blocks


def apply_text_transforms(text: str, transforms: list[str]) -> str:
    result = text
    for transform in transforms:
        if transform == "preserve":
            continue
        if transform == "strip_numbering":
            result = re.sub(
                r"^\s*(?:제\s*\d+\s*[장절관항]|\(\d+\)|\d+\)|\d+(?:\.\d+)*\.?|[가-힣]\.|[가-힣]\))\s+",
                "",
                result,
            )
        elif transform == "strip_bullet_marker":
            result = re.sub(r"^\s*(?:[-*•·ㅇ○□■▶])\s*", "", result)
        elif transform == "strip_markdown_emphasis":
            result = strip_inline_markdown(result)
        elif transform == "normalize_whitespace":
            result = normalize_text(result)
        elif transform == "blank":
            result = ""
        else:
            raise ValueError(f"unsupported text transform: {transform}")
    return normalize_text(result)


def subtitle_transforms(text: str) -> list[str]:
    if re.match(r"^\s*-\S", text):
        return ["strip_bullet_marker", "normalize_whitespace"]
    if re.match(r"^\s*(?:\d+\.|[가-힣]\.|\(\d+\))\s+", text):
        return ["strip_numbering", "normalize_whitespace"]
    return ["preserve"]


def render_step_text(block: MarkdownBlock) -> str:
    if block.kind == "list_item" and re.match(r"^[^:：]+[:：]\s*$", block.text):
        return re.sub(r"[:：]\s*$", "", block.text)
    return block.text


_CAPTION_RE = re.compile(
    r"^\s*(?:"
    r"[〈〔<\[（(]\s*(?:표|그림|Table|Figure)\s*\d+\s*[-–.]\s*\d+"
    # 괄호 없는 「표 N-M. 제목」 꼴.
    r"|(?:표|그림|Table|Figure)\s*\d+\s*[-–]\s*\d+\s*[.．](?:\s|$)"
    r")"
)


def is_caption_text(text: str) -> bool:
    """True for table/figure caption or figure-placeholder lines (〈표 N-M〉·표 N-M.·〈그림 N-M〉·[그림 N-M 위치])."""
    return bool(_CAPTION_RE.match(text or ""))


def is_figure_placeholder(text: str) -> bool:
    """True for figure-placeholder lines only (caption pattern + '위치'): 〈그림 N-M 위치〉·[그림 N-M 위치]."""
    return is_caption_text(text) and "위치" in (text or "")


def make_issue(source: str, problem: str, details: str, actions: list[str]) -> BlockingIssue:
    return BlockingIssue(
        severity="fatal",
        source=source,
        problem=problem,
        details=details,
        suggested_user_actions=actions,
    )


def is_page_heading(block: MarkdownBlock, title_block_id: int | None) -> bool:
    if block.kind != "heading":
        return False
    if title_block_id is not None and block.id == title_block_id:
        return False
    return block.level == 1 or block.text.startswith("[붙임]")
