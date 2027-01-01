"""realminute.context 시험: 단어집 저장소·수정 학습·사용자 단어집·주간계획 문서·사슬 공급자.

모델·네트워크를 부르지 않는다. 임시 폴더와 가상 데이터만 쓴다.
"""
from __future__ import annotations

import datetime
import json
import os
import zipfile
from pathlib import Path

import pytest

from realminute import context


_DRAWINGML_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


def _make_min_pptx(path: Path, slides: dict) -> Path:
    """최소 pptx. slides: {번호: [[문단1 run들], [문단2 run들], ...]}."""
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


def test_extract_pptx_text_orders_slides_and_paragraphs(tmp_path):
    pptx = _make_min_pptx(
        tmp_path / "plan.pptx",
        {
            2: [["둘째슬라이드"]],
            1: [["첫째문단"], ["둘째", "셋째"]],
        },
    )
    got = context.extract_pptx_text(pptx)
    assert got == [(1, "첫째문단\n둘째셋째"), (2, "둘째슬라이드")]


def test_extract_pptx_text_non_zip_returns_empty(tmp_path):
    plain = tmp_path / "plan.pptx"
    plain.write_text("pptx가 아님", encoding="utf-8")
    assert context.extract_pptx_text(plain) == []


def test_weekly_plan_markdown_format():
    doc = context.WeeklyPlanDoc(
        path="/plans/260914_주간계획.pptx", doc_date="2026-09-14", match="week"
    )
    md = context.weekly_plan_markdown(doc, [(1, "가\n나"), (2, "다")])
    assert "# 주간계획 문서" in md
    assert "/plans/260914_주간계획.pptx" in md
    assert "2026-09-14" in md
    assert "회의 주차" in md
    assert "## 슬라이드 1" in md
    assert "## 슬라이드 2" in md
    assert "가\n나" in md  # 슬라이드 텍스트는 다듬지 않는다
    latest = context.weekly_plan_markdown(
        context.WeeklyPlanDoc(path="/p.pptx", doc_date="2026-08-31", match="latest_before"),
        [],
    )
    assert "직전 최신" in latest


class _FakeWeeklyPlanProvider:
    name = "fake"

    def __init__(self, doc=None, exc: Exception | None = None):
        self._doc = doc
        self._exc = exc

    def find(self, meeting_date):
        if self._exc is not None:
            raise self._exc
        return self._doc


def test_chained_weekly_plan_provider_prefers_week():
    day = datetime.date(2026, 9, 16)
    first = context.WeeklyPlanDoc(
        path="/a.pptx", doc_date="2026-09-07", match="latest_before"
    )
    second = context.WeeklyPlanDoc(
        path="/b.pptx", doc_date="2026-09-14", match="week"
    )
    # ① 첫째 latest_before·둘째 week → 둘째 결과.
    chain = context.ChainedWeeklyPlanProvider(
        [_FakeWeeklyPlanProvider(first), _FakeWeeklyPlanProvider(second)]
    )
    assert chain.name == "chain"
    got = chain.find(day)
    assert got is not None and got.path == "/b.pptx"

    # ② 둘 다 latest_before → 첫째 결과.
    other = context.WeeklyPlanDoc(
        path="/c.pptx", doc_date="2026-09-01", match="latest_before"
    )
    chain2 = context.ChainedWeeklyPlanProvider(
        [_FakeWeeklyPlanProvider(first), _FakeWeeklyPlanProvider(other)]
    )
    got2 = chain2.find(day)
    assert got2 is not None and got2.path == "/a.pptx"

    # ③ 첫째 예외·둘째 week → 둘째.
    chain3 = context.ChainedWeeklyPlanProvider(
        [
            _FakeWeeklyPlanProvider(exc=RuntimeError("고장")),
            _FakeWeeklyPlanProvider(second),
        ]
    )
    got3 = chain3.find(day)
    assert got3 is not None and got3.path == "/b.pptx"

    # ④ 둘 다 None → None.
    chain4 = context.ChainedWeeklyPlanProvider(
        [_FakeWeeklyPlanProvider(None), _FakeWeeklyPlanProvider(None)]
    )
    assert chain4.find(day) is None


def test_weekly_plan_markdown_from_wiki_strips_frontmatter():
    doc = context.WeeklyPlanDoc(
        path="/wiki/260914_x_주간계획.md",
        doc_date="2026-09-14",
        match="week",
        source="wiki",
    )
    body = (
        "---\nupdated: 2026-09-14\n---\n"
        "# 기획조정실 9월 3주 주간계획\n"
        "> 원본: `dept://00 Weekly Meeting/2026년/260914_주간계획.pptx#sha256=bb`\n"
        "\n9월 3주 본문\n"
    )
    md = context.weekly_plan_markdown_from_wiki(doc, body)
    assert "# 주간계획 문서" in md
    assert "출처: 위키" in md
    assert "/wiki/260914_x_주간계획.md" in md
    assert "2026-09-14" in md
    assert "회의 주차" in md
    assert "updated:" not in md  # 프론트매터는 뗀다
    assert "> 원본:" in md  # 원본 추적줄은 남긴다
    assert "9월 3주 본문" in md
    latest = context.weekly_plan_markdown_from_wiki(
        context.WeeklyPlanDoc(
            path="/wiki/x.md", doc_date="2026-09-01", match="latest_before",
            source="wiki",
        ),
        "본문\n",
    )
    assert "직전 최신" in latest


def test_weekly_plan_markdown_from_wiki_strips_bom_frontmatter(tmp_path):
    doc = context.WeeklyPlanDoc(
        path=str(tmp_path / "plan.md"),
        doc_date="2026-07-06",
        match="week",
        source="wiki",
    )
    body = "---\ntitle: 7월2주 주간계획\ndate: 2026-07-06\n---\n\n# 이번 주 할 일\n\n- 성상조사 시작\n"
    # plain file: stripped as before
    assert context._strip_wiki_frontmatter(body).strip().startswith("# 이번 주")
    # BOM-saved file read back with plain utf-8 (as the wiki path does)
    raw = "\ufeff" + body
    assert context._strip_wiki_frontmatter(raw).strip().startswith("# 이번 주")
    assert "\ufeff" not in context._strip_wiki_frontmatter(raw)
    md = context.weekly_plan_markdown_from_wiki(doc, raw)
    assert "title:" not in md
    assert "\ufeff" not in md
    assert "# 이번 주 할 일" in md
    # BOM without front matter leaves no stray character either
    assert context._strip_wiki_frontmatter("\ufeff# 본문\n") == "# 본문\n"
    assert "\ufeff" not in context.weekly_plan_markdown_from_wiki(doc, "\ufeff# 본문\n")


