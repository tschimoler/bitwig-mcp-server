"""Convert between dB and the OSC fader value.

The fader curve is Bitwig's own, so it is not computed: scripts/calibrate_volume.py
records the text Bitwig shows for every value and saves it as a table.
"""

import json
import math
import re
from functools import lru_cache
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

_VOLUME_STR = re.compile(r"^([+-]?(?:\d+(?:\.\d+)?|inf|∞))\s*(?:db)?$", re.IGNORECASE)


def parse_volume_str(text: str) -> float:
    """The dB in Bitwig's volume text, e.g. "-6.0 dB"; -inf for silence.

    Raises:
        ValueError: If the text is not a dB value
    """
    cleaned = str(text).strip().replace("\u2212", "-")
    match = _VOLUME_STR.match(cleaned)
    if not match:
        raise ValueError(f"Unrecognised volume text: {text!r}")
    return float(match.group(1).replace("∞", "inf"))


def format_db(db: float) -> str:
    return "-inf" if db == -math.inf else f"{db:.1f}"


@lru_cache
def load_volume_table(resolution: int = 128) -> tuple[float, ...]:
    """The dB at each fader value from 0 to `resolution`.

    Raises:
        ValueError: If there is no calibration for this resolution
    """
    path = DATA_DIR / f"volume_db_{resolution}.json"
    if not path.exists():
        raise ValueError(
            f"No dB calibration for resolution {resolution} ({path.name} is missing). "
            "Run scripts/calibrate_volume.py."
        )
    strings = json.loads(path.read_text(encoding="utf-8"))["volume_str"]
    return tuple(parse_volume_str(text) for text in strings)


def db_to_value(db: float, resolution: int = 128) -> int:
    """The fader value whose dB is nearest to the one asked for.

    -inf gives 0. A finite dB never gives a silent value, however low it is.

    Raises:
        ValueError: If db is above the fader's maximum, or not a number
    """
    if math.isnan(db):
        raise ValueError("Invalid volume_db: not a number")
    table = load_volume_table(resolution)
    if db > max(table):
        raise ValueError(
            f"Invalid volume_db: {db:g} dB is above the fader's maximum of "
            f"{format_db(max(table))} dB"
        )
    if db == -math.inf:
        return 0
    audible = [value for value, level in enumerate(table) if level != -math.inf]
    return min(audible, key=lambda value: abs(table[value] - db))
