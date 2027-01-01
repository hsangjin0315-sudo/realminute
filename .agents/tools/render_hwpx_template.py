"""HWPX XML helpers: paragraph and table cloning, metadata-preserving zip rewrite."""

from __future__ import annotations

import copy
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence
from xml.etree import ElementTree

from hwpx_xml import serialize_with_source_namespaces

HP_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
HP = f"{{{HP_NS}}}"


@dataclass
class TableBlock:
    headers: list[str]
    rows: list[list[str]]


def normalize_text(text: str) -> str:
    text = re.sub(r"`([^`]+)`", r"\1", text.strip())
    text = re.sub(r"\s+", " ", text)
    return text


def parse_pipe_row(line: str) -> list[str]:
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    return [normalize_text(cell) for cell in cells]


def is_table_separator(line: str) -> bool:
    if not line.strip().startswith("|"):
        return False
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in cells)


def is_table_start(lines: list[str], index: int) -> bool:
    return (
        index + 1 < len(lines)
        and lines[index].strip().startswith("|")
        and is_table_separator(lines[index + 1])
    )


def strip_inline_markdown(text: str) -> str:
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return normalize_text(text)


def parse_table_block(lines: list[str], index: int) -> tuple[TableBlock, int]:
    headers = parse_pipe_row(lines[index])
    rows: list[list[str]] = []
    cursor = index + 2
    while cursor < len(lines) and lines[cursor].strip().startswith("|"):
        if not is_table_separator(lines[cursor]):
            row = parse_pipe_row(lines[cursor])
            if len(row) < len(headers):
                row.extend([""] * (len(headers) - len(row)))
            if len(row) > len(headers):
                row = row[: len(headers)]
            rows.append(row)
        cursor += 1
    return TableBlock(headers=headers, rows=rows), cursor


def clone_with_text(prototype: ElementTree.Element, text: str) -> ElementTree.Element:
    clone = copy.deepcopy(prototype)
    normalize_clone_ids(clone)
    set_para_text(clone, text)
    return clone


def ensure_text_node(run: ElementTree.Element) -> ElementTree.Element:
    text_node = run.find(f"./{HP}t")
    if text_node is None:
        text_node = ElementTree.Element(f"{HP}t")
        run.append(text_node)
    return text_node


def remove_lineseg(node: ElementTree.Element) -> None:
    for parent in node.iter():
        for lineseg in parent.findall(f"./{HP}linesegarray"):
            parent.remove(lineseg)


def normalize_clone_ids(node: ElementTree.Element) -> None:
    for para in node.findall(f".//{HP}p"):
        para.set("id", "0")
    if node.tag == f"{HP}p":
        node.set("id", "0")
    for tbl in node.findall(f".//{HP}tbl"):
        tbl.set("id", "0")
    if node.tag == f"{HP}tbl":
        node.set("id", "0")


def set_para_text(paragraph: ElementTree.Element, text: str) -> None:
    remove_lineseg(paragraph)
    runs = paragraph.findall(f"./{HP}run")
    if not runs:
        raise ValueError("paragraph prototype has no run")
    first_run = runs[0]
    text_nodes = paragraph.findall(f".//{HP}t")
    if text_nodes:
        text_nodes[0].text = text
        for extra in text_nodes[1:]:
            extra.text = ""
    else:
        ensure_text_node(first_run).text = text


def set_cell_text(cell: ElementTree.Element, text: str) -> None:
    paragraph = cell.find(f".//{HP}p")
    if paragraph is None:
        raise ValueError("table cell prototype has no paragraph")
    set_para_text(paragraph, text)


def top_level_paragraphs(root: ElementTree.Element) -> list[ElementTree.Element]:
    return [child for child in root if child.tag == f"{HP}p"]


def table_dimensions(tbl: ElementTree.Element) -> tuple[int, int]:
    rows = tbl.findall(f"./{HP}tr")
    col_count = max((len(row.findall(f"./{HP}tc")) for row in rows), default=0)
    return len(rows), col_count


def cell_size(cell: ElementTree.Element) -> ElementTree.Element:
    size = cell.find(f"./{HP}cellSz")
    if size is None:
        size = ElementTree.SubElement(cell, f"{HP}cellSz")
    return size


def resize_table_row(row: ElementTree.Element, col_count: int) -> None:
    cells = row.findall(f"./{HP}tc")
    if not cells:
        raise ValueError("table row prototype has no cells")
    while len(cells) < col_count:
        new_cell = copy.deepcopy(cells[-1])
        row.append(new_cell)
        cells.append(new_cell)
    for cell in cells[col_count:]:
        row.remove(cell)