def _glossary_store(tmp_path, name="gloss"):
    return context.GlossaryStore(tmp_path / name)


def _glossary_provider(tmp_path, seeder=None, name="gloss"):
    return context.GlossaryVocabularyProvider(
        _glossary_store(tmp_path, name), seeder=seeder
    )


def test_glossary_upsert_source_priority(tmp_path):
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path)
    assert store.upsert(
        [GlossaryEntry(canonical="라오스", kind="국가·지역", aliases=["라오"])],
        "seed",
    ) == {"added": 1, "merged": 0, "kept": 0}
    # user가 같은 id에 새 canonical → canonical이 바뀐다.
    rep = store.upsert(
        [
            GlossaryEntry(
                canonical="라오스 인민민주공화국",
                kind="국가·지역",
                aliases=["라오스", "라오"],
            )
        ],
        "user",
    )
    assert rep == {"added": 0, "merged": 1, "kept": 0}
    (got,) = store.load()
    assert got.canonical == "라오스 인민민주공화국"
    assert "라오" in got.aliases  # 별칭은 합집합
    assert got.canonical.lower() not in {a.lower() for a in got.aliases}
    # seed가 옛 canonical을 다시 넣어도 user 값이 남고 kept가 센다.
    rep2 = store.upsert(
        [GlossaryEntry(canonical="라오스", kind="국가·지역")], "seed"
    )
    assert rep2["kept"] == 1
    (got2,) = store.load()
    assert got2.canonical == "라오스 인민민주공화국"


def test_glossary_upsert_status_rules(tmp_path):
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path)
    store.upsert(
        [GlossaryEntry(canonical="니드프", kind="기관", status="tentative")], "learned"
    )
    # 들어온 confirmed는 기존 tentative를 올린다.
    store.upsert(
        [GlossaryEntry(canonical="니드프", kind="기관", status="confirmed")], "learned"
    )
    assert store.load()[0].status == "confirmed"
    # 들어온 tentative는 기존 confirmed를 내리지 못한다.
    store.upsert(
        [GlossaryEntry(canonical="니드프", kind="기관", status="tentative")], "learned"
    )
    assert store.load()[0].status == "confirmed"


def test_glossary_lint_conflict_and_user_wins(tmp_path):
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path)
    store.upsert(
        [GlossaryEntry(canonical="니드센터", kind="기관", aliases=["니드프"])], "seed"
    )
    store.upsert(
        [GlossaryEntry(canonical="NIDF", kind="기관", aliases=["니드프"])], "seed"
    )
    res = store.lint()
    assert len(res["conflicts"]) == 1
    assert res["conflicts"][0]["variant"] == "니드프"
    assert sorted(res["conflicts"][0]["canonicals"]) == ["NIDF", "니드센터"]
    assert {e.status for e in store.load()} == {"tentative"}

    # source=user 항목은 안 내려간다.
    store2 = _glossary_store(tmp_path, "gloss2")
    store2.upsert(
        [GlossaryEntry(canonical="우리표기", kind="기관", aliases=["니드프"])], "user"
    )
    store2.upsert(
        [GlossaryEntry(canonical="NIDF", kind="기관", aliases=["니드프"])], "seed"
    )
    res2 = store2.lint()
    assert len(res2["conflicts"]) == 1
    by_canon = {e.canonical: e.status for e in store2.load()}
    assert by_canon["우리표기"] == "confirmed"
    assert by_canon["NIDF"] == "tentative"


def test_glossary_lint_stale_and_cap(tmp_path):
    import datetime as _dt

    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path, "stale")
    old = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=200)).isoformat()
    # 낡음: learned·tentative·last_used_at 200일 전 → retired.
    store.upsert(
        [
            GlossaryEntry(
                canonical="옛말", kind="용어", status="tentative", last_used_at=old
            )
        ],
        "learned",
    )
    res = store.lint()
    assert res["retired_stale"] == 1
    assert store.load() == []
    assert store.load(include_retired=True)[0].status == "retired"

    # 상한: 5001개 넣으면 tentative 하나가 retired.
    big = _glossary_store(tmp_path, "big")
    big.upsert(
        [
            GlossaryEntry(
                canonical=f"용어{i:05d}", kind="용어", status="tentative", weight=float(i)
            )
            for i in range(5001)
        ],
        "learned",
    )
    res2 = big.lint()
    assert res2["retired_cap"] == 1
    assert res2["active"] == 5000


def test_glossary_save_is_atomic_and_sorted(tmp_path):
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path)
    store.upsert(
        [
            GlossaryEntry(canonical="나중", kind="용어"),
            GlossaryEntry(canonical="가나", kind="인물"),
            GlossaryEntry(canonical="가나", kind="기관"),
        ],
        "seed",
    )
    assert list(store.dir.glob("*.tmp")) == []
    path = store.dir / "glossary.jsonl"
    assert path.is_file()
    keys = [(json.loads(line)["kind"], json.loads(line)["canonical"])
            for line in path.read_text(encoding="utf-8").splitlines()]
    assert keys == sorted(keys)


class _FakeSeeder:
    name = "fake"

    def __init__(self):
        self.fingerprint_value = "v1"
        self.calls = 0

    def fingerprint(self):
        return self.fingerprint_value

    def seed(self):
        self.calls += 1
        return [context.GlossaryEntry(canonical="시드어", kind="용어")]


def test_glossary_ensure_seeded_runs_once_and_on_change(tmp_path):
    seeder = _FakeSeeder()
    prov = _glossary_provider(tmp_path, seeder=seeder)
    assert prov.terms() == ["시드어"]  # 처음 terms()에서 seed() 1회
    assert seeder.calls == 1
    assert prov.terms() == ["시드어"]  # 두 번째는 안 불린다
    assert seeder.calls == 1
    seeder.fingerprint_value = "v2"  # fingerprint를 바꾸면 다시 불린다
    assert prov.terms() == ["시드어"]
    assert seeder.calls == 2


