from __future__ import annotations

import pytest

from realminute.fields import is_finite_number, is_whole_number
from realminute.recording.inputs import clean_memo_blocks


@pytest.mark.parametrize("value", [0, 1.5, -2])
def test_finite_number_accepts_real_numbers(value):
    assert is_finite_number(value)


@pytest.mark.parametrize("value", [True, False, None, "1", float("nan"), float("inf"), 10 ** 400])
def test_finite_number_rejects_everything_else(value):
    assert not is_finite_number(value)


@pytest.mark.parametrize("value,low,high", [(0, 0, None), (5, 5, 5), (10 ** 400, 0, None)])
def test_whole_number_accepts_values_in_range(value, low, high):
    assert is_whole_number(value, low=low, high=high)


@pytest.mark.parametrize("value,low,high", [(True, 0, None), (1.0, 0, None), (-1, 0, None), (6, 0, 5), (0, 1, None)])
def test_whole_number_rejects_everything_else(value, low, high):
    assert not is_whole_number(value, low=low, high=high)


@pytest.mark.parametrize("audio_sec", [10 ** 400, float("nan"), True])
def test_memo_block_with_an_impossible_time_is_refused(audio_sec):
    assert clean_memo_blocks([{"id": "block-1", "text": "synthetic", "audio_sec": audio_sec}]) == (None, False)
