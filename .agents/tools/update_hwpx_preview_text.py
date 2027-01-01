"""Refresh Preview/PrvText.txt in a HWPX from all Contents/section*.xml text."""

from __future__ import annotations

import re
import struct
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree

from render_hwpx_template import compress_payload, dos_datetime, encode_name, parse_local_record

HP_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
HP = f"{{{HP_NS}}}"


def list_section_names(zf: zipfile.ZipFile) -> list[str]:
    names = [n for n in zf.namelist() if re.fullmatch(r"Contents/section\d+\.xml", n)]
    return sorted(names, key=lambda n: int(re.search(r"\d+", n).group()))


def text_from_section(section_xml: bytes) -> str:
    root = ElementTree.fromstring(section_xml)
    return "\n".join(t.text or "" for t in root.findall(f".//{HP}t"))


def preview_from_sections(section_texts: list[str]) -> bytes:
    text = "\n".join(section_texts)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:8000].encode("utf-8")


def rewrite_entry_preserving_metadata(src: Path, dst: Path, replacements: dict[str, bytes]) -> None:
    src_bytes = src.read_bytes()
    with zipfile.ZipFile(src, "r") as zin:
        infos = zin.infolist()

    local_parts: list[bytes] = []
    central_parts: list[bytes] = []
    offset = 0

    for info in infos:
        raw_record, filename_bytes, extra_bytes = parse_local_record(src_bytes, info)
        payload = replacements.get(info.filename)
        if payload is None:
            local_record = raw_record
            crc = info.CRC
            compressed_size = info.compress_size
            uncompressed_size = info.file_size
            dos_time, dos_date = dos_datetime(info.date_time)
        else:
            filename_bytes = encode_name(info)
            extra_bytes = info.extra
            compressed_bytes = compress_payload(info, payload)
            crc = zlib.crc32(payload) & 0xFFFFFFFF
            compressed_size = len(compressed_bytes)
            uncompressed_size = len(payload)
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


def refresh_preview(path: Path) -> None:
    with zipfile.ZipFile(path, "r") as zin:
        section_names = list_section_names(zin)
        if not section_names:
            raise ValueError(f"no Contents/section*.xml entries found in {path}")
        section_texts = [text_from_section(zin.read(name)) for name in section_names]

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        rewrite_entry_preserving_metadata(
            path,
            tmp_path,
            {"Preview/PrvText.txt": preview_from_sections(section_texts)},
        )
        tmp_path.replace(path)
    except PermissionError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        message = (
            f"Cannot update HWPX preview: {path}. "
            "The file may be open or locked by Hancom/Windows/OneDrive, "
            "or the path may be read-only. Close the file or choose a new output path."
        )
        raise PermissionError(exc.errno, message, str(path)) from exc