def test_glossary_seeder_failure_does_not_block_terms(tmp_path, capsys):
    from realminute.context import GlossaryEntry

    class _BoomSeeder:
        name = "boom"

        def fingerprint(self):
            return "x"

        def seed(self):
            raise RuntimeError("씨앗 고장")

    store = _glossary_store(tmp_path)
    store.upsert([GlossaryEntry(canonical="살아남음", kind="용어")], "seed")
    prov = context.GlossaryVocabularyProvider(store, seeder=_BoomSeeder())
    assert prov.terms() == ["살아남음"]  # seeder 예외에도 저장소 내용을 돌려준다
    assert "[glossary] 씨앗 갱신 실패" in capsys.readouterr().err


def test_glossary_terms_rules(tmp_path):
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path)
    store.upsert(
        [
            GlossaryEntry(
                canonical="라오스",
                kind="국가·지역",
                aliases=["라오"],
                misheard=["나오"],
                weight=10,
                projects=["이식쿨 폐기물관리 타당성조사"],
            ),
            GlossaryEntry(canonical="NIDF", kind="기관", aliases=["니드"], weight=1),
            GlossaryEntry(canonical="IKCA", kind="기관", aliases=["ikca"], weight=5),
            GlossaryEntry(canonical="X", kind="용어"),
        ],
        "seed",
    )
    prov = context.GlossaryVocabularyProvider(store)
    got = prov.terms(project_hint="이식쿨", limit=1000)
    assert "나오" not in got  # misheard는 안 나간다
    assert "라오" in got  # aliases는 나간다
    assert got[0] == "라오스"  # project_hint 일치 항목이 앞에 온다
    assert "IKCA" in got and "ikca" not in got  # 소문자 중복 제거
    assert "X" not in got  # 두 글자 미만 제외
    assert len(prov.terms(limit=2)) == 2  # limit


def test_glossary_hints_rules(tmp_path):
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path)
    store.upsert(
        [
            GlossaryEntry(
                canonical="라오스",
                kind="국가·지역",
                misheard=["나오"],
                status="tentative",
                weight=1,
            ),
            GlossaryEntry(
                canonical="무수수량", kind="용어", aliases=["누수"], weight=100
            ),
        ],
        "seed",
    )
    store.upsert(
        [GlossaryEntry(canonical="NIDF", kind="기관", aliases=["니드"], weight=100)],
        "learned",
    )
    prov = context.GlossaryVocabularyProvider(store)
    hints = prov.hints(limit=10)
    assert hints[0]["variant"] == "나오"  # misheard 항목이 앞(seed여도 misheard는 나간다)
    assert hints[0]["canonical"] == "라오스"
    assert any(h["status"] == "tentative" for h in hints)  # tentative 표시
    variants = {h["variant"] for h in hints}
    assert "니드" in variants  # learned 출처의 alias는 힌트에 나간다
    assert "누수" not in variants  # seed 출처의 alias(검색 동의어)는 힌트에서 뺀다
    assert len(prov.hints(limit=1)) == 1  # limit


def test_resolve_vocabulary_provider_glossary_and_null(tmp_path):
    base = {"MINUTES_GLOSSARY_DIR": str(tmp_path / "g")}
    # 호스트가 아무것도 등록하지 않았을 때 기본값("")은 씨앗 없는 저장소다.
    prov = context.resolve_vocabulary_provider({**base, "MINUTES_VOCAB_PROVIDER": ""})
    assert isinstance(prov, context.GlossaryVocabularyProvider)
    assert prov.seeder is None
    prov2 = context.resolve_vocabulary_provider(
        {**base, "MINUTES_VOCAB_PROVIDER": "glossary"}
    )
    assert isinstance(prov2, context.GlossaryVocabularyProvider)
    assert prov2.seeder is None
    prov3 = context.resolve_vocabulary_provider(
        {"MINUTES_VOCAB_PROVIDER": "none"}
    )
    assert isinstance(prov3, context.NullVocabularyProvider)
    with pytest.raises(ValueError):
        context.resolve_vocabulary_provider({"MINUTES_VOCAB_PROVIDER": "bogus"})


def test_cli_glossary_learn_hints_list(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(tmp_path / "g"))
    monkeypatch.setenv("MINUTES_VOCAB_PROVIDER", "glossary")  # 씨앗 없이 저장소만
    learn_file = tmp_path / "learn.json"
    learn_file.write_text(
        json.dumps(
            [
                {
                    "canonical": "라오스",
                    "kind": "국가·지역",
                    "misheard": ["나오"],
                    "status": "confirmed",
                    "projects": ["이식쿨 폐기물관리 타당성조사"],
                }
            ]
        ),
        encoding="utf-8",
    )
    assert context.main(["glossary", "learn", str(learn_file)]) == 0
    learned = json.loads(capsys.readouterr().out.strip())
    assert learned["schema"] == "ax-minutes-glossary/1"
    assert learned["report"]["added"] == 1

    assert context.main(["glossary", "hints", "이식쿨"]) == 0
    obj = json.loads(capsys.readouterr().out.strip())
    assert obj["schema"] == "ax-minutes-glossary/1"
    assert any(
        h["variant"] == "나오" and h["canonical"] == "라오스"
        for h in obj["hints"]
    )

    assert context.main(["glossary", "list"]) == 0
    listed = json.loads(capsys.readouterr().out.strip())
    assert listed["count"] == 1

    assert context.main(["glossary"]) == 2  # 인자 없음 → 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.strip().splitlines()) == 1


def test_glossary_load_non_utf8_file_does_not_crash(tmp_path, capsys, monkeypatch):
    gdir = tmp_path / "g"
    gdir.mkdir(parents=True, exist_ok=True)
    good = {"canonical": "라오스", "kind": "국가·지역", "status": "confirmed"}
    (gdir / "glossary.jsonl").write_bytes(
        b"\xff\xfe not utf8 \n" + (json.dumps(good, ensure_ascii=False) + "\n").encode("utf-8")
    )
    store = context.GlossaryStore(gdir)
    entries = store.load()  # UnicodeDecodeError 없이 살아남는다
    assert [e.canonical for e in entries] == ["라오스"]
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(gdir))
    monkeypatch.setenv("MINUTES_VOCAB_PROVIDER", "glossary")
    assert context.main(["glossary", "list"]) == 0
    listed = json.loads(capsys.readouterr().out.strip())
    assert listed["count"] == 1
    assert listed["entries"][0]["canonical"] == "라오스"


