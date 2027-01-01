from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from contextlib import AsyncExitStack
from pathlib import Path

import pytest

from realminute import reference_consent, source_tools
from realminute_connect import selected_folder
from realminute_connect.adapter import NotFound
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter
from test_source_index import world as world

DAY = "2026-01-14"
DOCUMENT = "2026-01-14-plan.md"
TOKEN = "orangewren"
BODY = f"# Synthetic {TOKEN}\n\nThe budget belongs to {TOKEN}.\n"
UNREACHABLE = source_tools.SEARCH_WARNINGS["source_unreachable"]


def _md(path: Path, text: str = BODY) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _replace(folder: Path, other: Path) -> None:
    folder.rename(folder.with_name(folder.name + "-old"))
    other.rename(folder)


def _change(case, index, world, root, document, scratch):
    if case in {"delete_busy", "delete", "delete_beside_denied"}:
        document.unlink()
        if case == "delete_busy":
            world.backend.busy = True
            index.round()
        if case == "delete_beside_denied":
            (root / "denied").mkdir()
            (root / "denied").chmod(0)
    elif case == "root_deleted_restart":
        shutil.rmtree(root)
        assert world.make().status()["state"] == "unreachable"
    elif case in {"file_unreadable", "subfolder_unreadable", "root_unreadable"}:
        target = {"file_unreadable": document, "subfolder_unreadable": document.parent, "root_unreadable": root}[case]
        target.chmod(0)
    elif case in {"root_replaced", "parent_replaced", "before_process_started"}:
        target = root.parent if case == "parent_replaced" else root
        replacement = scratch / "replacement"
        _md(replacement / document.relative_to(target), BODY.replace("Synthetic", "Replacement"))
        _replace(target, replacement)
        index.round()
        index.round()
    elif case in {"root_link", "parent_link", "file_link", "same_root_link", "subfolder_link", "hard_link"}:
        outside = scratch / "outside"
        _md(outside / "sub" / DOCUMENT, BODY.replace("Synthetic", "Outside"))
        if case == "hard_link":
            document.unlink()
            os.link(outside / "sub" / DOCUMENT, document)
        elif case in {"file_link", "same_root_link"}:
            document.unlink()
            target = outside / "sub" / DOCUMENT
            if case == "same_root_link":
                target = root / ".hidden" / DOCUMENT
                _md(target)
            document.symlink_to(target)
        else:
            target = {"root_link": root, "parent_link": root.parent, "subfolder_link": document.parent}[case]
            old = scratch / "moved"
            target.rename(old)
            target.symlink_to(old, target_is_directory=True)
        index.round()
        index.round()
    elif case in {"root_meeting", "parent_meeting", "subfolder_meeting"}:
        target = {"root_meeting": root, "parent_meeting": root.parent, "subfolder_meeting": document.parent}[case]
        (target / "metadata.json").write_text("{}", encoding="utf-8")
    elif case == "legacy_settings":
        settings = index.folder / "source.json"
        value = json.loads(settings.read_text(encoding="utf-8"))
        settings.write_text(json.dumps({"folder": value["folder"], "semantic": value["semantic"]}), encoding="utf-8")
        assert world.make().status()["state"] == "unreachable"
    elif case == "hidden":
        document.parent.rename(root / ".hidden")
    elif case == "non_markdown":
        for suffix in (".hwp", ".hwpx", ".docx", ".pdf"):
            document.with_suffix(suffix).write_text(BODY, encoding="utf-8")
        document.unlink()
    elif case == "reconnect":
        index.disconnect()
        index.connect(root, semantic=False)
    else:
        raise AssertionError(case)


CASES = (
    "delete_busy", "delete", "delete_beside_denied", "root_deleted_restart", "file_unreadable",
    "subfolder_unreadable", "root_unreadable", "root_replaced", "parent_replaced", "before_process_started",
    "root_link", "parent_link", "file_link", "same_root_link", "subfolder_link", "hard_link", "root_meeting",
    "parent_meeting", "subfolder_meeting", "legacy_settings", "hidden", "non_markdown", "reconnect",
)
ROOT_FAILURES = {
    "root_deleted_restart", "root_unreadable", "root_replaced", "parent_replaced", "before_process_started",
    "root_link", "parent_link", "root_meeting", "parent_meeting", "legacy_settings", "reconnect",
}


