"""Convert between dB and the OSC value of a track fader or a send.

The curves are Bitwig's own, so they are not computed: scripts/calibrate_volume.py
records the text Bitwig shows for every value and saves it as a table. Sends have
their own table, because their curve is not the track fader's (it ends at 0 dB).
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


def table_path(resolution: int, send: bool) -> Path:
    return DATA_DIR / f"{'send' if send else 'volume'}_db_{resolution}.json"


@lru_cache
def load_volume_table(resolution: int = 128, send: bool = False) -> tuple[float, ...]:
    """The dB at each fader (or send) value, 0 to `resolution` - 1.

    Raises:
        ValueError: If there is no calibration for this resolution
    """
    path = table_path(resolution, send)
    if not path.exists():
        raise ValueError(
            f"No dB calibration for resolution {resolution} ({path.name} is missing). "
            "Run scripts/calibrate_volume.py."
        )
    strings = json.loads(path.read_text(encoding="utf-8"))["volume_str"]
    return tuple(parse_volume_str(text) for text in strings)


def db_to_value(db: float, resolution: int = 128, send: bool = False) -> int:
    """The fader (or send) value whose dB is nearest to the one asked for.

    -inf gives 0. A finite dB never gives a silent value, however low it is.

    Raises:
        ValueError: If db is above the fader's maximum, or not a number
    """
    if math.isnan(db):
        raise ValueError("Invalid volume_db: not a number")
    table = load_volume_table(resolution, send)
    if db > max(table):
        raise ValueError(
            f"Invalid volume_db: {db:g} dB is above the "
            f"{'send' if send else 'fader'}'s maximum of "
            f"{format_db(max(table))} dB"
        )
    if db == -math.inf:
        return 0
    audible = [value for value, level in enumerate(table) if level != -math.inf]
    return min(audible, key=lambda value: abs(table[value] - db))
