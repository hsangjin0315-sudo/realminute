from __future__ import annotations

import types
import zipfile
from pathlib import Path

from realminute import context
from realminute.context import WeeklyPlanDoc, extract_office_text, extract_pptx_text
from realminute.recording.meeting_paths import prepare_weekly_plan_input

TRANSITIONAL = "http://schemas.openxmlformats.org/drawingml/2006/main"
STRICT = "http://purl.oclc.org/ooxml/drawingml/main"

FIRST = "주간 계획 총괄 현황"
SECOND = "누수 감지 센서 120대 배치 완료"


def _write_pptx(path: Path, drawing_ns: str, paras: list[list[str]]) -> Path:
    body = "".join(
        "<a:p>" + "".join(f"<a:r><a:t>{run}</a:t></a:r>" for run in para) + "</a:p>"
        for para in paras
    )
    slide = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"\n'
        f'       xmlns:a="{drawing_ns}"><p:cSld><p:spTree><p:sp><p:txBody>'
        f"{body}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("ppt/slides/slide1.xml", slide)
    return path


def test_strict_namespace_slide_text_matches_transitional(tmp_path):
    paras = [[FIRST], [SECOND]]
    transitional = _write_pptx(tmp_path / "transitional.pptx", TRANSITIONAL, paras)
    strict = _write_pptx(tmp_path / "strict.pptx", STRICT, paras)
    assert extract_pptx_text(strict) == extract_pptx_text(transitional)
    assert extract_pptx_text(strict) == [(1, f"{FIRST}\n{SECOND}")]


def test_strict_namespace_office_text(tmp_path):
    strict = _write_pptx(tmp_path / "strict.pptx", STRICT, [[FIRST], [SECOND]])
    text = extract_office_text(strict)
    assert FIRST in text
    assert SECOND in text


def _stub_session(tmp_path: Path):
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    return types.SimpleNamespace(session_dir=session_dir)


def _resolve_weekly_plan(path: Path):
    doc = WeeklyPlanDoc(path=str(path), doc_date="2026-09-14", match="week")

    class _Provider:
        name = "synthetic"

        def find(self, day):
            return doc

    return lambda env: _Provider()


def test_weekly_plan_input_returns_none_when_no_slide_text(tmp_path):
    empty = _write_pptx(tmp_path / "empty.pptx", TRANSITIONAL, [[""], []])
    assert extract_pptx_text(empty) == [(1, "\n")]
    context.set_weekly_plan_resolver(_resolve_weekly_plan(empty))
    try:
        out = prepare_weekly_plan_input(_stub_session(tmp_path), "2026-09-16")
    finally:
        context.set_weekly_plan_resolver(None)
    assert out is None
    assert not (tmp_path / "sess" / "inputs" / "weekly_plan.md").exists()


def test_weekly_plan_input_writes_strict_slide_text(tmp_path):
    strict = _write_pptx(tmp_path / "strict.pptx", STRICT, [[FIRST], [SECOND]])
    context.set_weekly_plan_resolver(_resolve_weekly_plan(strict))
    try:
        out = prepare_weekly_plan_input(_stub_session(tmp_path), "2026-09-16")
    finally:
        context.set_weekly_plan_resolver(None)
    assert out is not None
    content = Path(out).read_text(encoding="utf-8")
    assert FIRST in content
    assert SECOND in content
