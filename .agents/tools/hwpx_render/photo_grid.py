"""렌더가 끝난 HWPX 끝에 현장 사진 쪽(2열×2행 격자)을 덧붙인다.

- 그림 치수(orgSz·curSz·imgDim·sz·imgRect·imgClip)는 한 그림 안에서 서로 맞아야
  한/글이 그린다. 그림 좌표계는 픽셀×75다.
"""

from __future__ import annotations

import mimetypes
import random
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from hwpx_xml import serialize_with_source_namespaces

HP_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
HC_NS = "http://www.hancom.co.kr/hwpml/2011/core"
HH_NS = "http://www.hancom.co.kr/hwpml/2011/head"
OPF_NS = "http://www.idpf.org/2007/opf/"
HP = f"{{{HP_NS}}}"
HH = f"{{{HH_NS}}}"
OPF = f"{{{OPF_NS}}}"

PHOTO_HEADING = "현장 사진"
PER_PAGE = 4
COLS = 2
CELL_MARGIN_LR = 510
CELL_MARGIN_TB = 283
TABLE_OUT_MARGIN = 283
BOX_RATIO = 3 / 4
# 그림 한 줄도 문단 줄 간격만큼 높아진다. 여유가 없으면 상자 높이를 꽉 채운 사진이 칸 윗선에 닿는다.
LINE_ALLOWANCE = 850


def image_pixels(path: Path) -> tuple[int, int]:
    from PIL import Image, ImageOps

    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        return im.size


def _text_of(p: ElementTree.Element) -> str:
    return "".join(t.text or "" for t in p.iter(f"{HP}t")).strip()


def _body_width(root: ElementTree.Element) -> int:
    page = root.find(f".//{HP}pagePr")
    margin = page.find(f"{HP}margin") if page is not None else None
    if page is None or margin is None:
        raise ValueError("section has no hp:pagePr/hp:margin")
    width = int(page.get("width"))
    if page.get("landscape") == "NARROWLY":
        width = int(page.get("height"))
    return (width - int(margin.get("left", 0)) - int(margin.get("right", 0))
            - int(margin.get("gutter", 0)))


def _zero_indent(pp: ElementTree.Element) -> bool:
    values = [el.get("value") for el in pp.iter()
              if el.tag.split("}")[-1] in ("intent", "left", "right")]
    heading = pp.find(f"{HH}heading")
    return (all(v == "0" for v in values)
            and (heading is None or heading.get("type") == "NONE"))


def _pick_ids(header: ElementTree.Element) -> tuple[str, str, str]:
    """(가운데 정렬 문단 서식, 테두리만 있는 칸 서식, 표 문단 서식) id."""
    paras = [pp for pp in header.iter(f"{HH}paraPr") if _zero_indent(pp)]
    center = next((pp.get("id") for pp in paras
                   if (a := pp.find(f"{HH}align")) is not None
                   and a.get("horizontal") == "CENTER"), None)
    plain = paras[0].get("id") if paras else None
    border = None
    for bf in header.iter(f"{HH}borderFill"):
        sides = [bf.find(f"{HH}{s}Border") for s in ("left", "right", "top", "bottom")]
        if any(s is None or s.get("type") != "SOLID" for s in sides):
            continue
        if bf.find(f".//{{{HC_NS}}}winBrush") is not None:
            continue
        border = bf.get("id")
        break
    if center is None or border is None or plain is None:
        raise ValueError("template header lacks a centered paraPr or a plain bordered borderFill")
    return center, border, plain


def _fresh_id(used: set[str]) -> str:
    while True:
        value = str(random.randint(1_000_000_000, 2_000_000_000))
        if value not in used:
            used.add(value)
            return value


