from __future__ import annotations

import math
from typing import Any, Optional


def is_finite_number(value: Any) -> bool:
    """True for an int or float that converts to a finite float.

    JSON integers can exceed float range, which makes math.isfinite raise OverflowError.
    Python's json module also accepts NaN and Infinity.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def is_whole_number(value: Any, low: int = 0, high: Optional[int] = None) -> bool:
    """True for an int between low and high, both inclusive. A bool is not a number here."""
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return value >= low and (high is None or value <= high)
