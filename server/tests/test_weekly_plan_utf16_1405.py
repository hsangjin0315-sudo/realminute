import datetime
import json
from pathlib import Path

from realminute import context


def _run_weekly_plan(monkeypatch, capsys, doc, date="2026-03-11"):
    class Prov:
        name = "testwiki"

        def find(self, meeting_date):
            assert meeting_date == datetime.date.fromisoformat(date)
            return doc

    monkeypatch.setattr(context, "_weekly_plan_resolver", lambda env: Prov())
    rc = context.main(["weekly-plan", date, "--text"])
    out = json.loads(capsys.readouterr().out)
    return rc, out


def test_utf16_bom_wiki_plan_is_decoded(tmp_path, monkeypatch, capsys):
    wiki = tmp_path / "plan_ko.md"
    wiki.write_bytes("# 주간계획\n\n이번 주 할 일은 예산 5억원 확정이다.\n".encode("utf-16"))
    doc = context.WeeklyPlanDoc(
        path=str(wiki), doc_date="2026-03-09", match="week", source="wiki"
    )
    rc, out = _run_weekly_plan(monkeypatch, capsys, doc)
    assert rc == 0
    assert out["status"] == "ok"
    assert "예산 5억원" in (out.get("markdown") or "")
    assert "\x00" not in (out.get("markdown") or "")
    assert "\ufffd" not in (out.get("markdown") or "")


def test_utf16le_without_bom_wiki_plan_is_decoded_not_garbage(tmp_path, monkeypatch, capsys):
    wiki = tmp_path / "plan_en.md"
    wiki.write_bytes("# Weekly Plan\n\n- Budget 5M confirmed\n".encode("utf-16-le"))
    doc = context.WeeklyPlanDoc(
        path=str(wiki), doc_date="2026-03-09", match="week", source="wiki"
    )
    rc, out = _run_weekly_plan(monkeypatch, capsys, doc)
    assert rc == 0
    assert out["status"] == "ok"
    assert "Budget 5M confirmed" in (out.get("markdown") or "")
    assert "\x00" not in (out.get("markdown") or "")


def test_prepare_weekly_plan_input_decodes_utf16(tmp_path, monkeypatch):
    from realminute.recording import prepare_weekly_plan_input

    wiki = tmp_path / "plan_ko.md"
    wiki.write_bytes("# 주간계획\n\n이번 주 할 일은 예산 5억원 확정이다.\n".encode("utf-16"))
    doc = context.WeeklyPlanDoc(
        path=str(wiki), doc_date="2026-03-09", match="week", source="wiki"
    )

    class Prov:
        name = "testwiki"

        def find(self, meeting_date):
            return doc

    monkeypatch.setattr(context, "_weekly_plan_resolver", lambda env: Prov())
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    session = type("S", (), {"session_dir": session_dir})()
    out_path = prepare_weekly_plan_input(session, "2026-03-11")
    assert out_path is not None
    assert "예산 5억원" in Path(out_path).read_text(encoding="utf-8")


def test_nul_garbage_wiki_plan_is_an_error_not_ok(tmp_path, monkeypatch, capsys):
    wiki = tmp_path / "plan.md"
    wiki.write_bytes(b"a\x00\x01\x02")
    doc = context.WeeklyPlanDoc(
        path=str(wiki), doc_date="2026-03-09", match="week", source="wiki"
    )
    rc, out = _run_weekly_plan(monkeypatch, capsys, doc)
    assert rc == 1
    assert out["status"] == "error"
    assert out["error_code"] == "backend_error"
    assert "markdown" not in out
