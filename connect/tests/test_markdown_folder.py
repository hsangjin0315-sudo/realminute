"""Unit tests for the Markdown folder adapter on a tiny synthetic knowledge base."""
from __future__ import annotations

import threading

import pytest

from realminute_connect.adapter import InvalidInput, NotFound
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter
from realminute_connect.server import build_server


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def kb(tmp_path):
    write(tmp_path, "projects/river-survey/Home.md",
          "---\ntitle: 하천 수질조사\nstatus: active\ndescription: 하천 수질을 분기마다 조사한다\n---\n# 하천 수질조사\n\n담당은 김하늘 연구원이다.\n")
    write(tmp_path, "projects/river-survey/2026-03-02_착수보고.md",
          "---\ntitle: 착수보고\ndate: 2026-03-02\n---\n착수보고 자료. 조사 지점은 12곳.\n")
    write(tmp_path, "meetings/2026-03-09_회의록_수질.md",
          "---\ntitle: 3월 회의록\ndate: 2026-03-09\n---\n[하천 수질조사](<../projects/river-survey/Home.md>) 지점을 10곳으로 줄이기로 결정.\n")
    write(tmp_path, "meetings/2026-04-06_회의록_수질.md",
          "---\ntitle: 4월 회의록\ndate: 2026-04-06\nproject: river-survey\n---\n4월 결과 공유.\n")
    write(tmp_path, "meetings/2026-03-09_주간계획.md",
          "---\ntitle: 3월 2주 주간계획\ndate: 2026-03-09\ntags: [주간계획]\n---\n이번 주 할 일.\n")
    write(tmp_path, "knowledge/수질.md", "# 수질\n\n물의 질.\n")
    write(tmp_path, ".hidden/secret.md", "# hidden\n")
    return tmp_path


def test_korean_particles_match(kb):
    hits = MarkdownFolderAdapter(kb).search("회의록에서 결정을", limit=5)["hits"]
    assert hits and hits[0]["id"] == "meetings/2026-03-09_회의록_수질.md"


def test_hidden_files_are_not_indexed(kb):
    ad = MarkdownFolderAdapter(kb)
    assert all(not h["id"].startswith(".") for h in ad.search("hidden", limit=50)["hits"])
    with pytest.raises(NotFound):
        ad.get_document(".hidden/secret.md")


def test_project_membership_and_order(kb):
    p = MarkdownFolderAdapter(kb).get_project("river-survey")
    assert p["name"] == "하천 수질조사"
    assert p["reference_documents"][0] == "projects/river-survey/Home.md"
    # linked minutes and front-matter minutes both count, newest first
    assert p["past_minutes"] == ["meetings/2026-04-06_회의록_수질.md", "meetings/2026-03-09_회의록_수질.md"]


def test_search_within_project(kb):
    ad = MarkdownFolderAdapter(kb)
    ids = {h["id"] for h in ad.search("주간계획 할 일", limit=10, project_id="river-survey")["hits"]}
    assert "meetings/2026-03-09_주간계획.md" not in ids
    with pytest.raises(NotFound):
        ad.search("x", project_id="nope")


def test_context_by_week(kb):
    ad = MarkdownFolderAdapter(kb)
    docs = ad.find_context_by_date("2026-03-11", kind="weekly-plan")["documents"]
    assert [d["id"] for d in docs] == ["meetings/2026-03-09_주간계획.md"]
    with pytest.raises(InvalidInput):
        ad.find_context_by_date("2026-03-41")


def test_ids_are_not_paths(kb):
    ad = MarkdownFolderAdapter(kb)
    for bad in ("../outside.md", "/etc/passwd", "projects/../../x.md"):
        with pytest.raises(NotFound):
            ad.get_document(bad)


