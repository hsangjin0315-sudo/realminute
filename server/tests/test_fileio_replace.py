import os
import time

import pytest

from realminute.fileio import atomic_write_bytes


def _refusing_replace(monkeypatch, *, times, winerror):
    replace = os.replace
    attempts, sleeps = [], []

    def refused(source, target):
        attempts.append(target)
        if len(attempts) > times:
            return replace(source, target)
        error = PermissionError(13, "synthetic refusal")
        if winerror is not None:
            error.winerror = winerror
        raise error

    monkeypatch.setattr(os, "replace", refused)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return attempts, sleeps


@pytest.fixture
def target(tmp_path):
    path = tmp_path / "record.json"
    path.write_bytes(b"old")
    return path


@pytest.mark.parametrize("winerror", [5, 32])
def test_a_brief_windows_refusal_is_retried(target, monkeypatch, winerror):
    attempts, sleeps = _refusing_replace(monkeypatch, times=2, winerror=winerror)

    atomic_write_bytes(target, b"new")

    assert target.read_bytes() == b"new"
    assert len(attempts) == 3 and len(sleeps) == 2
    assert os.listdir(target.parent) == [target.name]


def test_a_lasting_refusal_is_raised_after_a_short_wait_and_keeps_the_original(target, monkeypatch):
    attempts, sleeps = _refusing_replace(monkeypatch, times=1000, winerror=5)

    with pytest.raises(PermissionError, match="synthetic refusal"):
        atomic_write_bytes(target, b"new")

    assert 1 < len(attempts) <= 10 and sum(sleeps) <= 1
    assert target.read_bytes() == b"old"
    assert os.listdir(target.parent) == [target.name]


@pytest.mark.parametrize("winerror", [None, 19])
def test_other_permission_errors_are_raised_at_once(target, monkeypatch, winerror):
    attempts, sleeps = _refusing_replace(monkeypatch, times=1000, winerror=winerror)

    with pytest.raises(PermissionError):
        atomic_write_bytes(target, b"new")

    assert len(attempts) == 1 and not sleeps
    assert target.read_bytes() == b"old"
    assert os.listdir(target.parent) == [target.name]
