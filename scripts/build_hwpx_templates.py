"""Generate the fictional HWPX templates and their render profiles under templates/hwpx/.

Each template is the blank document shipped with python-hwpx plus the styles and
one sample paragraph per role listed below. The profile selects those samples by
the ids this script assigns, so the two files cannot drift apart.

    pip install python-hwpx==7.4.0 lxml
    python3 scripts/build_hwpx_templates.py
"""

from __future__ import annotations

import copy
import json
import re
import sys
import zipfile
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from lxml import etree

NS = {
    "hh": "http://www.hancom.co.kr/hwpml/2011/head",
    "hp": "http://www.hancom.co.kr/hwpml/2011/paragraph",
    "hc": "http://www.hancom.co.kr/hwpml/2011/core",
    "opf": "http://www.idpf.org/2007/opf/",
}
HH, HP, HC, OPF = (f"{{{NS[key]}}}" for key in ("hh", "hp", "hc", "opf"))
BODY_WIDTH = 42520
FORBID = ["tbl", "fieldBegin", "fieldEnd", "bookmark"]
TABLE_HEADERS = ["항목", "담당", "기한", "비고"]


@dataclass(frozen=True)
class Role:
    id: str
    style_name: str
    sample: str
    maps_from: tuple[str, ...]
    size: int
    bold: bool = False
    left: int = 0
    before: int = 0
    marker: str = ""
    numbered: bool = False
    accent: bool = False
    page_break: bool = False


@dataclass(frozen=True)
class Template:
    id: str
    accent: str
    title_fill: str
    heading_marker: str
    item_marker: str
    detail_marker: str
    body_size: int


TEMPLATES = (
    Template("meeting_public_kr_v3", "#1F3864", "#E8EEF7", "□", "ㅇ", "-", 1200),
    Template("meeting_agenda_kr_v1", "#1E5631", "#EAF3EC", "■", "○", "-", 1150),
    Template("internal_report_kr_v1", "#333333", "#EFEFEF", "▶", "•", "-", 1100),
)


def roles(t: Template) -> tuple[Role, ...]:
    body = t.body_size
    return (
        Role("page_heading", "붙임 제목", "붙임 제목", ("heading:h1", "heading:attachment", "page_heading"),
             body + 400, bold=True, accent=True, page_break=True),
        Role("body_heading", "큰 제목", "큰 제목", ("heading:h2", "heading:h4", "heading:h5", "heading:h6"),
             body + 200, bold=True, before=1200, marker=t.heading_marker, accent=True),
        Role("numbering", "번호 제목", "번호 제목", ("heading:h3",), body + 50, bold=True,
             left=600, before=600, numbered=True),
        Role("paragraph", "서술 문단", "서술 문단", ("paragraph",), body, left=600, before=200),
        Role("body_item", "항목", "항목", ("list:depth0",), body, left=1000, before=300,
             marker=t.item_marker),
        Role("body_detail", "세부 항목", "세부 항목", ("list:depth1", "list:numbering_body"), body - 100,
             left=2200, before=100, marker=t.detail_marker),
        Role("remark", "참고", "※ 참고", ("list:remark",), body - 200, left=1600, before=100),
    )


def sub(parent: etree._Element, tag: str, **attrs: object) -> etree._Element:
    return etree.SubElement(parent, tag, {key: str(value) for key, value in attrs.items()})


def append_counted(container: etree._Element, element: etree._Element) -> str:
    element.set("id", str(max(int(child.get("id")) for child in container) + 1))
    container.append(element)
    container.set("itemCnt", str(len(container)))
    return element.get("id")


