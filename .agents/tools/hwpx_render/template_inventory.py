"""Template inventory extraction for profile-based HWPX rendering."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from render_hwpx_template import HP, load_section0_root, normalize_text, table_dimensions, top_level_paragraphs


@dataclass
class TemplateCandidate:
    candidate_id: str
    kind: str
    paragraph_index: int
    section: str = "Contents/section0.xml"
    paraPrIDRef: str = ""
    styleIDRef: str = ""
    pageBreak: str = ""
    charPrIDRefs: list[str] = field(default_factory=list)
    rows: int = 0
    columns: int = 0
    text_nodes: int = 0
    header_texts: list[str] = field(default_factory=list)
    sample_text: str = ""
    previous_text: str = ""
    next_text: str = ""
    previous_paraPrIDRef: str = ""
    previous_styleIDRef: str = ""
    previous_pageBreak: str = ""
    previous_text_nodes: int = 0
    next_paraPrIDRef: str = ""
    next_styleIDRef: str = ""
    next_pageBreak: str = ""
    next_text_nodes: int = 0
    before_first_page_break: bool = False
    after_first_page_break: bool = False
    is_title_table: bool = False
    has_tbl: bool = False
    has_fieldBegin: bool = False
    has_fieldEnd: bool = False
    has_bookmark: bool = False
    has_ctrl: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TemplateInventory:
    template: Path
    section: str
    candidates: list[TemplateCandidate]

    def find(self, candidate_id: str) -> TemplateCandidate:
        for candidate in self.candidates:
            if candidate.candidate_id == candidate_id:
                return candidate
        raise KeyError(candidate_id)

    def to_dict(self) -> dict:
        return {
            "template": str(self.template),
            "section": self.section,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


def _text(paragraph: ElementTree.Element) -> str:
    return normalize_text("".join(node.text or "" for node in paragraph.findall(f".//{HP}t")))


def _header_texts(tbl: ElementTree.Element) -> list[str]:
    first = tbl.find(f"./{HP}tr")
    if first is None:
        return []
    return [
        normalize_text("".join(node.text or "" for node in cell.findall(f".//{HP}t")))
        for cell in first.findall(f"./{HP}tc")
    ]


def _has(paragraph: ElementTree.Element, tag: str) -> bool:
    return paragraph.find(f".//{HP}{tag}") is not None


def _neighbor_attrs(paragraph: ElementTree.Element | None) -> dict[str, str | int]:
    if paragraph is None:
        return {
            "paraPrIDRef": "",
            "styleIDRef": "",
            "pageBreak": "",
            "text_nodes": 0,
        }
    return {
        "paraPrIDRef": paragraph.get("paraPrIDRef", ""),
        "styleIDRef": paragraph.get("styleIDRef", ""),
        "pageBreak": paragraph.get("pageBreak", ""),
        "text_nodes": len(paragraph.findall(f".//{HP}t")),
    }


def _candidate_for_paragraph(
    paragraph: ElementTree.Element,
    paragraph_index: int,
    table_index: int | None,
    previous_text: str,
    next_text: str,
    previous_paragraph: ElementTree.Element | None,
    next_paragraph: ElementTree.Element | None,
    first_page_break_index: int | None,
) -> TemplateCandidate:
    tbl = paragraph.find(f".//{HP}tbl")
    picture = paragraph.find(f".//{HP}pic")
    text_nodes = len(paragraph.findall(f".//{HP}t"))
    runs = paragraph.findall(f"./{HP}run")
    char_ids = sorted({run.get("charPrIDRef", "") for run in runs if run.get("charPrIDRef")})
    sample_text = _text(paragraph)
    previous = _neighbor_attrs(previous_paragraph)
    next_ = _neighbor_attrs(next_paragraph)
    before_first_page_break = first_page_break_index is not None and paragraph_index < first_page_break_index
    after_first_page_break = first_page_break_index is not None and paragraph_index > first_page_break_index

    if tbl is not None:
        rows, columns = table_dimensions(tbl)
        candidate_id = f"table:{table_index}"
        return TemplateCandidate(
            candidate_id=candidate_id,
            kind="table",
            paragraph_index=paragraph_index,
            paraPrIDRef=paragraph.get("paraPrIDRef", ""),
            styleIDRef=paragraph.get("styleIDRef", ""),
            pageBreak=paragraph.get("pageBreak", ""),
            charPrIDRefs=char_ids,
            rows=rows,
            columns=columns,
            text_nodes=text_nodes,
            header_texts=_header_texts(tbl),
            sample_text=sample_text,
            previous_text=previous_text,
            next_text=next_text,
            previous_paraPrIDRef=str(previous["paraPrIDRef"]),
            previous_styleIDRef=str(previous["styleIDRef"]),
            previous_pageBreak=str(previous["pageBreak"]),
            previous_text_nodes=int(previous["text_nodes"]),
            next_paraPrIDRef=str(next_["paraPrIDRef"]),
            next_styleIDRef=str(next_["styleIDRef"]),
            next_pageBreak=str(next_["pageBreak"]),
            next_text_nodes=int(next_["text_nodes"]),
            before_first_page_break=before_first_page_break,
            after_first_page_break=after_first_page_break,
            is_title_table=rows == 1 and columns == 1 and text_nodes >= 2,
            has_tbl=True,
            has_fieldBegin=_has(paragraph, "fieldBegin"),
            has_fieldEnd=_has(paragraph, "fieldEnd"),
            has_bookmark=_has(paragraph, "bookmark"),
            has_ctrl=_has(paragraph, "ctrl"),
        )

    if picture is not None:
        return TemplateCandidate(
            candidate_id=f"picture:{paragraph_index}",
            kind="picture",
            paragraph_index=paragraph_index,
            paraPrIDRef=paragraph.get("paraPrIDRef", ""),
            styleIDRef=paragraph.get("styleIDRef", ""),
            pageBreak=paragraph.get("pageBreak", ""),
            charPrIDRefs=char_ids,
            text_nodes=text_nodes,
            sample_text=sample_text,
            previous_text=previous_text,
            next_text=next_text,
            previous_paraPrIDRef=str(previous["paraPrIDRef"]),
            previous_styleIDRef=str(previous["styleIDRef"]),
            previous_pageBreak=str(previous["pageBreak"]),
            previous_text_nodes=int(previous["text_nodes"]),
            next_paraPrIDRef=str(next_["paraPrIDRef"]),
            next_styleIDRef=str(next_["styleIDRef"]),
            next_pageBreak=str(next_["pageBreak"]),
            next_text_nodes=int(next_["text_nodes"]),
            before_first_page_break=before_first_page_break,
            after_first_page_break=after_first_page_break,
        )

    return TemplateCandidate(
        candidate_id=f"paragraph:{paragraph_index}",
        kind="paragraph",
        paragraph_index=paragraph_index,
        paraPrIDRef=paragraph.get("paraPrIDRef", ""),
        styleIDRef=paragraph.get("styleIDRef", ""),
        pageBreak=paragraph.get("pageBreak", ""),
        charPrIDRefs=char_ids,
        text_nodes=text_nodes,
        sample_text=sample_text,
        previous_text=previous_text,
        next_text=next_text,
        previous_paraPrIDRef=str(previous["paraPrIDRef"]),
        previous_styleIDRef=str(previous["styleIDRef"]),
        previous_pageBreak=str(previous["pageBreak"]),
        previous_text_nodes=int(previous["text_nodes"]),
        next_paraPrIDRef=str(next_["paraPrIDRef"]),
        next_styleIDRef=str(next_["styleIDRef"]),
        next_pageBreak=str(next_["pageBreak"]),
        next_text_nodes=int(next_["text_nodes"]),
        before_first_page_break=before_first_page_break,
        after_first_page_break=after_first_page_break,
        has_fieldBegin=_has(paragraph, "fieldBegin"),
        has_fieldEnd=_has(paragraph, "fieldEnd"),
        has_bookmark=_has(paragraph, "bookmark"),
        has_ctrl=_has(paragraph, "ctrl"),
    )


def build_template_inventory(template: Path, section: str = "Contents/section0.xml") -> TemplateInventory:
    root = load_section0_root(template, section)
    paragraphs = top_level_paragraphs(root)
    paragraph_texts = [_text(paragraph) for paragraph in paragraphs]
    first_page_break_index = next(
        (index for index, paragraph in enumerate(paragraphs) if paragraph.get("pageBreak", "0") == "1"),
        None,
    )
    candidates: list[TemplateCandidate] = []
    table_index = 0
    for index, paragraph in enumerate(paragraphs):
        tbl = paragraph.find(f".//{HP}tbl")
        current_table_index = None
        if tbl is not None:
            current_table_index = table_index
            table_index += 1
        previous_text = paragraph_texts[index - 1] if index > 0 else ""
        next_text = paragraph_texts[index + 1] if index + 1 < len(paragraph_texts) else ""
        previous_paragraph = paragraphs[index - 1] if index > 0 else None
        next_paragraph = paragraphs[index + 1] if index + 1 < len(paragraphs) else None
        candidates.append(
            _candidate_for_paragraph(
                paragraph,
                index,
                current_table_index,
                previous_text,
                next_text,
                previous_paragraph,
                next_paragraph,
                first_page_break_index,
            )
        )
    return TemplateInventory(template=template, section=section, candidates=candidates)
