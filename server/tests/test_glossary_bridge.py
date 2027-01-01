"""단어집 중간다리(전사 표기 ↔ 단어집 영문 표준어 발음 대조) 시험. 모델·네트워크 호출 없음."""
from __future__ import annotations

import unittest
from types import SimpleNamespace

import realminute.glossary_bridge as gb


def entry(canonical: str, kind: str = "인물", status: str = "confirmed", aliases=(), source: str = "seed",
          evidence=None):
    return SimpleNamespace(canonical=canonical, kind=kind, status=status, aliases=list(aliases), source=source,
                           evidence=evidence or {})


LAO = [entry("Somchai Keomany"), entry("Bounthavy Sisouphanh"), entry("Nipaphone Sylavong"), entry("Pham Thi Lan")]


def matched(text: str, entries=LAO) -> list[tuple[str, str]]:
    return [(m["heard"], m["canonical"]) for m in gb.bridge_matches(text, entries)]


class SkeletonTest(unittest.TestCase):
    def test_hangul_and_latin_fold_to_same_skeleton(self):
        for ko, en in (("솜차이", "Somchai"), ("분타비", "Bounthavy"), ("분탑이", "Bounthavy"), ("깨오마니", "Keomany"),
                       ("톡토굴로바", "Toktogulova"), ("사티발디예바", "Satybaldieva"), ("캄펑", "Khamphong")):
            self.assertEqual(gb.skeleton(gb.romanize_hangul(ko)), gb.skeleton(en), (ko, en))

    def test_misspelled_latin_folds_too(self):
        self.assertEqual(gb.skeleton("Buntavi"), gb.skeleton("Bounthavy"))


class BridgeTest(unittest.TestCase):
    def test_transliteration_with_title(self):
        self.assertEqual(matched("어제 솜차이 담당관이 설문에 의견을 보냈어요."), [("솜차이", "Somchai Keomany")])
        self.assertEqual(matched("분 탑이 국장님은 현장 방문을 원하세요."), [("분 탑이", "Bounthavy Sisouphanh")])
        self.assertEqual(matched("번역은 VFS의 니파폰 코디네이터한테 맡기겠습니다."), [("니파폰", "Nipaphone Sylavong")])

    def test_code_switched_line_without_title(self):
        self.assertEqual(matched("오늘은 화상으로 맞추겠습니다. 솜차이, can you hear us?"), [("솜차이", "Somchai Keomany")])

    def test_misspelled_english_name(self):
        self.assertEqual(matched("Yes, Director Buntavi agreed."), [("Buntavi", "Bounthavy Sisouphanh")])

    def test_correct_english_name_is_not_hinted(self):
        self.assertEqual(matched("Somchai Keomany sent the survey."), [])

    def test_name_without_title_in_plain_korean_is_ignored(self):
        # 이름 자리 표지(호칭·직함·영어 섞인 줄)가 없으면 대조하지 않는다 — 일상어 오탐 방지.
        self.assertEqual(matched("솜차이 얘기는 나중에 하죠."), [])

    def test_everyday_words_do_not_match(self):
        entries = [entry("Haneul Kim"), entry("Seojin Yuk"), entry("Timur Asanov"), entry("ASANOV Maran"),
                   entry("Nurlan Abdyldaev"), entry("Souksavanh Phommachanh")]
        text = "필요한 부분은 그중에 말한 대로 정리하고, 드라마처럼 포함하죠 하늘 씨. 오늘은 여기까지 할게요."
        self.assertEqual(matched(text, entries), [])

    def test_english_mixed_line_opens_only_next_to_english(self):
        entries = [entry("Urika Saen"), entry("Yeogis Saen"), entry("Somchai Keomany")]
        self.assertEqual(matched("우리가 여기에서 정리할게요, thank you see you next week", entries), [])
        self.assertEqual(matched("Thank you, 솜차이.", entries), [("솜차이", "Somchai Keomany")])

    def test_title_words_inside_contact_names_are_not_keys(self):
        keys = {k for k, _e in gb._name_keys([entry("Timur Member"), entry("Aizada Executive Trainee")])}
        self.assertNotIn(gb.skeleton("Member"), keys)
        self.assertNotIn(gb.skeleton("Executive"), keys)

    def test_korean_people_in_latin_are_not_bridged(self):
        # 한국인의 영문 표기는 대조 대상에서 뺀다(전사에 한글로 나온다).
        self.assertEqual(gb._name_keys([entry("Haneul Kim"), entry("Seojin Yuk")]), [])

    def test_short_names_are_skipped(self):
        self.assertEqual(matched("판 박사님 의견대로 하죠.", [entry("Pham Thi Lan")]), [])

    def test_only_person_and_org_entries(self):
        self.assertEqual(matched("솜차이 담당관", [entry("Somchai Keomany", kind="용어")]), [])
        self.assertEqual(matched("솜차이 담당관", [entry("Somchai Keomany", status="retired")]), [])

    def test_central_asian_transliterations(self):
        entries = [entry("Aizada Toktogulova"), entry("Gulnara Satybaldieva"), entry("Shakharbek Asanov"),
                   entry("Ak-Maral Byrdy"), entry("Timur Asanov")]
        for ko, en in (("아이자다", "Aizada Toktogulova"), ("굴나라", "Gulnara Satybaldieva"),
                       ("샤하르벡", "Shakharbek Asanov"), ("아크마랄", "Ak-Maral Byrdy"), ("티무르", "Timur Asanov")):
            self.assertEqual(matched(f"{ko} 씨가 자료를 보냈습니다.", entries), [(ko, en)])



class ProvenanceTest(unittest.TestCase):
    """사용자가 확인한 항목과 자동 수집 후보를 구분한다 — 지시문에서 검색 확인 요구가 갈린다."""

    def test_answer_learned_is_user_confirmed_with_note(self):
        e = entry("Souksavanh Phommachanh", source="learned",
                  evidence={"origin": "answer", "note": "VFS 대표"})
        (m,) = gb.bridge_matches("쑥사완 씨가 입력을 끝냈습니다.", [e])
        self.assertTrue(m["confirmed_by_user"])
        self.assertEqual(m["note"], "VFS 대표")

    def test_seed_and_review_learned_are_candidates(self):
        seed = entry("Somchai Keomany", evidence={"origin": "mail_contacts", "note": "무시"})
        review = entry("Souksavanh Phommachanh", status="tentative", source="learned", evidence={"origin": "review"})
        self.assertFalse(gb.confirmed_by_user(seed))
        self.assertEqual(gb.entry_note(seed), "")  # 자동 수집 항목은 메모를 내보내지 않는다
        self.assertFalse(gb.confirmed_by_user(review))
        self.assertTrue(gb.confirmed_by_user(entry("Nipaphone Sylavong", source="user")))

    def test_note_is_capped(self):
        e = entry("Souksavanh Phommachanh", source="learned", evidence={"origin": "answer", "note": "가" * 200})
        self.assertLessEqual(len(gb.entry_note(e)), gb.NOTE_LIMIT)

    def test_entries_without_provenance_fields(self):
        bare = SimpleNamespace(canonical="Somchai Keomany", kind="인물", status="confirmed", aliases=[])
        (m,) = gb.bridge_matches("솜차이 담당관", [bare])
        self.assertFalse(m["confirmed_by_user"])
        self.assertEqual(m["note"], "")

if __name__ == "__main__":
    unittest.main()
