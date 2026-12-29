"""Read the value strings DrivenByMoss shows for device parameters.

Bitwig shows each parameter in its own units, such as "-18.0 dB", "10.0 ms", "4.00:1",
"50 %" or "Infinity:1". These helpers turn such a string into a number and a canonical
unit, so a requested value can be compared with what Bitwig reports. Text without a
number, such as "On" or a filter type's name, gives None.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Optional

_PATTERN = re.compile(
    r"^\s*(?P<num>[+-]?(?:\d+(?:\.\d*)?|\.\d+)|[+-]?inf(?:inity)?)\s*"
    r"(?P<unit>dB|ms|s|Hz|kHz|%|:1|st|ct)?\s*$",
    re.IGNORECASE,
)

# Unit as written (lower case) -> (canonical unit, factor to the canonical unit).
_UNITS = {
    "ms": ("ms", 1.0),
    "s": ("ms", 1000.0),
    "hz": ("Hz", 1.0),
    "khz": ("Hz", 1000.0),
    "db": ("dB", 1.0),
    "%": ("%", 1.0),
    ":1": (":1", 1.0),
    "st": ("st", 1.0),
    "ct": ("ct", 1.0),
}


@dataclass(frozen=True)
class Reading:
    """A number shown by Bitwig, in a canonical unit ("" when it has none)."""

    value: float
    unit: str


def parse_reading(text: str) -> Optional[Reading]:
    """The number and unit in a display string, or None if it has no number.

    "-18 dB" -> (-18, "dB"); "1 s" -> (1000, "ms"); "2 kHz" -> (2000, "Hz");
    "Infinity:1" -> (inf, ":1"); "-inf dB" -> (-inf, "dB"); "On" -> None.
    """
    match = _PATTERN.match(str(text))
    if match is None:
        return None
    number = match.group("num").lower()
    if "inf" in number:
        value = -math.inf if number.startswith("-") else math.inf
    else:
        value = float(number)
    unit = match.group("unit")
    if unit is None:
        return Reading(value, "")
    canonical, factor = _UNITS[unit.lower()]
    return Reading(value * factor, canonical)


def distance(a: float, b: float) -> float:
    """How far apart two values are; equal infinities are at distance 0."""
    return 0.0 if a == b else abs(a - b)


def is_steady(values: list[float], rising: bool) -> bool:
    """Whether values, in raw order, only rise (or only fall, if not `rising`)."""
    pairs = list(zip(values, values[1:]))
    if rising:
        return all(a <= b for a, b in pairs)
    return all(a >= b for a, b in pairs)
