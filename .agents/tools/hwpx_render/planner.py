"""Profile-based Markdown-to-HWPX render planning."""

from __future__ import annotations

from render_hwpx_plan import (
    BlockingIssue,
    MarkdownBlock,
    RenderPlan,
    RenderStep,
    TextTarget,
    is_caption_text,
    is_figure_placeholder,
    is_page_heading,
    make_issue,
    render_step_text,
    subtitle_transforms,
)

from hwpx_render.prototype_profile import ProfileResolutionError, TemplateProfile, candidate_summary
from hwpx_render.template_inventory import TemplateInventory


def _semantic_keys(
    block: MarkdownBlock,
    title_block_id: int | None,
    last_heading_prototype_id: str,
    has_children: bool = False,
) -> list[str]:
    if block.kind == "heading":
        if is_page_heading(block, title_block_id):
            keys = ["heading:attachment"] if block.text.startswith("[붙임]") else []
            return keys + [f"heading:h{block.level}", "page_heading"]
        return [f"heading:h{block.level}"]
    if block.kind == "table":
        return [f"table:{len(block.headers)}col", "table"]
    if block.kind == "image":
        return ["figure"]
    if block.kind == "list_item":
        if block.list_depth == 0 and block.text.startswith("※"):
            return ["list:remark", "list:depth0"]
        if last_heading_prototype_id == "numbering" and block.list_depth == 0:
            if has_children:
                return ["list:depth0_parent", "list:numbering_body", "list:depth0"]
            return ["list:numbering_body", "list:depth0"]
        if block.list_depth > 0:
            return [f"list:depth{block.list_depth}", "list:depth1"]
        return ["list:depth0"]
    if is_figure_placeholder(block.text):
        return ["figure_placeholder", "caption", "paragraph"]
    if is_caption_text(block.text):
        return ["caption", "paragraph"]
    return ["paragraph"]


def _prototype_for_keys(
    profile: TemplateProfile,
    resolved_ids: set[str],
    keys: list[str],
) -> str | None:
    seen: set[str] = set()
    for key in keys:
        for prototype_id in profile.prototype_ids_for(key):
            if prototype_id in seen:
                continue
            seen.add(prototype_id)
            if prototype_id in resolved_ids:
                return prototype_id
    return None


def _profile_issue(exc: ProfileResolutionError) -> BlockingIssue:
    details = str(exc)
    if exc.candidates:
        summaries = "; ".join(candidate_summary(candidate) for candidate in exc.candidates)
        details = f"{details}; candidates: {summaries}"
    return make_issue(
        "profile",
        "template_profile_resolution_failed",
        details,
        ["inspect the template inventory", "tighten the profile selector", "choose another template"],
    )


def _table_merge_issue(block: MarkdownBlock) -> BlockingIssue | None:
    occupied: set[tuple[int, int]] = set()
    row_count, col_count = len(block.rows) + 1, len(block.headers)
    for merge in block.table_merges:
        row, col = merge["row"], merge["col"]
        rowspan, colspan = merge["rowspan"], merge["colspan"]
        if row + rowspan > row_count or col + colspan > col_count:
            return make_issue(f"block:{block.id}", "table_merge_out_of_bounds", str(merge), ["correct row/col/span values"])
        coordinates = {(r, c) for r in range(row, row + rowspan) for c in range(col, col + colspan)}
        if occupied & coordinates:
            return make_issue(f"block:{block.id}", "table_merge_overlap", str(merge), ["remove the overlapping merge"])
        occupied |= coordinates
        for r, c in coordinates - {(row, col)}:
            if r > 0 and block.rows[r - 1][c]:
                return make_issue(
                    f"block:{block.id}",
                    "table_merge_covered_cell_has_text",
                    f"merge={merge} covers non-empty cell row={r} col={c}",
                    ["move the text to the merge start cell", "clear the covered cell"],
                )
    return None