def test_glossary_upsert_accepts_foreign_entry_objects_and_keeps_old_canonical(tmp_path):
    """스크립트 실행에서는 GlossaryEntry 클래스가 둘이다(__main__ vs 모듈).
    to_dict()를 가진 객체는 dict로 받아야 한다. 표준어가 바뀌면 옛 표준어는 별칭으로 남고,
    프로젝트 꼬리표는 합집합이다."""
    store = context.GlossaryStore(tmp_path)

    class Foreign:
        def to_dict(self):
            return {"canonical": "라오스", "kind": "국가·지역", "aliases": ["라오"],
                    "projects": ["A"], "weight": 5}

    rep = store.upsert([Foreign()], "seed")
    assert rep["added"] == 1
    store.upsert([context.GlossaryEntry(canonical="라오", kind="국가·지역",
                                                projects=["B"])], "user")
    got = store.load()
    assert len(got) == 1
    assert got[0].canonical == "라오"
    assert "라오스" in got[0].aliases and "라오" not in got[0].aliases
    assert sorted(got[0].projects) == ["A", "B"]


def test_extract_single_substitution():
    """한 줄에서 낱말 하나 바뀜 → 쌍 1개 count 1."""
    pairs = context.extract_term_substitutions(
        "# 회의\n\n아르곤 출장 보고\n", "# 회의\n\n아르곤국 출장 보고\n"
    )
    assert pairs == [{"variant": "아르곤", "canonical": "아르곤국", "count": 1}]


def test_extract_counts_repeats():
    """같은 치환이 세 줄 → count 3."""
    before = "\n".join(["아르곤 출장 보고", "일정 없음", "아르곤 출장 보고",
                        "아르곤 출장 보고", "마침"]) + "\n"
    after = "\n".join(["아르곤국 출장 보고", "일정 없음", "아르곤국 출장 보고",
                       "아르곤국 출장 보고", "마침"]) + "\n"
    pairs = context.extract_term_substitutions(before, after)
    assert pairs == [{"variant": "아르곤", "canonical": "아르곤국", "count": 3}]


def test_extract_ignores_rewrite():
    """문장 통째 재작성(양쪽 토큰 5개 이상 replace) → 빈 목록."""
    pairs = context.extract_term_substitutions(
        "아르곤 출장 일정 예산 협의 진행", "가나다 공단 사업 계획 확정 보고"
    )
    assert pairs == []


def test_extract_numeric_cases():
    """`3건`→`4건`은 숫자+글자라 살아남는다. 순수 숫자·날짜는 버린다."""
    survived = context.extract_term_substitutions("일정 3건 확정", "일정 4건 확정")
    assert survived == [{"variant": "3건", "canonical": "4건", "count": 1}]
    assert context.extract_term_substitutions("보고 3 확정", "보고 4 확정") == []
    assert context.extract_term_substitutions(
        "일자 2026-09 확정", "일자 2026-10 확정") == []


def test_extract_ignores_particle_only():
    """조사만 다른 것(OO공단은↔OO공단이)은 버린다."""
    assert context.extract_term_substitutions(
        "OO공단은 참석", "OO공단이 참석") == []
    assert context.extract_term_substitutions(
        "가나다를 확인", "가나다 확인") == []


def test_extract_md_table_cell():
    """md 표 안 셀 값 치환도 잡힌다."""
    pairs = context.extract_term_substitutions(
        "| 가나다 | 확인 |", "| 가나다(주) | 확인 |"
    )
    assert pairs == [{"variant": "가나다", "canonical": "가나다(주)", "count": 1}]


def test_substitutions_to_entries_kind_and_evidence():
    """known에 같은 canonical이 있으면 kind 승계, 없으면 '용어'.
    misheard에 이전 표기, status tentative, evidence origin·session."""
    from realminute.context import GlossaryEntry

    known = [GlossaryEntry(canonical="아르곤국", kind="국가·지역")]
    entries = context.substitutions_to_entries(
        [{"variant": "아르곤", "canonical": "아르곤국", "count": 2},
         {"variant": "가나다", "canonical": "가나다공단", "count": 1}],
        session_id="s1",
        origin="user_edit",
        known=known,
    )
    assert len(entries) == 2
    by_canon = {e.canonical: e for e in entries}
    assert by_canon["아르곤국"].kind == "국가·지역"  # kind 승계
    assert by_canon["가나다공단"].kind == "용어"
    assert by_canon["아르곤국"].misheard == ["아르곤"]
    assert all(e.status == "tentative" for e in entries)
    assert by_canon["아르곤국"].weight == 2.0
    assert by_canon["아르곤국"].evidence == {"session": "s1", "origin": "user_edit"}


def test_upsert_tentative_cannot_rename(tmp_path):
    """미확정 유입은 rank가 높아도 기존 canonical·kind·source를 못 바꾼다."""
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path, "tent-rename")
    store.upsert(
        [GlossaryEntry(canonical="가나다협회", kind="기관", aliases=["가나다"])],
        "seed",
    )
    # 검토 실행기가 거꾸로 고친 모양: 표준어는 '가나다', 옛 표준어가 별칭에 있다.
    store.upsert(
        [GlossaryEntry(canonical="가나다", kind="기관", aliases=["가나다협회"],
                       status="tentative",
                       evidence={"session": "s1", "origin": "review"})],
        "learned",
    )
    (got,) = store.load()
    assert got.canonical == "가나다협회"
    assert got.kind == "기관"
    assert got.source == "seed"
    assert got.status == "confirmed"


def _tentative_entry(canonical, session, origin):
    from realminute.context import GlossaryEntry

    return GlossaryEntry(canonical=canonical, kind="국가·지역", status="tentative",
                         evidence={"session": session, "origin": origin})


def test_upsert_user_edit_two_sessions_promotes(tmp_path):
    """user_edit 두 세션 → confirmed."""
    store = _glossary_store(tmp_path, "promote")
    store.upsert([_tentative_entry("아르곤국", "s1", "user_edit")], "learned")
    assert store.load()[0].status == "tentative"
    store.upsert([_tentative_entry("아르곤국", "s2", "user_edit")], "learned")
    got = store.load()[0]
    assert got.status == "confirmed"
    assert sorted(got.evidence.get("sessions", [])) == ["s1", "s2"]


