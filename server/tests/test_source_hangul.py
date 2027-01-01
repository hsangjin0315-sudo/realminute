import itertools
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from realminute import source_index
from realminute_connect import convert
from realminute_connect.adapter import NotFound
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter
from test_source_index import _call_search, gone, wait, world as world


@pytest.fixture
def rendered(monkeypatch):
    calls = []

    def render(command, name, data, *, interrupt):
        calls.append(name)
        return data.decode()

    monkeypatch.setattr(source_index, "find_kordoc", lambda: sys.executable)
    monkeypatch.setattr(convert, "_markdown", render)
    return calls


def reader(index):
    return MarkdownFolderAdapter(index.folder, selection=index._selected(index._settings()))


def test_only_hangul_is_converted_and_document_ids_do_not_collide(world, rendered):
    names = {"plan.hwp", "plan.HWPX", "plan.hwp.md"}
    for name in names | {"plan.pdf", "plan.docx", ".hidden.hwp", "~$old.hwp"}:
        (world.folder / name).write_text(f"cobaltfinch {name}")
    index = world.make()
    index.connect(world.folder, semantic=False)
    index.round()
    index.round()
    assert sorted(rendered) == ["plan.HWPX", "plan.hwp"]
    hits = _call_search(json.loads(index.search_command()), "cobaltfinch")["hits"]
    assert {hit["id"] for hit in hits} == names
    assert not (index.folder / "copy").exists()
    (world.folder / "plan.hwp.md").write_text("directedit")
    assert reader(index).search("directedit")["hits"][0]["id"] == "plan.hwp.md"
    index.disconnect()
    assert not (index.folder / "converted").exists()


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions")
@pytest.mark.parametrize("semantic,suffix", itertools.product((False, True), (".hwp", ".hwpx")))
def test_access_is_checked_before_every_exit_and_recovery(world, rendered, semantic, suffix):
    doc = world.folder / ("2026-03-10-report" + suffix)
    doc.write_text("cobaltfinch")
    index = world.make()
    index.connect(world.folder, semantic=semantic)
    index.round()
    adapter = reader(index)
    assert adapter.search("cobaltfinch")["hits"]
    assert adapter.find_context_by_date("2026-03-10")["documents"]
    assert "cobaltfinch" in adapter.get_document(doc.name)["content"]
    doc.chmod(0)
    try:
        with pytest.raises(NotFound):
            adapter.get_document(doc.name)
        assert not adapter.search("cobaltfinch")["hits"]
        assert not adapter.find_context_by_date("2026-03-10")["documents"]
        assert not any((index.folder / "converted").iterdir())
        index.round()
        assert index.status()["unread"] == 1
        assert adapter.search("budget")["hits"]
    finally:
        doc.chmod(0o600)
    index.round()
    assert index.status()["unread"] == 0 and adapter.search("cobaltfinch")["hits"]
    doc.write_text("revisedfinch")
    assert not adapter.search("cobaltfinch")["hits"]
    index.round()
    assert adapter.search("revisedfinch")["hits"]
    doc.unlink()
    index.round()
    assert not any((index.folder / "converted").iterdir())


@pytest.mark.parametrize("link", [False, True])
def test_swapped_folder_blocks_conversion_across_restart(world, tmp_path, rendered, link):
    doc = world.folder / "plan.hwpx"
    doc.write_text("cobaltfinch")
    index = world.make()
    index.connect(world.folder, semantic=False)
    index.round()
    old = reader(index)
    assert old.search("cobaltfinch")["hits"]
    saved = world.folder.rename(tmp_path / "saved")
    if link:
        world.folder.symlink_to(saved, target_is_directory=True)
    else:
        world.folder.mkdir()
        doc.write_text("cobaltfinch replacement")
    for current in (index, world.make()):
        current.round()
        assert current.status()["state"] == "unreachable"
        assert not old.search("cobaltfinch")["hits"]
        with pytest.raises(NotFound):
            old.get_document(doc.name)
        assert not list((index.folder / "converted").rglob("*"))
    assert rendered == [doc.name]
    current.connect(saved, semantic=False)
    current.round()
    assert reader(current).search("cobaltfinch")["hits"]
    assert not old.search("cobaltfinch")["hits"]


def test_timeout_retries_the_same_source_and_drops_stale_text(world, monkeypatch, rendered):
    doc = world.folder / "plan.hwp"
    doc.write_text("cobaltfinch")
    index = world.make()
    index.connect(world.folder, semantic=False)
    index.round()
    doc.write_text("revisedfinch")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("kordoc", 1)

    with monkeypatch.context() as patch:
        patch.setattr(convert, "_markdown", timeout)
        index.round()
    assert index.status()["unread"] == 1
    assert not reader(index).search("cobaltfinch")["hits"]
    assert not any((index.folder / "converted").iterdir())
    index.round()
    assert index.status()["unread"] == 0
    assert reader(index).search("revisedfinch")["hits"]


