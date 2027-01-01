#!/usr/bin/env python3
"""#477: interrupted minutes save completes in place on retry.

Covers user-edit crash windows (before index, before meta.json) and the
skill-output path returning an unindexed record without reattaching it.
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
EDITED_TEXT = VALID_TEXT + "\n추가된 결정 사항 기록.\n"
LATER_TEXT = VALID_TEXT + "\nSynthetic later decision.\n"
PROFILE = {"usage": "기록형", "style": "민간", "output": "렌더형"}


def _index(minutes_dir: Path):
    return json.loads((minutes_dir / "index.json").read_text(encoding="utf-8"))


def _listed_versions(minutes_dir: Path):
    return [v.get("version") for v in _index(minutes_dir)["versions"]]


class TestInterruptedVersionRecovery477(unittest.TestCase):
    def _make_v1(self, session_dir: Path):
        minutes_dir = session_dir / "minutes"
        minutes_dir.mkdir(parents=True, exist_ok=True)
        (minutes_dir / "v1").mkdir(exist_ok=True)
        (minutes_dir / "v1" / "minutes.md").write_text(VALID_TEXT, encoding="utf-8")
        rec = save_minutes_version(
            session_dir, VALID_TEXT, PROFILE, "2026-10-20", [], "review_pending", [])
        return rec

    def test_user_edit_crash_before_index_completes_v2(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "s1"
            sdir.mkdir()
            base = self._make_v1(sdir)
            with mock.patch.object(
                job, "_update_minutes_index",
                side_effect=OSError("synthetic crash before index")):
                with self.assertRaises(OSError):
                    save_user_edit_version(
                        sdir, EDITED_TEXT, base, job.sha256_text(VALID_TEXT))
            rec2 = save_user_edit_version(
                sdir, EDITED_TEXT, base, job.sha256_text(VALID_TEXT))
            self.assertEqual(rec2["version"], 2)
            self.assertEqual(_listed_versions(sdir / "minutes"), [1, 2])
            self.assertEqual(_index(sdir / "minutes")["current_version"], 2)
            self.assertFalse((sdir / "minutes" / "v3").exists())
            # Retry is idempotent for the completed version: original bytes
            # and metadata survive reload.
            reloaded = json.loads(
                (sdir / "minutes" / "v2" / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(reloaded["sha256"], job.sha256_text(EDITED_TEXT))
            self.assertEqual(
                (sdir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8"),
                EDITED_TEXT)

    def test_user_edit_crash_before_meta_completes_v2(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "s2"
            sdir.mkdir()
            base = self._make_v1(sdir)
            real_write = job.atomic_write_json

            def flaky(path, data):
                if path.name == "meta.json" and "v2" in str(path):
                    raise OSError("synthetic crash before meta.json")
                return real_write(path, data)

            with mock.patch.object(job, "atomic_write_json", side_effect=flaky):
                with self.assertRaises(OSError):
                    save_user_edit_version(
                        sdir, EDITED_TEXT, base, job.sha256_text(VALID_TEXT))
            self.assertTrue((sdir / "minutes" / "v2" / "minutes.md").is_file())
            rec2 = save_user_edit_version(
                sdir, EDITED_TEXT, base, job.sha256_text(VALID_TEXT))
            self.assertEqual(rec2["version"], 2)
            self.assertEqual(_listed_versions(sdir / "minutes"), [1, 2])
            self.assertFalse((sdir / "minutes" / "v3").exists())
            self.assertEqual(
                (sdir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8"),
                EDITED_TEXT)

    def test_skill_path_reattaches_unindexed_v2(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "s3"
            sdir.mkdir()
            self._make_v1(sdir)
            with mock.patch.object(
                job, "_update_minutes_index",
                side_effect=OSError("synthetic crash before index")):
                with self.assertRaises(OSError):
                    save_minutes_version(
                        sdir, EDITED_TEXT, PROFILE, "2026-10-20", [],
                        "review_pending", [])
            rec = save_minutes_version(
                sdir, EDITED_TEXT, PROFILE, "2026-10-20", [],
                "review_pending", [])
            self.assertEqual(rec["version"], 2)
            self.assertEqual(_listed_versions(sdir / "minutes"), [1, 2])
            self.assertEqual(_index(sdir / "minutes")["current_version"], 2)

    def test_skill_complete_orphan_retry_preserves_newer_current(self):
        for failure in (None, "read", "commit"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                sdir = Path(tmp) / "session"
                sdir.mkdir()
                self._make_v1(sdir)
                minutes_dir = sdir / "minutes"
                with mock.patch.object(
                    job, "_update_minutes_index",
                    side_effect=OSError("synthetic crash before index")):
                    with self.assertRaisesRegex(OSError, "synthetic crash"):
                        save_minutes_version(
                            sdir, EDITED_TEXT, PROFILE, "2026-10-20", [],
                            "review_pending", [])
                orphan_meta = (minutes_dir / "v2" / "meta.json").read_bytes()
                orphan = json.loads(orphan_meta)
                self.assertEqual(_listed_versions(minutes_dir), [1])
                self.assertEqual(_index(minutes_dir)["current_version"], 1)
                newer = save_minutes_version(
                    sdir, LATER_TEXT, PROFILE, "2026-10-20", [],
                    "review_pending", [])
                self.assertEqual(newer["version"], 3)
                self.assertEqual(_listed_versions(minutes_dir), [1, 3])
                self.assertEqual(_index(minutes_dir)["current_version"], 3)
                original_files = {
                    path: path.read_bytes()
                    for version in (1, 2, 3)
                    for path in (minutes_dir / f"v{version}").iterdir()
                    if path.is_file()
                }
                index_before = (minutes_dir / "index.json").read_bytes()
                if failure is not None:
                    # A failed snapshot read changes nothing; a failed commit
                    # rolls the published index back before a subsequent retry.
                    with mock.patch.object(
                        job.MinutesArtifacts, failure,
                        side_effect=OSError("synthetic recovery failure")):
                        with self.assertRaisesRegex(OSError, "synthetic recovery failure"):
                            save_minutes_version(
                                sdir, EDITED_TEXT, PROFILE, "2026-10-20", [],
                                "review_pending", [])
                    self.assertEqual(
                        (minutes_dir / "index.json").read_bytes(), index_before)
                    self.assertEqual(
                        {path: path.read_bytes() for path in original_files},
                        original_files)
                for _ in range(2):
                    recovered = save_minutes_version(
                        sdir, EDITED_TEXT, PROFILE, "2026-10-20", [],
                        "review_pending", [])
                    self.assertEqual(recovered, orphan)
                    # Reload from disk after both repair and an ordinary retry.
                    index = job._load_minutes_index(minutes_dir)
                    self.assertEqual(index["current_version"], 3)
                    self.assertEqual(index["versions"], [
                        json.loads(original_files[minutes_dir / "v1" / "meta.json"]),
                        orphan, newer,
                    ])
                    self.assertEqual(
                        {path: path.read_bytes() for path in original_files},
                        original_files)
                    self.assertEqual(
                        (minutes_dir / "v2" / "meta.json").read_bytes(), orphan_meta)
                    self.assertFalse((minutes_dir / "v4").exists())

    def test_skill_repair_checks_current_at_write_in_every_recovery_branch(self):
        for branch in ("scan", "current", "collision"):
            with self.subTest(branch=branch), tempfile.TemporaryDirectory() as tmp:
                sdir = Path(tmp) / "session"
                sdir.mkdir()
                self._make_v1(sdir)
                minutes_dir = sdir / "minutes"
                with mock.patch.object(
                    job, "_update_minutes_index",
                    side_effect=OSError("synthetic crash before index")):
                    with self.assertRaises(OSError):
                        save_minutes_version(
                            sdir, EDITED_TEXT, PROFILE, "2026-10-20", [],
                            "review_pending", [])
                orphan_files = {
                    path: path.read_bytes()
                    for path in (minutes_dir / "v2").iterdir() if path.is_file()
                }
                if branch == "current":
                    index = _index(minutes_dir)
                    index["current_version"] = 2
                    (minutes_dir / "index.json").write_text(
                        json.dumps(index), encoding="utf-8")
                real_update = job._update_minutes_index
                newer_records = []

                def save_newer_before_repair(directory, version, record, **kwargs):
                    if version == 2:
                        newer_records.append(save_minutes_version(
                            sdir, LATER_TEXT, PROFILE, "2026-10-20", [],
                            "review_pending", []))
                    return real_update(directory, version, record, **kwargs)

                with mock.patch.object(
                    job, "_update_minutes_index", side_effect=save_newer_before_repair
                ), mock.patch.object(
                    job, "_existing_version_numbers", wraps=job._existing_version_numbers
                ) as numbers, mock.patch.object(
                    job, "next_minutes_version", wraps=job.next_minutes_version
                ) as next_version:
                    if branch == "collision":
                        # Model a directory appearing after the initial scan
                        # and allocation decision, without threads or sleeps.
                        numbers.return_value = [1]
                        next_version.return_value = 2
                    recovered = save_minutes_version(
                        sdir, EDITED_TEXT, PROFILE, "2026-10-20", [],
                        "review_pending", [])
                self.assertEqual(recovered, json.loads(
                    orphan_files[minutes_dir / "v2" / "meta.json"]))
                self.assertEqual(len(newer_records), 1)
                self.assertEqual(newer_records[0]["version"], 3)
                index = job._load_minutes_index(minutes_dir)
                self.assertEqual(index["current_version"], 3)
                self.assertEqual([v["version"] for v in index["versions"]], [1, 2, 3])
                self.assertEqual(index["versions"][-1], newer_records[0])
                self.assertEqual(
                    (minutes_dir / "v3" / "minutes.md").read_text(encoding="utf-8"),
                    LATER_TEXT)
                self.assertEqual(
                    {path: path.read_bytes() for path in orphan_files}, orphan_files)
                self.assertFalse((minutes_dir / "v4").exists())


if __name__ == "__main__":
    unittest.main()
