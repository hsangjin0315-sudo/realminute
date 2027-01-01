import itertools
import os
import sys
from unittest.mock import patch

import pytest

from realminute import authoring_choices, desktop_cli, reference_consent, source_tools
from test_solo_server import MINUTES, Harness, meeting, settled, write
from test_source_index import _call_search, wait

pytest.importorskip("mcp")

CLAUDE = {"choice": "claude", "sends_to": ["claude"]}


@pytest.mark.parametrize("options", [{}, {"semantic": False}], ids=["default", "words"])
@pytest.mark.skipif(sys.platform != "linux", reason="requires the Linux folder marker")
def test_folder_connection_refuses_missing_birthtime(tmp_path, options):
    from realminute import solo_setup
    from realminute_connect import selected_folder
    from realminute_connect.convert import Refused

    folder = tmp_path / "docs"
    folder.mkdir()
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        info = os.fstat(fd)
        if hasattr(info, "st_birthtime"):
            pytest.skip("requires fstat without st_birthtime")
        assert info.st_dev and info.st_ino
        assert selected_folder._marker(fd) == [info.st_dev, info.st_ino, 0]
    finally:
        os.close(fd)

    def check(harness, data, client, backend):
        with patch.object(solo_setup, "public_error", wraps=solo_setup.public_error) as error:
            status, reply = client.call("POST", "/api/source-folder", {"dir": str(folder), **options})
        assert status == 400 and "안전하게 열 수 없습니다" in reply["error"], reply
        error.assert_called_once()
        refused = error.call_args.args[0]
        assert isinstance(refused, Refused)
        assert isinstance(refused.__cause__, selected_folder.SourceUnreachable)
        assert not (data / "source_search" / "source.json").exists()
        status, shown = client.call("GET", "/api/source-folder")
        assert status == 200 and shown["supported"] and shown["folder"] == "", shown

    Harness(check).run()


def test_the_folder_is_searched_only_after_the_consent_question(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "plan.md").write_text("# 합성 계획\n\n분기 점검 예산은 합성값 7731입니다.\n", encoding="utf-8")
    (folder / "report.hwp").write_text("합성 문서 예산 9991", encoding="utf-8")
    searched = []

    def writer(tool, env, system, material, send, *, model="", source=None, company=False):
        if source is not None:
            searched.append(_call_search(source.with_ticket, "분기 점검 예산"))
        return MINUTES

    def check(harness, data, client, backend):
        assert client.call("POST", "/api/authoring", {"provider": "claude", "consent": True, "auto": False})[0] == 200
        status, shown = client.call("GET", "/api/source-folder")
        assert status == 200 and shown["supported"] and shown["folder"] == "", shown
        assert client.call("POST", "/api/source-folder", {"dir": str(data)})[0] == 400
        assert client.call("POST", "/api/source-folder", {"dir": "docs"})[0] == 400
        assert client.call("POST", "/api/source-folder", {"dir": str(folder)}, csrf=False)[0] == 403
        status, shown = client.call("POST", "/api/source-folder", {"dir": str(folder)})
        assert status == 200 and shown["folder"] == str(folder.resolve()), shown

        def status_now():
            return client.call("GET", "/api/source-folder")[1]

        wait(lambda: status_now()["state"] == "missing_model")
        assert not (data / "source_search" / "copy").exists()

        status, words = client.call("POST", "/api/source-folder", {"semantic": False})
        assert status == 200 and words["state"] not in ("missing_model", "failed", "indexing"), words
        wait(lambda: status_now()["state"] == "ready")
        assert client.call("POST", "/api/source-folder", {"semantic": True})[0] == 200
        wait(lambda: status_now()["state"] == "missing_model")

        _, listing = client.call("GET", "/api/meetings/authoring-choices")
        assert listing["reference_consent_writers"] == ["claude"]
        session = meeting(backend, "claude")
        body = {"session_id": session.session_id, "dry_run": False, "audience": "internal", "author_choice": CLAUDE}
        status, answer = client.call("POST", "/api/meetings/transcribe", body)
        assert (status, answer["block"]) == (409, "reference-consent-required"), answer
        assert not searched

        status, answer = client.call("POST", "/api/meetings/transcribe", {
            **body, "reference_consent": {"decision": "once", "places": ["claude"]}})
        assert status == 202, answer
        job = settled(backend, answer["job_id"])
        assert job["stage"] in ("review_pending", "completed"), job
        assert searched and all(reply["status"] == "ok" and reply["results"] for reply in searched), searched
        assert "7731" in searched[0]["results"][0]["snippet"]
        assert "9991" not in str(searched[0])
        assert searched[0]["warnings"] == [source_tools.SEARCH_WARNINGS["semantic_unavailable"]]
        report = session.last_report_text
        assert "자료 검색 1회" in report and source_tools.SEARCH_WARNINGS["semantic_unavailable"] in report, report

        assert client.call("DELETE", "/api/source-folder", {})[0] == 200
        assert reference_consent.mcp_search_command() == "" and (folder / "plan.md").is_file()
        _, listing = client.call("GET", "/api/meetings/authoring-choices")
        assert listing["reference_consent_writers"] == []

    with patch.object(desktop_cli, "unusable_reason", lambda *a: ""), patch.object(desktop_cli, "write", writer):
        Harness(check).run()