def test_publish_and_learn_roundtrip(kb):
    ad = MarkdownFolderAdapter(kb)
    doc_id = ad.publish_minutes("5월 회의록", "# 5월\n\n검증 표식 Q7Z.", "2026-05-04", project_id="river-survey")["id"]
    assert doc_id in ad.get_project("river-survey")["past_minutes"]
    assert ad.search("Q7Z", limit=3)["hits"][0]["id"] == doc_id
    res = ad.vocabulary_learn([{"canonical": "김하늘", "kind": "person", "misheard": ["김하눌"]},
                               {"canonical": "", "kind": "person"}])
    assert res["accepted"] == 1 and len(res["rejected"]) == 1
    entries = MarkdownFolderAdapter(kb).vocabulary(include_misheard=True)["entries"]
    assert {"canonical": "김하늘", "kind": "person", "aliases": [], "misheard": ["김하눌"]} in entries
    assert all("misheard" not in e for e in ad.vocabulary()["entries"])


def test_symlink_escape_is_not_indexed(kb, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    (outside / "secret.md").write_text("# 비밀\n\n바깥 표식 V9K.\n", encoding="utf-8")
    (kb / "notes_link.md").symlink_to(outside / "secret.md")
    (kb / "alias.md").symlink_to(kb / "knowledge" / "수질.md")
    ad = MarkdownFolderAdapter(kb)
    assert ad.search("V9K", limit=50)["hits"] == []
    with pytest.raises(NotFound):
        ad.get_document("notes_link.md")
    ids = {h["id"] for h in ad.search("물의 질", limit=50)["hits"]}
    assert "alias.md" in ids  # 루트 안을 가리키는 symlink는 그대로 읽는다


def test_read_only_hides_write_tools(kb):
    import asyncio
    tools = asyncio.run(build_server(MarkdownFolderAdapter(kb, read_only=True)).list_tools())
    names = {t.name for t in tools}
    assert {"search", "get_document", "list_projects", "get_project"} <= names
    assert not names & {"publish_minutes", "vocabulary_learn"}


def test_vocabulary_learn_rejects_string_aliases_and_non_dict(kb, tmp_path):
    glossary_dir = tmp_path / "shared-glossary"
    glossary_dir.mkdir()
    vocab_file = glossary_dir / "glossary.jsonl"
    original = b'{"canonical":"Synthetic retained term"}\n'
    vocab_file.write_bytes(original)
    ad = MarkdownFolderAdapter(kb, glossary_dir=glossary_dir)
    res = ad.vocabulary_learn([{"canonical": "X", "kind": "term",
                                "aliases": "abc", "misheard": "xy"}])
    assert res["accepted"] == 0 and len(res["rejected"]) == 1
    assert vocab_file.read_bytes() == original
    res2 = ad.vocabulary_learn([None])
    assert res2["accepted"] == 0 and len(res2["rejected"]) == 1
    assert vocab_file.read_bytes() == original
    with pytest.raises(InvalidInput):
        ad.vocabulary_learn("notalist")
    assert vocab_file.read_bytes() == original


def test_search_and_vocabulary_reject_non_integer_limit(kb):
    ad = MarkdownFolderAdapter(kb)
    for bad in ("abc", None):
        with pytest.raises(InvalidInput):
            ad.search("수질", limit=bad)
        with pytest.raises(InvalidInput):
            ad.vocabulary(limit=bad)


def test_zero_limit_returns_no_results(kb):
    ad = MarkdownFolderAdapter(kb)
    assert ad.search("수질", limit=0)["hits"] == []
    assert ad.search("수질", limit=0, project_id="river-survey")["hits"] == []
    assert ad.vocabulary(limit=0)["entries"] == []


def test_vocabulary_skips_torn_last_line(kb):
    ad = MarkdownFolderAdapter(kb)
    ad.vocabulary_learn([
        {"canonical": "Alice Kim", "kind": "person", "aliases": [], "misheard": []},
        {"canonical": "River Project", "kind": "project", "aliases": [], "misheard": []},
    ])
    raw = ad._vocab_file.read_bytes()
    cut = raw.rfind(b"\n", 0, len(raw) - 1)
    ad._vocab_file.write_bytes(raw[: cut + 25])
    entries = ad.vocabulary()["entries"]
    assert any(e["canonical"] == "Alice Kim" for e in entries)


def _learn_two(ad):
    ad.vocabulary_learn([
        {"canonical": "Alice Kim", "kind": "person", "aliases": [], "misheard": []},
        {"canonical": "River Project", "kind": "project", "aliases": [], "misheard": []},
    ])


def test_vocabulary_learn_after_torn_tail_keeps_new_entry(kb):
    ad = MarkdownFolderAdapter(kb)
    _learn_two(ad)
    raw = ad._vocab_file.read_bytes()
    cut = raw.rfind(b"\n", 0, len(raw) - 1)
    ad._vocab_file.write_bytes(raw[: cut + 25])
    res = ad.vocabulary_learn([{"canonical": "Bob Lee", "kind": "person", "aliases": [], "misheard": []}])
    assert res["accepted"] == 1
    names = {e["canonical"] for e in MarkdownFolderAdapter(kb).vocabulary()["entries"]}
    assert {"Alice Kim", "Bob Lee"} <= names
    assert "River Project" not in names


def test_vocabulary_learn_after_unterminated_valid_tail(kb):
    ad = MarkdownFolderAdapter(kb)
    _learn_two(ad)
    ad._vocab_file.write_bytes(ad._vocab_file.read_bytes().rstrip(b"\n"))
    ad.vocabulary_learn([{"canonical": "Bob Lee", "kind": "person", "aliases": [], "misheard": []}])
    names = {e["canonical"] for e in MarkdownFolderAdapter(kb).vocabulary()["entries"]}
    assert {"Alice Kim", "River Project", "Bob Lee"} <= names


def test_vocabulary_interior_corruption_is_not_skipped(kb):
    ad = MarkdownFolderAdapter(kb)
    _learn_two(ad)
    first, second = ad._vocab_file.read_bytes().split(b"\n")[:2]
    ad._vocab_file.write_bytes(first[:20] + b"\n" + second + b"\n")
    with pytest.raises(ValueError):
        ad.vocabulary()


def test_vocabulary_invalid_utf8_in_complete_record_is_not_accepted(kb):
    ad = MarkdownFolderAdapter(kb)
    _learn_two(ad)
    lines = ad._vocab_file.read_bytes().split(b"\n")
    lines[0] = lines[0].replace(b"Alice", b"Al\xffce")
    ad._vocab_file.write_bytes(b"\n".join(lines))
    with pytest.raises(UnicodeDecodeError):
        ad.vocabulary()


def test_vocabulary_skips_wellformed_records_with_unexpected_shape(kb):
    import json
    ad = MarkdownFolderAdapter(kb)
    ad.vocabulary_learn([{"canonical": "Alice Kim", "kind": "person", "aliases": [], "misheard": []}])
    with ad._vocab_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"hello": "world"}) + "\n")
        fh.write(json.dumps([1, 2, 3]) + "\n")
        fh.write(json.dumps({"canonical": "Synthetic Term", "kind": []}) + "\n")
        fh.write(json.dumps({"canonical": "Synthetic Term", "kind": {}}) + "\n")
    names = {e["canonical"] for e in ad.vocabulary()["entries"]}
    assert "Alice Kim" in names
    assert "world" not in names


