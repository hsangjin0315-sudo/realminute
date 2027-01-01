from __future__ import annotations

import itertools
import os
import subprocess
import sys
from pathlib import Path

import pytest

from realminute_connect import convert as conv
from realminute_connect.server import main


@pytest.fixture(autouse=True)
def fake_kordoc(monkeypatch):
    monkeypatch.setattr(conv, "_markdown", lambda command, name, data: data.decode("utf-8"))
    for name in conv.APP_DATA_ENV:
        monkeypatch.delenv(name, raising=False)


def run(source: Path, copy: Path, data: Path) -> dict:
    return conv.convert(source, copy, app_data=[data], kordoc=sys.executable)


def put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def snapshot(folder: Path) -> dict:
    return {p.relative_to(folder).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in folder.rglob("*") if p.is_file() and not p.is_symlink()}


@pytest.fixture
def folders(tmp_path):
    source, data = tmp_path / "source", tmp_path / "app"
    source.mkdir()
    data.mkdir()
    return source, data / "copy", data


def test_only_documents_are_copied_and_the_source_is_not_touched(folders, tmp_path):
    source, copy, data = folders
    put(source / "projects/alpha/plan.hwp", "plan")
    put(source / "report.PDF", "report")
    for skipped in (".hidden.docx", ".secret/a.docx", "~$lock.docx", "voice.m4a", "sheet.xlsx"):
        put(source / skipped, "no")
    outside = put(tmp_path / "outside/leak.docx", "leak")
    (source / "link.docx").symlink_to(outside)
    (source / "linked").symlink_to(outside.parent, target_is_directory=True)
    before = snapshot(source)

    report = run(source, copy, data)

    assert (report["converted"], report["failed"], report["complete"]) == (2, [], True)
    assert sorted(snapshot(copy).keys() - {".lock", conv.RECORD_NAME}) == ["projects/alpha/plan.hwp.md", "report.PDF.md"]
    assert snapshot(source) == before
    assert run(source, copy, data)["unchanged"] == 2
    put(source / "report.PDF", "report, second version")
    assert run(source, copy, data)["converted"] == 1
    assert "second version" in (copy / "report.PDF.md").read_text(encoding="utf-8")


def test_text_of_a_document_is_not_read_as_front_matter(folders):
    source, copy, data = folders
    put(source / "a.docx", "---\nproject: other\ntype: minutes\n---\nbody")
    run(source, copy, data)
    assert (copy / "a.docx.md").read_text(encoding="utf-8").startswith("---\ntitle: a.docx\n---\n\n---\nproject")


PLACES = ("same", "inside_source", "around_source", "in_app", "outside_app", "app_itself", "other_case")
SOURCES = ("apart", "holds_app", "in_app")


@pytest.mark.parametrize("copy_place, source_place", list(itertools.product(PLACES, SOURCES)))
def test_folder_table(tmp_path, copy_place, source_place):
    data = tmp_path / "root" / "app"
    source = {"apart": tmp_path / "root" / "docs", "holds_app": tmp_path / "root", "in_app": data / "docs"}[source_place]
    data.mkdir(parents=True)
    source.mkdir(exist_ok=True)
    copy = {"same": source, "inside_source": source / "c", "around_source": source.parent, "in_app": data / "copy",
            "outside_app": tmp_path / "elsewhere", "app_itself": data,
            "other_case": source.parent / source.name.upper() / "c"}[copy_place]
    if copy_place == "other_case" and not (source.parent / source.name.upper()).exists():
        pytest.skip("case-sensitive file system")
    accepted = copy_place == "in_app" and source_place == "apart"
    if accepted:
        conv.check_folders(source.resolve(), copy.resolve(), [data.resolve()])
    else:
        reason = "원본 폴더와 달라야" if copy_place in ("same", "inside_source", "around_source", "other_case") else ""
        with pytest.raises(conv.Refused, match=reason):
            conv.check_folders(source.resolve(), copy.resolve(), [data.resolve()])


def test_refused_runs_change_nothing(folders, tmp_path):
    source, copy, data = folders
    put(source / "a.docx", "a")
    with pytest.raises(conv.Refused):
        conv.convert(source, copy, app_data=[], kordoc=sys.executable)
    mine = put(data / "mine/keep.txt", "keep").parent
    with pytest.raises(conv.Refused):
        run(source, mine, data)
    assert sorted(p.name for p in mine.iterdir()) == ["keep.txt"]
    run(source, copy, data)
    other = tmp_path / "other"
    other.mkdir()
    before = snapshot(copy)
    with pytest.raises(conv.Refused):
        run(other, copy, data)
    with pytest.raises(conv.Refused):
        run(tmp_path / "gone", copy, data)
    assert snapshot(copy) == before