@pytest.mark.parametrize("case", CASES)
def test_originals_at_every_read_exit(world, tmp_path, case):
    if (case.endswith("_unreadable") or case == "delete_beside_denied") and (os.name == "nt" or os.geteuid() == 0):
        pytest.skip("needs POSIX permissions")
    root = tmp_path / "selected" / "docs"
    document = root / "sub" / DOCUMENT
    _md(document)
    index = world.make()
    index.connect(root, semantic=False)
    word_command = index.search_command()
    index.set_semantic(True)
    index.round()
    assert index.status()["state"] == "ready"
    meaning_command = index.search_command()
    assert not (index.folder / "copy").exists()

    proof = reference_consent.make_proof(reference_consent.LOCAL_ACCOUNT_ID, ["claude"], "once")

    async def check():
        async with AsyncExitStack() as stack:
            clients = []
            for command in (word_command, meaning_command):
                ticket = reference_consent.issue_ticket(world.data, proof, place="claude", command=command)
                assert ticket is not None
                upstream = await stack.enter_async_context(source_tools.McpUpstreamClient(json.loads(command)))
                client = source_tools.SourceToolSession(ticket, upstream=upstream)
                first = await client.call("search", query=TOKEN)
                assert first["status"] == "ok" and first["results"][0]["title"] == f"Synthetic {TOKEN}"
                assert "warnings" not in first
                handle = first["results"][0]["handle"]
                assert TOKEN in (await client.call("open_document", handle=handle))["results"][0]["content"]
                assert (await client.call("find_by_date", date=DAY))["results"][0]["handle"] == handle
                clients.append((client, upstream, handle))

            _change(case, index, world, root, document, tmp_path)
            for client, upstream, handle in clients:
                for op, inputs in (("search", {"query": TOKEN}), ("find_by_date", {"date": DAY})):
                    reply = await client.call(op, **inputs)
                    assert reply["status"] == "ok" and reply["results"] == [], reply
                    assert (UNREACHABLE in reply.get("warnings", [])) is (case in ROOT_FAILURES), reply
                with pytest.raises(source_tools.UpstreamError):
                    await upstream.get_document(f"sub/{DOCUMENT}")
                opened = await client.call("open_document", handle=handle)
                assert not opened.get("results") and TOKEN not in json.dumps(opened), opened

            if case == "before_process_started":
                async with source_tools.McpUpstreamClient(json.loads(meaning_command)) as late:
                    assert await late.search(TOKEN) == []
                    assert late.last_warnings == ["source_unreachable"]

    try:
        asyncio.run(check())
    finally:
        denied = {"file_unreadable": document, "subfolder_unreadable": document.parent,
                  "root_unreadable": root, "delete_beside_denied": root / "denied"}.get(case)
        if denied is not None and denied.exists():
            denied.chmod(0o700)


def test_reconnect_keeps_original_and_legacy_copy_hashes(world, tmp_path):
    source = tmp_path / "original"
    doc = source / DOCUMENT
    _md(doc)
    index = world.make()
    copy = index.folder / "copy"
    _md(copy / DOCUMENT, "# Legacy\n\nsecondwren")
    _md(copy / ".source-copy.json", "{}")
    protected = (doc, copy / DOCUMENT, copy / ".source-copy.json")
    hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in protected]

    async def check(command):
        async with source_tools.McpUpstreamClient(json.loads(command)) as upstream:
            assert await upstream.search("secondwren") == []
            assert TOKEN in (await upstream.get_document(DOCUMENT))["content"]

    index.connect(source, semantic=False)
    asyncio.run(check(index.search_command()))
    index.disconnect()
    index.connect(source)
    index.round()
    assert [hashlib.sha256(path.read_bytes()).hexdigest() for path in protected] == hashes


def test_edit_is_visible_before_the_meaning_index_updates(world, tmp_path):
    root = tmp_path / "selected"
    doc = root / DOCUMENT
    _md(doc)
    index = world.make()
    index.connect(root)
    index.round()
    command = index.search_command()

    async def check():
        async with source_tools.McpUpstreamClient(json.loads(command)) as upstream:
            assert await upstream.search(TOKEN)
            _md(doc, BODY.replace(TOKEN, "violetfinch"))
            assert await upstream.search(TOKEN) == []
            assert "violetfinch" in (await upstream.search("violetfinch"))[0]["snippet"]
            assert "violetfinch" in (await upstream.get_document(DOCUMENT))["content"]

    asyncio.run(check())


@pytest.mark.skipif(os.name == "nt", reason="POSIX permits renaming a folder while a file is open")
def test_root_replaced_after_open_and_before_read_drops_the_result(world, tmp_path, monkeypatch):
    root = tmp_path / "selected"
    _md(root / DOCUMENT)
    index = world.make()
    index.connect(root, semantic=False)
    selected = index._selected(index._settings())
    adapter = MarkdownFolderAdapter(root, selection=selected)
    replacement = tmp_path / "replacement"
    _md(replacement / DOCUMENT, BODY.replace("Synthetic", "Replacement"))
    original_open = selected_folder._open

    def replace_after_open(path, parent, *, directory):
        result = original_open(path, parent, directory=directory)
        if path == root / DOCUMENT and not directory:
            _replace(root, replacement)
        return result

    monkeypatch.setattr(selected_folder, "_open", replace_after_open)
    with pytest.raises(NotFound):
        adapter.get_document(DOCUMENT)
    assert (root / DOCUMENT).read_text(encoding="utf-8").startswith("# Replacement")
    assert adapter.search(TOKEN) == {"hits": [], "warning": "source_unreachable"}


@pytest.mark.skipif(os.name != "nt", reason="requires a local Windows NTFS volume")
def test_windows_junction_to_the_original_is_refused(world, tmp_path):
    index = world.make()
    root = tmp_path / "selected"
    _md(root / DOCUMENT)
    index.connect(root, semantic=False)
    command = index.search_command()
    moved = tmp_path / "moved"
    root.rename(moved)
    subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(root), str(moved)], check=True)

    async def check():
        async with source_tools.McpUpstreamClient(json.loads(command)) as upstream:
            assert await upstream.search(TOKEN) == []
            assert upstream.last_warnings == ["source_unreachable"]

    asyncio.run(check())
