from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from realminute.fields import is_whole_number
from realminute.fileio import atomic_write_text

TRIAL_ID = "caption-trial-20261114"
VERSION = 1
CAP_MICROUSD = 70_000_000
SPENDABLE_MICROUSD = 69_800_000
PREVIOUS_LIMITS = (
    (5_000_000, 4_800_000),
    (30_000_000, 29_800_000),
    (60_000_000, 59_800_000),
    (65_000_000, 64_800_000),
)
SPENDING_MARGIN_MICROUSD = 200_000
CAP_FLOOR_MICROUSD = 1_000_000
CAP_CEILING_MICROUSD = 200_000_000
USD_PATTERN = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.[0-9]{1,2})?")
PRIOR_PROVIDER_MICROUSD = 0
PRICE_MICROUSD_PER_SECOND = 400
PRICE_CHECKED_DATE = "2026-11-14"
ROUND_SECONDS = 15
MARGIN_SECONDS = 5
ATTEMPT_MIN = 1
ATTEMPT_MAX = 240
LOCK_TIMEOUT_DEFAULT = 5.0

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class BudgetError(Exception):
    pass


class BudgetExhaustedError(BudgetError):
    pass


@dataclass(frozen=True)
class Reservation:
    attempt_audio_seconds: int
    reserved_seconds: int
    cost_microusd: int
    token: str


@dataclass(frozen=True)
class LedgerView:
    reserved_microusd: int
    attempts: int
    reserved_seconds: int
    cap_microusd: int
    spendable_microusd: int


def _view(data: dict) -> LedgerView:
    return LedgerView(
        reserved_microusd=int(data["reserved_microusd"]),
        attempts=int(data["attempts"]),
        reserved_seconds=int(data["reserved_seconds"]),
        cap_microusd=int(data["cap_microusd"]),
        spendable_microusd=int(data["spendable_microusd"]),
    )


def microusd_from_usd(text: str) -> int:
    if not isinstance(text, str) or USD_PATTERN.fullmatch(text) is None:
        raise BudgetError("cap format")
    cap = int(Decimal(text) * 1_000_000)
    if not is_whole_number(cap, CAP_FLOOR_MICROUSD, CAP_CEILING_MICROUSD):
        raise BudgetError("cap range")
    return cap


def reserved_seconds_for(attempt_audio_seconds: int) -> int:
    if not is_whole_number(attempt_audio_seconds, ATTEMPT_MIN, ATTEMPT_MAX):
        raise BudgetError("attempt range")
    total = attempt_audio_seconds + MARGIN_SECONDS
    blocks = (total + ROUND_SECONDS - 1) // ROUND_SECONDS
    return blocks * ROUND_SECONDS


def cost_for(attempt_audio_seconds: int) -> tuple[int, int]:
    seconds = reserved_seconds_for(attempt_audio_seconds)
    return seconds, seconds * PRICE_MICROUSD_PER_SECOND


def _process_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def _lock_path(ledger_path: Path) -> Path:
    return ledger_path.with_name(ledger_path.name + ".lock")