def test_disconnect_interrupts_kordoc_and_discards_scratch(world, monkeypatch, tmp_path):
    started = tmp_path / "started"
    converter = tmp_path / "converter.py"
    converter.write_text(
        "import os, time\nfrom pathlib import Path\n"
        f"Path({str(started)!r}).write_text(str(os.getpid()) + '\\n' + str(Path.cwd()))\n"
        "time.sleep(6)\n", encoding="utf-8")
    monkeypatch.setattr(source_index, "find_kordoc", lambda: (sys.executable, str(converter)))
    doc = world.folder / "active.hwp"
    doc.write_bytes(b"synthetic")
    index = world.make()
    index.connect(world.folder, semantic=False)
    thread = threading.Thread(target=index.round)
    thread.start()
    wait(lambda: started.exists() and len(started.read_text().splitlines()) == 2)
    pid, scratch = started.read_text().splitlines()
    stop = threading.Thread(target=index.disconnect)
    stop.start()
    stop.join(timeout=2)
    try:
        assert not stop.is_alive()
    finally:
        stop.join(timeout=8)
        thread.join(timeout=8)
    assert not thread.is_alive() and gone(int(pid))
    assert not Path(scratch).exists() and not (index.folder / "converted").exists()
    assert doc.read_bytes() == b"synthetic" and not index.search_command()


def test_replacing_the_root_during_conversion_cannot_publish_text(world, tmp_path, monkeypatch, rendered):
    doc = world.folder / "plan.hwp"
    doc.write_text("cobaltfinch")

    def replace(*args, **kwargs):
        world.folder.rename(tmp_path / "saved")
        world.folder.mkdir()
        doc.write_text("replacement")
        return "cobaltfinch"

    monkeypatch.setattr(convert, "_markdown", replace)
    index = world.make()
    index.connect(world.folder, semantic=False)
    index.round()
    assert index.status()["state"] == "unreachable"
    assert not list((index.folder / "converted").rglob("*"))
    assert not reader(index).search("cobaltfinch")["hits"]


def test_a_redirected_conversion_store_never_receives_documents(world, tmp_path, rendered):
    (world.folder / "plan.hwp").write_text("cobaltfinch")
    index = world.make()
    index.connect(world.folder, semantic=False)
    other = tmp_path / "private"
    other.mkdir()
    (index.folder / "converted").symlink_to(other, target_is_directory=True)
    index.round()
    assert not list(other.iterdir())
    assert not reader(index).search("cobaltfinch")["hits"]
    assert reader(index).search("budget")["hits"]
    index.disconnect()
    assert other.is_dir()


def test_removing_access_blocks_existing_readers_as_well_as_new_commands(world, rendered):
    (world.folder / "plan.hwp").write_text("cobaltfinch")
    accounts = []
    index = world.make(per_person=lambda: bool(accounts))
    index.connect(world.folder, semantic=False)
    index.round()
    old = reader(index)
    assert old.search("cobaltfinch")["hits"]
    accounts.append(1)
    index.round()
    assert not index.search_command()
    assert not old.search("cobaltfinch")["hits"]
    assert not (index.folder / "converted").exists()


def test_invalid_cache_or_unreadable_subtree_does_not_hide_markdown(world, rendered):
    sub = world.folder / "sub"
    sub.mkdir()
    doc = sub / "plan.hwp"
    doc.write_text("cobaltfinch")
    index = world.make()
    index.connect(world.folder, semantic=False)
    index.round()
    adapter = reader(index)
    cache, = (index.folder / "converted").iterdir()
    cache.write_bytes(b"tampered text")
    assert not adapter.search("tampered")["hits"]
    assert not adapter.search("cobaltfinch")["hits"]
    index.round()
    assert adapter.search("cobaltfinch")["hits"]
    (sub / "metadata.json").write_text("{}")
    assert not adapter.search("cobaltfinch")["hits"]
    assert not cache.exists()
    assert adapter.search("budget")["hits"]


def test_disconnect_does_not_delete_a_folder_moved_over_the_store(world, rendered):
    doc = world.folder / "plan.hwp"
    doc.write_text("cobaltfinch")
    index = world.make()
    index.connect(world.folder, semantic=False)
    index.round()
    store = index.folder / "converted"
    store.rename(index.folder / "moved")
    world.folder.rename(store)
    index.round()
    index.disconnect()
    assert (store / doc.name).read_text() == "cobaltfinch"


def test_missing_converter_and_recording_do_not_block_original_markdown(world, rendered, monkeypatch):
    (world.folder / "plan.hwp").write_text("cobaltfinch")
    index = world.make()
    index.connect(world.folder, semantic=False)
    with monkeypatch.context() as patch:
        patch.setattr(source_index, "find_kordoc", lambda: None)
        index.round()
        status = index.status()
        assert status["unread"] == 1 and not status["converter"]
        assert reader(index).search("budget")["hits"]
    world.backend.busy = True
    index.round()
    assert index.status()["state"] == "paused" and not rendered
    world.backend.busy = False
    index.round()
    assert index.status()["unread"] == 0 and reader(index).search("cobaltfinch")["hits"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_failed_cache_cleanup_does_not_lose_the_new_account_recovery_code(tmp_path):
    from test_solo_accounts import ADMIN, Install, call, running

    install = Install(tmp_path)
    docs = tmp_path / "selected"
    docs.mkdir()
    with running(install) as server:
        server.sign_in()

        def post(path, body):
            status, _, payload = call(server, "POST", path, body, cookie=server.cookie, csrf=server.csrf)
            assert status == 200
            return payload

        post("/api/source-folder", {"dir": str(docs), "semantic": False})
        store = install.data / "source_search"
        converted = store / "converted"
        converted.mkdir()
        converted.chmod(0)
        try:
            assert post("/api/access", {"action": "admin", **ADMIN})["recovery_code"]
            assert not (store / "source.json").exists()
        finally:
            converted.chmod(0o700)
