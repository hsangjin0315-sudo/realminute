"""#192: 답변 뒤 모델 제안은 사용자가 실제로 답한 표기와 맞을 때만 확정된다.

모델이 `glossary_learned.json`에 적어 낸 철자를 그대로 `confirmed`로 두면
`confirmed_by_user()`가 참이 되어 다시 묻지 않으므로, 사용자 답변에 없는
제안은 `tentative`로 둔다.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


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


def test_answer_guess_without_user_match_is_tentative(tmp_path):
    from realminute.glossary_bridge import confirmed_by_user

    _, captured = _harvest(tmp_path, [
        {"canonical": "WorngSpeling", "kind": "용어",
         "misheard": ["x"], "question_id": "q1"},
    ], answers=["전혀 다른 내용입니다"])
    (entry,) = captured["entries"]
    assert entry["status"] == "tentative"
    assert entry["evidence"]["origin"] == "answer"
    probe = SimpleNamespace(status=entry["status"], source="learned",
                            evidence=entry["evidence"])
    assert confirmed_by_user(probe) is False


def test_answer_guess_without_answers_is_tentative(tmp_path):
    _, captured = _harvest(tmp_path, [
        {"canonical": "WorngSpeling", "kind": "용어", "question_id": "q1"},
    ])
    (entry,) = captured["entries"]
    assert entry["status"] == "tentative"


def test_answer_term_matching_user_answer_is_confirmed(tmp_path):
    from realminute.glossary_bridge import confirmed_by_user

    _, captured = _harvest(tmp_path, [
        {"canonical": "니드프", "kind": "기관", "misheard": ["니드프를"],
         "question_id": "q1"},
    ], answers=["담당은 니드프를 중심으로 합니다"])
    (entry,) = captured["entries"]
    assert entry["status"] == "confirmed"
    probe = SimpleNamespace(status=entry["status"], source="learned",
                            evidence=entry["evidence"])
    assert confirmed_by_user(probe) is True


def test_harvest_for_records_forwards_answers(tmp_path):
    from realminute.recording import _harvest_glossary_for_records

    session = SimpleNamespace(session_dir=Path(tmp_path), session_id="s1")
    seen = {}

    def _fake(sdir, version, sid, **kwargs):
        seen.update(kwargs)
        return {"learned": 1, "lint": {}}

    with mock.patch("realminute.recording.harvest_glossary_learned",
                     side_effect=_fake):
        res = _harvest_glossary_for_records(
            session, [{"version": 2}], answers=["니드프 확정"])
    assert res["learned"] == 1
    assert seen.get("answers") == ["니드프 확정"]