def set_table_cell_text(row: ElementTree.Element, values: list[str]) -> None:
    cells = row.findall(f"./{HP}tc")
    if len(cells) != len(values):
        raise ValueError(f"row cell count mismatch: cells={len(cells)} values={len(values)}")
    for cell, value in zip(cells, values, strict=True):
        set_cell_text(cell, value)


def table_total_width(tbl: ElementTree.Element) -> int:
    tbl_size = tbl.find(f"./{HP}sz")
    if tbl_size is not None:
        try:
            total_width = int(tbl_size.get("width", "0"))
            if total_width > 0:
                return total_width
        except ValueError:
            pass
    first_row = tbl.find(f"./{HP}tr")
    if first_row is None:
        return 0
    total = 0
    for cell in first_row.findall(f"./{HP}tc"):
        try:
            total += int(cell_size(cell).get("width", "0") or "0")
        except ValueError:
            pass
    return total


def text_width_score(text: str) -> float:
    score = 0.0
    for ch in text:
        if ch.isspace():
            score += 0.25
        elif ord(ch) > 127:
            score += 1.4
        else:
            score += 0.8
    return score


def estimate_column_weights(headers: list[str], rows: list[list[str]]) -> list[float]:
    weights: list[float] = []
    for col_index, header in enumerate(headers):
        values = [row[col_index] for row in rows if col_index < len(row)]
        header_score = text_width_score(header) * 1.35
        if values:
            scores = [text_width_score(value) for value in values]
            avg_score = sum(scores) / len(scores)
            max_score = max(scores)
            body_score = (avg_score * 0.45) + (max_score * 0.55)
        else:
            body_score = 0.0
        weights.append(max(1.0, header_score, body_score))
    return weights


def resolve_column_weights(
    headers: list[str],
    rows: list[list[str]],
    col_widths: str | Sequence[float] | dict[str, float] | None,
) -> list[float]:
    col_count = len(headers)
    if col_widths in (None, "text", "auto"):
        return estimate_column_weights(headers, rows)
    if col_widths == "equal":
        return [1.0] * col_count
    if isinstance(col_widths, dict):
        return [max(float(col_widths.get(header, 1.0)), 0.1) for header in headers]
    if isinstance(col_widths, Sequence) and not isinstance(col_widths, (str, bytes)):
        if len(col_widths) != col_count:
            raise ValueError(f"col_widths length mismatch: expected={col_count} got={len(col_widths)}")
        return [max(float(value), 0.1) for value in col_widths]
    raise ValueError(f"unsupported col_widths strategy: {col_widths!r}")