def test_upsert_same_session_twice_stays_tentative(tmp_path):
    """같은 세션 두 번 → tentative 유지."""
    store = _glossary_store(tmp_path, "same-sess")
    store.upsert([_tentative_entry("아르곤국", "s1", "user_edit")], "learned")
    store.upsert([_tentative_entry("아르곤국", "s1", "user_edit")], "learned")
    assert store.load()[0].status == "tentative"


def test_upsert_review_many_sessions_stays_tentative(tmp_path):
    """review 세 세션 → tentative 유지(검토 실행기는 같은 실수를 반복할 수 있다)."""
    store = _glossary_store(tmp_path, "review-stays")
    for sess in ("s1", "s2", "s3"):
        store.upsert([_tentative_entry("아르곤국", sess, "review")], "learned")
    got = store.load()[0]
    assert got.status == "tentative"
    assert sorted(got.evidence.get("sessions", [])) == ["s1", "s2", "s3"]
    assert got.evidence.get("user_edit_sessions", []) == []


def test_upsert_user_overrides_seed_and_survives(tmp_path):
    """user 출처가 seed의 canonical을 덮고, 그 뒤 seed가 다시 와도 user 값이 남는다."""
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path, "user-wins")
    store.upsert([GlossaryEntry(canonical="B국", kind="국가·지역")], "seed")
    store.upsert(
        [GlossaryEntry(canonical="B국(확정)", kind="국가·지역", aliases=["B국"])],
        "user",
    )
    assert store.load()[0].canonical == "B국(확정)"
    store.upsert([GlossaryEntry(canonical="B국", kind="국가·지역")], "seed")
    got = store.load()[0]
    assert got.canonical == "B국(확정)"
    assert got.source == "user"


def test_parse_user_glossary_csv(tmp_path):
    """CSV(머리글 표준어,종류,별칭,오기,프로젝트)."""
    entries = context.parse_user_glossary(
        "표준어,종류,별칭,오기,프로젝트\n"
        "가나다공단,기관,가나다,가나타,\n"
        "# 주석 줄은 건너뜀\n"
        ",기관,별칭,오기,\n",
        path_label="user.csv",
    )
    assert len(entries) == 1
    (entry,) = entries
    assert entry.canonical == "가나다공단"
    assert entry.kind == "기관"
    assert entry.aliases == ["가나다"]
    assert entry.misheard == ["가나타"]
    assert entry.source == "user"
    assert entry.status == "confirmed"
    assert entry.weight == 100
    assert entry.evidence == {"file": "user.csv", "row": 2}


def test_parse_user_glossary_md_table():
    """md 표. '|'는 값이 아니라 열 구분이므로 값 나누기에 쓰지 않는다."""
    entries = context.parse_user_glossary(
        "| 표준어 | 종류 | 별칭 | 오기 |\n"
        "| --- | --- | --- | --- |\n"
        "| 가나다공단 | 기관 | 가나다;가나다(주) | 가나타 |\n",
        path_label="user.md",
    )
    assert len(entries) == 1
    (entry,) = entries
    assert entry.canonical == "가나다공단"
    assert entry.kind == "기관"
    assert entry.aliases == ["가나다", "가나다(주)"]
    assert entry.misheard == ["가나타"]


def test_parse_user_glossary_md_table_no_leading_pipe():
    """md 표는 앞뒤 '|' 없이도 같은 항목으로 파싱된다."""
    entries = context.parse_user_glossary(
        "표준어 | 종류 | 별칭 | 오기\n"
        "--- | --- | --- | ---\n"
        "가나다공단 | 기관 | 가나다;가나다(주) | 가나타\n",
        path_label="user.md",
    )
    assert len(entries) == 1
    (entry,) = entries
    assert entry.canonical == "가나다공단"
    assert entry.kind == "기관"
    assert entry.aliases == ["가나다", "가나다(주)"]
    assert entry.misheard == ["가나타"]


def test_parse_user_glossary_csv_with_pipe_in_extra_column():
    """CSV 머리글의 무시되는 여분 열 이름에 '|'가 있어도 CSV로 파싱된다."""
    entries = context.parse_user_glossary(
        "canonical,kind,notes|source\n"
        "DemoTerm,용어,synthetic\n",
        path_label="user.csv",
    )
    assert len(entries) == 1
    (entry,) = entries
    assert entry.canonical == "DemoTerm"
    assert entry.kind == "용어"


def test_parse_user_glossary_english_header_bad_kind_bom():
    """머리글 영문·kind 허용 밖 → '용어'·BOM."""
    entries = context.parse_user_glossary(
        "﻿canonical,kind,aliases,misheard,projects\n"
        "아르곤,엉뚱한값,아르곤협,아르곤느,B사업\n",
        path_label="user.csv",
    )
    assert len(entries) == 1
    (entry,) = entries
    assert entry.canonical == "아르곤"
    assert entry.kind == "용어"
    assert entry.aliases == ["아르곤협"]
    assert entry.projects == ["B사업"]


def test_parse_user_glossary_no_canonical_column():
    """머리글에 표준어 열이 없으면 빈 목록(예외 없음)."""
    assert context.parse_user_glossary("별칭,오기\n가나다,가나타\n") == []
    assert context.parse_user_glossary("") == []
    assert context.parse_user_glossary("# 주석만\n") == []


def test_ensure_user_glossary_reflects_and_skips(tmp_path, monkeypatch):
    """첫 hints()에 반영, 파일 안 바꾸면 upsert 안 함, 고치면 다시 반영."""
    user_file = tmp_path / "user.csv"
    user_file.write_text("표준어,종류\n가나다공단,기관\n", encoding="utf-8")
    store = _glossary_store(tmp_path, "user-gloss")
    prov = context.GlossaryVocabularyProvider(store, seeder=None)
    monkeypatch.setenv("MINUTES_USER_GLOSSARY", str(user_file))

    # terms()는 확정 항목의 표준어를 내므로 사용자 파일 반영을 직접 보여준다
    # (hints()는 변이→표준어 행만 나가서 별칭 없는 항목은 안 보인다).
    terms = prov.terms(limit=100)
    assert "가나다공단" in terms

    calls: list = []
    orig = store.upsert

    def _counting(entries, source):
        calls.append(source)
        return orig(entries, source)

    monkeypatch.setattr(store, "upsert", _counting)
    prov.terms(limit=100)
    assert calls == []  # 지문이 같으면 건너뛴다

    user_file.write_text("표준어,종류\n가나다공단,기관\n아르곤국,국가·지역\n",
                         encoding="utf-8")
    os.utime(user_file, ns=(10**18, 10**18 + 5000))  # mtime 강제 변경
    terms2 = prov.terms(limit=100)
    assert calls == ["user"]
    assert "아르곤국" in terms2
    # 사용자 파일에서 지워진 항목은 저장소에 남는다.
    assert "가나다공단" in terms2


