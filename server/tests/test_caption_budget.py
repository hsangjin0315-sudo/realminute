from __future__ import annotations

import json
import multiprocessing
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from realminute import caption_budget

from realminute.caption_budget import BudgetError
from realminute.caption_budget import BudgetExhaustedError
from realminute.caption_budget import TrialBudget
from realminute.caption_budget import cost_for
from realminute.caption_budget import initialize_ledger
from realminute.caption_budget import read_ledger
from realminute.caption_budget import reserved_seconds_for


def ledger_path(tmp: str) -> Path:
    return Path(tmp) / "trial.json"


FIRST_TRIAL_VALUES = {"CAP_MICROUSD": 5_000_000, "SPENDABLE_MICROUSD": 4_800_000}
FIRST_TRIAL_LIMITS = mock.patch.multiple(caption_budget, **FIRST_TRIAL_VALUES)
SIXTY_DOLLAR_LIMITS = {"CAP_MICROUSD": 60_000_000, "SPENDABLE_MICROUSD": 59_800_000}
SIXTY_FIVE_DOLLAR_LIMITS = {"CAP_MICROUSD": 65_000_000, "SPENDABLE_MICROUSD": 64_800_000}


class PricingTest(unittest.TestCase):
    def test_reserved_seconds_cover_margin_and_rounding(self):
        self.assertEqual((reserved_seconds_for(1), cost_for(1)[1]), (15, 6000))
        self.assertEqual((reserved_seconds_for(60), cost_for(60)[1]), (75, 30000))
        self.assertEqual((reserved_seconds_for(240), cost_for(240)[1]), (255, 102000))

    def test_attempt_range_is_closed(self):
        for bad in (0, 241, -1, "60", 1.5, True):
            with self.assertRaises(BudgetError):
                reserved_seconds_for(bad)