class Header:
    def __init__(self, payload: bytes):
        self.root = etree.fromstring(payload)
        refs = self.root.find(f"{HH}refList")
        self.borders, self.chars, self.paras, self.styles = (
            refs.find(f"{HH}{name}")
            for name in ("borderFills", "charProperties", "paraProperties", "styles"))
        self.bullets = etree.Element(f"{HH}bullets", itemCnt="0")
        refs.find(f"{HH}numberings").addnext(self.bullets)

    def border(self, fill: str = "") -> str:
        element = copy.deepcopy(self.borders[0])
        for side in ("left", "right", "top", "bottom"):
            line = element.find(f"{HH}{side}Border")
            line.set("type", "SOLID")
            line.set("width", "0.12 mm")
        if fill:
            brush = sub(element, f"{HC}fillBrush")
            sub(brush, f"{HC}winBrush", faceColor=fill, hatchColor="#999999", alpha=0)
        return append_counted(self.borders, element)

    def char(self, size: int, bold: bool = False, color: str = "#000000") -> str:
        element = copy.deepcopy(self.chars[0])
        element.set("height", str(size))
        element.set("textColor", color)
        if bold:
            element.find(f"{HH}underline").addprevious(etree.Element(f"{HH}bold"))
        return append_counted(self.chars, element)

    def bullet(self, char: str) -> str:
        element = etree.Element(f"{HH}bullet", id=str(len(self.bullets) + 1), char=char, useImage="0")
        sub(element, f"{HH}paraHead", level=0, align="LEFT", useInstWidth=0, autoIndent=1,
            widthAdjust=0, textOffsetType="PERCENT", textOffset=50, numFormat="DIGIT",
            charPrIDRef=4294967295, checkable=0)
        self.bullets.append(element)
        self.bullets.set("itemCnt", str(len(self.bullets)))
        return element.get("id")

    def para(self, *, align: str = "JUSTIFY", left: int = 0, before: int = 0,
             heading: tuple[str, str] = ("NONE", "0")) -> str:
        element = copy.deepcopy(self.paras[0])
        element.find(f"{HH}align").set("horizontal", align)
        element.find(f"{HH}heading").set("type", heading[0])
        element.find(f"{HH}heading").set("idRef", heading[1])
        for margin in element.iter(f"{HH}margin"):
            margin.find(f"{HC}left").set("value", str(left))
            margin.find(f"{HC}prev").set("value", str(before))
        return append_counted(self.paras, element)

    def style(self, name: str, para: str, char: str) -> str:
        element = etree.Element(f"{HH}style", id="", type="PARA", name=name, engName="",
                                paraPrIDRef=para, charPrIDRef=char, nextStyleIDRef="0",
                                langID="1042", lockForm="0")
        style_id = append_counted(self.styles, element)
        element.set("nextStyleIDRef", style_id)
        return style_id


def paragraph(text: str, para: str, style: str, char: str, page_break: bool = False) -> etree._Element:
    element = etree.Element(f"{HP}p", id="0", paraPrIDRef=para, styleIDRef=style,
                            pageBreak="1" if page_break else "0", columnBreak="0", merged="0")
    sub(sub(element, f"{HP}run", charPrIDRef=char), f"{HP}t").text = text
    return element


def table(rows: list[list[list[etree._Element]]], widths: list[int], borders: list[str],
          *, table_id: int, inline: bool) -> etree._Element:
    row_height = 2000
    element = etree.Element(f"{HP}tbl", {
        "id": str(table_id), "zOrder": "0", "numberingType": "TABLE", "textWrap": "TOP_AND_BOTTOM",
        "textFlow": "BOTH_SIDES", "lock": "0", "dropcapstyle": "None", "pageBreak": "CELL",
        "repeatHeader": "1", "rowCnt": str(len(rows)), "colCnt": str(len(widths)),
        "cellSpacing": "0", "borderFillIDRef": borders[-1], "noAdjust": "0"})
    sub(element, f"{HP}sz", width=sum(widths), widthRelTo="ABSOLUTE",
        height=row_height * len(rows), heightRelTo="ABSOLUTE", protect=0)
    sub(element, f"{HP}pos", treatAsChar=int(inline), affectLSpacing=0, flowWithText=1,
        allowOverlap=0, holdAnchorAndSO=0, vertRelTo="PARA", horzRelTo="COLUMN",
        vertAlign="TOP", horzAlign="LEFT", vertOffset=0, horzOffset=0)
    sub(element, f"{HP}outMargin", left=0, right=0, top=283, bottom=283)
    sub(element, f"{HP}inMargin", left=510, right=510, top=141, bottom=141)
    for row_index, (row, border) in enumerate(zip(rows, borders)):
        tr = sub(element, f"{HP}tr")
        for col_index, (paragraphs, width) in enumerate(zip(row, widths)):
            tc = sub(tr, f"{HP}tc", name="", header=int(row_index == 0 and len(rows) > 1),
                     hasMargin=0, protect=0, editable=0, dirty=0, borderFillIDRef=border)
            cell = sub(tc, f"{HP}subList", id="", textDirection="HORIZONTAL", lineWrap="BREAK",
                       vertAlign="CENTER", linkListIDRef=0, linkListNextIDRef=0, textWidth=0,
                       textHeight=0, hasTextRef=0, hasNumRef=0)
            cell.extend(paragraphs)
            sub(tc, f"{HP}cellAddr", colAddr=col_index, rowAddr=row_index)
            sub(tc, f"{HP}cellSpan", colSpan=1, rowSpan=1)
            sub(tc, f"{HP}cellSz", width=width, height=row_height)
            sub(tc, f"{HP}cellMargin", left=510, right=510, top=141, bottom=141)
    return element


def table_paragraph(tbl: etree._Element) -> etree._Element:
    element = etree.Element(f"{HP}p", id="0", paraPrIDRef="0", styleIDRef="0",
                            pageBreak="0", columnBreak="0", merged="0")
    run = sub(element, f"{HP}run", charPrIDRef="0")
    run.append(tbl)
    sub(run, f"{HP}t")
    return element