def test_ensure_user_glossary_without_seeder_and_seed_state_kept(tmp_path, monkeypatch):
    """씨앗 어댑터 없는 공급자에서도 동작하고, 씨앗 상태(fingerprint)를 지우지 않는다."""
    seeder = _FakeSeeder()
    user_file = tmp_path / "user.csv"
    user_file.write_text("표준어,종류\n가나다공단,기관\n", encoding="utf-8")
    monkeypatch.setenv("MINUTES_USER_GLOSSARY", str(user_file))
    prov = _glossary_provider(tmp_path, seeder=seeder, name="seed-user")
    assert seeder.calls == 0
    terms = prov.terms()
    assert seeder.calls == 1
    assert "가나다공단" in terms  # 씨앗 뒤 사용자 파일이 반영된다
    state = json.loads((prov.store.dir / "seed-state.json").read_text(encoding="utf-8"))
    assert state["fingerprint"] == "v1"  # 씨앗 상태 유지
    assert state["user_glossary"]["fingerprint"].startswith(str(user_file) + ":")

    # 사용자 파일만 바뀌면 씨앗은 다시 돌지 않는다.
    user_file.write_text("표준어,종류\n가나다공단,기관\n아르곤국,국가·지역\n",
                         encoding="utf-8")
    os.utime(user_file, ns=(10**18, 10**18 + 9000))
    terms2 = prov.terms()
    assert seeder.calls == 1
    assert "아르곤국" in terms2
    state2 = json.loads((prov.store.dir / "seed-state.json").read_text(encoding="utf-8"))
    assert state2["fingerprint"] == "v1"


def test_cli_glossary_diff_and_user_import(tmp_path, capsys, monkeypatch):
    """`glossary diff --dry-run`·실학습·`user-import` JSON 확인."""
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(tmp_path / "g"))
    monkeypatch.setenv("MINUTES_VOCAB_PROVIDER", "glossary")  # 씨앗 없이 저장소만
    monkeypatch.delenv("MINUTES_USER_GLOSSARY", raising=False)
    before = tmp_path / "before.md"
    after = tmp_path / "after.md"
    before.write_text("# 회의\n\n아르곤 출장 보고\n", encoding="utf-8")
    after.write_text("# 회의\n\n아르곤국 출장 보고\n", encoding="utf-8")

    assert context.main(
        ["glossary", "diff", str(before), str(after), "--session", "s1", "--dry-run"]
    ) == 0
    dry = json.loads(capsys.readouterr().out.strip())
    assert dry["schema"] == "ax-minutes-glossary/1"
    assert dry["pairs"] == [{"variant": "아르곤", "canonical": "아르곤국", "count": 1}]
    assert dry["report"]["learned"] == 0

    assert context.main(
        ["glossary", "diff", str(before), str(after), "--session", "s1"]
    ) == 0
    learned = json.loads(capsys.readouterr().out.strip())
    assert learned["pairs"] == dry["pairs"]
    assert learned["report"]["added"] == 1

    assert context.main(["glossary", "diff", str(before), str(after)]) == 2

    user_file = tmp_path / "user.csv"
    user_file.write_text("표준어,종류,별칭\n가나다공단,기관,가나다\n", encoding="utf-8")
    assert context.main(["glossary", "user-import", str(user_file)]) == 0
    imported = json.loads(capsys.readouterr().out.strip())
    assert imported["schema"] == "ax-minutes-glossary/1"
    assert imported["path"] == str(user_file)
    assert imported["report"]["added"] == 1

    # env 경로와 같은 파일이면 상태가 기록된다.
    monkeypatch.setenv("MINUTES_USER_GLOSSARY", str(user_file))
    assert context.main(["glossary", "user-import"]) == 0
    capsys.readouterr()
    state = json.loads(
        (tmp_path / "g" / "seed-state.json").read_text(encoding="utf-8")
    )
    assert state["user_glossary"]["path"] == str(user_file)


def test_substitutions_skip_variant_that_is_a_confirmed_term():
    """이전 표기가 이미 확정된 표준어·별칭이면(정식 표기를 일반어로 바꿔 쓴 문장 수정) 학습하지 않는다."""
    from realminute.context import GlossaryEntry, substitutions_to_entries

    known = [
        GlossaryEntry(canonical="가나다공단", kind="기관", aliases=["GNK"], status="confirmed"),
        GlossaryEntry(canonical="아르곤국", kind="국가·지역", status="tentative"),
    ]
    pairs = [
        {"variant": "GNK", "canonical": "발주처", "count": 1},
        {"variant": "가나다공단", "canonical": "발주처", "count": 1},
        {"variant": "아르곤", "canonical": "아르곤국", "count": 1},
        {"variant": "지엔케이", "canonical": "GNK", "count": 1},
    ]
    got = substitutions_to_entries(pairs, session_id="s1", origin="review", known=known)
    assert [(e.canonical, e.kind, e.misheard) for e in got] == [
        ("아르곤국", "국가·지역", ["아르곤"]),
        ("GNK", "기관", ["지엔케이"]),   # 별칭으로도 kind를 찾는다
    ]


def test_extract_strips_trailing_sentence_punctuation():
    from realminute.context import extract_term_substitutions

    got = extract_term_substitutions("회의 장소는 아르곤.", "회의 장소는 아르곤국.")
    assert got == [{"variant": "아르곤", "canonical": "아르곤국", "count": 1}]


