"""#309: minutes editor saves learn name corrections into the glossary.

When someone fixes a misheard name in the minutes editor, the save path must
run the `glossary diff` step: the correction is stored as tentative
(origin user_edit, provenance visible in source/evidence) and promoted to
confirmed only when the same correction is made in another session. Wording
edits learn nothing, a tentative edit never demotes a confirmed entry, and a
glossary failure never breaks the save.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute.recording import RecordingServer, SessionManager, trigger_meeting_pipeline_integration
from reference_consent_fixture import reference_consent_given
from test_recording import FakeAuthoringRunner, MockTranscription, VALID_MINUTES_A


def _glossary_env(store_dir: Path):
    return mock.patch.dict(os.environ, {
        "MINUTES_VOCAB_PROVIDER": "glossary",
        "MINUTES_GLOSSARY_DIR": str(store_dir),
    })


class UserEditGlossaryLearnTest(unittest.TestCase):
    def setUp(self):
        from realminute import job
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.mgr = SessionManager(base_dir=self.base)
        # Without this the default review runner (codex) would be started for real.
        self._review_runner = job.MINUTES_REVIEW_RUNNER
        job.MINUTES_REVIEW_RUNNER = ""

    def tearDown(self):
        from realminute import job
        job.MINUTES_REVIEW_RUNNER = self._review_runner
        self.tmp.cleanup()

    def _session_with_v1(self, title="어휘학습회의", manager=None):
        mgr = manager or self.mgr
        session = mgr.create_session(title=title, project="IKCA")
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A),
            )
        return session

    def _store(self):
        from realminute.context import GlossaryStore
        return GlossaryStore(self.base / "glossary")

    def test_backfill_learns_name_correction_as_tentative(self):
        """고친 이름은 미확정으로 배우고, 출처가 남고, 전사 어휘에는 안 나간다."""
        from realminute.context import GlossaryVocabularyProvider

        session = self._session_with_v1()
        server = RecordingServer("127.0.0.1", 0, self.base, bind=False)
        try:
            v1 = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            with _glossary_env(self.base / "glossary"):
                res = server.backfill_user_edit(
                    session.session_id, 1, v1.replace("홍길동", "홍길순", 1))
            self.assertTrue(res.get("ok"), res)
            entries = self._store().load(include_retired=True)
            self.assertEqual(len(entries), 1, [e.to_dict() for e in entries])
            (entry,) = entries
            self.assertEqual(entry.canonical, "홍길순")
            self.assertIn("홍길동", entry.misheard)
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(entry.source, "learned")
            self.assertEqual((entry.evidence or {}).get("origin"), "user_edit")
            self.assertEqual((entry.evidence or {}).get("session"), session.session_id)
            # 미확정은 전사 어휘에 나가지 않는다.
            self.assertNotIn("홍길순", GlossaryVocabularyProvider(self._store()).lookup_terms())
        finally:
            server.shutdown()

    def test_backfill_ignores_wording_edits(self):
        """문장 다듬기는 배울 쌍이 없어 단어집이 그대로다."""
        session = self._session_with_v1()
        server = RecordingServer("127.0.0.1", 0, self.base, bind=False)
        try:
            v1 = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            body = v1.replace("- A 결정을 합의함", "- 여러 안건을 폭넓게 논의한 뒤 최종안을 확정함", 1)
            with _glossary_env(self.base / "glossary"):
                res = server.backfill_user_edit(session.session_id, 1, body)
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(self._store().load(include_retired=True), [])
        finally:
            server.shutdown()

    def test_backfill_never_learns_surname_shaped_adjectives_across_sessions(self):
        from realminute.context import GlossaryVocabularyProvider

        server = RecordingServer("127.0.0.1", 0, self.base, bind=False)
        session_ids = set()
        try:
            with _glossary_env(self.base / "glossary"):
                for title in ("형용사 검토 A", "형용사 검토 B"):
                    session = self._session_with_v1(title=title, manager=server.session_manager)
                    session_ids.add(session.session_id)
                    minutes_dir = session.session_dir / "minutes"
                    v1 = (minutes_dir / "v1" / "minutes.md").read_text(encoding="utf-8")
                    self.assertIn("홍길동 본부장", v1)
                    # Insert prose into a valid body before correcting the adjective.
                    before = v1.replace(
                        "- A 결정을 합의함", "- A 결정을 합의함\n- 공정한 평가를 진행한다", 1)
                    self.assertIn("- 공정한 평가를 진행한다", before)
                    inserted = server.backfill_user_edit(session.session_id, 1, before)
                    self.assertTrue(inserted.get("ok"), inserted)
                    self.assertEqual(inserted.get("version"), 2, inserted)
                    self.assertEqual(self._store().load(include_retired=True), [])

                    after = before.replace("- 공정한 평가를 진행한다", "- 공평한 평가를 진행한다", 1)
                    saved = server.backfill_user_edit(session.session_id, 2, after)
                    self.assertTrue(saved.get("ok"), saved)
                    self.assertEqual(saved.get("status"), 200, saved)
                    self.assertEqual(saved.get("version"), 3, saved)
                    self.assertEqual(
                        (minutes_dir / "v3" / "minutes.md").read_text(encoding="utf-8"), after)
                    self.assertEqual(
                        (minutes_dir / "v2" / "minutes.md").read_text(encoding="utf-8"), before)
                    self.assertEqual(self._store().load(include_retired=True), [])
                    provider = GlossaryVocabularyProvider(self._store())
                    self.assertEqual(provider.lookup_hints(), [])
                    self.assertEqual(provider.lookup_terms(), [])
            self.assertEqual(len(session_ids), 2)
        finally:
            server.shutdown()

    def test_backfill_name_pair_promotes_only_after_another_saved_session(self):
        from realminute.context import GlossaryVocabularyProvider

        server = RecordingServer("127.0.0.1", 0, self.base, bind=False)
        session_ids = []
        try:
            with _glossary_env(self.base / "glossary"):
                for expected_status in ("tentative", "confirmed"):
                    session = self._session_with_v1(manager=server.session_manager)
                    session_ids.append(session.session_id)
                    v1 = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(
                        encoding="utf-8")
                    self.assertIn("홍길동 본부장", v1)
                    saved = server.backfill_user_edit(
                        session.session_id, 1, v1.replace("홍길동", "홍길순", 1))
                    self.assertTrue(saved.get("ok"), saved)
                    self.assertEqual(saved.get("version"), 2, saved)
                    (entry,) = self._store().load(include_retired=True)
                    self.assertEqual(entry.status, expected_status)
                    self.assertEqual(entry.canonical, "홍길순")
                    self.assertEqual(entry.source, "learned")
                    self.assertEqual(entry.evidence["origin"], "user_edit")
                    self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": session_ids})
                    provider = GlossaryVocabularyProvider(self._store())
                    if expected_status == "tentative":
                        self.assertEqual(provider.lookup_hints(), [])
                        self.assertEqual(provider.lookup_terms(), [])
                    else:
                        self.assertEqual(
                            [(h["variant"], h["canonical"], h["status"])
                             for h in provider.lookup_hints()],
                            [("홍길동", "홍길순", "confirmed")],
                        )
                        self.assertEqual(provider.lookup_terms(), ["홍길순"])
            self.assertEqual(len(set(session_ids)), 2)
        finally:
            server.shutdown()

    def test_unchanged_backfill_does_not_harvest(self):
        session = self._session_with_v1()
        server = RecordingServer("127.0.0.1", 0, self.base, bind=False)
        try:
            v1 = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            with _glossary_env(self.base / "glossary"), mock.patch(
                    "realminute.recording.server.harvest_user_edit_glossary") as harvest:
                saved = server.backfill_user_edit(session.session_id, 1, v1)
            self.assertTrue(saved.get("ok"), saved)
            self.assertTrue(saved.get("unchanged"), saved)
            self.assertEqual(saved.get("version"), 1, saved)
            harvest.assert_not_called()
            self.assertEqual(self._store().load(include_retired=True), [])
        finally:
            server.shutdown()

    def test_same_correction_in_second_session_promotes_to_confirmed(self):
        """같은 쌍이 다른 세션에서 또 나오면 확정된다(#309 승격 규칙)."""
        from realminute.job import harvest_user_edit_glossary

        before = "## 참석\n- 홍길동 본부장 참석\n"
        after = "## 참석\n- 홍길순 본부장 참석\n"
        with _glossary_env(self.base / "glossary"):
            first = harvest_user_edit_glossary(before, after, "sess-a")
            self.assertEqual(first.get("learned"), 1, first)
            (entry,) = self._store().load(include_retired=True)
            self.assertEqual(entry.status, "tentative")
            second = harvest_user_edit_glossary(before, after, "sess-b")
            self.assertEqual(second.get("learned"), 1, second)
            (entry,) = [e for e in self._store().load(include_retired=True)
                        if e.canonical == "홍길순"]
            self.assertEqual(entry.status, "confirmed")
            self.assertIn("홍길동", entry.misheard)

    def test_tentative_edit_never_demotes_confirmed(self):
        """확정 표기는 미확정 유입에 바뀌지 않는다(#192 규칙, 한 세션만으론 오류형도 안 붙는다)."""
        from realminute.context import GlossaryEntry
        from realminute.job import harvest_user_edit_glossary

        with _glossary_env(self.base / "glossary"):
            self._store().upsert(
                [GlossaryEntry(canonical="홍길순", kind="인물", status="confirmed",
                               evidence={"session": "s0", "origin": "answer"})],
                "learned")
            rep = harvest_user_edit_glossary(
                "## 참석\n- 홍길동 본부장 참석\n",
                "## 참석\n- 홍길순 본부장 참석\n", "sess-a")
            self.assertEqual(rep.get("learned"), 1, rep)
            (entry,) = self._store().load(include_retired=True)
            self.assertEqual(entry.canonical, "홍길순")
            self.assertEqual(entry.status, "confirmed")
            self.assertNotIn("홍길동", entry.misheard)

    def test_glossary_failure_never_breaks_save(self):
        """단어집이 죽어도 저장은 새 판본으로 끝난다."""
        session = self._session_with_v1()
        server = RecordingServer("127.0.0.1", 0, self.base, bind=False)
        try:
            v1 = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            with _glossary_env(self.base / "glossary"), mock.patch(
                    "realminute.context.GlossaryStore.upsert",
                    side_effect=OSError("단어집 잠금 실패")):
                res = server.backfill_user_edit(
                    session.session_id, 1, v1.replace("홍길동", "홍길순", 1))
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("version"), 2, res)
        finally:
            server.shutdown()

    def test_rejected_edit_learns_nothing(self):
        """거절된 입력(빈 본문)은 단어집을 건드리지 않는다."""
        session = self._session_with_v1()
        server = RecordingServer("127.0.0.1", 0, self.base, bind=False)
        try:
            with _glossary_env(self.base / "glossary"):
                res = server.backfill_user_edit(session.session_id, 1, "   \n  ")
            self.assertEqual(res.get("status"), 400, res)
            self.assertEqual(self._store().load(include_retired=True), [])
        finally:
            server.shutdown()


if __name__ == "__main__":
    unittest.main()
