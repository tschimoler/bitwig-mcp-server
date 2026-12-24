"""Decode Eventide H9 preset dumps into algorithm names and knob values (PRU-36).

Pure functions: no MIDI I/O. The state service (PRU-37) does the I/O.

A dump's first hex line holds the algorithm and ten knob values in Eventide's field order (see
``HEX_KNOB_ORDER``). The decimal line is not used: it is stale after a write-back (docs/h9-sysex.md).
Values are derived from the raw hex values and the catalogue in ``data/h9_algorithms.json``.
Only ``linear`` knobs get a value in units, and those mappings are unverified on the pedal.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "h9_algorithms.json"

# Largest raw knob value the pedal sends (0x7FE0 is full scale).
RAW_MAX = 0x7FE0

# H9 knob numbers for the ten knob fields on the dump's first hex line, in line order.
HEX_KNOB_ORDER: tuple[int, ...] = (7, 8, 9, 10, 6, 5, 4, 3, 2, 1)

_HEADER = re.compile(r"^\[(\d+)\]\s+(\d+)\s+(\d+)\s+(\d+)")


@dataclass(frozen=True)
class KnobSpec:
    knob: int
    name: str
    scale: str
    unit: str
    min: float | None
    max: float | None
    options: tuple[str, ...]
    verified: bool


@dataclass(frozen=True)
class AlgorithmSpec:
    module: int
    module_name: str
    index: int
    name: str
    footswitch: str
    knobs: tuple[KnobSpec, ...]


@dataclass(frozen=True)
class KnobState:
    knob: int
    name: str
    raw: int
    value: float | None
    unit: str
    scale: str
    verified: bool


@dataclass(frozen=True)
class H9State:
    preset: int
    module: int
    algorithm_index: int
    algorithm: str
    module_name: str
    knobs: tuple[KnobState, ...]
    expression: int
    preset_name: str


def _knob_spec(data: dict[str, Any]) -> KnobSpec:
    options = tuple(str(o) for o in data.get("options", ()))
    return KnobSpec(
        knob=int(data["knob"]),
        name=str(data["name"]),
        scale=str(data["scale"]),
        unit=str(data["unit"]),
        min=None if data["min"] is None else float(data["min"]),
        max=None if data["max"] is None else float(data["max"]),
        options=options,
        verified=bool(data["verified"]),
    )


@lru_cache(maxsize=1)
def load_catalog() -> dict[tuple[int, int], AlgorithmSpec]:
    """Return every algorithm keyed by (module, index), as in the dump's header."""
    raw = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    catalog: dict[tuple[int, int], AlgorithmSpec] = {}
    for entry in raw["algorithms"]:
        spec = AlgorithmSpec(
            module=int(entry["module"]),
            module_name=str(entry["module_name"]),
            index=int(entry["index"]),
            name=str(entry["name"]),
            footswitch=str(entry["footswitch"]),
            knobs=tuple(_knob_spec(k) for k in entry["knobs"]),
        )
        catalog[(spec.module, spec.index)] = spec
    return catalog


def lookup_algorithm(module: int, index: int) -> AlgorithmSpec:
    """Return the algorithm for a (module, index) pair, or raise ValueError if the pair is unknown."""
    try:
        return load_catalog()[(module, index)]
    except KeyError:
        raise ValueError(
            f"unknown H9 algorithm: module {module}, index {index}"
        ) from None


def raw_to_value(knob: KnobSpec, raw: int) -> float | None:
    """Convert a raw knob value to its real-unit value, or None when the scale is unknown."""
    if knob.scale != "linear" or knob.min is None or knob.max is None:
        return None
    return knob.min + (raw / RAW_MAX) * (knob.max - knob.min)


def value_to_raw(knob: KnobSpec, value: float) -> int:
    """Convert a real-unit value to the raw knob value sent to the pedal.

    Raises ValueError when the knob's scale is unknown (give the raw value instead) or the value is outside
    the knob's range.
    """
    if knob.scale != "linear" or knob.min is None or knob.max is None:
        raise ValueError(
            f"knob {knob.knob} ({knob.name}) has no known scale; set it by raw value, not by units"
        )
    if not knob.min <= value <= knob.max:
        raise ValueError(
            f"knob {knob.knob} ({knob.name}) takes {knob.min:g}..{knob.max:g} {knob.unit}, got {value:g}"
        )
    raw = round((value - knob.min) / (knob.max - knob.min) * RAW_MAX)
    return max(0, min(RAW_MAX, raw))


def _parse_raw(token: str, what: str) -> int:
    try:
        raw = int(token, 16)
    except ValueError:
        raise ValueError(f"{what} is not a hex value: {token!r}") from None
    if not 0 <= raw <= RAW_MAX:
        raise ValueError(f"{what} is out of range: {token}")
    return raw


def decode(dump: str) -> H9State:
    """Decode a current-preset dump (the reply to a PROGRAM_WANT, ``4E``) into an H9State.

    The dump is ``\\r\\n``-separated ASCII: a ``[preset] algorithm format module`` header, then the hex
    lines, then the decimal line, the ``C_xxxx`` checksum and the preset name (cut to 16 characters).
    """
    lines = [
        line.strip() for line in dump.replace("\x00", "").splitlines() if line.strip()
    ]
    if len(lines) < 2:
        raise ValueError("dump has too few lines")

    header = _HEADER.match(lines[0])
    if header is None:
        raise ValueError(f"not a preset dump header: {lines[0]!r}")
    preset, header_algorithm, _format, module = (int(g) for g in header.groups())

    fields = lines[1].split()
    if len(fields) != 12:
        raise ValueError(f"first hex line should have 12 fields, got {len(fields)}")
    line_algorithm = _parse_raw(fields[0], "algorithm")
    if line_algorithm != header_algorithm:
        raise ValueError(
            f"algorithm in header ({header_algorithm}) and hex line ({line_algorithm}) differ"
        )

    spec = lookup_algorithm(module, header_algorithm)
    knob_raw: dict[int, int] = {
        knob_number: _parse_raw(fields[position + 1], f"knob {knob_number}")
        for position, knob_number in enumerate(HEX_KNOB_ORDER)
    }
    expression = _parse_raw(fields[11], "expression")

    checksum_at = next(
        (i for i, line in enumerate(lines) if line.startswith("C_")), None
    )
    if checksum_at is None or checksum_at + 1 >= len(lines):
        raise ValueError("dump has no checksum line followed by a preset name")
    preset_name = lines[checksum_at + 1]

    knobs = tuple(
        KnobState(
            knob=knob.knob,
            name=knob.name,
            raw=knob_raw[knob.knob],
            value=raw_to_value(knob, knob_raw[knob.knob]),
            unit=knob.unit,
            scale=knob.scale,
            verified=knob.verified,
        )
        for knob in spec.knobs
    )
    return H9State(
        preset=preset,
        module=module,
        algorithm_index=header_algorithm,
        algorithm=spec.name,
        module_name=spec.module_name,
        knobs=knobs,
        expression=expression,
        preset_name=preset_name,
    )


def encode_knob(state: H9State, knob: int, value: float) -> int:
    """Return the raw value to write for ``knob`` (H9 numbering, 1-10) so it reads back as ``value``.

    Only linear knobs can be set by value. Other knobs need their raw value.
    """
    spec = lookup_algorithm(state.module, state.algorithm_index)
    matches = [k for k in spec.knobs if k.knob == knob]
    if not matches:
        raise ValueError(f"{spec.name} has no knob {knob}")
    return value_to_raw(matches[0], value)