def test_upsert_tentative_into_confirmed_is_staged_until_two_user_edits(tmp_path):
    """미확정 유입이 확정 항목에 닿으면 변이를 바로 합치지 않고 보류한다. user_edit 두 세션이면 승격."""
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path, "stage")
    store.upsert([GlossaryEntry(canonical="아르곤국", kind="국가·지역", evidence={"seed": "x"})], "seed")

    def tentative(sess, origin):
        return GlossaryEntry(canonical="아르곤국", kind="국가·지역", misheard=["아르곤"],
                             status="tentative", evidence={"session": sess, "origin": origin})

    store.upsert([tentative("s1", "user_edit")], "learned")
    (got,) = store.load()
    assert got.misheard == []
    assert got.source == "seed" and got.status == "confirmed"
    assert got.evidence.get("seed") == "x" and "origin" not in got.evidence
    assert got.evidence["pending_variants"]["아르곤"]["user_edit_sessions"] == ["s1"]

    store.upsert([tentative("s1", "user_edit")], "learned")      # 같은 세션 반복은 세지 않는다
    (got,) = store.load()
    assert got.misheard == []

    store.upsert([tentative("s2", "user_edit")], "learned")
    (got,) = store.load()
    assert got.misheard == ["아르곤"]
    assert "pending_variants" not in got.evidence


def test_upsert_tentative_review_never_promotes_into_confirmed(tmp_path):
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path, "stage-review")
    store.upsert([GlossaryEntry(canonical="아르곤국", kind="국가·지역")], "seed")
    for sess in ("s1", "s2", "s3"):
        store.upsert(
            [GlossaryEntry(canonical="아르곤국", kind="국가·지역", misheard=["아르곤"],
                           status="tentative", evidence={"session": sess, "origin": "review"})],
            "learned",
        )
    (got,) = store.load()
    assert got.misheard == []
    assert sorted(got.evidence["pending_variants"]["아르곤"]["sessions"]) == ["s1", "s2", "s3"]
    assert got.evidence["pending_variants"]["아르곤"]["user_edit_sessions"] == []


def test_hints_exclude_user_edit_tentative_and_put_confirmed_first(tmp_path):
    from realminute.context import GlossaryEntry, GlossaryVocabularyProvider

    store = _glossary_store(tmp_path, "hints-tent")
    store.upsert(
        [
            GlossaryEntry(canonical="OO공단", kind="기관", misheard=["오오공단"], status="tentative",
                          weight=50, evidence={"session": "s1", "origin": "user_edit"}),
            GlossaryEntry(canonical="B국", kind="국가·지역", misheard=["비국"], status="tentative",
                          weight=50, evidence={"session": "s1", "origin": "review"}),
            GlossaryEntry(canonical="아르곤국", kind="국가·지역", misheard=["아르곤"], status="confirmed",
                          weight=1, evidence={"session": "s1", "origin": "answer"}),
        ],
        "learned",
    )
    hints = GlossaryVocabularyProvider(store).hints("", 40)
    assert [(h["variant"], h["canonical"], h["status"]) for h in hints] == [
        ("아르곤", "아르곤국", "confirmed"),
        ("비국", "B국", "tentative"),
    ]


# --- 공급자 등록부 ---------------------------------------------------------------


@pytest.fixture
def registry_snapshot():
    """등록부는 모듈 전역 상태다. 시험이 바꾼 것을 되돌린다."""
    slots = (context._SEARCH, context._PROJECTS, context._VOCABULARY)
    saved = [(dict(s.factories), s.default) for s in slots]
    hooks = (context._weekly_plan_resolver, context._glossary_dir_default, context._cli_root_resolver)
    prog = context.CLI_PROG
    yield
    for slot, (factories, default) in zip(slots, saved):
        slot.factories.clear()
        slot.factories.update(factories)
        slot.default = default
    context.set_weekly_plan_resolver(hooks[0])
    context.set_glossary_dir_default(hooks[1])
    context._cli_root_resolver = hooks[2]
    context.configure_cli(prog=prog)


class _ListSearch:
    def __init__(self, name, hits):
        self.name = name
        self._hits = hits

    def search(self, query, top_k=4):
        return self._hits[:top_k]


def test_registry_defaults_without_host():
    assert context.resolve_search_provider({}).name == "none"
    assert context.resolve_project_registry({}).name == "none"
    assert context.resolve_weekly_plan_provider({}).name == "none"
    with pytest.raises(ValueError, match="허용: none"):
        context.resolve_search_provider({"MINUTES_SEARCH_PROVIDER": "bogus"})


def test_registry_host_provider_becomes_default_and_is_selectable(registry_snapshot):
    hit = context.SearchHit(path="projects/demo/Home.md", title="Demo", score=1.0)
    seen = {}

    def factory(env, repo_root):
        seen["repo_root"] = repo_root
        return _ListSearch("demo", [hit])

    context.register_search_provider("Demo", factory, default=True)
    assert context.resolve_search_provider({}, repo_root=Path("/r")).search("q") == [hit]
    assert seen["repo_root"] == Path("/r")
    assert context.resolve_search_provider({"MINUTES_SEARCH_PROVIDER": " DEMO "}).name == "demo"
    assert context.resolve_search_provider({"MINUTES_SEARCH_PROVIDER": "none"}).name == "none"
    with pytest.raises(ValueError, match="허용: none, markdown, demo"):
        context.resolve_search_provider({"MINUTES_SEARCH_PROVIDER": "bogus"})
    with pytest.raises(ValueError):
        context.register_search_provider("  ", factory)


def test_glossary_dir_precedence(tmp_path, registry_snapshot):
    assert context.resolve_glossary_dir({"XDG_DATA_HOME": str(tmp_path)}) == tmp_path / "realminute" / "glossary"
    context.set_glossary_dir_default(lambda env: tmp_path / "host")
    assert context.resolve_glossary_dir({"XDG_DATA_HOME": str(tmp_path)}) == tmp_path / "host"
    assert context.resolve_glossary_dir({"MINUTES_GLOSSARY_DIR": str(tmp_path / "env")}) == tmp_path / "env"
    assert not (tmp_path / "host").exists()  # 해석만 하고 만들지 않는다


def test_weekly_plan_resolver_hook(registry_snapshot):
    doc = context.WeeklyPlanDoc(path="/plans/w.pptx", doc_date="2026-09-14", match="week")

    class _One:
        name = "one"

        def find(self, meeting_date):
            return doc

    context.set_weekly_plan_resolver(lambda env: _One())
    assert context.resolve_weekly_plan_provider({}).find(datetime.date(2026, 9, 15)) is doc
    context.set_weekly_plan_resolver(None)
    assert isinstance(context.resolve_weekly_plan_provider({}), context.NullWeeklyPlanProvider)


