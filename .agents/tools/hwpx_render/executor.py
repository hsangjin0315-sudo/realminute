"""Profile-based render plan executor."""

from __future__ import annotations

import copy
from xml.etree import ElementTree

from render_hwpx_plan import MarkdownBlock, RenderPlan, TextTarget, apply_text_transforms
from render_hwpx_template import (
    HP,
    clone_table_paragraph_with_data,
    clone_with_text,
    remove_lineseg,
    top_level_paragraphs,
)

from hwpx_render.prototype_profile import ResolvedProfile


def _block_text(blocks_by_id: dict[int, MarkdownBlock], target: TextTarget | None) -> str:
    if target is None:
        return ""
    block = blocks_by_id[target.source_block]
    return apply_text_transforms(block.text, target.transforms)


def _attach_native_caption(obj: ElementTree.Element, prototype: ElementTree.Element, text: str, side: str) -> None:
    for old in obj.findall(f"./{HP}caption"):
        obj.remove(old)
    caption = ElementTree.Element(f"{HP}caption", side=side, fullSz="0", width="0", gap="850", lastWidth="0")
    sublist = ElementTree.SubElement(
        caption,
        f"{HP}subList",
        id="",
        textDirection="HORIZONTAL",
        lineWrap="BREAK",
        vertAlign="TOP",
        linkListIDRef="0",
        linkListNextIDRef="0",
        textWidth="0",
        textHeight="0",
        hasTextRef="0",
        hasNumRef="0",
    )
    paragraph = clone_with_text(prototype, text)
    paragraph.set("pageBreak", "0")
    sublist.append(paragraph)
    after_margin = next((index + 1 for index, child in enumerate(obj) if child.tag == f"{HP}outMargin"), 0)
    obj.insert(after_margin, caption)


def apply_profile_plan_to_root(
    root: ElementTree.Element,
    blocks: list[MarkdownBlock],
    plan: RenderPlan,
    resolved: ResolvedProfile,
) -> None:
    if plan.status == "blocked":
        raise ValueError("blocked render plan cannot be executed")

    paragraphs = top_level_paragraphs(root)
    blocks_by_id = {block.id: block for block in blocks}
    object_id = max(
        (int(value) for element in root.iter() if element.tag in (f"{HP}pic", f"{HP}tbl") for value in (element.get("id", "0"), element.get("instid", "0")) if value.isdigit()),
        default=0,
    ) + 1

    if resolved.title_target is not None:
        title_index = resolved.title_target.candidate.paragraph_index
        if title_index >= len(paragraphs):
            raise ValueError("title target candidate is outside section paragraphs")

        title_para = paragraphs[title_index]
        title_nodes = title_para.findall(f".//{HP}tbl//{HP}t")
        if len(title_nodes) < 2:
            raise ValueError("title box does not contain two text nodes")

        title_nodes[0].text = _block_text(blocks_by_id, plan.title)
        title_nodes[1].text = _block_text(blocks_by_id, plan.subtitle)
        for extra in title_nodes[2:]:
            extra.text = ""
        remove_lineseg(title_para)

        anchor_index = min(title_index + 1, len(paragraphs) - 1)
        for index in range(len(paragraphs) - 1, anchor_index, -1):
            root.remove(paragraphs[index])

        anchor_node = paragraphs[anchor_index]
        current = anchor_node
    else:
        if not paragraphs:
            raise ValueError("template section has no paragraphs to anchor body render")
        for index in range(len(paragraphs) - 1, 0, -1):
            root.remove(paragraphs[index])
        anchor = paragraphs[0]
        for t_node in anchor.findall(f".//{HP}t"):
            t_node.text = ""
        remove_lineseg(anchor)
        anchor_node = None
        current = anchor
    for step in plan.steps:
        prototype_id = step.prototype_id or step.prototype
        resolved_proto = resolved.prototypes.get(prototype_id)
        if resolved_proto is None:
            raise ValueError(f"unresolved prototype_id in render plan: {prototype_id}")
        proto_para = paragraphs[resolved_proto.candidate.paragraph_index]
        if step.kind == "table":
            new_para = clone_table_paragraph_with_data(
                proto_para,
                step.table_headers,
                step.table_rows,
                merges=step.table_merges,
                min_col_width=1300,
            )
            table = new_para.find(f".//{HP}tbl")
            table.set("id", str(object_id))
            object_id += 1
            if step.caption_text:
                caption_proto = resolved.prototypes.get("caption") or resolved.prototypes.get("body_item")
                if caption_proto is None:
                    raise ValueError("native caption needs a caption or body_item prototype")
                _attach_native_caption(
                    table,
                    paragraphs[caption_proto.candidate.paragraph_index],
                    step.caption_text,
                    step.caption_side or "TOP",
                )
        elif step.kind == "image":
            new_para = copy.deepcopy(proto_para)
            picture = new_para.find(f".//{HP}pic")
            if picture is None:
                raise ValueError("figure prototype has no hp:pic")
            picture.set("id", str(object_id))
            picture.set("instid", str(object_id + 1))
            object_id += 2
            if step.caption_text:
                caption_proto = resolved.prototypes.get("caption") or resolved.prototypes.get("body_item")
                if caption_proto is None:
                    raise ValueError("native caption needs a caption or body_item prototype")
                _attach_native_caption(
                    picture,
                    paragraphs[caption_proto.candidate.paragraph_index],
                    step.caption_text,
                    step.caption_side or "BOTTOM",
                )
        else:
            text = apply_text_transforms(step.text, step.transforms)
            new_para = clone_with_text(proto_para, text)
            char_override = resolved_proto.spec.char_override
            if char_override:
                for run in new_para.findall(f".//{HP}run"):
                    run.set("charPrIDRef", char_override)
            if step.page_break:
                new_para.set("pageBreak", "1")
        root.insert(list(root).index(current) + 1, new_para)
        current = new_para

    if anchor_node is not None and plan.steps:
        # The empty anchor shares id 0 with the clones and Hangul would merge its style into them.
        root.remove(anchor_node)
