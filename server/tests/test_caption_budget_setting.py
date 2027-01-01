from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import realminute
from realminute.caption_budget import BudgetError
from realminute.caption_budget import BudgetExhaustedError
from realminute.caption_budget import TrialBudget
from realminute.caption_budget import initialize_ledger
from realminute.caption_budget import read_ledger

SRC = str(Path(realminute.__file__).resolve().parents[1])

PRODUCTION_SHAPE = {
    "attempts": 9236,
    "cap_microusd": 70_000_000,
    "price_checked_date": "2026-11-14",
    "price_microusd_per_second": 400,
    "prior_provider_microusd": 0,
    "reserved_microusd": 64_799_200,
    "reserved_seconds": 161_998,
    "spendable_microusd": 69_800_000,
    "trial_id": "caption-trial-20261114",
    "version": 1,
}


def write_ledger(tmp: str, **changes) -> Path:
    path = Path(tmp) / "trial.json"
    data = dict(PRODUCTION_SHAPE)
    data.update(changes)
    path.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
    return path


def run_cli(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC
    return subprocess.run(
        [sys.executable, "-m", "realminute.caption_budget", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


class SetCommandTest(unittest.TestCase):
    def test_raised_cap_applies_to_a_running_budget_without_restart(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp, reserved_microusd=69_790_000, reserved_seconds=174_475)
            running = TrialBudget(path)
            with self.assertRaises(BudgetExhaustedError):
                running.reserve(60)
            done = run_cli("set", "80", str(path))
            self.assertEqual(done.returncode, 0, done.stderr)
            running.reserve(60)
            after = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((after["cap_microusd"], after["spendable_microusd"]),
                             (80_000_000, 79_800_000))
            self.assertEqual((after["reserved_microusd"], after["attempts"]), (69_820_000, 9237))

    def test_cap_above_ceiling_or_malformed_is_refused_and_ledger_untouched(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp)
            before = path.read_bytes()
            for bad in ("200.01", "201", "1000", "0", "0.5", "-5", "abc", "1e3", "70.001", "nan", ""):
                done = run_cli("set", bad, str(path))
                self.assertNotEqual(done.returncode, 0, bad)
                self.assertEqual(path.read_bytes(), before, bad)
            self.assertEqual(run_cli("set", "200", str(path)).returncode, 0)
            self.assertEqual(read_ledger(path).cap_microusd, 200_000_000)

    def test_cents_are_kept_exactly(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp)
            self.assertEqual(run_cli("set", "72.5", str(path)).returncode, 0)
            view = read_ledger(path)
            self.assertEqual((view.cap_microusd, view.spendable_microusd), (72_500_000, 72_300_000))

    def test_lowering_is_allowed_down_to_current_spend_only(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp)
            self.assertEqual(run_cli("set", "65", str(path)).returncode, 0)
            with self.assertRaises(BudgetExhaustedError):
                TrialBudget(path).reserve(60)
            before = path.read_bytes()
            refused = run_cli("set", "64", str(path))
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("65", refused.stderr)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(read_ledger(path).reserved_microusd, 64_799_200)

    def test_cap_set_to_a_previous_limit_is_not_moved_back_by_reserve(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "trial.json"
            initialize_ledger(path)
            self.assertEqual(run_cli("set", "65", str(path)).returncode, 0)
            TrialBudget(path).reserve(60)
            view = read_ledger(path)
            self.assertEqual((view.cap_microusd, view.spendable_microusd), (65_000_000, 64_800_000))

    def test_changes_are_recorded_in_the_ledger(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp)
            self.assertEqual(run_cli("set", "80", str(path)).returncode, 0)
            self.assertEqual(run_cli("set", "75", str(path)).returncode, 0)
            changes = json.loads(path.read_text(encoding="utf-8"))["cap_changes"]
            self.assertEqual(
                [(change["from_microusd"], change["to_microusd"]) for change in changes],
                [(70_000_000, 80_000_000), (80_000_000, 75_000_000)],
            )
            for change in changes:
                self.assertIsNotNone(datetime.fromisoformat(change["at"]).tzinfo)

    def test_set_prints_the_new_cap_and_spend(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp)
            done = run_cli("set", "80", str(path))
            shown = json.loads(done.stdout)
            self.assertEqual(
                (shown["cap_microusd"], shown["previous_cap_microusd"], shown["reserved_microusd"]),
                (80_000_000, 70_000_000, 64_799_200),
            )

    def test_missing_or_corrupt_ledger_is_refused_without_writing(self):
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            self.assertNotEqual(run_cli("set", "80", str(missing)).returncode, 0)
            self.assertFalse(missing.exists())
            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{broken", encoding="utf-8")
            self.assertNotEqual(run_cli("set", "80", str(corrupt)).returncode, 0)
            self.assertEqual(corrupt.read_text(encoding="utf-8"), "{broken")

    def test_one_argument_form_still_shows_the_ledger(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp)
            done = run_cli(str(path))
            self.assertEqual(done.returncode, 0, done.stderr)
            shown = json.loads(done.stdout)
            self.assertEqual((shown["reserved_microusd"], shown["cap_microusd"]),
                             (64_799_200, 70_000_000))


class SetCapLockTest(unittest.TestCase):
    def test_set_waits_on_the_reservation_lock(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp)
            before = path.read_bytes()
            fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with self.assertRaises(BudgetError):
                    TrialBudget(path).set_cap(80_000_000, deadline=time.monotonic() + 0.2)
            finally:
                os.close(fd)
            self.assertEqual(path.read_bytes(), before)
            TrialBudget(path).set_cap(80_000_000)
            self.assertEqual(read_ledger(path).cap_microusd, 80_000_000)


class LedgerCompatibilityTest(unittest.TestCase):
    def test_production_shaped_ledger_keeps_cap_and_spend_on_reserve(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp)
            TrialBudget(path).reserve(60)
            after = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((after["cap_microusd"], after["spendable_microusd"]),
                             (70_000_000, 69_800_000))
            self.assertEqual((after["reserved_microusd"], after["attempts"]), (64_829_200, 9237))

    def test_hand_edited_cap_above_ceiling_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = write_ledger(tmp, cap_microusd=300_000_000, spendable_microusd=299_800_000)
            with self.assertRaises(BudgetError):
                TrialBudget(path).reserve(60)

    def test_malformed_change_record_fails_closed(self):
        for changes in ("x", [{"at": "now"}], [{"at": 1, "from_microusd": 1, "to_microusd": 2}]):
            with TemporaryDirectory() as tmp:
                path = write_ledger(tmp, cap_changes=changes)
                with self.assertRaises(BudgetError):
                    TrialBudget(path).reserve(60)


if __name__ == "__main__":
    unittest.main()
