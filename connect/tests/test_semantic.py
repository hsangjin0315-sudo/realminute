from __future__ import annotations

import itertools
import json
import os
import sqlite3
import threading
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from realminute_connect import semantic
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter
from realminute_connect.semantic import LlamaServer, Rejected, SemanticIndex, Unavailable, chunk_spans, codes

CONCEPTS = (("휴가", "연차", "쉬는 날"), ("서버", "장비"), ("예산", "돈"))


class Fake:
    """The llama-server interface with a deterministic "meaning": one axis per concept."""

    model = "fake"

    def __init__(self):
        self.down = False
        self.embedded: list[str] = []

    def pieces(self, text):
        return [ch.encode("utf-8") for ch in text]

    def embed(self, texts, *, query=False):
        if self.down:
            raise Unavailable("down")
        self.embedded += texts
        out = []
        for text in texts:
            if query:
                text = text.split("Query: ", 1)[1]
            raw = [float(any(word in text for word in words)) for words in CONCEPTS] + [0.1]
            norm = sum(x * x for x in raw) ** 0.5
            out.append(array("f", (x / norm for x in raw)))
        return out



def put(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


DONE = {"indexed": 0, "removed": 0, "failed": 0, "stopped": False}


@pytest.fixture
def world(tmp_path):
    root, index_dir = tmp_path / "wiki", tmp_path / "app" / "index"
    put(root, "hr/leave.md", "# 근태\n연차는 15일이다.\n")
    put(root, "it/server.md", "# 전산\n장비 E-5503 점검 절차.\n")
    put(root, "fin/budget.md", "# 재무\n예산 편성 지침.\n")
    fake = Fake()
    wiki = MarkdownFolderAdapter(root, read_only=True, glossary_dir=tmp_path / "glossary",
                                 semantic=SemanticIndex(index_dir, fake))
    return wiki, fake, root, index_dir


def ids(result):
    return [hit["id"] for hit in result["hits"]]


def word_only(root, tmp_path, *args, **kwargs):
    return MarkdownFolderAdapter(root, read_only=True, glossary_dir=tmp_path / "glossary").search(*args, **kwargs)


def test_meaning_finds_a_paraphrase_and_codes_come_first(world, tmp_path):
    wiki, _, root, _ = world
    assert wiki.update_index() == DONE | {"indexed": 3}
    assert wiki.update_index() == DONE
    found = wiki.search("쉬는 날 며칠")
    assert "warning" not in found and ids(found)[0] == "hr/leave.md"
    assert found["hits"][0]["snippet"] == "연차는 15일이다."
    assert "hr/leave.md" not in ids(word_only(root, tmp_path, "쉬는 날 며칠"))
    coded = wiki.search("휴가 중 e-5503")
    assert ids(coded)[0] == "it/server.md"
    scores = [hit["score"] for hit in coded["hits"]]
    assert scores == sorted(scores, reverse=True)


SERVER = ("up", "down")
INDEX = ("complete", "partial", "none", "broken")


@pytest.mark.parametrize("server, state", list(itertools.product(SERVER, INDEX)))
def test_search_table(world, tmp_path, server, state):
    wiki, fake, root, index_dir = world
    if state != "none":
        wiki.update_index()
    if state == "partial":
        put(root, "new.md", "예산 새 문서")
    if state == "broken":
        (index_dir / semantic.INDEX_NAME).write_bytes(b"not a database" * 100)
    fake.down = server == "down"
    found = wiki.search("예산")
    words = word_only(root, tmp_path, "예산")["hits"]
    if server == "down" or state == "broken":
        assert found["warning"] == "semantic_unavailable" and found["hits"] == words
    elif state == "none":
        assert found["warning"] == "indexing" and found["hits"] == words
    elif state == "partial":
        assert found["warning"] == "indexing" and {"new.md", "fin/budget.md"} <= set(ids(found)[:2])
        assert len(ids(found)) == 4
    else:
        assert "warning" not in found
    fake.down = False
    wiki.update_index()
    assert "warning" not in wiki.search("예산")


def test_without_semantic_the_result_is_the_word_search(world, tmp_path):
    _, _, root, _ = world
    found = word_only(root, tmp_path, "예산")
    assert set(found) == {"hits"} and ids(found) == ["fin/budget.md"]


@pytest.mark.parametrize("event, updated", list(itertools.product(("edit", "delete", "rename"), (False, True))))
def test_old_text_is_gone_from_the_first_search_after_a_change(world, event, updated):
    wiki, _, root, _ = world
    wiki.update_index()
    path = root / "hr/leave.md"
    if event == "edit":
        path.write_text("# 근태\n복장 규정으로 바뀐 글.\n", encoding="utf-8")
    elif event == "delete":
        path.unlink()
    else:
        path.rename(root / "hr/moved.md")
    if updated:
        wiki.update_index()
    found = wiki.search("연차 휴가")
    assert found.get("warning") == ("indexing" if event != "delete" and not updated else None)
    if event != "rename":
        assert "15일" not in json.dumps(found, ensure_ascii=False)
    if event != "edit":
        assert "hr/leave.md" not in ids(found)
    elif not updated:
        assert "hr/leave.md" not in ids(found)


def test_only_changed_files_are_embedded_again_and_removed_ones_leave(world):
    wiki, fake, root, index_dir = world
    wiki.update_index()
    fake.embedded.clear()
    put(root, "fin/budget.md", "# 재무\n예산 개정.\n")
    (root / "it/server.md").unlink()
    assert wiki.update_index() == DONE | {"indexed": 1, "removed": 1}
    assert len(fake.embedded) == 1
    with sqlite3.connect(index_dir / semantic.INDEX_NAME) as db:
        assert {row[0] for row in db.execute("SELECT id FROM chunks")} == {"hr/leave.md", "fin/budget.md"}


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid") or os.getuid() == 0, reason="needs chmod")
def test_a_folder_that_cannot_be_read_is_not_a_deletion(world):
    wiki, _, root, _ = world
    wiki.update_index()
    (root / "hr").chmod(0)
    try:
        assert wiki.update_index()["removed"] == 0
    finally:
        (root / "hr").chmod(0o755)
    assert wiki.update_index() == DONE


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid") or os.getuid() == 0, reason="needs chmod")
def test_a_folder_that_lists_but_does_not_open_is_not_a_deletion(world):
    wiki, _, root, _ = world
    wiki.update_index()
    (root / "hr").chmod(0o444)
    try:
        assert wiki.update_index()["removed"] == 0
    finally:
        (root / "hr").chmod(0o755)
    assert wiki.update_index() == DONE


def test_a_folder_that_vanishes_after_the_scan_is_not_a_deletion(world, tmp_path):
    wiki, _, root, _ = world
    wiki.update_index()
    (root / "it/server.md").unlink()
    real = wiki.semantic.update

    def dropped(*args):
        root.rename(tmp_path / "off")
        try:
            return real(*args)
        finally:
            (tmp_path / "off").rename(root)

    wiki.semantic.update = dropped
    assert wiki.update_index()["removed"] == 0
    wiki.semantic.update = real
    assert wiki.update_index()["removed"] == 1


def test_removal_table(world, monkeypatch):
    wiki, _, root, _ = world
    target, real_lstat, real_walk, real_isdir = str(wiki.root / "hr/leave.md"), os.lstat, os.walk, os.path.isdir
    states = (None, FileNotFoundError, NotADirectoryError, PermissionError, OSError)
    for scanned, state, alive in itertools.product((True, False), states, (True, False)):

        def lstat(path, *args, **kwargs):
            if str(path) != target or state is None:
                return real_lstat(path, *args, **kwargs)
            raise state()

        def walk(top, *args, onerror=None, **kwargs):
            if not scanned and onerror:
                onerror(PermissionError())
            return real_walk(top, *args, onerror=onerror, **kwargs)

        asked = []
        wiki.semantic.update = lambda texts, removable, stop: asked.append(removable("hr/leave.md"))
        with monkeypatch.context() as patch:
            patch.setattr(os, "lstat", lstat)
            patch.setattr(os, "walk", walk)
            patch.setattr(os.path, "isdir", lambda p: real_isdir(p) if Path(p) != wiki.root else alive)
            wiki.update_index()
        expected = scanned and alive and state in (FileNotFoundError, NotADirectoryError)
        assert asked == [expected], (scanned, state, alive)


def test_a_failed_update_leaves_the_word_search_and_resumes(world):
    wiki, fake, _, _ = world
    real = fake.embed

    def fail_on_second(texts, *, query=False):
        if not query and fake.embedded:
            raise Unavailable("stopped")
        return real(texts, query=query)

    fake.embed = fail_on_second
    with pytest.raises(Unavailable):
        wiki.update_index()
    fake.embed = real
    assert wiki.search("예산")["warning"] == "indexing"
    assert wiki.update_index()["indexed"] == 2


def test_update_stops_between_batches_and_resumes(world, tmp_path):
    wiki, fake, root, _ = world
    put(root, "zz.md", "가" * 4000)
    asked = []
    stopped = wiki.update_index(lambda: asked.append(1) or len(asked) > 7)
    assert stopped["stopped"] and stopped["indexed"] == 3
    found = wiki.search("예산")
    assert found == {"hits": word_only(root, tmp_path, "예산")["hits"], "warning": "indexing"}
    assert wiki.update_index() == DONE | {"indexed": 1}


@pytest.mark.parametrize("for_good", (True, False))
def test_a_refused_document_does_not_stop_the_others(world, for_good):
    wiki, fake, _, _ = world
    real = fake.embed

    def refuse_server_doc(texts, *, query=False):
        if not query and any("점검" in text for text in texts):
            raise Rejected("refused", for_good=for_good)
        return real(texts, query=query)

    fake.embed = refuse_server_doc
    assert wiki.update_index() == DONE | {"indexed": 2, "failed": 1}
    found = wiki.search("점검 절차")
    assert ids(found)[0] == "it/server.md"
    assert found.get("warning") == (None if for_good else "indexing")
    assert wiki.update_index() == DONE | {"failed": 0 if for_good else 1}


def test_nothing_embedded_is_not_an_index(world):
    wiki, fake, _, _ = world
    real = fake.embed

    def refuse_all(texts, *, query=False):
        if not query:
            raise Rejected("refused", for_good=False)
        return real(texts, query=query)

    fake.embed = refuse_all
    assert wiki.update_index()["failed"] == 3
    assert wiki.search("예산")["warning"] == "indexing"


def test_the_index_holds_no_text_and_nothing_is_printed(world, capsys, caplog):
    wiki, fake, _, index_dir = world
    wiki.update_index()
    wiki.search("비밀질문 연차")
    fake.down = True
    wiki.search("비밀질문 연차")
    stored = (index_dir / semantic.INDEX_NAME).read_bytes()
    assert "연차".encode() not in stored and "편성".encode() not in stored
    out = capsys.readouterr()
    assert not out.out and not out.err and not caplog.text
    assert os.listdir(index_dir) == [semantic.INDEX_NAME]


def test_per_group_is_kept(world):
    wiki, _, root, _ = world
    for n in range(4):
        put(root, f"hr/{n}.md", "휴가 안내")
    wiki.update_index()
    groups = [hit["group"] for hit in wiki.search("휴가", limit=50, per_group=2)["hits"]]
    assert sorted(groups) == ["fin", "hr", "hr", "it"]


def test_long_documents_give_snippets_within_the_limit(world):
    wiki, _, root, _ = world
    put(root, "long.md", "머리말 " * 400 + "\n" + "연차" + "가" * 2000)
    wiki.update_index()
    assert all(len(hit["snippet"]) <= 500 for hit in wiki.search("쉬는 날")["hits"])


def test_the_index_may_not_live_in_the_source_or_the_copy(world, tmp_path):
    _, fake, root, _ = world
    source = tmp_path / "originals"
    source.mkdir()
    (root / ".source-copy.json").write_text(json.dumps({"source": str(source), "files": {}}), encoding="utf-8")
    for bad in (root / "index", root, source / "index"):
        with pytest.raises(ValueError, match="outside"):
            MarkdownFolderAdapter(root, semantic=SemanticIndex(bad, fake), glossary_dir=tmp_path / "glossary")


def test_delete_stays_in_the_index_folder_and_follows_no_link(world, tmp_path):
    wiki, fake, _, index_dir = world
    wiki.update_index()
    outside = put(tmp_path / "keep", "other.txt", "mine")
    (index_dir / "other.txt").symlink_to(outside)
    (index_dir / f"{semantic.INDEX_NAME}-journal").symlink_to(outside)
    wiki.semantic.delete()
    assert outside.read_text() == "mine"
    assert os.listdir(index_dir) == ["other.txt"]
    victim = put(tmp_path / "victim", semantic.INDEX_NAME, "data").parent
    linked = tmp_path / "linked"
    linked.symlink_to(victim, target_is_directory=True)
    with pytest.raises(Unavailable):
        SemanticIndex(linked, fake).delete()
    with pytest.raises(Unavailable):
        SemanticIndex(linked, fake).update({}, lambda _: True)
    assert (victim / semantic.INDEX_NAME).read_text() == "data"
    SemanticIndex(tmp_path / "never-made", fake).delete()


def test_chunks_overlap_and_cut_only_between_characters():
    text = "가나다라마바사" * 300
    data = text.encode()
    pieces = [data[i:i + 2] for i in range(0, len(data), 2)]
    spans = chunk_spans(text, pieces)
    assert spans[0][0] == 0 and spans[-1][1] == len(text) and len(spans) > 2
    assert all(b[0] < a[1] for a, b in zip(spans, spans[1:]))
    assert all(len(text[a:b].encode()) <= (semantic.WINDOW + 1) * 2 + 2 for a, b in spans)
    assert chunk_spans("", []) == [(0, 0)]
    assert chunk_spans("abc", [b"x"]) == [(0, 3)]


def test_codes():
    assert codes("PO-2026-0342 와 3,850만 원, mfp-3f, stg-07") == ["PO-2026-0342", "3,850", "mfp-3f", "stg-07"]
    assert codes("12월 18일 연차 5일") == []


class Stub(BaseHTTPRequestHandler):
    seen: list = []
    reply: tuple = (200, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Stub.seen.append((self.path, self.headers["Authorization"], body))
        status, payload = Stub.reply
        self.send_response(status)
        if status == 307:
            self.send_header("Location", "http://example.invalid/steal")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://example.invalid:1")
    monkeypatch.setenv("http_proxy", "http://example.invalid:1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Stub.seen = []
    address = [f"http://127.0.0.1:{server.server_port}", "k3y"]
    client = LlamaServer(lambda: tuple(address))
    client.address = address
    yield client
    server.shutdown()
    server.server_close()


def test_client_sends_the_key_past_no_proxy_and_reads_replies(stub):
    Stub.reply = (200, {"tokens": [{"id": 1, "piece": "a"}, {"id": 2, "piece": [234, 176]}]})
    assert stub.pieces("x") == [b"a", b"\xea\xb0"]
    stub.address[1] = "n3w"
    Stub.reply = (200, {"data": [{"index": 1, "embedding": [0, 2]}, {"index": 0, "embedding": [3, 4]}]})
    assert [list(v) for v in stub.embed(["a", "b"])] == [pytest.approx([0.6, 0.8]), [0, 1]]
    assert [auth for _, auth, _ in Stub.seen] == ["Bearer k3y", "Bearer n3w"]


@pytest.mark.parametrize("reply, kind", [
    ((503, {}), Unavailable), ((401, {}), Unavailable), ((307, {}), Unavailable), ((400, {}), Rejected),
    ((500, {}), Rejected), ((200, {"data": []}), Unavailable), ((200, []), Unavailable),
    ((200, {"data": [{"index": 0, "embedding": [0, 0]}]}), Unavailable)])
def test_client_failures_carry_no_text_and_tell_refusal_from_outage(stub, reply, kind):
    Stub.reply = reply
    with pytest.raises(Unavailable) as caught:
        stub.embed(["비밀 본문"], query=True)
    assert type(caught.value) is kind and "비밀" not in str(caught.value) and len(Stub.seen) == 1


@pytest.mark.parametrize("url", ["http://localhost:1", "https://127.0.0.1:1", "http://127.0.0.1",
                                 "http://10.0.0.1:1", "http://127.0.0.1:1@example.com:2", "http://x@127.0.0.1:1",
                                 None])
def test_only_loopback_addresses_are_used(url):
    client = LlamaServer(lambda: (url, "k"))
    client._opener = None
    with pytest.raises(Unavailable):
        client.embed(["x"])


def test_the_warning_reaches_an_mcp_client(world):
    import anyio

    from realminute_connect.server import build_server

    wiki, fake, _, _ = world
    fake.down = True
    result = anyio.run(build_server(wiki).call_tool, "search", {"query": "예산"})
    assert "semantic_unavailable" in json.dumps(result[1] if isinstance(result, tuple) else [b.text for b in result],
                                   ensure_ascii=False)