def _read_ledger(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BudgetError("ledger missing") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise BudgetError("ledger corrupt") from exc
    return data


def _check_schema(data: object) -> dict:
    if not isinstance(data, dict):
        raise BudgetError("ledger corrupt")
    try:
        version = data["version"]
        trial_id = data["trial_id"]
        cap = data["cap_microusd"]
        spendable = data["spendable_microusd"]
        prior = data["prior_provider_microusd"]
        reserved = data["reserved_microusd"]
        attempts = data["attempts"]
        reserved_seconds = data["reserved_seconds"]
        price = data["price_microusd_per_second"]
        checked = data["price_checked_date"]
    except KeyError as exc:
        raise BudgetError("ledger corrupt") from exc
    if version != VERSION:
        raise BudgetError("ledger corrupt")
    if trial_id != TRIAL_ID:
        raise BudgetError("ledger corrupt")
    if not is_whole_number(cap, CAP_FLOOR_MICROUSD, CAP_CEILING_MICROUSD):
        raise BudgetError("ledger corrupt")
    if not is_whole_number(spendable, 0) or spendable != cap - SPENDING_MARGIN_MICROUSD:
        raise BudgetError("ledger corrupt")
    changes = data.get("cap_changes", [])
    if not isinstance(changes, list) or not all(_is_cap_change(change) for change in changes):
        raise BudgetError("ledger corrupt")
    if not is_whole_number(prior, 0) or prior != PRIOR_PROVIDER_MICROUSD:
        raise BudgetError("ledger corrupt")
    if not is_whole_number(reserved, 0):
        raise BudgetError("ledger corrupt")
    if not is_whole_number(attempts, 0):
        raise BudgetError("ledger corrupt")
    if not is_whole_number(reserved_seconds, 0):
        raise BudgetError("ledger corrupt")
    if not is_whole_number(price, 0) or price != PRICE_MICROUSD_PER_SECOND:
        raise BudgetError("ledger price changed")
    if checked != PRICE_CHECKED_DATE:
        raise BudgetError("ledger price changed")
    pending = data.get("pending_reservations", {})
    if not isinstance(pending, dict) or any(
        not is_whole_number(seconds, 1, reserved_seconds) for seconds in pending.values()
    ):
        raise BudgetError("ledger corrupt")
    if not isinstance(trial_id, str):
        raise BudgetError("ledger corrupt")
    return data


def _is_cap_change(change: object) -> bool:
    return (
        isinstance(change, dict)
        and set(change) == {"at", "from_microusd", "to_microusd"}
        and isinstance(change["at"], str)
        and is_whole_number(change["from_microusd"], 0)
        and is_whole_number(change["to_microusd"], 0)
    )


def _initial_ledger() -> dict:
    return {
        "version": VERSION,
        "trial_id": TRIAL_ID,
        "cap_microusd": CAP_MICROUSD,
        "spendable_microusd": SPENDABLE_MICROUSD,
        "prior_provider_microusd": PRIOR_PROVIDER_MICROUSD,
        "reserved_microusd": 0,
        "attempts": 0,
        "reserved_seconds": 0,
        "price_microusd_per_second": PRICE_MICROUSD_PER_SECOND,
        "price_checked_date": PRICE_CHECKED_DATE,
    }


def initialize_ledger(path: str | Path) -> LedgerView:
    ledger_path = Path(path)
    if ledger_path.is_symlink():
        raise BudgetError("ledger symlink")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with _process_lock(ledger_path):
        if ledger_path.exists():
            return _view(_check_schema(_read_ledger(ledger_path)))
        data = _initial_ledger()
        payload = json.dumps(data, sort_keys=True) + "\n"
        atomic_write_text(ledger_path, payload, fsync_dir=True, refuse_symlink=True)
        return _view(data)


def read_ledger(path: str | Path) -> LedgerView:
    ledger_path = Path(path)
    if ledger_path.is_symlink():
        raise BudgetError("ledger symlink")
    with _process_lock(ledger_path):
        return _view(_check_schema(_read_ledger(ledger_path)))


class TrialBudget:
    def __init__(self, ledger_path: str | Path) -> None:
        path = Path(ledger_path)
        if not str(path):
            raise BudgetError("ledger path")
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    @contextmanager
    def _locked_ledger(self, deadline: float | None):
        if deadline is None:
            deadline = time.monotonic() + LOCK_TIMEOUT_DEFAULT
        ledger_path = self._path
        if ledger_path.is_symlink():
            raise BudgetError("ledger symlink")
        with _process_lock(ledger_path):
            lock_file = _lock_path(ledger_path)
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            if lock_file.is_symlink():
                raise BudgetError("ledger symlink")
            raw_fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                while True:
                    try:
                        fcntl.flock(raw_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise BudgetError("ledger busy")
                        time.sleep(0.01)
                yield _check_schema(_read_ledger(ledger_path))
            finally:
                os.close(raw_fd)

    def _write_ledger(self, data: dict) -> None:
        payload = json.dumps(data, sort_keys=True) + "\n"
        atomic_write_text(self._path, payload, fsync_dir=True, refuse_symlink=True)

    def reserve(self, audio_limit_seconds: int, *, deadline: float | None = None) -> Reservation:
        seconds, cost = cost_for(audio_limit_seconds)
        token = uuid4().hex
        with self._locked_ledger(deadline) as data:
            limits = (data["cap_microusd"], data["spendable_microusd"])
            if not data.get("cap_changes") and limits in PREVIOUS_LIMITS:
                data["cap_microusd"] = CAP_MICROUSD
                data["spendable_microusd"] = SPENDABLE_MICROUSD
            if data["reserved_microusd"] + cost > data["spendable_microusd"]:
                raise BudgetExhaustedError("budget exhausted")
            data["reserved_microusd"] += cost
            data["attempts"] += 1
            data["reserved_seconds"] += seconds
            data.setdefault("pending_reservations", {})[token] = seconds
            self._write_ledger(data)
        return Reservation(audio_limit_seconds, seconds, cost, token)

    def set_cap(self, cap_microusd: int, *, deadline: float | None = None) -> tuple[int, LedgerView]:
        if not is_whole_number(cap_microusd, CAP_FLOOR_MICROUSD, CAP_CEILING_MICROUSD):
            raise BudgetError("cap range")
        spendable = cap_microusd - SPENDING_MARGIN_MICROUSD
        with self._locked_ledger(deadline) as data:
            if spendable < data["reserved_microusd"]:
                raise BudgetError("cap below spend")
            previous = data["cap_microusd"]
            data.setdefault("cap_changes", []).append({
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "from_microusd": previous,
                "to_microusd": cap_microusd,
            })
            data["cap_microusd"] = cap_microusd
            data["spendable_microusd"] = spendable
            self._write_ledger(data)
            return previous, _view(data)

    def settle(self, reservation: Reservation, sent_seconds: int) -> None:
        if not is_whole_number(sent_seconds, 0, reservation.attempt_audio_seconds):
            raise BudgetError("settlement range")
        with self._locked_ledger(None) as data:
            pending = data.get("pending_reservations", {})
            if reservation.token not in pending:
                return
            held_seconds = pending.pop(reservation.token)
            if held_seconds != reservation.reserved_seconds:
                raise BudgetError("reservation mismatch")
            unused_seconds = held_seconds - sent_seconds
            unused_cost = unused_seconds * PRICE_MICROUSD_PER_SECOND
            if unused_seconds > data["reserved_seconds"] or unused_cost > data["reserved_microusd"]:
                raise BudgetError("ledger corrupt")
            data["reserved_seconds"] -= unused_seconds
            data["reserved_microusd"] -= unused_cost
            self._write_ledger(data)


def _lowest_cap_usd(reserved_microusd: int) -> int:
    needed = reserved_microusd + SPENDING_MARGIN_MICROUSD
    return -(-needed // 1_000_000)


def _shown(view: LedgerView) -> dict:
    return {
        "trial_id": TRIAL_ID,
        "cap_microusd": view.cap_microusd,
        "spendable_microusd": view.spendable_microusd,
        "reserved_microusd": view.reserved_microusd,
        "attempts": view.attempts,
        "reserved_seconds": view.reserved_seconds,
    }


def main(argv: list[str]) -> int:
    if len(argv) == 1:
        print(json.dumps(_shown(initialize_ledger(argv[0])), sort_keys=True))
        return 0
    if len(argv) == 3 and argv[0] == "set":
        budget = TrialBudget(argv[2])
        try:
            cap = microusd_from_usd(argv[1])
            previous, view = budget.set_cap(cap)
        except BudgetError as exc:
            if str(exc) == "cap below spend":
                reserved = read_ledger(budget.path).reserved_microusd
                print(f"cap below spend: lowest allowed is {_lowest_cap_usd(reserved)} USD", file=sys.stderr)
            else:
                print(exc, file=sys.stderr)
            return 1
        print(json.dumps(dict(_shown(view), previous_cap_microusd=previous), sort_keys=True))
        return 0
    print("usage: caption_budget <ledger-path> | caption_budget set <usd> <ledger-path>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