def distribute_widths(
    total_width: int,
    weights: list[float],
    min_col_width: int = 1800,
    max_col_width: int | None = None,
) -> list[int]:
    col_count = len(weights)
    if total_width <= 0 or col_count <= 0:
        return []
    min_width = max(1, min(min_col_width, total_width // col_count))
    active = set(range(col_count))
    widths = [0] * col_count
    remaining = total_width

    while active:
        weight_sum = sum(weights[index] for index in active)
        changed = False
        for index in list(active):
            proposed = round(remaining * weights[index] / weight_sum) if weight_sum > 0 else remaining // len(active)
            if proposed < min_width:
                widths[index] = min_width
                remaining -= min_width
                active.remove(index)
                changed = True
            elif max_col_width is not None and proposed > max_col_width:
                widths[index] = max_col_width
                remaining -= max_col_width
                active.remove(index)
                changed = True
        if not changed:
            break

    if active:
        weight_sum = sum(weights[index] for index in active)
        assigned = 0
        active_list = list(active)
        for index in active_list[:-1]:
            width = round(remaining * weights[index] / weight_sum) if weight_sum > 0 else remaining // len(active_list)
            widths[index] = width
            assigned += width
        widths[active_list[-1]] = remaining - assigned

    delta = total_width - sum(widths)
    widths[-1] += delta
    return widths


def redistribute_table_widths(
    tbl: ElementTree.Element,
    headers: list[str],
    rows: list[list[str]],
    col_widths: str | Sequence[float] | dict[str, float] | None = "text",
    min_col_width: int = 1800,
    max_col_width: int | None = None,
) -> None:
    col_count = len(headers)
    total_width = table_total_width(tbl)
    if total_width <= 0 or col_count <= 0:
        return

    weights = resolve_column_weights(headers, rows, col_widths)
    widths = distribute_widths(total_width, weights, min_col_width=min_col_width, max_col_width=max_col_width)
    if not widths:
        return
    for row in tbl.findall(f"./{HP}tr"):
        for col_index, cell in enumerate(row.findall(f"./{HP}tc")):
            cell_size(cell).set("width", str(widths[col_index]))


def normalize_table_spans(tbl: ElementTree.Element) -> None:
    for tc in tbl.findall(f".//{HP}tc"):
        span = tc.find(f"./{HP}cellSpan")
        if span is None:
            span = ElementTree.SubElement(tc, f"{HP}cellSpan")
        span.set("colSpan", "1")
        span.set("rowSpan", "1")


def apply_table_merges(tbl: ElementTree.Element, merges: list[dict[str, int]]) -> None:
    rows = tbl.findall(f"./{HP}tr")
    col_count = int(tbl.get("colCnt", "0"))
    occupied: set[tuple[int, int]] = set()
    covered: dict[tuple[int, int], tuple[int, int]] = {}
    for merge in merges:
        row, col = merge["row"], merge["col"]
        rowspan, colspan = merge["rowspan"], merge["colspan"]
        if row + rowspan > len(rows) or col + colspan > col_count:
            raise ValueError(f"table merge out of bounds: {merge}")
        coordinates = {(r, c) for r in range(row, row + rowspan) for c in range(col, col + colspan)}
        if occupied & coordinates:
            raise ValueError(f"table merge overlaps another merge: {merge}")
        occupied |= coordinates
        for coordinate in coordinates - {(row, col)}:
            covered[coordinate] = (row, col)

    cells_by_coord: dict[tuple[int, int], ElementTree.Element] = {}
    for row_index, tr in enumerate(rows):
        cells = tr.findall(f"./{HP}tc")
        if len(cells) != col_count:
            raise ValueError("table merge requires an unmerged rectangular source table")
        for col_index, cell in enumerate(cells):
            cells_by_coord[(row_index, col_index)] = cell

    for merge in merges:
        row, col = merge["row"], merge["col"]
        target = cells_by_coord[(row, col)]
        span = target.find(f"./{HP}cellSpan")
        if span is None:
            span = ElementTree.SubElement(target, f"{HP}cellSpan")
        span.set("rowSpan", str(merge["rowspan"]))
        span.set("colSpan", str(merge["colspan"]))
        width = sum(int(cell_size(cells_by_coord[(row, current_col)]).get("width", "0")) for current_col in range(col, col + merge["colspan"]))
        cell_size(target).set("width", str(width))

    for (row, col), _owner in sorted(covered.items(), reverse=True):
        rows[row].remove(cells_by_coord[(row, col)])

    for row_index, tr in enumerate(rows):
        for cell in tr.findall(f"./{HP}tc"):
            addr = cell.find(f"./{HP}cellAddr")
            if addr is None:
                addr = ElementTree.SubElement(cell, f"{HP}cellAddr")
            original = next(coordinate for coordinate, candidate in cells_by_coord.items() if candidate is cell)
            addr.set("rowAddr", str(original[0]))
            addr.set("colAddr", str(original[1]))


def clone_table_with_data(
    prototype_tbl: ElementTree.Element,
    headers: list[str],
    rows: list[list[str]],
    *,
    merges: list[dict[str, int]] | None = None,
    col_widths: str | Sequence[float] | dict[str, float] | None = "text",
    min_col_width: int = 1800,
    max_col_width: int | None = None,
) -> ElementTree.Element:
    if not headers:
        raise ValueError("table header is empty")
    col_count = len(headers)
    for row in rows:
        if len(row) != col_count:
            raise ValueError(f"table row length mismatch: expected={col_count} got={len(row)}")

    tbl = copy.deepcopy(prototype_tbl)
    normalize_clone_ids(tbl)
    remove_lineseg(tbl)

    template_rows = tbl.findall(f"./{HP}tr")
    if len(template_rows) < 2:
        raise ValueError("table prototype needs at least header and data rows")

    try:
        original_row_count = max(int(tbl.get("rowCnt", str(len(template_rows)))), 1)
    except ValueError:
        original_row_count = max(len(template_rows), 1)
    original_height = 0
    tbl_size = tbl.find(f"./{HP}sz")
    if tbl_size is not None:
        try:
            original_height = int(tbl_size.get("height", "0"))
        except ValueError:
            original_height = 0

    header_row = copy.deepcopy(template_rows[0])
    data_row_proto = copy.deepcopy(template_rows[1])
    for row in template_rows:
        tbl.remove(row)

    resize_table_row(header_row, col_count)
    set_table_cell_text(header_row, headers)
    tbl.append(header_row)
    for row_values in rows:
        data_row = copy.deepcopy(data_row_proto)
        resize_table_row(data_row, col_count)
        set_table_cell_text(data_row, row_values)
        tbl.append(data_row)

    normalize_table_spans(tbl)
    normalize_table_geometry(tbl)
    tbl.set("colCnt", str(col_count))
    redistribute_table_widths(
        tbl,
        headers,
        rows,
        col_widths=col_widths,
        min_col_width=min_col_width,
        max_col_width=max_col_width,
    )
    if merges:
        apply_table_merges(tbl, merges)

    if tbl_size is not None and original_height > 0:
        new_row_count = len(rows) + 1
        scaled = max(1, round(original_height * new_row_count / original_row_count))
        tbl_size.set("height", str(scaled))
    return tbl


def clone_table_paragraph_with_data(
    prototype_para: ElementTree.Element,
    headers: list[str],
    rows: list[list[str]],
    *,
    merges: list[dict[str, int]] | None = None,
    col_widths: str | Sequence[float] | dict[str, float] | None = "text",
    min_col_width: int = 1800,
    max_col_width: int | None = None,
) -> ElementTree.Element:
    clone = copy.deepcopy(prototype_para)
    normalize_clone_ids(clone)
    proto_tbl = clone.find(f".//{HP}tbl")
    if proto_tbl is None:
        raise ValueError("table paragraph prototype has no table")
    new_tbl = clone_table_with_data(
        proto_tbl,
        headers,
        rows,
        merges=merges,
        col_widths=col_widths,
        min_col_width=min_col_width,
        max_col_width=max_col_width,
    )
    parent = next(node for node in clone.iter() if proto_tbl in node)
    parent[list(parent).index(proto_tbl)] = new_tbl
    for caption_el in new_tbl.findall(f"./{HP}caption"):
        new_tbl.remove(caption_el)
    table_texts = set(clone.findall(f".//{HP}tbl//{HP}t"))
    for t_node in clone.findall(f".//{HP}t"):
        if t_node not in table_texts:
            t_node.text = ""
    remove_lineseg(clone)
    return clone


def normalize_table_geometry(tbl: ElementTree.Element) -> None:
    rows = tbl.findall(f"./{HP}tr")
    try:
        template_rows = max(int(tbl.get("rowCnt", "1")), 1)
    except ValueError:
        template_rows = 1
    tbl.set("rowCnt", str(len(rows)))
    max_cols = max((len(tr.findall(f"./{HP}tc")) for tr in rows), default=0)
    if max_cols:
        tbl.set("colCnt", str(max_cols))

    original_height = 0
    size = tbl.find(f"./{HP}sz")
    if size is not None:
        try:
            original_height = int(size.get("height", "0"))
        except ValueError:
            original_height = 0

    for row_index, tr in enumerate(rows):
        for col_index, tc in enumerate(tr.findall(f"./{HP}tc")):
            addr = tc.find(f"./{HP}cellAddr")
            if addr is None:
                addr = ElementTree.SubElement(tc, f"{HP}cellAddr")
            addr.set("rowAddr", str(row_index))
            addr.set("colAddr", str(col_index))

    if size is not None and rows and original_height > 0:
        scaled = max(1, round(original_height * len(rows) / template_rows))
        size.set("height", str(scaled))


def normalize_xml_declaration(payload: bytes) -> bytes:
    if payload.startswith(b"<?xml"):
        end = payload.find(b"?>")
        decl = b'<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>'
        rest = payload[end + 2 :]
        rest = rest.lstrip(b"\r\n")
        payload = decl + rest
    return payload


def dos_datetime(date_time: tuple[int, int, int, int, int, int]) -> tuple[int, int]:
    year, month, day, hour, minute, second = date_time
    dos_time = (hour << 11) | (minute << 5) | (second // 2)
    dos_date = ((year - 1980) << 9) | (month << 5) | day
    return dos_time, dos_date


def parse_local_record(src_bytes: bytes, info: zipfile.ZipInfo) -> tuple[bytes, bytes, bytes]:
    header_offset = info.header_offset
    header = struct.unpack_from("<IHHHHHIIIHH", src_bytes, header_offset)
    signature = header[0]
    if signature != 0x04034B50:
        raise ValueError(f"invalid local header signature for {info.filename}: {signature:#x}")
    filename_len = header[9]
    extra_len = header[10]
    name_start = header_offset + 30
    data_start = name_start + filename_len + extra_len
    data_end = data_start + info.compress_size
    filename_bytes = src_bytes[name_start : name_start + filename_len]
    extra_bytes = src_bytes[name_start + filename_len : data_start]
    raw_record = src_bytes[header_offset:data_end]
    return raw_record, filename_bytes, extra_bytes


def encode_name(info: zipfile.ZipInfo) -> bytes:
    encoding = "utf-8" if info.flag_bits & 0x800 else "cp437"
    return info.filename.encode(encoding)


def compress_payload(info: zipfile.ZipInfo, data: bytes) -> bytes:
    if info.compress_type == zipfile.ZIP_STORED:
        return data
    if info.compress_type == zipfile.ZIP_DEFLATED:
        compressor = zlib.compressobj(level=1, wbits=-15)
        return compressor.compress(data) + compressor.flush()
    raise ValueError(f"unsupported compression type: {info.compress_type}")


def rewrite_zip_preserving_metadata(src: Path, dst: Path, new_section_bytes: bytes, section_name: str = "Contents/section0.xml") -> None:
    src_bytes = src.read_bytes()
    with zipfile.ZipFile(src, "r") as zin:
        infos = zin.infolist()

    local_parts: list[bytes] = []
    central_parts: list[bytes] = []
    offset = 0

    for info in infos:
        raw_record, filename_bytes, extra_bytes = parse_local_record(src_bytes, info)
        if info.filename == section_name:
            filename_bytes = encode_name(info)
            extra_bytes = info.extra
            compressed_bytes = compress_payload(info, new_section_bytes)
            crc = zlib.crc32(new_section_bytes) & 0xFFFFFFFF
            compressed_size = len(compressed_bytes)
            uncompressed_size = len(new_section_bytes)
            dos_time, dos_date = dos_datetime(info.date_time)
            local_header = struct.pack(
                "<IHHHHHIIIHH",
                0x04034B50,
                info.extract_version,
                info.flag_bits,
                info.compress_type,
                dos_time,
                dos_date,
                crc,
                compressed_size,
                uncompressed_size,
                len(filename_bytes),
                len(extra_bytes),
            )
            local_record = local_header + filename_bytes + extra_bytes + compressed_bytes
        else:
            local_record = raw_record
            crc = info.CRC
            compressed_size = info.compress_size
            uncompressed_size = info.file_size
            dos_time, dos_date = dos_datetime(info.date_time)

        local_parts.append(local_record)

        version_made_by = (info.create_system << 8) | info.create_version
        central_parts.append(
            struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014B50,
                version_made_by,
                info.extract_version,
                info.flag_bits,
                info.compress_type,
                dos_time,
                dos_date,
                crc,
                compressed_size,
                uncompressed_size,
                len(filename_bytes),
                len(info.extra),
                len(info.comment),
                0,
                info.internal_attr,
                info.external_attr,
                offset,
            )
            + filename_bytes
            + info.extra
            + info.comment
        )
        offset += len(local_record)

    central_directory = b"".join(central_parts)
    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        len(infos),
        len(infos),
        len(central_directory),
        offset,
        0,
    )
    dst.write_bytes(b"".join(local_parts) + central_directory + eocd)


def load_section0_root(template: Path, section: str = "Contents/section0.xml") -> ElementTree.Element:
    with zipfile.ZipFile(template, "r") as zf:
        return ElementTree.fromstring(zf.read(section))


def serialize_section0(root: ElementTree.Element, source: bytes) -> bytes:
    return normalize_xml_declaration(serialize_with_source_namespaces(root, source))


def write_rendered_template(template: Path, output: Path, root: ElementTree.Element, section: str = "Contents/section0.xml") -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(template, "r") as zf:
        source = zf.read(section)
    try:
        rewrite_zip_preserving_metadata(template, output, serialize_section0(root, source), section)
    except PermissionError as exc:
        message = (
            f"Cannot write HWPX output: {output}. "
            "The file may be open or locked by Hancom/Windows/OneDrive, "
            "or the path may be read-only. Close the file or choose a new output path."
        )
        raise PermissionError(exc.errno, message, str(output)) from exc
    return output


def render_template_with_transform(
    template: Path,
    output: Path,
    transform: Callable[[ElementTree.Element], None],
    section: str = "Contents/section0.xml",
) -> Path:
    root = load_section0_root(template, section)
    transform(root)
    return write_rendered_template(template, output, root, section)