def build_profile_render_plan(
    blocks: list[MarkdownBlock],
    inventory: TemplateInventory,
    profile: TemplateProfile,
) -> RenderPlan:
    blocking_issues: list[BlockingIssue] = []
    warnings: list[BlockingIssue] = []
    steps: list[RenderStep] = []

    try:
        resolved = profile.resolve(inventory)
    except ProfileResolutionError as exc:
        return RenderPlan(
            status="blocked",
            title=None,
            subtitle=None,
            steps=[],
            blocking_issues=[_profile_issue(exc)],
            warnings=[],
        )
    resolved_ids = set(resolved.prototypes)

    first_h1 = next((block for block in blocks if block.kind == "heading" and block.level == 1), None)
    title = TextTarget(source_block=first_h1.id) if first_h1 and resolved.title_target else None

    subtitle_block = None
    if first_h1 is not None and resolved.title_target:
        subtitle_block = next(
            (
                block
                for block in blocks
                if block.id > first_h1.id and block.kind == "paragraph" and block.text
            ),
            None,
        )
    subtitle = None
    if subtitle_block:
        transforms = subtitle_transforms(subtitle_block.text)
        subtitle = TextTarget(source_block=subtitle_block.id, transforms=transforms)
        if "strip_numbering" in transforms:
            warnings.append(
                BlockingIssue(
                    severity="warning",
                    source=f"block:{subtitle_block.id}",
                    problem="subtitle_numbering_will_be_removed",
                    details="The subtitle target should not include explicit numbering.",
                    suggested_user_actions=[],
                )
            )

    def _has_child_items(index: int) -> bool:
        block = blocks[index]
        if block.kind != "list_item":
            return False
        nxt = blocks[index + 1] if index + 1 < len(blocks) else None
        return bool(nxt and nxt.kind == "list_item" and nxt.list_depth > block.list_depth)

    last_heading_prototype_id = ""
    for index, block in enumerate(blocks):
        if title and block.id == title.source_block:
            continue
        if subtitle and block.id == subtitle.source_block:
            continue
        if is_caption_text(block.text) and index + 1 < len(blocks) and blocks[index + 1].kind == "table":
            continue

        keys = _semantic_keys(
            block,
            title.source_block if title else None,
            last_heading_prototype_id,
            has_children=_has_child_items(index),
        )
        prototype_id = _prototype_for_keys(profile, resolved_ids, keys)
        if prototype_id is None:
            blocking_issues.append(
                make_issue(
                    f"block:{block.id}",
                    "template_profile_has_no_prototype",
                    f"Block semantic keys {keys!r} have no resolved profile prototype.",
                    ["update the template profile", "provide another template", "allow conversion to plain body text"],
                )
            )
            continue

        spec = resolved.prototypes[prototype_id].spec
        page_break = block.kind == "heading" and "page_heading" in keys
        if block.kind == "table":
            merge_issue = _table_merge_issue(block)
            if merge_issue:
                blocking_issues.append(merge_issue)
                continue
            caption = blocks[index - 1] if index > 0 and is_caption_text(blocks[index - 1].text) else None
            steps.append(
                RenderStep(
                    source_block=block.id,
                    kind="table",
                    prototype=prototype_id,
                    prototype_id=prototype_id,
                    table_headers=block.headers,
                    table_rows=block.rows,
                    table_merges=block.table_merges,
                    caption_text=caption.text if caption else "",
                    caption_side="TOP" if caption else "",
                    page_break=page_break,
                )
            )
        elif block.kind == "image":
            steps.append(
                RenderStep(
                    source_block=block.id,
                    kind="image",
                    prototype=prototype_id,
                    prototype_id=prototype_id,
                    caption_text=block.text,
                    caption_side="BOTTOM",
                    image_src=block.image_src,
                )
            )
        else:
            transforms = list(spec.transforms) if spec.transforms else ["preserve"]
            steps.append(
                RenderStep(
                    source_block=block.id,
                    kind=block.kind,
                    prototype=prototype_id,
                    prototype_id=prototype_id,
                    text=render_step_text(block),
                    transforms=transforms,
                    page_break=page_break,
                )
            )
        if block.kind == "heading":
            last_heading_prototype_id = spec.id

    return RenderPlan(
        status="blocked" if blocking_issues else "ready",
        title=title,
        subtitle=subtitle,
        steps=steps,
        blocking_issues=blocking_issues,
        warnings=warnings,
    )
