#!/usr/bin/env python3
"""#477 follow-up: stale user-edit orphans must not be revived.

An interrupted save leaves an unlisted version dir holding the retried
bytes. If another save lands first and the same content is submitted again
from the newer base, the old orphan must be preserved as-is and a new
version recorded from the current base — never reattach the orphan with
its stale ancestry or move current_version backwards. Same for origin:
a residue from one origin must not complete a save from another.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import job
from realminute.job import (
    save_minutes_version,
    save_user_edit_version,
)


VALID_TEXT = (
    "# Example weekly sync\n- Example project sync\n\n"
    "## 회의 개요\n- 목적: Example reason\n\n"
    "## 주요 결정사항 및 합의사항\n- Example decision\n\n"
    "## 향후 계획\n- Example next step\n"
)
TEXT_A = VALID_TEXT + "\n추가된 결정 사항 기록.\n"
TEXT_B = VALID_TEXT + "\n전혀 다른 후속 수정 내용.\n"
PROFILE = {"usage": "기록형", "style": "민간", "output": "렌더형"}


def _index(minutes_dir: Path):
    return json.loads((minutes_dir / "index.json").read_text(encoding="utf-8"))


def _listed_versions(minutes_dir: Path):
    return [v.get("version") for v in _index(minutes_dir)["versions"]]


class TestStaleOrphanNotRevived477(unittest.TestCase):
    def _make_v1(self, session_dir: Path):
        minutes_dir = session_dir / "minutes"
        minutes_dir.mkdir(parents=True, exist_ok=True)
        (minutes_dir / "v1").mkdir(exist_ok=True)
        (minutes_dir / "v1" / "minutes.md").write_text(VALID_TEXT, encoding="utf-8")
        return save_minutes_version(
            session_dir, VALID_TEXT, PROFILE, "2026-10-20", [], "review_pending", [])

    def test_complete_orphan_not_revived_after_intervening_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "s"
            sdir.mkdir()
            base_v1 = self._make_v1(sdir)
            with mock.patch.object(
                job, "_update_minutes_index",
                side_effect=OSError("synthetic crash before index")):
                with self.assertRaises(OSError):
                    save_user_edit_version(
                        sdir, TEXT_A, base_v1, job.sha256_text(VALID_TEXT))
            rec_b = save_user_edit_version(
                sdir, TEXT_B, base_v1, job.sha256_text(VALID_TEXT))
            self.assertEqual(rec_b["version"], 3)
            base_v3 = next(
                v for v in _index(sdir / "minutes")["versions"]
                if v.get("version") == 3)
            rec_a = save_user_edit_version(
                sdir, TEXT_A, base_v3, job.sha256_text(TEXT_B))
            self.assertEqual(rec_a["version"], 4)
            self.assertEqual(rec_a.get("base_version"), 3)
            self.assertEqual(_listed_versions(sdir / "minutes"), [1, 3, 4])
            self.assertEqual(_index(sdir / "minutes")["current_version"], 4)
            # The abandoned v2 keeps its original ancestry instead of being
            # reattached with stale base_version/trace.
            orphan = json.loads(
                (sdir / "minutes" / "v2" / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(orphan.get("base_version"), 1)
            self.assertEqual(orphan.get("version"), 2)

    def test_meta_missing_orphan_not_reused_after_intervening_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "s"
            sdir.mkdir()
            base_v1 = self._make_v1(sdir)
            real_write = job.atomic_write_json

            def flaky(path, data):
                if path.name == "meta.json" and "v2" in str(path):
                    raise OSError("synthetic crash before meta.json")
                return real_write(path, data)

            with mock.patch.object(job, "atomic_write_json", side_effect=flaky):
                with self.assertRaises(OSError):
                    save_user_edit_version(
                        sdir, TEXT_A, base_v1, job.sha256_text(VALID_TEXT))
            self.assertTrue((sdir / "minutes" / "v2" / "minutes.md").is_file())
            rec_b = save_user_edit_version(
                sdir, TEXT_B, base_v1, job.sha256_text(VALID_TEXT))
            self.assertEqual(rec_b["version"], 3)
            base_v3 = next(
                v for v in _index(sdir / "minutes")["versions"]
                if v.get("version") == 3)
            rec_a = save_user_edit_version(
                sdir, TEXT_A, base_v3, job.sha256_text(TEXT_B))
            self.assertEqual(rec_a["version"], 4)
            self.assertEqual(rec_a.get("base_version"), 3)
            self.assertEqual(_listed_versions(sdir / "minutes"), [1, 3, 4])
            self.assertEqual(_index(sdir / "minutes")["current_version"], 4)
            # The abandoned v2 dir is preserved untouched, not rebuilt.
            self.assertFalse((sdir / "minutes" / "v2" / "meta.json").exists())
            self.assertEqual(
                (sdir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8"),
                TEXT_A)

    def test_origin_mismatch_does_not_revive_orphan(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "s"
            sdir.mkdir()
            base_v1 = self._make_v1(sdir)
            with mock.patch.object(
                job, "_update_minutes_index",
                side_effect=OSError("synthetic crash before index")):
                with self.assertRaises(OSError):
                    save_user_edit_version(
                        sdir, TEXT_A, base_v1, job.sha256_text(VALID_TEXT))
            rec = save_user_edit_version(
                sdir, TEXT_A, base_v1, job.sha256_text(VALID_TEXT),
                origin="info_undo")
            self.assertEqual(rec["version"], 3)
            self.assertEqual(rec.get("origin"), "info_undo")
            self.assertEqual(_listed_versions(sdir / "minutes"), [1, 3])
            self.assertEqual(_index(sdir / "minutes")["current_version"], 3)
            orphan = json.loads(
                (sdir / "minutes" / "v2" / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(orphan.get("origin"), "user_edit")


if __name__ == "__main__":
    unittest.main()
