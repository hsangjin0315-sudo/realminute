"""Package integrity check of a rendered HWPX against its template."""

from __future__ import annotations

import zipfile
from pathlib import Path


def zip_digest(path: Path) -> list[tuple[str, int, int, int, int, int]]:
    with zipfile.ZipFile(path) as zf:
        return [
            (
                info.filename,
                info.compress_type,
                info.file_size,
                info.flag_bits,
                info.create_version,
                info.extract_version,
            )
            for info in zf.infolist()
        ]


def verify_zip(template: Path, output: Path) -> list[str]:
    problems: list[str] = []
    template_digest = zip_digest(template)
    output_digest = zip_digest(output)
    if len(template_digest) != len(output_digest):
        problems.append(f"ZIP entry count mismatch: template={len(template_digest)} output={len(output_digest)}")
        return problems
    for (src_name, src_comp, _, src_flag, src_create_ver, src_extract_ver), (
        dst_name,
        dst_comp,
        _,
        dst_flag,
        dst_create_ver,
        dst_extract_ver,
    ) in zip(template_digest, output_digest):
        if src_name != dst_name:
            problems.append(f"ZIP entry order/name mismatch: {src_name} != {dst_name}")
            continue
        if src_comp != dst_comp:
            problems.append(f"ZIP compression changed for {src_name}: {src_comp} -> {dst_comp}")
        if src_flag != dst_flag:
            problems.append(f"ZIP flag_bits changed for {src_name}: {src_flag} -> {dst_flag}")
        if src_create_ver != dst_create_ver:
            problems.append(f"ZIP create_version changed for {src_name}: {src_create_ver} -> {dst_create_ver}")
        if src_extract_ver != dst_extract_ver:
            problems.append(f"ZIP extract_version changed for {src_name}: {src_extract_ver} -> {dst_extract_ver}")
    mimetype_src = next((entry for entry in template_digest if entry[0] == "mimetype"), None)
    mimetype_dst = next((entry for entry in output_digest if entry[0] == "mimetype"), None)
    if mimetype_src and mimetype_dst and mimetype_src[1] != mimetype_dst[1]:
        problems.append(f"mimetype compression changed: {mimetype_src[1]} -> {mimetype_dst[1]}")
    return problems

