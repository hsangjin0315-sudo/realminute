"""Small validators for profile-based HWPX rendering."""

from __future__ import annotations

import zipfile
from pathlib import Path
from xml.etree import ElementTree

from render_hwpx_plan import MarkdownBlock, RenderPlan, apply_text_transforms
from render_hwpx_template import HP, normalize_text, table_dimensions, top_level_paragraphs
from update_hwpx_preview_text import preview_from_sections, text_from_section
from verify_hwpx_template import verify_zip


def preview_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        return zf.read("Preview/PrvText.txt").decode("utf-8", errors="replace")


def _normalized_lines(text: str) -> list[str]:
    return [normalize_text(line) for line in text.splitlines() if normalize_text(line)]


def _paragraph_text(paragraph: ElementTree.Element) -> str:
    return normalize_text("".join(node.text or "" for node in paragraph.findall(f".//{HP}t")))


def _table_texts(tbl: ElementTree.Element) -> list[list[str]]:
    row_count, col_count = int(tbl.get("rowCnt", "0")), int(tbl.get("colCnt", "0"))
    rows = [[""] * col_count for _ in range(row_count)]
    for tr in tbl.findall(f"./{HP}tr"):
        for tc in tr.findall(f"./{HP}tc"):
            addr = tc.find(f"./{HP}cellAddr")
            if addr is None:
                continue
            row, col = int(addr.get("rowAddr", "-1")), int(addr.get("colAddr", "-1"))
            if 0 <= row < row_count and 0 <= col < col_count:
                rows[row][col] = normalize_text("".join(node.text or "" for node in tc.findall(f'.//{HP}t')))
    return rows


def _find_title_table_paragraph(paragraphs: list[ElementTree.Element]) -> ElementTree.Element | None:
    for paragraph in paragraphs:
        tbl = paragraph.find(f".//{HP}tbl")
        if tbl is None:
            continue
        rows, columns = table_dimensions(tbl)
        if rows == 1 and columns == 1 and len(paragraph.findall(f".//{HP}tbl//{HP}t")) >= 2:
            return paragraph
    return None


def _check_table_geometry(root: ElementTree.Element) -> list[str]:
    problems: list[str] = []
    for table_index, tbl in enumerate(root.findall(f".//{HP}tbl")):
        tr_nodes = tbl.findall(f"./{HP}tr")
        row_count = len(tr_nodes)
        if tbl.get("rowCnt") != str(row_count):
            problems.append(f"table rowCnt mismatch at table:{table_index}: attr={tbl.get('rowCnt')} actual={row_count}")
        try:
            col_count = int(tbl.get("colCnt", "0"))
        except ValueError:
            problems.append(f"invalid colCnt at table:{table_index}")
            continue
        covered: set[tuple[int, int]] = set()
        for row_index, tr in enumerate(tr_nodes):
            cells = tr.findall(f"./{HP}tc")
            for tc in cells:
                addr = tc.find(f"./{HP}cellAddr")
                if addr is None:
                    problems.append(f"missing cellAddr at table:{table_index} row={row_index}")
                    continue
                row, col = int(addr.get("rowAddr", "-1")), int(addr.get("colAddr", "-1"))
                span = tc.find(f"./{HP}cellSpan")
                rowspan = int(span.get("rowSpan", "1")) if span is not None else 1
                colspan = int(span.get("colSpan", "1")) if span is not None else 1
                coordinates = {(r, c) for r in range(row, row + rowspan) for c in range(col, col + colspan)}
                if row < 0 or col < 0 or row + rowspan > row_count or col + colspan > col_count or covered & coordinates:
                    problems.append(f"invalid cell span at table:{table_index}: {addr.attrib}")
                covered |= coordinates
                if tc.find(f".//{HP}linesegarray") is not None:
                    problems.append(f"linesegarray remains in table at table:{table_index} row={row_index}")
        expected = {(row, col) for row in range(row_count) for col in range(col_count)}
        if covered != expected:
            problems.append(f"table logical grid incomplete at table:{table_index}")
    return problems


def _expected_text(blocks_by_id: dict[int, MarkdownBlock], target) -> str:
    if target is None:
        return ""
    return apply_text_transforms(blocks_by_id[target.source_block].text, target.transforms)


def _check_plan_expectations(root: ElementTree.Element, blocks: list[MarkdownBlock], plan: RenderPlan) -> list[str]:
    problems: list[str] = []
    paragraphs = top_level_paragraphs(root)
    blocks_by_id = {block.id: block for block in blocks}
    title_paragraph = _find_title_table_paragraph(paragraphs)
    if title_paragraph is None:
        problems.append("title box table not found")
    else:
        title_nodes = title_paragraph.findall(f".//{HP}tbl//{HP}t")
        if len(title_nodes) < 2:
            problems.append("title box does not contain two text nodes")
        else:
            expected = [_expected_text(blocks_by_id, plan.title), _expected_text(blocks_by_id, plan.subtitle)]
            actual = [normalize_text(title_nodes[0].text or ""), normalize_text(title_nodes[1].text or "")]
            if actual != expected:
                problems.append(f"title box mismatch: {actual!r} != {expected!r}")

    paragraph_texts = [(_paragraph_text(paragraph), paragraph) for paragraph in paragraphs]
    rendered_texts = [text for text, _ in paragraph_texts]
    for step in plan.steps:
        if step.kind != "table":
            expected_text = apply_text_transforms(step.text, step.transforms)
            if expected_text and expected_text not in rendered_texts:
                problems.append(f"missing plan step text: {expected_text}")
        if step.page_break:
            if not any(text == step.text and paragraph.get("pageBreak") == "1" for text, paragraph in paragraph_texts):
                problems.append(f"pageBreak missing for plan step text: {step.text}")

    expected_tables = [[step.table_headers, *step.table_rows] for step in plan.steps if step.kind == "table"]
    if expected_tables:
        rendered_tables: list[list[list[str]]] = []
        for paragraph in paragraphs[1:]:
            tbl = paragraph.find(f".//{HP}tbl")
            if tbl is not None:
                rendered_tables.append(_table_texts(tbl))
        if rendered_tables != expected_tables:
            problems.append(f"table content mismatch: expected {len(expected_tables)} got {len(rendered_tables)}")
    return problems


def verify_output(
    template: Path,
    output: Path,
    *,
    require_preview: bool = True,
    blocks: list[MarkdownBlock] | None = None,
    plan: RenderPlan | None = None,
    section: str = "Contents/section0.xml",
) -> list[str]:
    problems = verify_zip(template, output)
    if plan is not None and any(step.kind == "image" for step in plan.steps):
        problems = [
            problem
            for problem in problems
            if not problem.startswith("ZIP entry count mismatch") and not problem.startswith("ZIP entry order/name mismatch")
        ]
    with zipfile.ZipFile(output) as zf:
        root = ElementTree.fromstring(zf.read(section))
    if require_preview:
        if section == "Contents/section0.xml":
            with zipfile.ZipFile(output) as zf:
                expected = preview_from_sections([text_from_section(zf.read(section))]).decode("utf-8")
            if _normalized_lines(expected) != _normalized_lines(preview_text(output)):
                problems.append("preview text differs from section text")
    problems.extend(_check_table_geometry(root))
    if blocks is not None and plan is not None:
        problems.extend(_check_plan_expectations(root, blocks, plan))
    return problems
