"""weekly-plan --text: Windows(CP949) wiki plan is read; truly undecodable file is an error (#478)."""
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


def test_cp949_wiki_plan_is_decoded(tmp_path, monkeypatch, capsys):
    wiki = tmp_path / "plan.md"
    wiki.write_bytes("# 주간계획\n\n이번 주 할 일은 예산 5억원 확정이다.\n".encode("cp949"))
    doc = context.WeeklyPlanDoc(
        path=str(wiki), doc_date="2026-03-09", match="week", source="wiki"
    )
    rc, out = _run_weekly_plan(monkeypatch, capsys, doc)
    assert rc == 0
    assert out["status"] == "ok"
    assert "예산" in (out.get("markdown") or "")
    assert "\ufffd" not in (out.get("markdown") or "")


def test_undecodable_wiki_plan_is_an_error_not_header_only(tmp_path, monkeypatch, capsys):
    wiki = tmp_path / "plan.md"
    wiki.write_bytes(b"\xff\xfe\x00broken")
    doc = context.WeeklyPlanDoc(
        path=str(wiki), doc_date="2026-03-09", match="week", source="wiki"
    )
    rc, out = _run_weekly_plan(monkeypatch, capsys, doc)
    assert rc == 1
    assert out["status"] == "error"
    assert out["error_code"] == "backend_error"
    assert "markdown" not in out


def test_missing_wiki_plan_file_is_an_error(tmp_path, monkeypatch, capsys):
    doc = context.WeeklyPlanDoc(
        path=str(tmp_path / "no-such-plan.md"),
        doc_date="2026-03-09",
        match="week",
        source="wiki",
    )
    rc, out = _run_weekly_plan(monkeypatch, capsys, doc)
    assert rc == 1
    assert out["status"] == "error"
    assert out["error_code"] == "backend_error"
    assert "markdown" not in out


def test_prepare_weekly_plan_input_decodes_cp949(tmp_path, monkeypatch):
    from realminute.recording import prepare_weekly_plan_input

    wiki = tmp_path / "plan.md"
    wiki.write_bytes("# 주간계획\n\n예산 5억원 확정\n".encode("cp949"))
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
    assert "예산" in Path(out_path).read_text(encoding="utf-8")
