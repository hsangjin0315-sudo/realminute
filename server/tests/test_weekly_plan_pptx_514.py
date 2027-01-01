"""weekly-plan --text: missing/corrupt PPTX is an error, not header-only ok (#514)."""
import datetime
import json
import zipfile

from realminute import context

_DRAWINGML_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


def _make_min_pptx(path, slides):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        for num, paras in slides.items():
            body = "".join(
                "<a:p>"
                + "".join(f"<a:r><a:t>{run}</a:t></a:r>" for run in para)
                + "</a:p>"
                for para in paras
            )
            zf.writestr(
                f"ppt/slides/slide{num}.xml",
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
                f' xmlns:a="{_DRAWINGML_NS}"><p:cSld><p:spTree><p:sp><p:txBody>'
                f"{body}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
            )
    return path


def _run(monkeypatch, capsys, doc, date="2026-09-16"):
    class Prov:
        name = "testpptx"

        def find(self, meeting_date):
            assert meeting_date == datetime.date.fromisoformat(date)
            return doc

    monkeypatch.setattr(context, "_weekly_plan_resolver", lambda env: Prov())
    rc = context.main(["weekly-plan", date, "--text"])
    out = json.loads(capsys.readouterr().out)
    return rc, out


def _pptx_doc(path):
    return context.WeeklyPlanDoc(
        path=str(path), doc_date="2026-09-14", match="week", source="pptx"
    )


def test_missing_pptx_is_an_error_not_header_only(tmp_path, monkeypatch, capsys):
    rc, out = _run(monkeypatch, capsys, _pptx_doc(tmp_path / "no-such-plan.pptx"))
    assert rc == 1
    assert out["status"] == "error"
    assert out["error_code"] == "backend_error"
    assert "markdown" not in out


def test_corrupt_pptx_is_an_error_not_header_only(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "plan.pptx"
    bad.write_text("this is not a zip", encoding="utf-8")
    rc, out = _run(monkeypatch, capsys, _pptx_doc(bad))
    assert rc == 1
    assert out["status"] == "error"
    assert out["error_code"] == "backend_error"
    assert "markdown" not in out


def test_slide_less_pptx_is_an_error_not_header_only(tmp_path, monkeypatch, capsys):
    empty = tmp_path / "empty.pptx"
    with zipfile.ZipFile(empty, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
    rc, out = _run(monkeypatch, capsys, _pptx_doc(empty))
    assert rc == 1
    assert out["status"] == "error"
    assert out["error_code"] == "backend_error"
    assert "markdown" not in out


def test_valid_pptx_still_ok(tmp_path, monkeypatch, capsys):
    good = _make_min_pptx(tmp_path / "plan.pptx", {1: [["weekly content"]]})
    rc, out = _run(monkeypatch, capsys, _pptx_doc(good))
    assert rc == 0
    assert out["status"] == "ok"
    assert "weekly content" in (out.get("markdown") or "")