def build(template: Template, parts: dict[str, bytes]) -> tuple[dict[str, bytes], dict]:
    header = Header(parts["Contents/header.xml"])
    plain_border = header.border()
    shaded_border = header.border(template.title_fill)
    centered = header.para(align="CENTER")

    section = etree.fromstring(parts["Contents/section0.xml"])
    skeleton_paragraph = section[0]
    section_run = skeleton_paragraph[0]
    for child in list(section):
        section.remove(child)

    title_lines = []
    for name, sample, size, bold, color in (
        ("제목", "회의록 제목", template.body_size + 800, True, template.accent),
        ("부제", "부제", template.body_size, False, "#000000"),
    ):
        char = header.char(size, bold, color)
        title_lines.append(paragraph(sample, centered, header.style(name, centered, char), char))
    title = table_paragraph(table([[title_lines]], [BODY_WIDTH], [shaded_border], table_id=1, inline=True))
    title.insert(0, copy.deepcopy(section_run))
    section.append(title)
    section.append(paragraph("", "0", "0", "0"))

    prototypes = []
    for role in roles(template):
        heading = ("NONE", "0")
        if role.numbered:
            heading = ("NUMBER", "1")
        elif role.marker:
            heading = ("BULLET", header.bullet(role.marker))
        para = header.para(left=role.left, before=role.before, heading=heading)
        char = header.char(role.size, role.bold, template.accent if role.accent else "#000000")
        style = header.style(role.style_name, para, char)
        section.append(paragraph(role.sample, para, style, char, role.page_break))
        prototypes.append({
            "id": role.id, "role": "paragraph",
            "selector": {"paraPrIDRef": para, "styleIDRef": style, "forbid": FORBID},
            "maps_from": list(role.maps_from), "priority": 100, "required": True,
        })

    cell_char = header.char(template.body_size - 100)
    head_char = header.char(template.body_size - 100, bold=True)
    cell_style = header.style("표 내용", "0", cell_char)
    head_style = header.style("표 머리", centered, head_char)
    rows = [
        [[paragraph(text, centered, head_style, head_char)] for text in TABLE_HEADERS],
        [[paragraph(text, "0", cell_style, cell_char)] for text in ("내용", "이름", "날짜", "메모")],
    ]
    section.append(table_paragraph(table(
        rows, [19000, 7500, 7500, 8520], [shaded_border, plain_border], table_id=2, inline=False)))
    prototypes.append({
        "id": "data_table_4col", "role": "table",
        "selector": {"container": "table", "min_rows": 2, "exclude_title_box": True,
                     "header_contains": TABLE_HEADERS},
        "maps_from": ["table:4col", "table"], "priority": 100, "required": True,
    })

    content = etree.fromstring(parts["Contents/content.hpf"])
    for meta in content.iter(f"{OPF}meta"):
        meta.text = "2000-01-01T00:00:00Z" if meta.get("name").endswith("Date") else None

    def xml(root: etree._Element) -> bytes:
        return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    built = dict(parts)
    del built["Preview/PrvImage.png"]
    built["Contents/header.xml"] = xml(header.root)
    built["Contents/section0.xml"] = xml(section)
    built["Contents/content.hpf"] = xml(content)
    built["Preview/PrvText.txt"] = "\n".join(
        node.text for node in section.iter(f"{HP}t") if node.text).encode("utf-8")
    built["settings.xml"] = re.sub(rb' pos="\d+"', b' pos="0"', parts["settings.xml"])

    profile = {
        "template_id": template.id,
        "version": 1,
        "title_target": {
            "role": "title_box",
            "selector": {"container": "table", "min_text_nodes": 2, "exclude_as_body_table": True},
            "required": True,
        },
        "prototypes": prototypes,
    }
    return built, profile


def main(argv: list[str]) -> int:
    out_dir = Path(argv[0]) if argv else Path(__file__).resolve().parents[1] / "templates" / "hwpx"
    out_dir.mkdir(parents=True, exist_ok=True)
    with (files("hwpx") / "data" / "Skeleton.hwpx").open("rb") as stream, zipfile.ZipFile(stream) as skeleton:
        parts = {info.filename: skeleton.read(info) for info in skeleton.infolist()}
        compression = {info.filename: info.compress_type for info in skeleton.infolist()}
    for template in TEMPLATES:
        built, profile = build(template, parts)
        with zipfile.ZipFile(out_dir / f"{template.id}.hwpx", "w") as package:
            for name, payload in built.items():
                info = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
                info.compress_type = compression[name]
                info.create_system = 0
                package.writestr(info, payload)
        (out_dir / f"{template.id}.profile.json").write_text(
            json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