def test_vocabulary_torn_tail_mid_multibyte_character(kb):
    ad = MarkdownFolderAdapter(kb)
    ad.vocabulary_learn([{"canonical": "Alice Kim", "kind": "person", "aliases": [], "misheard": []}])
    before = {e["canonical"] for e in ad.vocabulary()["entries"]}
    ad.vocabulary_learn([{"canonical": "\uc11c\uc6b8 \ud504\ub85c\uc81d\ud2b8", "kind": "project", "aliases": [], "misheard": []}])
    raw = ad._vocab_file.read_bytes()
    cut = raw.rfind("\uc11c".encode())
    ad._vocab_file.write_bytes(raw[: cut + 1])
    assert {e["canonical"] for e in ad.vocabulary()["entries"]} == before


@pytest.mark.parametrize("raw, expected", [
    ("2026-10-07", "2026-10-07"),
    ("261007", "2026-10-07"),
    ("261340", ""),
    ("260230", ""),
    ("000000", ""),
    ("2026-02-30", ""),
    ("notadate", ""),
])
def test_parse_date_rejects_impossible_dates(raw, expected):
    from realminute_connect.adapters.markdown_folder import _parse_date

    assert _parse_date(raw) == expected


def test_one_character_queries_find_longer_words(tmp_path):
    (tmp_path / "a.md").write_text("# 점검\n\nvitamin B complex 회의 기록\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("# 예산\n\n예산 집행 현황\n", encoding="utf-8")
    ad = MarkdownFolderAdapter(tmp_path)
    assert [h["id"] for h in ad.search("B", limit=10)["hits"]] == [ad.search("vitamin", limit=10)["hits"][0]["id"]]
    hits = ad.search("회", limit=10)["hits"]
    assert len(hits) == 1 and "회의" in hits[0]["snippet"]
    assert ad.search("집", limit=10)["hits"][0]["id"] != hits[0]["id"]


def test_uppercase_extension_is_indexed(tmp_path):
    (tmp_path / "UPPER.MD").write_text("# upper\n\n대문자 확장자 표식 Z9Q.\n", encoding="utf-8")
    (tmp_path / "lower.md").write_text("# lower\n\n소문자 표식 Z9Q.\n", encoding="utf-8")
    (tmp_path / "mixed.Md").write_text("# mixed\n\n섞인 확장자 표식 Z9Q.\n", encoding="utf-8")
    ad = MarkdownFolderAdapter(tmp_path)
    assert "UPPER.MD" in ad._docs
    assert "mixed.Md" in ad._docs
    assert ad.get_document("UPPER.MD")["title"] == "upper"
    ids = {h["id"] for h in ad.search("Z9Q", limit=10)["hits"]}
    assert {"UPPER.MD", "lower.md", "mixed.Md"} <= ids


def test_uppercase_home_extension_is_project_home(tmp_path):
    write(tmp_path, "projects/alpha/Home.MD",
          "---\ntitle: Alpha Project\n---\n# Alpha Project\n\nBody.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_project("alpha")["name"] == "Alpha Project"
    assert ad.get_project("alpha")["reference_documents"][0] == "projects/alpha/Home.MD"


def test_home_lookup_does_not_cross_case_differing_projects(tmp_path):
    write(tmp_path, "projects/alpha/Home.MD",
          "---\ntitle: Alpha Lower Home\n---\n# Alpha Lower Home\n\nBody.\n")
    (tmp_path / "projects" / "Alpha").mkdir(parents=True, exist_ok=True)
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_project("alpha")["name"] == "Alpha Lower Home"
    assert ad.get_project("alpha")["reference_documents"] == ["projects/alpha/Home.MD"]
    if (tmp_path / "projects" / "alpha").samefile(tmp_path / "projects" / "Alpha"):
        # A case-folding disk holds one directory, so "Alpha" is no project here.
        assert ad._home_doc("Alpha") is None
    else:
        assert ad.get_project("Alpha")["name"] == "Alpha"
        assert ad.get_project("Alpha")["reference_documents"] == []


def test_bom_front_matter_is_parsed(tmp_path):
    (tmp_path / "bom.md").write_bytes(
        "\ufeff---\ntitle: BOM note\ndate: 2026-03-02\n---\n# Ignored\n\nBody marker BOM9.\n".encode(
            "utf-8"
        )
    )
    ad = MarkdownFolderAdapter(tmp_path)
    doc = ad.get_document("bom.md")
    assert doc["title"] == "BOM note"
    assert doc.get("date") == "2026-03-02"
    assert doc["metadata"]["title"] == "BOM note"
    assert "---" not in doc["content"]
    assert "\ufeff" not in doc["content"]
    assert [d["id"] for d in ad.find_context_by_date("2026-03-04")["documents"]] == ["bom.md"]


def test_concurrent_search_and_publish_does_not_crash(tmp_path):
    for i in range(30):
        (tmp_path / f"doc{i}.md").write_text(
            f"# doc {i}\n\n공통 검색어 반복 내용 {i}\n", encoding="utf-8"
        )
    ad = MarkdownFolderAdapter(tmp_path)
    errors: list = []
    completed = 0
    progress_lock = threading.Lock()
    stop = threading.Event()
    go = threading.Barrier(5)

    def searcher() -> None:
        nonlocal completed
        go.wait(timeout=30)
        while not stop.is_set():
            try:
                ad.search("공통 검색어", limit=10)
            except Exception as exc:  # noqa: BLE001 - any reader failure counts
                errors.append(exc)
                stop.set()
                break
            with progress_lock:
                completed += 1

    threads = [threading.Thread(target=searcher) for _ in range(4)]
    for t in threads:
        t.start()
    go.wait(timeout=30)
    try:
        for i in range(30):
            ad.publish_minutes(f"제목 {i}", f"공통 검색어 본문 {i}", "2026-01-05")
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert not errors
    assert completed > 0


def test_short_terms_do_not_change_ordinary_queries():
    from realminute_connect.textsearch import Bm25Index, tokenize
    assert tokenize("회 회의록") == tokenize("회의록")
    assert tokenize("a meeting plan") == ["meeting", "plan"]
    assert tokenize("회") == ["1:회"] and tokenize("B") == ["b"]
    idx = Bm25Index()
    idx.add("x", "회의록 정리 회의록")
    idx.add("y", "회의록 한 줄 회 의 록")
    before = idx.search("회의록", 5)
    assert [d for d, _ in before] == ["x", "y"]


def test_windows_cp949_file_is_decoded_and_searchable(tmp_path):
    text = "# 회의록\n\n오늘 회의에서는 예산 5억원을 확정했다.\n"
    target = tmp_path / "meetings" / "260101_회의록_주간.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("cp949"))
    ad = MarkdownFolderAdapter(tmp_path)
    doc = ad.get_document("meetings/260101_회의록_주간.md")
    assert "예산" in doc["content"]
    assert "\ufffd" not in doc["content"]
    hits = ad.search("예산", limit=5)["hits"]
    assert [h["id"] for h in hits] == ["meetings/260101_회의록_주간.md"]


def test_compact_yyyymmdd_filename_date_matches_week(tmp_path):
    write(tmp_path, "meetings/20240115_주간계획.md", "# 주간계획\n\n할 일.\n")
    write(tmp_path, "meetings/2024-01-15_주간계획.md", "# 주간계획\n\n할 일.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["meetings/20240115_주간계획.md"].date == "2024-01-15"
    docs = ad.find_context_by_date("2024-01-17")["documents"]
    ids = {d["id"] for d in docs}
    assert {"meetings/20240115_주간계획.md", "meetings/2024-01-15_주간계획.md"} <= ids


def test_compact_yyyymmdd_parse_date(tmp_path):
    from realminute_connect.adapters.markdown_folder import _parse_date

    assert _parse_date("20240115") == "2024-01-15"
    assert _parse_date("20241301") == ""
    assert _parse_date("20240230") == ""
    write(tmp_path, "meetings/20241301_주간계획.md", "# 주간계획\n\n할 일.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["meetings/20241301_주간계획.md"].date == ""


def test_filename_date_directly_followed_by_korean(tmp_path):
    from realminute_connect.adapters.markdown_folder import _parse_date

    assert _parse_date("2026-7-6") == "2026-07-06"
    assert _parse_date("2026-13-1") == ""
    assert _parse_date("2026-2-30") == ""
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "meetings/260706회의록.md",
          "---\ntype: minutes\nproject: alpha\n---\n\n# M\n\n내용.\n")
    write(tmp_path, "meetings/2026-07-06회의록.md",
          "---\ntype: minutes\nproject: alpha\n---\n\n# M\n\n내용.\n")
    write(tmp_path, "meetings/260706_회의록.md",
          "---\ntype: minutes\nproject: alpha\n---\n\n# M\n\n내용.\n")
    write(tmp_path, "meetings/2026-07-06_회의록.md",
          "---\ntype: minutes\nproject: alpha\n---\n\n# M\n\n내용.\n")
    write(tmp_path, "meetings/note.md",
          "---\ndate: 2026-7-6\ntype: minutes\nproject: alpha\n---\n\n# M\n\n내용.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    for doc_id in ("meetings/260706회의록.md", "meetings/2026-07-06회의록.md",
                   "meetings/260706_회의록.md", "meetings/2026-07-06_회의록.md",
                   "meetings/note.md"):
        assert ad._docs[doc_id].date == "2026-07-06", doc_id
    ids = {d["id"] for d in ad.find_context_by_date("2026-07-08")["documents"]}
    assert {"meetings/260706회의록.md", "meetings/2026-07-06회의록.md",
            "meetings/260706_회의록.md", "meetings/2026-07-06_회의록.md"} <= ids
    assert {"meetings/260706회의록.md", "meetings/2026-07-06회의록.md",
            "meetings/260706_회의록.md", "meetings/2026-07-06_회의록.md",
            "meetings/note.md"} <= set(ad.get_project("alpha")["past_minutes"])


def test_vocabulary_filters_knowledge_terms_by_project(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "projects/beta/Home.md", "# Beta\n")
    write(tmp_path, "knowledge/beta_term.md",
          "---\ntitle: BetaOnlyTermXYZ\nproject: beta\n---\n내용\n")
    write(tmp_path, "knowledge/shared_term.md", "# SharedTermXYZ\n\n공유.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    alpha = {e["canonical"] for e in ad.vocabulary(project_id="alpha")["entries"]}
    assert "BetaOnlyTermXYZ" not in alpha
    assert "SharedTermXYZ" in alpha
    beta = ad.vocabulary(project_id="beta")["entries"]
    assert "BetaOnlyTermXYZ" in {e["canonical"] for e in beta}
    tagged = [e for e in beta if e["canonical"] == "BetaOnlyTermXYZ"][0]
    assert tagged.get("project_ids") == ["beta"]
    assert "BetaOnlyTermXYZ" in {e["canonical"] for e in ad.vocabulary()["entries"]}


def test_undecodable_file_is_skipped_not_mojibake(tmp_path):
    (tmp_path / "bad.md").write_bytes(b"# notes\n\n\xff\xff\xff\xff\n")
    (tmp_path / "good.md").write_text("# notes\n\n정상 표식 W4X.\n", encoding="utf-8")
    ad = MarkdownFolderAdapter(tmp_path)
    with pytest.raises(NotFound):
        ad.get_document("bad.md")
    assert all(h["id"] != "bad.md" for h in ad.search("notes", limit=10)["hits"])
    assert [h["id"] for h in ad.search("W4X", limit=10)["hits"]] == ["good.md"]


def test_publish_reuses_document_after_interrupted_receipt(tmp_path):
    ad = MarkdownFolderAdapter(tmp_path)
    meta = {"session_id": "sess-1", "version": 2, "source_sha256": "abc123"}
    first = ad.publish_minutes("주간 회의", "본문 표식 R8T.", "2026-10-12", metadata=dict(meta))
    # The receipt handoff was interrupted (published_id never saved): a fresh
    # instance retries the same logical publication and must not write again.
    retry = MarkdownFolderAdapter(tmp_path).publish_minutes(
        "주간 회의", "본문 표식 R8T.", "2026-10-12", metadata=dict(meta))
    assert retry["id"] == first["id"]
    assert [p.name for p in sorted((tmp_path / "meetings").glob("*.md"))] == \
        [first["id"].split("/")[-1]]
    # The same instance deduplicates too, even when the retry uses another title.
    again = ad.publish_minutes("다른 제목", "다른 본문", "2026-10-12", metadata=dict(meta))
    assert again["id"] == first["id"]
    # Publications without a fingerprint keep the old numbered-copy behaviour.
    plain1 = ad.publish_minutes("주간 회의", "본문 표식 R8T.", "2026-10-12")
    plain2 = ad.publish_minutes("주간 회의", "본문 표식 R8T.", "2026-10-12")
    assert plain1["id"] != plain2["id"]


def test_publish_with_ambiguous_fingerprint_raises(tmp_path):
    meta = {"session_id": "sess-9", "version": 3, "source_sha256": "deadbeef"}
    front = ("---\ntype: minutes\ntitle: 복사본\nsession_id: sess-9\nversion: 3\n"
             "source_sha256: deadbeef\n---\n\n본문.\n")
    meetings = tmp_path / "meetings"
    meetings.mkdir(parents=True)
    (meetings / "2026-10-12_a.md").write_text(front, encoding="utf-8")
    (meetings / "2026-10-12_b.md").write_text(front, encoding="utf-8")
    ad = MarkdownFolderAdapter(tmp_path)
    with pytest.raises(ValueError, match="ambiguous"):
        ad.publish_minutes("주간 회의", "본문", "2026-10-12", metadata=dict(meta))
    assert {_p.name for _p in meetings.glob("*.md")} == {"2026-10-12_a.md", "2026-10-12_b.md"}


def test_publish_reuses_file_when_indexing_was_interrupted(tmp_path):
    ad = MarkdownFolderAdapter(tmp_path)
    meta = {"session_id": "sess-2", "version": 1, "source_sha256": "cafe01"}
    orig_add = ad._add
    calls = {"n": 0}

    def flaky(path):
        if calls["n"] == 0:
            calls["n"] += 1
            raise OSError("transient post-write index failure")
        return orig_add(path)

    ad._add = flaky
    with pytest.raises(OSError, match="transient"):
        ad.publish_minutes("주간 회의", "본문 표식 K4M.", "2026-10-12", metadata=dict(meta))
    written = sorted((tmp_path / "meetings").glob("*.md"))
    assert len(written) == 1
    # The same adapter retries: the file exists on disk but was never indexed,
    # so the retry must reconcile with destination front matter, not the index.
    retry = ad.publish_minutes("주간 회의", "본문 표식 K4M.", "2026-10-12", metadata=dict(meta))
    assert retry["id"] == "meetings/" + written[0].name
    assert sorted((tmp_path / "meetings").glob("*.md")) == written
    assert ad.get_document(retry["id"])["title"] == "주간 회의"


def test_publish_ignores_indexed_document_that_is_gone_from_disk(tmp_path):
    ad = MarkdownFolderAdapter(tmp_path)
    meta = {"session_id": "sess-3", "version": 1, "source_sha256": "f00d01"}
    first = ad.publish_minutes("주간 회의", "본문 표식 Z7Q.", "2026-10-12", metadata=dict(meta))
    (tmp_path / first["id"]).unlink()
    # The index still lists the removed file; it must not be acknowledged as published.
    again = ad.publish_minutes("주간 회의", "본문 표식 Z7Q.", "2026-10-12", metadata=dict(meta))
    assert (tmp_path / again["id"]).is_file()


def test_publish_fails_closed_when_destination_scan_errors(tmp_path):
    ad = MarkdownFolderAdapter(tmp_path)
    meta = {"session_id": "sess-4", "version": 1, "source_sha256": "f00d02"}
    ad.publish_minutes("주간 회의", "본문 표식 Y2P.", "2026-10-12", metadata=dict(meta))

    def broken(*_a, **_k):
        raise OSError("destination unreadable")

    ad._find_on_disk_by_fingerprint = broken
    with pytest.raises(OSError, match="unreadable"):
        ad.publish_minutes("주간 회의", "본문 표식 Y2P.", "2026-10-12", metadata=dict(meta))
    assert len(list((tmp_path / "meetings").glob("*.md"))) == 1


def test_reference_and_autolink_attribute_project(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n\nHome marker Q1W.\n")
    write(tmp_path, "meetings/reflink.md",
          "# M\n\nSee home marker Q1W [home][h].\n\n[h]: ../projects/alpha/Home.md\n")
    write(tmp_path, "meetings/autolink.md",
          "# M\n\nSee home marker Q1W <../projects/alpha/Home.md>.\n")
    write(tmp_path, "knowledge/other.md",
          "# Other\n\nSee [old](../archive-projects/alpha/notes.md).\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["meetings/reflink.md"].projects == {"alpha"}
    assert ad._docs["meetings/autolink.md"].projects == {"alpha"}
    assert ad._docs["knowledge/other.md"].projects == set()
    refs = ad.get_project("alpha")["reference_documents"]
    assert "meetings/reflink.md" in refs
    assert "meetings/autolink.md" in refs
    hits = {h["id"] for h in ad.search("marker Q1W", project_id="alpha")["hits"]}
    assert {"meetings/reflink.md", "meetings/autolink.md"} <= hits


def test_list_form_project_front_matter_belongs_to_project(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha Home\n")
    write(tmp_path, "knowledge/from_list.md",
          "---\ntitle: ListForm\nproject: [alpha, nope]\n---\n알파 프로젝트 외부 문서 키워드\n")
    write(tmp_path, "knowledge/from_str.md",
          "---\ntitle: StrForm\nproject: alpha\n---\n알파 프로젝트 외부 문서 키워드\n")
    ad = MarkdownFolderAdapter(tmp_path)
    refs = ad.get_project("alpha")["reference_documents"]
    assert "knowledge/from_str.md" in refs
    assert "knowledge/from_list.md" in refs
    hits = {h["id"] for h in ad.search("키워드", project_id="alpha")["hits"]}
    assert {"knowledge/from_str.md", "knowledge/from_list.md"} <= hits


def test_fenced_code_is_ignored_for_title(tmp_path):
    write(tmp_path, "knowledge/leak-sensor.md",
          "```python\n# sensor.py\nreading = 1\n```\n\n# 누수 감지 센서\n\n누수 감지 센서 내용.\n")
    write(tmp_path, "knowledge/tilde-term.md",
          "~~~\n# tilde.py\n~~~\n\n# 틸데 용어\n\n틸데 용어 내용.\n")
    write(tmp_path, "knowledge/unclosed-term.md",
          "```python\n# unclosed.py\ncode here\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["knowledge/leak-sensor.md"].title == "누수 감지 센서"
    assert ad.get_document("knowledge/leak-sensor.md")["title"] == "누수 감지 센서"
    hits = ad.search("누수")["hits"]
    assert hits and hits[0]["title"] == "누수 감지 센서"
    canonicals = {e["canonical"] for e in ad.vocabulary()["entries"]}
    assert "누수 감지 센서" in canonicals
    assert "sensor.py" not in canonicals
    assert ad._docs["knowledge/tilde-term.md"].title == "틸데 용어"
    assert "tilde.py" not in canonicals
    assert ad._docs["knowledge/unclosed-term.md"].title == "unclosed-term"
    assert "unclosed.py" not in canonicals


def test_inline_code_span_is_not_a_fence_for_title(tmp_path):
    write(tmp_path, "knowledge/example.md",
          "```inline example```\n\n# Actual title\n\nActual body.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["knowledge/example.md"].title == "Actual title"
    assert ad.get_document("knowledge/example.md")["title"] == "Actual title"
    hits = ad.search("Actual")["hits"]
    assert hits and hits[0]["title"] == "Actual title"
    canonicals = {e["canonical"] for e in ad.vocabulary()["entries"]}
    assert "Actual title" in canonicals
    assert "example" not in canonicals
