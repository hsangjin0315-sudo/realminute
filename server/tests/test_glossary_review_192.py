"""#192 리뷰 회신: 부분 문자열 오확정, 답변-확정 학습의 lint 강등, 열린 잠금.

앞선 고침 위에 리뷰가 막은 세 경우를 묶는다:
- 모델 제안 "Atlas"가 답변 "Use AtlasPlus."에 들어 있다는 이유만으로 확정되면
  안 된다. 한글 조사("니드프를")는 같은 용어로 본다.
- 답변에서 확정된 학습 항목은 미확정 별칭 충돌로 내려가면 안 된다.
- 잠금을 잡지 못하면 쓰지 않고 중단해야 한다.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


def _harvest(tmp_path, items, **kwargs):
    from realminute import job as mmj

    vdir = Path(tmp_path) / "minutes" / "v3"
    vdir.mkdir(parents=True)
    (vdir / "glossary_learned.json").write_text(
        json.dumps(items), encoding="utf-8")
    captured = {}

    class FakeProv:
        name = "glossary"

        def learn(self, entries, source="learned"):
            captured["entries"] = list(entries)
            captured["source"] = source
            return {"added": len(entries), "merged": 0, "kept": 0,
                    "lint": {}}

    with mock.patch("realminute.context.resolve_vocabulary_provider",
                     return_value=FakeProv()):
        report = mmj.harvest_glossary_learned(Path(tmp_path), 3, "sess1",
                                              **kwargs)
    return report, captured


def _store(tmp_path, name="gloss"):
    from realminute.context import GlossaryStore

    store_dir = tmp_path / name
    store_dir.mkdir(parents=True, exist_ok=True)
    return GlossaryStore(store_dir)


def test_answer_truncation_inside_answered_term_is_tentative(tmp_path):
    """답변 "Use AtlasPlus." 속 "Atlas" 제안은 다른 용어의 일부이므로 미확정이다."""
    from realminute.glossary_bridge import confirmed_by_user

    _, captured = _harvest(tmp_path, [
        {"canonical": "Atlas", "kind": "용어", "question_id": "q1"},
    ], answers=["Use AtlasPlus."])
    (entry,) = captured["entries"]
    assert entry["status"] == "tentative"
    probe = SimpleNamespace(status=entry["status"], source="learned",
                            evidence=entry["evidence"])
    assert confirmed_by_user(probe) is False


def test_answer_whole_word_match_is_confirmed(tmp_path):
    """독립된 낱말로 답한 제안은 확정된다(위 오탐과 대조)."""
    from realminute.glossary_bridge import confirmed_by_user

    _, captured = _harvest(tmp_path, [
        {"canonical": "Atlas", "kind": "용어", "question_id": "q1"},
    ], answers=["Use Atlas today."])
    (entry,) = captured["entries"]
    assert entry["status"] == "confirmed"
    probe = SimpleNamespace(status=entry["status"], source="learned",
                            evidence=entry["evidence"])
    assert confirmed_by_user(probe) is True


def test_answer_korean_particle_match_is_confirmed(tmp_path):
    """"니드프를"은 니드프를 답한 것으로 본다(기존 의도 유지)."""
    _, captured = _harvest(tmp_path, [
        {"canonical": "니드프", "kind": "기관", "question_id": "q1"},
    ], answers=["담당은 니드프를 중심으로 합니다"])
    (entry,) = captured["entries"]
    assert entry["status"] == "confirmed"


@pytest.mark.parametrize("separator", [
    "-", "‐", "‑", "–", ".", "/", "\\", "'", "’", "+", "&", "·", ":", "@", "_",
])
@pytest.mark.parametrize("canonical", ["Atlas", "Plus"])
def test_answer_punctuated_prefix_and_suffix_stay_tentative(
        tmp_path, separator, canonical):
    """Neither component of an answered punctuated term is user-confirmed."""
    from realminute.glossary_bridge import confirmed_by_user

    report, captured = _harvest(tmp_path, [
        {"canonical": canonical, "kind": "용어", "question_id": "q1"},
    ], answers=[f"Use Atlas{separator}Plus."])
    assert report == {"learned": 1, "skipped": 0, "lint": {}}
    (entry,) = captured["entries"]
    assert entry["status"] == "tentative"
    assert entry["evidence"]["origin"] == "answer"
    probe = SimpleNamespace(status=entry["status"], source="learned",
                            evidence=entry["evidence"])
    assert confirmed_by_user(probe) is False


@pytest.mark.parametrize(("canonical", "answered"), [
    ("C", "C++"), ("C+", "C++"), ("C", "C#"),
    ("Atlas", "Atlas-"), ("Plus", "-Plus"), ("Plus", "#Plus"),
    ("Atlas", "Atlas(Plus)"), ("Plus", "Atlas(Plus)"),
])
def test_answer_technical_term_punctuation_is_not_a_boundary(
        tmp_path, canonical, answered):
    _, captured = _harvest(tmp_path, [
        {"canonical": canonical, "kind": "용어"},
    ], answers=[f"Use {answered}."])
    (entry,) = captured["entries"]
    assert entry["status"] == "tentative"


@pytest.mark.parametrize("answer", [
    "Use Atlas.", "Use Atlas, please.", "Use Atlas; then continue.",
    "Use Atlas: this is the term.", "Atlas!", "Atlas?",
    'Use "Atlas".', "Use (Atlas).", "Use [Atlas].", "Use ‘Atlas’.",
    "Use 「Atlas」。",
])
def test_answer_sentence_punctuation_still_confirms_whole_term(tmp_path, answer):
    from realminute.glossary_bridge import confirmed_by_user

    _, captured = _harvest(tmp_path, [
        {"canonical": "Atlas", "kind": "용어"},
    ], answers=[answer])
    (entry,) = captured["entries"]
    assert entry["status"] == "confirmed"
    probe = SimpleNamespace(status=entry["status"], source="learned",
                            evidence=entry["evidence"])
    assert confirmed_by_user(probe) is True


@pytest.mark.parametrize("canonical", [
    "Atlas-Plus", "Atlas.Plus", "Atlas/Plus", "Atlas'Plus", "Atlas+Plus", "C++", "C#",
])
def test_answer_full_punctuated_term_is_confirmed(tmp_path, canonical):
    _, captured = _harvest(tmp_path, [
        {"canonical": canonical, "kind": "용어"},
    ], answers=[{"id": "q1", "answer": f'Use "{canonical.upper()}".'}])
    (entry,) = captured["entries"]
    assert entry["status"] == "confirmed"


@pytest.mark.parametrize(("canonical", "answer"), [
    ("니드프", "니드프를."), ("Atlas-Plus", "Atlas-Plus를 사용합니다."),
    ("Atlas-Plus", "Atlas-Plus에는 문제가 없습니다."), ("C++", "C++을 사용합니다."),
])
def test_answer_particle_after_full_term_is_confirmed(tmp_path, canonical, answer):
    _, captured = _harvest(tmp_path, [
        {"canonical": canonical, "kind": "용어"},
    ], answers=[answer])
    (entry,) = captured["entries"]
    assert entry["status"] == "confirmed"


@pytest.mark.parametrize("separator", ["-", ".", "+"])
def test_answer_particle_does_not_hide_punctuated_continuation(tmp_path, separator):
    _, captured = _harvest(tmp_path, [
        {"canonical": "Atlas", "kind": "용어"},
    ], answers=[f"Use Atlas를{separator}Plus."])
    (entry,) = captured["entries"]
    assert entry["status"] == "tentative"


@pytest.mark.parametrize("canonical", ["Atlas", "Plus"])
def test_answer_later_whole_term_match_still_confirms(tmp_path, canonical):
    _, captured = _harvest(tmp_path, [
        {"canonical": canonical, "kind": "용어"},
    ], answers=[f"Use Atlas-Plus, then {canonical}."])
    (entry,) = captured["entries"]
    assert entry["status"] == "confirmed"


@pytest.mark.parametrize("answer", [
    "Use the .atlas file.", ".atlas file.", ".atlas", ".atlas.",
    'Use the ".atlas" file.', "Use the '.atlas' file.",
    "Use the ‘.atlas’ file.", "Use the “.atlas” file.",
    "Use the (.atlas) file.", "Use the [.atlas] file.",
    "Use the {.atlas} file.", "Use the <.atlas> file.",
    "Use the «.atlas» file.", "Use the 「.atlas」 file.",
    "Use the 『.atlas』 file.", '".atlas" is the file.',
    "(.atlas) is the file.", 'Use the (".atlas") file.',
    ".atlas를 사용합니다.", 'Use ".atlas를".',
    ".atlas에는 문제가 없습니다.", "Use the .ATLAS file.",
])
def test_answer_dot_prefix_is_preserved_when_confirming(tmp_path, answer):
    """Only the full dot-prefixed spelling is confirmed by these answers."""
    from realminute.glossary_bridge import confirmed_by_user

    report, captured = _harvest(tmp_path, [
        {"canonical": "atlas", "kind": "용어", "question_id": "q1"},
        {"canonical": ".atlas", "kind": "용어", "question_id": "q1"},
    ], answers=[answer])
    assert report == {"learned": 2, "skipped": 0, "lint": {}}
    truncated, complete = captured["entries"]
    assert truncated["canonical"] == "atlas"
    assert complete["canonical"] == ".atlas"
    for entry, status, user_confirmed in (
        (truncated, "tentative", False), (complete, "confirmed", True),
    ):
        assert entry["status"] == status
        assert entry["evidence"]["origin"] == "answer"
        probe = SimpleNamespace(status=entry["status"], source="learned",
                                evidence=entry["evidence"])
        assert confirmed_by_user(probe) is user_confirmed


@pytest.mark.parametrize("prefix", [
    ",", ";", ":", "!", "?", "…", "，", "。", "；", "：", "！", "？", "、",
])
def test_answer_other_leading_sentence_marks_stay_attached(tmp_path, prefix):
    from realminute.glossary_bridge import confirmed_by_user

    _, captured = _harvest(tmp_path, [
        {"canonical": "atlas", "kind": "용어"},
        {"canonical": f"{prefix}atlas", "kind": "용어"},
    ], answers=[f'Use "{prefix}atlas".'])
    truncated, complete = captured["entries"]
    for entry, status, user_confirmed in (
        (truncated, "tentative", False), (complete, "confirmed", True),
    ):
        assert entry["status"] == status
        assert entry["evidence"]["origin"] == "answer"
        probe = SimpleNamespace(status=entry["status"], source="learned",
                                evidence=entry["evidence"])
        assert confirmed_by_user(probe) is user_confirmed


@pytest.mark.parametrize("answer", [
    "Use the .atlas file, then atlas.", ".atlas, then atlas.",
    'Use ".atlas", then (atlas).',
    ".atlas를 사용한 뒤 atlas를 사용합니다.",
])
def test_answer_later_whole_term_after_dot_prefix_is_confirmed(tmp_path, answer):
    from realminute.glossary_bridge import confirmed_by_user

    _, captured = _harvest(tmp_path, [
        {"canonical": "atlas", "kind": "용어"},
    ], answers=[answer])
    (entry,) = captured["entries"]
    assert entry["status"] == "confirmed"
    assert entry["evidence"]["origin"] == "answer"
    probe = SimpleNamespace(status=entry["status"], source="learned",
                            evidence=entry["evidence"])
    assert confirmed_by_user(probe) is True


@pytest.mark.parametrize("answer", [
    "Use the file(.atlas).", 'Use the file".atlas".',
    'Use the file(".atlas").', "Use the (.atlas)file.",
    'Use the ".atlas"file.', "Use the (.atlas를)file.",
])
def test_answer_dot_prefix_wrappers_cannot_cross_adjacent_text(tmp_path, answer):
    from realminute.glossary_bridge import confirmed_by_user

    _, captured = _harvest(tmp_path, [
        {"canonical": ".atlas", "kind": "용어"},
    ], answers=[answer])
    (entry,) = captured["entries"]
    assert entry["status"] == "tentative"
    assert entry["evidence"]["origin"] == "answer"
    probe = SimpleNamespace(status=entry["status"], source="learned",
                            evidence=entry["evidence"])
    assert confirmed_by_user(probe) is False


def test_lint_keeps_answer_confirmed_learned_against_tentative_alias(tmp_path):
    """답변에서 확정된 학습 항목은 미확정 별칭 충돌으로 내려가지 않는다."""
    from realminute.context import GlossaryEntry, GlossaryVocabularyProvider
    from realminute.glossary_bridge import confirmed_by_user

    store = _store(tmp_path)
    store.upsert(
        [GlossaryEntry(canonical="AnswerTerm", kind="용어",
                       aliases=["shared-alias"], status="confirmed",
                       evidence={"session": "s", "origin": "answer"})],
        "learned")
    before = [e for e in store.load(include_retired=True)
              if e.canonical == "AnswerTerm"]
    assert len(before) == 1 and confirmed_by_user(before[0]) is True
    store.upsert(
        [GlossaryEntry(canonical="LearnedOther", kind="용어",
                       aliases=["shared-alias"], status="tentative",
                       evidence={"session": "s", "origin": "review"})],
        "learned")
    report = store.lint()
    assert len(report["conflicts"]) == 1
    by_canon = {e.canonical: e.status
                for e in store.load(include_retired=True)}
    assert by_canon["AnswerTerm"] == "confirmed"
    assert "AnswerTerm" in GlossaryVocabularyProvider(store).lookup_terms()


def test_lock_failure_aborts_upsert_without_writing(tmp_path):
    """잠금을 잡지 못하면 upsert는 올리고 파일은 그대로 둔다."""
    from realminute import context as minutes_context
    from realminute.context import GlossaryEntry

    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="Base", kind="용어")], "seed")
    target = store.dir / "glossary.jsonl"
    before = target.read_text(encoding="utf-8")
    with mock.patch.object(minutes_context.fcntl, "flock",
                           side_effect=OSError("잠금 실패")):
        with pytest.raises(OSError):
            store.upsert([GlossaryEntry(canonical="New", kind="용어")],
                         "learned")
    assert target.read_text(encoding="utf-8") == before
    assert {e.canonical for e in store.load(include_retired=True)} == {"Base"}


def test_lock_failure_aborts_lint_without_writing(tmp_path):
    """잠금을 잡지 못하면 lint도 파일을 고치지 않는다."""
    from realminute import context as minutes_context
    from realminute.context import GlossaryEntry

    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="Base", kind="용어")], "seed")
    target = store.dir / "glossary.jsonl"
    before = target.read_text(encoding="utf-8")
    with mock.patch.object(minutes_context.fcntl, "flock",
                           side_effect=OSError("잠금 실패")):
        with pytest.raises(OSError):
            store.lint()
    assert target.read_text(encoding="utf-8") == before
