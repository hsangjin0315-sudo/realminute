"""HWPX package output helpers with runtime-first save and preview refresh."""

from __future__ import annotations

import shutil
import tempfile
import mimetypes
import zipfile
from pathlib import Path
from typing import Callable
from xml.etree import ElementTree

from hwpx_xml import serialize_with_source_namespaces
from render_hwpx_template import render_template_with_transform
from update_hwpx_preview_text import refresh_preview


HP_NS = "http://www.hancom.co.kr/hwpml/2011/paragraph"
HC_NS = "http://www.hancom.co.kr/hwpml/2011/core"
OPF_NS = "http://www.idpf.org/2007/opf/"
HP = f"{{{HP_NS}}}"
HC = f"{{{HC_NS}}}"
OPF = f"{{{OPF_NS}}}"


def render_runtime_first(
    template: Path,
    output: Path,
    transform: Callable[[ElementTree.Element], None],
    section: str = "Contents/section0.xml",
) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hwpx-render-") as temp_dir:
        runtime_output = Path(temp_dir) / output.name
        render_template_with_transform(template, runtime_output, transform, section)
        refresh_preview(runtime_output)
        try:
            shutil.copyfile(runtime_output, output)
        except PermissionError as exc:
            message = (
                f"Cannot copy HWPX output to final path: {output}. "
                "The file may be open or locked by Hancom/Windows/OneDrive, "
                "or the path may be read-only. Keep the runtime output or choose a derived output path."
            )
            raise PermissionError(exc.errno, message, str(output)) from exc
    return output


def embed_plan_images(output: Path, master: Path, plan, section: str = "Contents/section0.xml") -> None:
    """Embed local Markdown image files into already-rendered picture prototypes."""
    image_steps = [step for step in plan.steps if step.kind == "image"]
    if not image_steps:
        return
    with zipfile.ZipFile(output, "r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
        infos = zin.infolist()
    root = ElementTree.fromstring(entries[section])
    pictures = root.findall(f".//{HP}pic")
    if len(pictures) < len(image_steps):
        raise ValueError("rendered output has fewer picture objects than figure plan steps")
    content = ElementTree.fromstring(entries["Contents/content.hpf"])
    manifest = content.find(f".//{OPF}manifest")
    if manifest is None:
        raise ValueError("Contents/content.hpf has no OPF manifest")
    used_ids = {item.get("id", "") for item in manifest.findall(f"./{OPF}item")}
    next_index = 1
    for picture, step in zip(pictures[-len(image_steps):], image_steps, strict=True):
        source = (master.parent / step.image_src).resolve()
        if not source.is_file():
            raise ValueError(f"figure source does not exist: {source}")
        suffix = source.suffix.lower() or ".png"
        media_type = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        while f"image{next_index}" in used_ids:
            next_index += 1
        image_id = f"image{next_index}"
        next_index += 1
        entry_name = f"BinData/{image_id}{suffix}"
        entries[entry_name] = source.read_bytes()
        ElementTree.SubElement(
            manifest,
            f"{OPF}item",
            id=image_id,
            href=entry_name,
            **{"media-type": media_type, "isEmbeded": "1"},
        )
        image_ref = picture.find(f".//{HC}img")
        if image_ref is None:
            raise ValueError("picture prototype has no hc:img binary reference")
        image_ref.set("binaryItemIDRef", image_id)
    entries[section] = serialize_with_source_namespaces(root, entries[section])
    entries["Contents/content.hpf"] = serialize_with_source_namespaces(content, entries["Contents/content.hpf"])
    temp = output.with_suffix(output.suffix + ".images.tmp")
    with zipfile.ZipFile(temp, "w") as zout:
        for info in infos:
            zout.writestr(info, entries[info.filename])
        for name, payload in entries.items():
            if name not in {info.filename for info in infos}:
                zout.writestr(name, payload, compress_type=zipfile.ZIP_DEFLATED)
    temp.replace(output)
    refresh_preview(output)