class LedgerLifecycleTest(unittest.TestCase):
    def test_initialize_then_reserve_persists_integers(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            view = initialize_ledger(path)
            self.assertEqual((view.reserved_microusd, view.attempts), (0, 0))
            budget = TrialBudget(path)
            reservation = budget.reserve(60, deadline=time.monotonic() + 5.0)
            self.assertEqual((reservation.reserved_seconds, reservation.cost_microusd), (75, 30000))
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["trial_id"], "caption-trial-20261114")
            self.assertTrue(all(isinstance(data[key], int) for key in (
                "cap_microusd", "spendable_microusd", "prior_provider_microusd",
                "reserved_microusd", "attempts", "reserved_seconds",
                "price_microusd_per_second")))
            self.assertFalse(any(isinstance(value, float) for value in data.values()))

    def test_restart_keeps_reserved_without_reset(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            TrialBudget(path).reserve(60, deadline=time.monotonic() + 5.0)
            again = initialize_ledger(path)
            self.assertEqual((again.reserved_microusd, again.attempts), (30000, 1))
            view = read_ledger(path)
            self.assertEqual((view.reserved_microusd, view.reserved_seconds), (30000, 75))

    def test_settlement_is_idempotent_and_preserves_other_reservations(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            budget = TrialBudget(path)
            first = budget.reserve(60)
            second = budget.reserve(60)
            reopened = TrialBudget(path)
            reopened.settle(first, 2)
            budget.settle(first, 0)
            view = read_ledger(path)
            self.assertEqual((view.reserved_seconds, view.reserved_microusd, view.attempts),
                             (77, 30800, 2))
            reopened.settle(second, 0)
            self.assertEqual(read_ledger(path).reserved_microusd, 800)

    def test_missing_ledger_fails_closed_without_create(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            with self.assertRaises(BudgetError):
                TrialBudget(path).reserve(60, deadline=time.monotonic() + 5.0)
            self.assertFalse(path.exists())

    def test_corrupt_ledger_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(BudgetError):
                TrialBudget(path).reserve(60, deadline=time.monotonic() + 5.0)
            with self.assertRaises(BudgetError):
                initialize_ledger(path)

    def test_changed_price_or_trial_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            data = json.loads(path.read_text(encoding="utf-8"))
            data["price_microusd_per_second"] = 300
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(BudgetError):
                TrialBudget(path).reserve(10, deadline=time.monotonic() + 5.0)
            data["price_microusd_per_second"] = 400
            data["trial_id"] = "other-trial"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(BudgetError):
                TrialBudget(path).reserve(10, deadline=time.monotonic() + 5.0)

    def test_symlink_ledger_is_refused(self):
        with TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.json"
            initialize_ledger(real)
            link = Path(tmp) / "link.json"
            link.symlink_to(real)
            with self.assertRaises(BudgetError):
                TrialBudget(link).reserve(10, deadline=time.monotonic() + 5.0)

    def test_consumed_attempts_are_never_refunded(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            budget = TrialBudget(path)
            budget.reserve(10, deadline=time.monotonic() + 5.0)
            before = read_ledger(path)
            self.assertFalse(hasattr(budget, "refund"))
            after = read_ledger(path)
            self.assertEqual((before.reserved_microusd, after.reserved_microusd), (6000, 6000))
            self.assertEqual(after.attempts, 1)


@FIRST_TRIAL_LIMITS
class LedgerCapTest(unittest.TestCase):
    def test_spendable_cap_blocks_further_attempts(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            budget = TrialBudget(path)
            for _ in range(47):
                budget.reserve(240, deadline=time.monotonic() + 5.0)
            view = read_ledger(path)
            self.assertEqual(view.reserved_microusd, 47 * 102000)
            with self.assertRaises(BudgetExhaustedError):
                budget.reserve(240, deadline=time.monotonic() + 5.0)
            self.assertEqual(read_ledger(path).reserved_microusd, 47 * 102000)
            budget.reserve(1, deadline=time.monotonic() + 5.0)
            self.assertEqual(read_ledger(path).reserved_microusd, 4800000)
            with self.assertRaises(BudgetExhaustedError):
                budget.reserve(1, deadline=time.monotonic() + 5.0)

    def test_threaded_reserves_never_exceed_cap(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            errors: list = []
            barrier = threading.Barrier(8)

            def work():
                budget = TrialBudget(path)
                try:
                    barrier.wait(timeout=5.0)
                    for _ in range(6):
                        try:
                            budget.reserve(240, deadline=time.monotonic() + 5.0)
                        except BudgetExhaustedError:
                            return
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=work) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20.0)
            self.assertEqual(errors, [])
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertLessEqual(read_ledger(path).reserved_microusd, 4800000)


def _child_reserve(path_str: str, count: int, seconds: int, queue) -> None:
    try:
        with mock.patch.multiple(caption_budget, **FIRST_TRIAL_VALUES):
            budget = TrialBudget(path_str)
            made = 0
            for _ in range(count):
                try:
                    budget.reserve(seconds, deadline=time.monotonic() + 10.0)
                    made += 1
                except BudgetExhaustedError:
                    break
        queue.put(made)
    except Exception as exc:  # noqa: BLE001
        queue.put(exc)


@FIRST_TRIAL_LIMITS
class LedgerProcessTest(unittest.TestCase):
    def test_two_processes_share_one_cap(self):
        with TemporaryDirectory() as tmp:
            path = str(ledger_path(tmp))
            initialize_ledger(path)
            queue = multiprocessing.Queue()
            first = multiprocessing.Process(target=_child_reserve, args=(path, 30, 240, queue))
            second = multiprocessing.Process(target=_child_reserve, args=(path, 30, 240, queue))
            first.start()
            second.start()
            first.join(timeout=60.0)
            second.join(timeout=60.0)
            self.assertEqual((first.exitcode, second.exitcode), (0, 0))
            made = queue.get(timeout=10.0) + queue.get(timeout=10.0)
            view = read_ledger(path)
            self.assertEqual(view.attempts, made)
            self.assertEqual(view.reserved_microusd, made * 102000)
            self.assertLessEqual(view.reserved_microusd, 4800000)


class LedgerRaiseTest(unittest.TestCase):
    @mock.patch.multiple(caption_budget, **SIXTY_DOLLAR_LIMITS)
    def test_first_trial_ledger_keeps_its_spend_and_moves_to_the_raised_cap(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            with FIRST_TRIAL_LIMITS:
                initialize_ledger(path)
                budget = TrialBudget(path)
                for _ in range(47):
                    budget.reserve(240, deadline=time.monotonic() + 5.0)
                budget.reserve(1, deadline=time.monotonic() + 5.0)
                with self.assertRaises(BudgetExhaustedError):
                    budget.reserve(1, deadline=time.monotonic() + 5.0)
            self.assertEqual(read_ledger(path).reserved_microusd, 4_800_000)
            TrialBudget(path).reserve(60, deadline=time.monotonic() + 5.0)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((data["cap_microusd"], data["spendable_microusd"]), (60_000_000, 59_800_000))
            self.assertEqual((data["reserved_microusd"], data["attempts"]), (4_830_000, 49))

    @mock.patch.multiple(caption_budget, **SIXTY_DOLLAR_LIMITS)
    def test_exhausted_thirty_dollar_ledger_is_accepted_and_spends_under_sixty(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            data = json.loads(path.read_text(encoding="utf-8"))
            data.update(
                cap_microusd=30_000_000,
                spendable_microusd=29_800_000,
                reserved_microusd=29_778_000,
                attempts=972,
                reserved_seconds=29_778_000 // 400,
            )
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(read_ledger(path).reserved_microusd, 29_778_000)
            self.assertEqual(initialize_ledger(path).attempts, 972)
            with mock.patch.multiple(caption_budget, CAP_MICROUSD=30_000_000, SPENDABLE_MICROUSD=29_800_000):
                with self.assertRaises(BudgetExhaustedError):
                    TrialBudget(path).reserve(60, deadline=time.monotonic() + 5.0)
            reservation = TrialBudget(path).reserve(60, deadline=time.monotonic() + 5.0)
            self.assertEqual(reservation.cost_microusd, 30_000)
            after = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((after["cap_microusd"], after["spendable_microusd"]), (60_000_000, 59_800_000))
            self.assertEqual((after["reserved_microusd"], after["attempts"]), (29_808_000, 973))

    @mock.patch.multiple(caption_budget, **SIXTY_FIVE_DOLLAR_LIMITS)
    def test_exhausted_sixty_dollar_ledger_can_reserve_under_sixty_five(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            data = json.loads(path.read_text(encoding="utf-8"))
            data.update(
                cap_microusd=60_000_000,
                spendable_microusd=59_800_000,
                reserved_microusd=59_790_000,
                attempts=1993,
                reserved_seconds=149_475,
            )
            path.write_text(json.dumps(data), encoding="utf-8")
            with mock.patch.multiple(caption_budget, **SIXTY_DOLLAR_LIMITS):
                with self.assertRaises(BudgetExhaustedError):
                    TrialBudget(path).reserve(60)
            TrialBudget(path).reserve(60)
            after = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((after["cap_microusd"], after["spendable_microusd"]),
                             (65_000_000, 64_800_000))
            self.assertEqual((after["reserved_microusd"], after["reserved_seconds"], after["attempts"]),
                             (59_820_000, 149_550, 1994))

    def test_exhausted_sixty_five_dollar_ledger_can_reserve_under_seventy(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            data = json.loads(path.read_text(encoding="utf-8"))
            data.update(
                cap_microusd=65_000_000,
                spendable_microusd=64_800_000,
                reserved_microusd=64_790_000,
                attempts=2160,
                reserved_seconds=161_975,
            )
            path.write_text(json.dumps(data), encoding="utf-8")
            with mock.patch.multiple(caption_budget, **SIXTY_FIVE_DOLLAR_LIMITS):
                with self.assertRaises(BudgetExhaustedError):
                    TrialBudget(path).reserve(60)
            TrialBudget(path).reserve(60)
            after = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((after["cap_microusd"], after["spendable_microusd"]),
                             (70_000_000, 69_800_000))
            self.assertEqual((after["reserved_microusd"], after["reserved_seconds"], after["attempts"]),
                             (64_820_000, 162_050, 2161))

    def test_unknown_limits_still_block(self):
        with TemporaryDirectory() as tmp:
            path = ledger_path(tmp)
            initialize_ledger(path)
            data = json.loads(path.read_text(encoding="utf-8"))
            data["spendable_microusd"] = 50_000_000
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(BudgetError):
                TrialBudget(path).reserve(60, deadline=time.monotonic() + 5.0)


if __name__ == "__main__":
    unittest.main()