@pytest.mark.parametrize("original, state, scan",
                         list(itertools.product(("kept", "deleted"), ("ours", "edited", "link", "missing"),
                                                ("complete", "incomplete"))))
def test_removal_table(folders, tmp_path, monkeypatch, original, state, scan):
    source, copy, data = folders
    put(source / "sub/a.docx", "a")
    run(source, copy, data)
    target = copy / "sub/a.docx.md"
    outside = put(tmp_path / "outside.md", target.read_text(encoding="utf-8"))
    if state == "edited":
        put(target, "written by someone else")
    elif state == "link":
        target.unlink()
        target.symlink_to(outside)
    elif state == "missing":
        target.unlink()
    if original == "deleted":
        (source / "sub/a.docx").unlink()
    if scan == "incomplete":
        real = os.walk

        def walk(top, onerror=None, **kwargs):
            onerror(PermissionError("denied"))
            return real(top, **kwargs)

        monkeypatch.setattr(conv.os, "walk", walk)

    report = run(source, copy, data)

    removed = original == "deleted" and state == "ours" and scan == "complete"
    assert report["removed"] == int(removed)
    assert outside.exists()
    if original == "deleted" and state in ("edited", "link") and scan == "complete":
        assert [rel for rel, _ in report["failed"]] == ["sub/a.docx"]
    if state == "edited":
        assert target.read_text(encoding="utf-8") == "written by someone else"
    if state == "link":
        assert target.is_symlink()
    if state == "ours":
        assert target.exists() is not removed
    assert report["complete"] is (scan == "complete")


def test_a_folder_link_in_the_copy_is_not_followed(folders, tmp_path):
    source, copy, data = folders
    put(source / "sub/a.docx", "a")
    run(source, copy, data)
    outside = tmp_path / "outside"
    outside.mkdir()
    (copy / "sub").rename(tmp_path / "moved")
    put(outside / "a.docx.md", (tmp_path / "moved/a.docx.md").read_text(encoding="utf-8"))
    (copy / "sub").symlink_to(outside, target_is_directory=True)
    put(source / "sub/a.docx", "new text")
    assert run(source, copy, data)["failed"]
    (source / "sub/a.docx").unlink()
    assert run(source, copy, data)["removed"] == 0
    assert (outside / "a.docx.md").is_file()


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs file modes")
def test_an_unreadable_folder_keeps_the_copies(folders, capsys):
    source, copy, data = folders
    put(source / "sub/a.docx", "a")
    run(source, copy, data)
    args = ["convert", str(source), str(copy), "--app-data", str(data), "--kordoc", sys.executable]
    for locked in (source / "sub", source):
        locked.chmod(0)
        try:
            assert main(args) == 1
        finally:
            locked.chmod(0o755)
        assert (copy / "sub/a.docx.md").is_file()
    assert "지우지 않았습니다" in capsys.readouterr().out


def test_a_failed_file_is_listed_and_loses_its_old_copy(folders, monkeypatch, capsys):
    source, copy, data = folders
    put(source / "a.docx", "a")
    run(source, copy, data)
    put(source / "a.docx", "changed text")

    def broken(command, name, data):
        raise ValueError("문서를 읽지 못했습니다")

    monkeypatch.setattr(conv, "_markdown", broken)
    assert main(["convert", str(source), str(copy), "--app-data", str(data), "--kordoc", sys.executable]) == 1
    out = capsys.readouterr().out
    assert "전체 열람 공통 자료" in out and "실패: a.docx" in out
    assert not (copy / "a.docx.md").exists()


def test_kordoc_runs_offline_on_a_temporary_copy(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setenv("SOME_API_KEY", "secret")
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(argv=argv, env=kwargs["env"])
        Path(argv[argv.index("-o") + 1]).write_text("text", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(conv.subprocess, "run", fake_run)
    assert conv._markdown(["kordoc"], "dir/name.HWP", b"x") == "text"
    assert seen["env"]["KORDOC_OFFLINE"] == seen["env"]["KORDOC_NO_HANCOM"] == "1"
    assert "SOME_API_KEY" not in seen["env"]
    assert Path(seen["argv"][1]).name == "document.hwp"
    assert seen["argv"][seen["argv"].index("--ocr-mode") + 1] == "off"


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs file modes")
@pytest.mark.parametrize("failures, then", list(itertools.product((1, 2, 3), ("update", "delete"))))
def test_repeated_write_failures_do_not_orphan_the_copy(folders, failures, then):
    source, copy, data = folders
    put(source / "sub/a.docx", "secretword")
    run(source, copy, data)
    (copy / "sub").chmod(0o555)
    try:
        for attempt in range(failures):
            put(source / "sub/a.docx", "new" + " text" * attempt)
            assert run(source, copy, data)["failed"]
    finally:
        (copy / "sub").chmod(0o755)

    if then == "delete":
        (source / "sub/a.docx").unlink()
    report = run(source, copy, data)

    assert report["failed"] == []
    if then == "delete":
        assert not (copy / "sub/a.docx.md").exists()
    else:
        assert "secretword" not in (copy / "sub/a.docx.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("failure, state", list(itertools.product(
    ("error", "empty", "timeout", "unreadable_source"), ("ours", "edited", "missing", "none"))))
