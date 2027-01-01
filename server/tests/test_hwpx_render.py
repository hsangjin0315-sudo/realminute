from __future__ import annotations

import importlib
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

import pytest

from realminute import web

ROOT = Path(__file__).resolve().parents[2]

MINUTES = """# 새벼리컨설팅 주간 회의록
- 가상 회의실

## 회의 개요
- 일시: 2026-01-05
  - 온라인 참여 포함

### 누수 감지 실증
- 센서 배치안을 검토함
  - 2구역부터 설치
- ※ 수치는 모두 가상임

| 항목 | 담당 | 기한 | 비고 |
|---|---|---|---|
| 배치도 작성 | 김가상 | 1월 12일 | 초안 |

| 구분 | 값 |
|---|---|
| 센서 | 12 |

## [붙임] 참고 자료
- 참고 목록
""" + "".join(f"- 가상 논의 항목 {n}번은 다음 회의에서 다시 확인하기로 함\n" for n in range(300))


@pytest.mark.parametrize("template_id", web._MEET_HWPX_TEMPLATES)
def test_long_minutes_with_two_tables_and_photos_render(tmp_path, template_id):
    image = pytest.importorskip("PIL.Image")
    with mock.patch.object(web, "REPO_ROOT", ROOT):
        template, profile = web.MeetingsHandlerMixin()._meet_hwpx_template_paths(template_id)
    assert template.parent == ROOT / "templates" / "hwpx"
    minutes = tmp_path / "minutes.md"
    minutes.write_text(MINUTES, encoding="utf-8")
    photos = []
    for n in range(5):
        photo = tmp_path / f"photo{n}.jpg"
        image.new("RGB", (400, 300), (40 * n, 90, 140)).save(photo)
        photos += ["--photo", str(photo)]
    output = tmp_path / "out.hwpx"

    proc = subprocess.run(
        [sys.executable, str(ROOT / ".agents" / "tools" / "render_hwpx.py"), str(minutes),
         "--template", str(template), "--profile", str(profile), "--output", str(output),
         "--verify", *photos],
        capture_output=True, text=True, timeout=120)

    assert proc.returncode == 0, proc.stderr
    with zipfile.ZipFile(output) as package:
        section = package.read("Contents/section0.xml").decode("utf-8")
        pictures = [name for name in package.namelist() if name.startswith("BinData/")]
    for text in ("새벼리컨설팅 주간 회의록", "배치도 작성", "센서", "가상 논의 항목 299번"):
        assert text in section
    assert len(pictures) == 5


@pytest.mark.parametrize("tables", [
    pytest.param("| 안건 |\n|---|\n| 센서 배치 |\n", id="one-column"),
    pytest.param("| 항목 | 담당 |\n|---|---|\n", id="header-only"),
    pytest.param("| 가 | 나 | 다 | 라 | 마 | 바 |\n|---|---|---|---|---|---|\n| 1 | 2 | 3 | 4 | 5 | 6 |\n\n"
                 "| 안건 |\n|---|\n", id="six-columns-then-one-header"),
])
def test_narrow_and_header_only_tables_render(tmp_path, tables):
    template_id = web._MEET_HWPX_DEFAULT_TEMPLATE
    minutes = tmp_path / "minutes.md"
    minutes.write_text(f"# 가상 회의록\n- 가상 회의실\n\n## 논의\n{tables}", encoding="utf-8")
    output = tmp_path / "out.hwpx"

    proc = subprocess.run(
        [sys.executable, str(ROOT / ".agents" / "tools" / "render_hwpx.py"), str(minutes),
         "--template", str(ROOT / "templates" / "hwpx" / f"{template_id}.hwpx"),
         "--profile", str(ROOT / "templates" / "hwpx" / f"{template_id}.profile.json"),
         "--output", str(output), "--verify"],
        capture_output=True, text=True, timeout=120)

    assert proc.returncode == 0, proc.stderr
    with zipfile.ZipFile(output) as package:
        section = package.read("Contents/section0.xml").decode("utf-8")
    assert section.count("<hp:tbl ") == 1 + tables.count("|---|\n")


@pytest.fixture
def hwpx_xml(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / ".agents" / "tools"))
    return importlib.import_module("hwpx_xml")


@pytest.mark.parametrize("template_id", web._MEET_HWPX_TEMPLATES)
def test_xml_parts_keep_their_bytes_when_nothing_changes(hwpx_xml, template_id):
    with zipfile.ZipFile(ROOT / "templates" / "hwpx" / f"{template_id}.hwpx") as package:
        for part in ("Contents/section0.xml", "Contents/header.xml", "Contents/content.hpf"):
            source = package.read(part)
            assert hwpx_xml.serialize_with_source_namespaces(ElementTree.fromstring(source), source) == source.replace(
                b"<hp:t></hp:t>", b"<hp:t/>")


def test_written_xml_escapes_text_and_attributes(hwpx_xml):
    source = b'<a xmlns="urn:default" xmlns:p="urn:p"/>'
    root = ElementTree.fromstring(source)
    child = ElementTree.SubElement(root, "{urn:p}b", {"{http://www.w3.org/XML/1998/namespace}space": "\"<&>\t\n\r'"})
    child.text = "<&>\r\"'"
    child.tail = "]]>&"
    ElementTree.SubElement(root, "{urn:p}c").text = ""

    written = hwpx_xml.serialize_with_source_namespaces(root, source)

    assert written.split(b"\n", 1)[1].decode("utf-8") == (
        '<a xmlns="urn:default" xmlns:p="urn:p"><p:b xml:space="&quot;&lt;&amp;&gt;&#9;&#10;&#13;\'">'
        '&lt;&amp;&gt;&#13;"\'</p:b>]]&gt;&amp;<p:c></p:c></a>')
    parsed = ElementTree.fromstring(written)
    assert (parsed[0].items(), parsed[0].text, parsed[0].tail) == (child.items(), child.text, child.tail)
