from __future__ import annotations

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter
from realminute_connect.convert import convert

KORDOC_DIR = os.environ.get("RM_KORDOC_DIR", "")
pytestmark = pytest.mark.skipif(not KORDOC_DIR or shutil.which("node") is None, reason="RM_KORDOC_DIR is not set")

CASES = {
    "projects/alpha/점검계획.hwp": ("누수 센서 교정 주기", "누수 감지 센서는 분기마다 교정한다."),
    "projects/beta/수요조사.hwpx": ("교육 수요조사 대상", "역량강화 교육 수요조사 대상은 기술직 마흔 명이다."),
    "meetings/성상조사.pdf": ("폐기물 성상조사 시료", "생활폐기물 성상조사 시료는 하루 열 건을 채취한다."),
    "knowledge/배출계수.docx": ("전력 배출계수 갱신", "전력 배출계수는 해마다 일월에 갱신한다."),
}

_HWP_SCRIPT = """
const { readFileSync, writeFileSync } = require('node:fs');
globalThis.measureTextWidth = (font, text) => text.length * 10;
const main = require.resolve('@rhwp/core', { paths: [process.argv[1]] });
import(require('node:url').pathToFileURL(main)).then((m) => {
  m.initSync({ module: readFileSync(main.replace(/rhwp\\.js$/, 'rhwp_bg.wasm')) });
  const doc = m.HwpDocument.createEmpty();
  doc.createBlankDocument();
  doc.insertText(0, 0, 0, process.argv[3]);
  writeFileSync(process.argv[2], process.argv[2].endsWith('.hwpx') ? doc.exportHwpx() : doc.exportHwp());
});
"""


def _docx(path: Path, text: str) -> None:
    ns = "http://schemas.openxmlformats.org"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml",
                   f'<Types xmlns="{ns}/package/2006/content-types"><Default Extension="rels" '
                   'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/'
                   'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels",
                   f'<Relationships xmlns="{ns}/package/2006/relationships"><Relationship Id="r1" '
                   f'Type="{ns}/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                   "</Relationships>")
        z.writestr("word/document.xml",
                   f'<w:document xmlns:w="{ns}/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>{text}</w:t>'
                   "</w:r></w:p></w:body></w:document>")


def _pdf(path: Path, text: str) -> None:
    codes = text.encode("utf-16-be")
    chars = sorted({codes[i:i + 2].hex() for i in range(0, len(codes), 2)})
    cmap = ("/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /U def "
            "1 begincodespacerange <0000> <FFFF> endcodespacerange "
            f"{len(chars)} beginbfchar {' '.join(f'<{c}> <{c}>' for c in chars)} endbfchar "
            "endcmap end end").encode()
    content = f"BT /F1 12 Tf 40 700 Td <{codes.hex()}> Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Resources<</Font<</F1 4 0 R>>>>/Contents 7 0 R>>",
        b"<</Type/Font/Subtype/Type0/BaseFont/Synthetic/Encoding/Identity-H/DescendantFonts[5 0 R]/ToUnicode 6 0 R>>",
        b"<</Type/Font/Subtype/CIDFontType2/BaseFont/Synthetic/CIDSystemInfo"
        b"<</Registry(Adobe)/Ordering(Identity)/Supplement 0>>/DW 1000>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(cmap), cmap),
        b"<</Length %d>>stream\n%s\nendstream" % (len(content), content),
    ]
    out, offsets = bytearray(b"%PDF-1.7\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    path.write_bytes(bytes(out))


def test_every_format_is_found_and_opened(tmp_path):
    source, data = tmp_path / "source", tmp_path / "app"
    data.mkdir()
    for rel, (_, sentence) in CASES.items():
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".docx":
            _docx(path, sentence)
        elif path.suffix == ".pdf":
            _pdf(path, sentence)
        else:
            subprocess.run(["node", "-e", _HWP_SCRIPT, str(Path(KORDOC_DIR).resolve()), str(path), sentence],
                           check=True, capture_output=True)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in source.rglob("*") if p.is_file()}

    cli = Path(KORDOC_DIR).resolve() / "node_modules/kordoc/dist/cli.js"
    report = convert(source, data / "copy", app_data=[data], kordoc=str(cli))

    assert (report["converted"], report["failed"]) == (len(CASES), [])
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in source.rglob("*") if p.is_file()}
    wiki = MarkdownFolderAdapter(data / "copy", read_only=True, glossary_dir=tmp_path / "glossary")
    for rel, (question, sentence) in CASES.items():
        hits = wiki.search(question, limit=50, per_group=2)["hits"]
        assert hits[0]["id"] == f"{rel}.md", question
        assert sentence.rstrip(".") in wiki.get_document(hits[0]["id"])["content"]
    assert {hit["group"] for hit in wiki.search("는다 한다", limit=50, per_group=2)["hits"]} <= {
        "projects/alpha", "projects/beta", "meetings", "knowledge"}