def _pic_xml(pic_id: str, inst_id: str, image_id: str, px: tuple[int, int],
             box_w: int, box_h: int) -> str:
    ow, oh = px[0] * 75, px[1] * 75
    scale = min(box_w / ow, box_h / oh)
    w, h = max(1, int(ow * scale)), max(1, int(oh * scale))
    return (
        f'<hp:pic id="{pic_id}" zOrder="0" numberingType="PICTURE" textWrap="TOP_AND_BOTTOM" '
        f'textFlow="BOTH_SIDES" lock="0" dropcapstyle="None" href="" groupLevel="0" '
        f'instid="{inst_id}" reverse="0">'
        f'<hp:offset x="0" y="0"/><hp:orgSz width="{ow}" height="{oh}"/>'
        f'<hp:curSz width="{w}" height="{h}"/><hp:flip horizontal="0" vertical="0"/>'
        f'<hp:rotationInfo angle="0" centerX="{w // 2}" centerY="{h // 2}" rotateimage="1"/>'
        f'<hp:renderingInfo><hc:transMatrix e1="1" e2="0" e3="0" e4="0" e5="1" e6="0"/>'
        f'<hc:scaMatrix e1="{w / ow:.6f}" e2="0" e3="0" e4="0" e5="{h / oh:.6f}" e6="0"/>'
        f'<hc:rotMatrix e1="1" e2="0" e3="0" e4="0" e5="1" e6="0"/></hp:renderingInfo>'
        f'<hc:img binaryItemIDRef="{image_id}" bright="0" contrast="0" effect="REAL_PIC" alpha="0"/>'
        f'<hp:imgRect><hc:pt0 x="0" y="0"/><hc:pt1 x="{ow}" y="0"/>'
        f'<hc:pt2 x="{ow}" y="{oh}"/><hc:pt3 x="0" y="{oh}"/></hp:imgRect>'
        f'<hp:imgClip left="0" right="{ow}" top="0" bottom="{oh}"/>'
        f'<hp:inMargin left="0" right="0" top="0" bottom="0"/>'
        f'<hp:imgDim dimwidth="{ow}" dimheight="{oh}"/><hp:effects/>'
        f'<hp:sz width="{w}" widthRelTo="ABSOLUTE" height="{h}" heightRelTo="ABSOLUTE" protect="0"/>'
        f'<hp:pos treatAsChar="1" affectLSpacing="0" flowWithText="1" allowOverlap="0" '
        f'holdAnchorAndSO="0" vertRelTo="PARA" horzRelTo="PARA" vertAlign="TOP" horzAlign="LEFT" '
        f'vertOffset="0" horzOffset="0"/><hp:outMargin left="0" right="0" top="0" bottom="0"/>'
        f'</hp:pic>'
    )


def _table_paragraph_xml(cells: list[str | None], *, tbl_id: str, page_break: bool,
                         ids: tuple[str, str, str], body_w: int, box_w: int, box_h: int) -> str:
    center, border, plain = ids
    rows = (len(cells) + COLS - 1) // COLS
    col_w = body_w // COLS
    cell_h = box_h + 2 * CELL_MARGIN_TB + LINE_ALLOWANCE
    trs = []
    for r in range(rows):
        tcs = []
        for c in range(COLS):
            pic = cells[r * COLS + c] if r * COLS + c < len(cells) else None
            run = f'<hp:run charPrIDRef="0">{pic}<hp:t/></hp:run>' if pic else '<hp:run charPrIDRef="0"/>'
            tcs.append(
                f'<hp:tc name="" header="0" hasMargin="1" protect="0" editable="0" dirty="0" '
                f'borderFillIDRef="{border}"><hp:subList id="" textDirection="HORIZONTAL" '
                f'lineWrap="BREAK" vertAlign="CENTER" linkListIDRef="0" linkListNextIDRef="0" '
                f'textWidth="0" textHeight="0" hasTextRef="0" hasNumRef="0">'
                f'<hp:p id="0" paraPrIDRef="{center}" styleIDRef="0" pageBreak="0" '
                f'columnBreak="0" merged="0">{run}</hp:p></hp:subList>'
                f'<hp:cellAddr colAddr="{c}" rowAddr="{r}"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
                f'<hp:cellSz width="{col_w}" height="{cell_h}"/>'
                f'<hp:cellMargin left="{CELL_MARGIN_LR}" right="{CELL_MARGIN_LR}" '
                f'top="{CELL_MARGIN_TB}" bottom="{CELL_MARGIN_TB}"/></hp:tc>'
            )
        trs.append("<hp:tr>" + "".join(tcs) + "</hp:tr>")
    table = (
        f'<hp:tbl id="{tbl_id}" zOrder="0" numberingType="TABLE" textWrap="TOP_AND_BOTTOM" '
        f'textFlow="BOTH_SIDES" lock="0" dropcapstyle="None" pageBreak="CELL" repeatHeader="0" '
        f'rowCnt="{rows}" colCnt="{COLS}" cellSpacing="0" borderFillIDRef="{border}" noAdjust="0">'
        f'<hp:sz width="{col_w * COLS}" widthRelTo="ABSOLUTE" height="{cell_h * rows}" '
        f'heightRelTo="ABSOLUTE" protect="0"/>'
        f'<hp:pos treatAsChar="1" affectLSpacing="0" flowWithText="1" allowOverlap="0" '
        f'holdAnchorAndSO="0" vertRelTo="PARA" horzRelTo="PARA" vertAlign="TOP" horzAlign="LEFT" '
        f'vertOffset="0" horzOffset="0"/>'
        f'<hp:outMargin left="0" right="0" top="{TABLE_OUT_MARGIN}" bottom="{TABLE_OUT_MARGIN}"/>'
        f'<hp:inMargin left="{CELL_MARGIN_LR}" right="{CELL_MARGIN_LR}" '
        f'top="{CELL_MARGIN_TB}" bottom="{CELL_MARGIN_TB}"/>'
        + "".join(trs) + "</hp:tbl>"
    )
    return (
        f'<hp:p id="0" paraPrIDRef="{plain}" styleIDRef="0" pageBreak="{1 if page_break else 0}" '
        f'columnBreak="0" merged="0"><hp:run charPrIDRef="0">{table}<hp:t/></hp:run></hp:p>'
    )


