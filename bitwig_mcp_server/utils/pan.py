"""Convert between pan in -100..+100 (0 centre) and DrivenByMoss's 0..127 (64 centre).

Recipes, set_track_pan and the track reads all use these, so a pan given in one form
reads back the same in the other. Lives here rather than in mcp/tools.py because
mcp/resources.py formats pan too, and it cannot import from tools.py.
"""

import math
from typing import Any


def pan_to_value(pan: float) -> int:
    """Turn a -100..+100 pan (0 centre) into DrivenByMoss's 0..127 (64 centre)."""
    if pan < 0:
        return round(64 + pan * 64 / 100)
    return round(64 + pan * 63 / 100)


def value_to_pan(value: float) -> int:
    """Turn a 0..127 pan value (64 centre) back into whole-number -100..+100 pan."""
    if value < 64:
        return round((value - 64) * 100 / 64)
    return round((value - 64) * 100 / 63)


def pan_text(pan: float) -> str:
    """A pan as the reports show it: L30, R20 or centre."""
    if pan == 0:
        return "centre"
    return f"{'L' if pan < 0 else 'R'}{abs(pan):g}"


def pan_reached(reported: Any, value: int) -> bool:
    """Whether a reported 0..127 pan is within one step of the value sent."""
    if not isinstance(reported, (int, float)) or isinstance(reported, bool):
        return False
    return abs(reported - value) <= 1


def pan_with_raw_text(value: Any) -> str:
    """A raw 0..127 pan as the reads show it: R25 (80), or centre (64)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return f"{value}"
    if not math.isfinite(value):
        return f"{value}"
    return f"{pan_text(value_to_pan(value))} ({value:g})"
