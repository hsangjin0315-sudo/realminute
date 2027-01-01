#!/usr/bin/env python3
"""#519: metadata-missing recovery must preserve a newer current version.

Interrupt save_minutes_version for text A after v2/minutes.md but before
meta.json, save different text B as current v3, then retry A. The retry must
reattach v2 to the version list without moving current back to 2.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import job
from realminute.job import save_minutes_version


VALID_TEXT = (
    "# Example weekly sync\n- Example project sync\n\n"
    "## 회의 개요\n- 목적: Example reason\n\n"
    "## 주요 결정사항 및 합의사항\n- Example decision\n\n"
    "## 향후 계획\n- Example next step\n"
)
TEXT_A = VALID_TEXT + "\nText A decision.\n"
TEXT_B = VALID_TEXT + "\nText B decision.\n"
PROFILE = {"usage": "기록형", "style": "민간", "output": "렌더형"}


def _index(minutes_dir: Path):
    return json.loads((minutes_dir / "index.json").read_text(encoding="utf-8"))


def _listed_versions(minutes_dir: Path):
    return [v.get("version") for v in _index(minutes_dir)["versions"]]


class TestMetadataMissingRecoveryPreservesCurrent519(unittest.TestCase):
    def _make_v1(self, session_dir: Path):
        return save_minutes_version(
            session_dir, VALID_TEXT, PROFILE, "2026-10-20", [],
            "review_pending", [])

    def _interrupt_a_before_meta(self, session_dir: Path):
        real_write = job.atomic_write_json

        def flaky(path, data):
            if path.name == "meta.json" and "v2" in str(path):
                raise OSError("synthetic crash before meta.json")
            return real_write(path, data)

        with mock.patch.object(job, "atomic_write_json", side_effect=flaky):
            with self.assertRaisesRegex(OSError, "synthetic crash"):
                save_minutes_version(
                    session_dir, TEXT_A, PROFILE, "2026-10-20", [],
                    "review_pending", [])

    def test_meta_missing_retry_preserves_newer_current(self):
        for failure in (None, "read", "commit"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                sdir = Path(tmp) / "session"
                sdir.mkdir()
                self._make_v1(sdir)
                minutes_dir = sdir / "minutes"
                self._interrupt_a_before_meta(sdir)
                self.assertTrue((minutes_dir / "v2" / "minutes.md").is_file())
                self.assertFalse((minutes_dir / "v2" / "meta.json").exists())
                newer = save_minutes_version(
                    sdir, TEXT_B, PROFILE, "2026-10-20", [],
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
                    with mock.patch.object(
                        job.MinutesArtifacts, failure,
                        side_effect=OSError("synthetic recovery failure")):
                        with self.assertRaisesRegex(
                                OSError, "synthetic recovery failure"):
                            save_minutes_version(
                                sdir, TEXT_A, PROFILE, "2026-10-20", [],
                                "review_pending", [])
                    self.assertEqual(
                        (minutes_dir / "index.json").read_bytes(), index_before)
                    self.assertEqual(
                        {path: path.read_bytes() for path in original_files},
                        original_files)
                for _ in range(2):
                    recovered = save_minutes_version(
                        sdir, TEXT_A, PROFILE, "2026-10-20", [],
                        "review_pending", [])
                    self.assertEqual(recovered["version"], 2)
                    self.assertEqual(recovered["sha256"], job.sha256_text(TEXT_A))
                    index = job._load_minutes_index(minutes_dir)
                    self.assertEqual(index["current_version"], 3)
                    self.assertEqual(
                        [v["version"] for v in index["versions"]], [1, 2, 3])
                    self.assertEqual(index["versions"][-1], newer)
                    self.assertEqual(
                        (minutes_dir / "v2" / "minutes.md").read_text(
                            encoding="utf-8"), TEXT_A)
                    self.assertEqual(
                        {path: path.read_bytes() for path in original_files
                         if path.name != "meta.json" or "v2" not in str(path)},
                        {path: data for path, data in original_files.items()
                         if path.name != "meta.json" or "v2" not in str(path)})
                    self.assertFalse((minutes_dir / "v4").exists())

    def test_meta_missing_collision_branch_preserves_newer_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "session"
            sdir.mkdir()
            self._make_v1(sdir)
            minutes_dir = sdir / "minutes"
            self._interrupt_a_before_meta(sdir)
            real_update = job._update_minutes_index
            newer_records = []

            def save_newer_before_repair(directory, version, record, **kwargs):
                if version == 2:
                    newer_records.append(save_minutes_version(
                        sdir, TEXT_B, PROFILE, "2026-10-20", [],
                        "review_pending", []))
                return real_update(directory, version, record, **kwargs)

            with mock.patch.object(
                job, "_update_minutes_index", side_effect=save_newer_before_repair
            ), mock.patch.object(
                job, "_existing_version_numbers", wraps=job._existing_version_numbers
            ) as numbers, mock.patch.object(
                job, "next_minutes_version", wraps=job.next_minutes_version
            ) as next_version:
                # Hide the v2 orphan from the initial scan so recovery goes
                # through the allocation-collision branch.
                numbers.return_value = [1]
                next_version.return_value = 2
                recovered = save_minutes_version(
                    sdir, TEXT_A, PROFILE, "2026-10-20", [],
                    "review_pending", [])
            self.assertEqual(recovered["version"], 2)
            self.assertEqual(len(newer_records), 1)
            self.assertEqual(newer_records[0]["version"], 3)
            index = job._load_minutes_index(minutes_dir)
            self.assertEqual(index["current_version"], 3)
            self.assertEqual([v["version"] for v in index["versions"]], [1, 2, 3])
            self.assertFalse((minutes_dir / "v4").exists())


if __name__ == "__main__":
    unittest.main()