def append_photo_grid(output: Path, photos: list[Path],
                      section: str = "Contents/section0.xml") -> int:
    """사진 격자를 붙이고 넣은 그림 수를 돌려준다. 사진이 없으면 아무것도 하지 않는다."""
    if not photos:
        return 0
    with zipfile.ZipFile(output, "r") as zin:
        infos = zin.infolist()
        entries = {info.filename: zin.read(info.filename) for info in infos}
    root = ElementTree.fromstring(entries[section])
    header = ElementTree.fromstring(entries["Contents/header.xml"])
    content = ElementTree.fromstring(entries["Contents/content.hpf"])
    manifest = content.find(f".//{OPF}manifest")
    if manifest is None:
        raise ValueError("Contents/content.hpf has no OPF manifest")

    top = [p for p in root if p.tag == f"{HP}p"]
    heading = next((p for p in reversed(top) if _text_of(p) == PHOTO_HEADING), None)
    if heading is None:
        raise ValueError(f"rendered section has no '{PHOTO_HEADING}' heading paragraph")
    heading.set("pageBreak", "1")

    ids = _pick_ids(header)
    body_w = _body_width(root)
    box_w = body_w // COLS - 2 * CELL_MARGIN_LR
    box_h = int(box_w * BOX_RATIO)

    used = set(re.findall(r'\b(?:id|instid)="(\d+)"', entries[section].decode("utf-8")))
    used_items = {item.get("id", "") for item in manifest.findall(f"./{OPF}item")}
    next_index = 1
    pics: list[str] = []
    for photo in photos:
        while f"image{next_index}" in used_items:
            next_index += 1
        image_id = f"image{next_index}"
        used_items.add(image_id)
        suffix = photo.suffix.lower() or ".jpg"
        entry_name = f"BinData/{image_id}{suffix}"
        entries[entry_name] = photo.read_bytes()
        ElementTree.SubElement(manifest, f"{OPF}item", id=image_id, href=entry_name, **{
            "media-type": mimetypes.guess_type(photo.name)[0] or "image/jpeg",
            "isEmbeded": "1"})
        pics.append(_pic_xml(_fresh_id(used), _fresh_id(used), image_id,
                             image_pixels(photo), box_w, box_h))

    wrapper_open = f'<w xmlns:hp="{HP_NS}" xmlns:hc="{HC_NS}">'
    for page, start in enumerate(range(0, len(pics), PER_PAGE)):
        xml = _table_paragraph_xml(pics[start:start + PER_PAGE], tbl_id=_fresh_id(used),
                                   page_break=page > 0, ids=ids, body_w=body_w,
                                   box_w=box_w, box_h=box_h)
        root.append(ElementTree.fromstring(wrapper_open + xml + "</w>")[0])

    entries[section] = serialize_with_source_namespaces(root, entries[section])
    entries["Contents/content.hpf"] = serialize_with_source_namespaces(content, entries["Contents/content.hpf"])
    names = {info.filename for info in infos}
    temp = output.with_suffix(output.suffix + ".photos.tmp")
    with zipfile.ZipFile(temp, "w") as zout:
        for info in infos:
            zout.writestr(info, entries[info.filename])
        for name, payload in entries.items():
            if name not in names:
                zout.writestr(name, payload, compress_type=zipfile.ZIP_STORED)
    temp.replace(output)
    return len(pics)


def check_photo_grid(output: Path, expected: int, section: str = "Contents/section0.xml") -> list[str]:
    """덧붙인 뒤 구조 검사: 압축 무결성, 그림·BinData·manifest 수, id 중복."""
    problems: list[str] = []
    with zipfile.ZipFile(output) as zf:
        bad = zf.testzip()
        if bad:
            problems.append(f"corrupt zip entry: {bad}")
        xml = zf.read(section).decode("utf-8")
        hpf = zf.read("Contents/content.hpf").decode("utf-8")
        names = zf.namelist()
    root = ElementTree.fromstring(xml.encode("utf-8"))
    refs = [img.get("binaryItemIDRef") for img in root.iter(f"{{{HC_NS}}}img")]
    if len(refs) < expected:
        problems.append(f"picture count {len(refs)} < photos {expected}")
    for ref in refs:
        if f'id="{ref}"' not in hpf:
            problems.append(f"manifest lacks {ref}")
        if not any(n.startswith(f"BinData/{ref}.") for n in names):
            problems.append(f"BinData lacks {ref}")
    obj_ids = [el.get("id") for el in root.iter() if el.tag in (f"{HP}pic", f"{HP}tbl")]
    if len(obj_ids) != len(set(obj_ids)):
        problems.append("duplicate picture/table id")
    return problems