def test_cli_search_uses_host_prog_and_root(capsys, monkeypatch, registry_snapshot):
    hit = context.SearchHit(path="meetings/2026-09-14.md", title="정기회의", score=2.5)
    context.register_search_provider("demo", lambda env, root: _ListSearch("demo", [hit]), default=True)
    context.configure_cli(prog="demo-minutes", root=lambda name: f"/srv/{name}")
    monkeypatch.delenv("MINUTES_SEARCH_PROVIDER", raising=False)
    assert context.main(["search", "정기회의", "--top", "3"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["provider"] == "demo" and out["status"] == "ok" and out["root"] == "/srv/demo"
    assert out["hits"] == [{"path": "meetings/2026-09-14.md", "title": "정기회의", "score": 2.5}]
    assert context.main(["search"]) == 2
    assert capsys.readouterr().err.startswith("사용법: demo-minutes search")

    def broken_root(name):
        raise OSError("no root")

    context.configure_cli(root=broken_root)
    assert context.main(["search", "정기회의"]) == 0
    assert json.loads(capsys.readouterr().out)["root"] == ""


def test_cli_project_backend_failure_is_error(capsys, monkeypatch, registry_snapshot):
    class _Boom:
        name = "boom"

        def list(self):
            raise RuntimeError("backend down")

        def resolve(self, pid):
            raise RuntimeError("backend down")

    context.register_project_registry("boom", lambda env, root: _Boom())
    monkeypatch.setenv("MINUTES_PROJECT_REGISTRY", "boom")
    assert context.main(["project", "list"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "error" and out["projects"] == []
    assert out["error_code"] == "internal_error"
    assert context.main(["project", "resolve", "anything"]) == 1
    out2 = json.loads(capsys.readouterr().out)
    assert out2["status"] == "error" and out2["project"] is None
    assert out2["error_code"] == "internal_error"


def _snapshot_tree(root: Path) -> dict:
    """폴더 아래 모든 바이트와 목록을 찍는다. 없으면 빈 dict."""
    snap: dict = {}
    root = Path(root)
    if not root.exists():
        return snap
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_dir():
            snap["dir:" + rel] = b""
        elif path.is_file():
            snap["file:" + rel] = path.read_bytes()
        else:
            snap["other:" + rel] = b""
    return snap


def test_glossary_strict_lookup_leaves_populated_store_untouched(tmp_path):
    from realminute.context import GlossaryEntry

    store = _glossary_store(tmp_path, "strict-pop")
    store.upsert(
        [
            GlossaryEntry(
                canonical="라오스", kind="국가·지역", aliases=["라오"],
                misheard=["나오"], weight=10,
            ),
            GlossaryEntry(canonical="NIDF", kind="기관", aliases=["니드"], weight=1),
        ],
        "seed",
    )
    prov = context.GlossaryVocabularyProvider(store, seeder=None)
    # 저장소 내용을 읽어 기대 결과를 고정한다.
    assert "라오스" in prov.terms(limit=100)
    before = _snapshot_tree(tmp_path / "strict-pop")
    assert before  # 채워진 상태

    terms = prov.terms("", 100, strict=True)
    hints = prov.hints("", 40, strict=True)
    assert "라오스" in terms and "라오" in terms and "나오" not in terms
    assert any(h["variant"] == "나오" and h["canonical"] == "라오스" for h in hints)
    # lookup_* 별칭도 같은 읽기 전용 경로다.
    assert prov.lookup_terms("", 100) == terms
    assert prov.lookup_hints("", 40) == hints
    assert context.strict_terms(prov, "", 100) == terms
    assert context.strict_hints(prov, "", 40) == hints
    assert _snapshot_tree(tmp_path / "strict-pop") == before


def test_glossary_strict_lookup_skips_seed_and_user_import(tmp_path, monkeypatch, capsys):
    from realminute.context import GlossaryEntry

    seeder = _FakeSeeder()
    user_file = tmp_path / "strict-user.csv"
    user_file.write_text("표준어,종류\n가나다공단,기관\n", encoding="utf-8")
    monkeypatch.setenv("MINUTES_USER_GLOSSARY", str(user_file))
    store = _glossary_store(tmp_path, "strict-empty")
    prov = context.GlossaryVocabularyProvider(store, seeder=seeder)

    # 비어 있는데도 strict 읽기는 씨앗·사용자 반영을 하지 않는다.
    assert prov.terms("", 100, strict=True) == []
    assert prov.hints("", 40, strict=True) == []
    assert seeder.calls == 0
    assert _snapshot_tree(tmp_path / "strict-empty") == {}
    assert context.strict_terms(prov, "", 5) == []

    # 채운 뒤 씨앗 지문·사용자 파일이 바뀌어도 strict 읽기는 그대로 둔다.
    store.upsert(
        [GlossaryEntry(canonical="살아남음", kind="용어")], "seed",
    )
    before = _snapshot_tree(tmp_path / "strict-empty")
    seeder.fingerprint_value = "v2"
    user_file.write_text(
        "표준어,종류\n가나다공단,기관\n아르곤국,국가·지역\n", encoding="utf-8",
    )
    os.utime(user_file, ns=(10**18, 10**18 + 7000))
    terms = prov.lookup_terms("", 100)
    hints = prov.lookup_hints("", 40)
    assert terms == ["살아남음"]
    assert seeder.calls == 0
    assert _snapshot_tree(tmp_path / "strict-empty") == before
    # 쓰기 없는 CLI 조회도 같은 저장소를 바꾸지 않는다.
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(tmp_path / "strict-empty"))
    monkeypatch.setenv("MINUTES_VOCAB_PROVIDER", "glossary")
    monkeypatch.setenv("MINUTES_USER_GLOSSARY", str(user_file))
    before_cli = _snapshot_tree(tmp_path / "strict-empty")
    assert context.main(["glossary", "terms", "살아남"]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["terms"] == ["살아남음"]
    assert context.main(["glossary", "hints", "살아남"]) == 0
    capsys.readouterr()
    assert _snapshot_tree(tmp_path / "strict-empty") == before_cli