def test_the_reference_consent_preference_can_be_saved_on_the_pc_app():
    def check(harness, data, client, backend):
        status, answer = client.call("POST", "/api/meetings/reference-consent",
                                     {"places": ["claude"], "mode": "always"})
        assert (status, answer.get("reference_consent")) == (200, {"claude": "always"}), answer

    Harness(check).run()


def test_writing_reports_a_folder_replacement_after_its_first_search(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "plan.md").write_text("# 합성 계획\n\n분기 점검 예산 7731\n", encoding="utf-8")
    replies = []

    def writer(tool, env, system, material, send, *, model="", source=None, company=False):
        if source is not None and not replies:
            replies.append(_call_search(source.with_ticket, "분기 점검 예산"))
            folder.rename(tmp_path / "old-docs")
            folder.mkdir()
            (folder / "plan.md").write_text("# 교체 자료\n\n분기 점검 예산 1187\n", encoding="utf-8")
            replies.append(_call_search(source.with_ticket, "분기 점검 예산"))
        return MINUTES

    def check(harness, data, client, backend):
        assert client.call("POST", "/api/authoring", {"provider": "claude", "consent": True, "auto": False})[0] == 200
        assert client.call("POST", "/api/source-folder", {"dir": str(folder)})[0] == 200
        session = meeting(backend, "claude")
        status, answer = client.call("POST", "/api/meetings/transcribe", {
            "session_id": session.session_id, "dry_run": False, "audience": "internal", "author_choice": CLAUDE,
            "reference_consent": {"decision": "once", "places": ["claude"]},
        })
        assert status == 202, answer
        assert settled(backend, answer["job_id"])["stage"] in ("review_pending", "completed")
        assert "7731" in replies[0]["results"][0]["snippet"]
        warning = source_tools.SEARCH_WARNINGS["source_unreachable"]
        assert replies[1] == {"status": "ok", "results": [], "warnings": [warning]}
        assert warning in session.last_report_text
        assert client.call("GET", "/api/source-folder")[1]["state"] == "unreachable"

    with patch.object(desktop_cli, "unusable_reason", lambda *a: ""), patch.object(desktop_cli, "write", writer):
        Harness(check).run()


@pytest.mark.parametrize("connected, provider, admin, answer", itertools.product(
    (False, True), ("claude", "codex", "opencode", "gemini", "local"), (False, True),
    ("unanswered", "once", "always", "refuse")))
def test_who_may_search_the_folder(tmp_path, connected, provider, admin, answer):
    host = authoring_choices.Host(
        connected=lambda: (provider, {provider: authoring_choices.HostAI(provider, provider, frozenset({provider}),
                                                                         lambda *a: "")}),
        voice=frozenset, inputs=lambda *a: {})
    reference_consent.use_folder_search((lambda: "[]") if connected else None)
    try:
        choice, refused = authoring_choices._pick_host(host, "", "", {provider: {"excerpts": admin}})
        searches = connected and provider in ("claude", "codex", "opencode")
        assert not refused and choice.excerpts is (searches and admin) and choice.admin_allows_sources is admin
        assert reference_consent.supports_reference_consent(provider) is searches
        assert reference_consent.uses_mcp_tools(provider) is searches
        if searches:
            action = reference_consent.decide_start(
                press="editor", ai="tools", admin_excerpts=admin, tools_locked=True, answer=answer)[1]
            assert (action == "with") is (admin and answer in ("once", "always"))
            assert (action == "hold") is (admin and answer == "unanswered")
    finally:
        reference_consent.use_folder_search(None)