def test_failed_conversion_table(folders, monkeypatch, failure, state):
    source, copy, data = folders
    put(source / "a.docx", "secretword")
    if state != "none":
        run(source, copy, data)
    target = copy / "a.docx.md"
    if state == "edited":
        put(target, "written by someone else")
    elif state == "missing":
        target.unlink()
    put(source / "a.docx", "changed text")

    def broken(*args):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("kordoc", 1)
        if failure == "unreadable_source":
            raise PermissionError("denied")
        raise ValueError("문서를 읽지 못했습니다" if failure == "error" else "글자가 없습니다")

    monkeypatch.setattr(conv, "_read_source" if failure == "unreadable_source" else "_markdown", broken)
    report = run(source, copy, data)

    assert [rel for rel, _ in report["failed"]] == ["a.docx"]
    if state == "edited":
        assert target.read_text(encoding="utf-8") == "written by someone else"
    else:
        kept = state == "ours" and failure == "unreadable_source"
        assert target.exists() is kept
        assert ("이전 사본" in report["failed"][0][1]) is (failure == "unreadable_source" and state != "none")


@pytest.mark.parametrize("place", ("meetings/m1", "_trash/m1", "m1"))
def test_meeting_folders_of_an_undeclared_app_folder_are_left_out(folders, tmp_path, place):
    source, copy, data = folders
    put(source / place / "inputs/attachments/hr.docx", "private")
    put(source / "open.docx", "open")
    run(source, copy, data)
    put(source / place / "metadata.json", "{}")

    report = run(source, copy, data)

    assert sorted(p.name for p in copy.rglob("*.md")) == ["open.docx.md"]
    assert report["meetings"] == 1
    for inside in (source / place, source / place / "inputs"):
        with pytest.raises(conv.Refused):
            run(inside, data / "other", data)


def test_markdown_is_copied_as_it_is_and_needs_no_converter(folders):
    source, copy, data = folders
    put(source / "a/note.md", "---\nproject: alpha\n---\nbody")
    put(source / "a/plan.hwp", "plan")

    report = conv.convert(source, copy, app_data=[data], kordoc=None)

    assert report["converted"] == 1 and report["documents"] == 2
    assert [(rel, reason.split(".")[0]) for rel, reason in report["failed"]] == [("a/plan.hwp", conv.NO_CONVERTER)]
    assert (copy / "a/note.md").read_text(encoding="utf-8") == "---\nproject: alpha\n---\nbody"
    (source / "a/note.md").unlink()
    assert conv.convert(source, copy, app_data=[data], kordoc=None)["removed"] == 1
    assert not (copy / "a/note.md").exists()


def test_kordoc_command_finds_the_bundled_node_exe(tmp_path):
    bin_dir = tmp_path / "bin"
    cli = bin_dir / "kordoc/dist/cli.js"
    cli.parent.mkdir(parents=True)
    cli.write_text("module.exports = 1;", encoding="utf-8")
    (bin_dir / "node.exe").write_bytes(b"MZ")

    assert conv.kordoc_command(str(cli)) == [str(bin_dir / "node.exe"), str(cli)]
    assert conv.kordoc_command((str(bin_dir / "node.exe"), str(cli))) == [str(bin_dir / "node.exe"), str(cli)]
    with pytest.raises(conv.Refused):
        conv.kordoc_command((str(bin_dir / "node.exe"), str(tmp_path / "missing.js")))


def test_a_stop_leaves_the_rest_for_the_next_run(folders):
    source, copy, data = folders
    for name in ("a.md", "b.md"):
        put(source / name, name)

    assert conv.convert(source, copy, app_data=[data], kordoc=None, should_stop=lambda: True)["stopped"]
    assert not list(copy.glob("*.md"))
    assert conv.convert(source, copy, app_data=[data], kordoc=None)["converted"] == 2
