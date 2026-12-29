"""Eventide H9 SysEx framing, preset-dump editing and the stored-presets list (PRU-37).

Pure functions: no MIDI I/O. Framing, the checksum and the write-back were confirmed on the pedal (docs/h9-sysex.md).
The spike script scripts/h9_sysex.py keeps its own copy of the framing and checksum.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from bitwig_mcp_server.h9.params import H9State, decode

HEADER: tuple[int, int, int] = (0xF0, 0x1C, 0x70)
END = 0xF7

PRESETS_WANT = 0x48
PRESETS_DUMP = 0x49
PROGRAM_WANT = 0x4E
PROGRAM_DUMP = 0x4F

_PRESET_HEADER = re.compile(r"^\[(\d+)\]")


def build(code: int, payload: bytes = b"", sysex_id: int = 0) -> bytes:
    """Frame an Eventide message. sysex_id 0 addresses every unit."""
    return bytes([*HEADER, sysex_id, code, *payload, END])


def strip_realtime(data: Sequence[int]) -> list[int]:
    """Drop the real-time bytes (F8-FF, MIDI clock) that arrive inside a SysEx message."""
    return [byte for byte in data if byte < 0xF8]


def parse(message: Sequence[int]) -> tuple[int, int, bytes] | None:
    """Return (sysex_id, code, payload) for a complete Eventide message, else None."""
    if len(message) < 6 or tuple(message[:3]) != HEADER or message[-1] != END:
        return None
    return message[3], message[4], bytes(message[5:-1])


def dump_lines(text: str) -> list[str]:
    """The non-empty lines of a dump, without the NUL padding and surrounding spaces."""
    return [
        line.strip() for line in text.replace("\0", "").splitlines() if line.strip()
    ]


def checksum(lines: Sequence[str]) -> str:
    """The C_ value for a dump: the three hex lines and the truncated decimal line, mod 0x10000.

    The pedal writes it without leading zeros.
    """
    total = sum(int(field, 16) for line in lines[1:4] for field in line.split())
    total += sum(int(float(field)) for field in lines[4].split())
    return f"C_{total & 0xFFFF:x}"


def sound_fields(text: str) -> tuple[int, ...]:
    """The hex fields of the sound (the three hex lines), for telling an edited sound from a stored one.

    The decimal line is left out: it goes stale after a write-back.
    """
    lines = dump_lines(text)
    return tuple(int(field, 16) for line in lines[1:4] for field in line.split())


def write_knob(text: str, field: int, raw: int) -> str:
    """Return the dump with one hex field changed and the checksum recomputed, ready for PROGRAM_DUMP.

    ``field`` indexes the first hex line: 0 is the algorithm, 1-10 are the knobs in Eventide's order
    (see ``HEX_KNOB_ORDER`` in params), 11 is the expression value.
    Raises ValueError if the dump is malformed or its checksum does not match.
    """
    lines = dump_lines(text)
    if len(lines) < 7 or lines[5] != checksum(lines):
        raise ValueError(
            "the preset dump is malformed or its checksum does not match; not writing it back"
        )
    fields = lines[1].split()
    if not 1 <= field <= 10:
        raise ValueError(f"knob field must be 1-10, got {field}")
    fields[field] = f"{raw:x}"
    lines[1] = " ".join(fields)
    lines[5] = checksum(lines)
    body = [lines[0], *(f" {line}" for line in lines[1:5]), *lines[5:]]
    return "\r\n".join(body) + "\r\n\0"


@dataclass(frozen=True)
class StoredPreset:
    """One preset from the presets dump, with its dump text."""

    number: int
    state: H9State
    dump: str

    @property
    def name(self) -> str:
        """The preset name, cut to 16 characters by the pedal."""
        return self.state.preset_name


def parse_presets(text: str) -> dict[int, StoredPreset]:
    """Split the presets dump (the reply to PRESETS_WANT) into stored presets, keyed by number.

    Each preset is a block of seven lines: header, three hex lines, decimal line, C_ line and name.
    Raises ValueError if a block does not decode or its checksum does not match.
    """
    blocks: list[tuple[int, list[str]]] = []
    for line in dump_lines(text):
        header = _PRESET_HEADER.match(line)
        if header is not None:
            blocks.append((int(header.group(1)), [line]))
        elif blocks:
            blocks[-1][1].append(line)

    presets: dict[int, StoredPreset] = {}
    for number, block in blocks:
        if len(block) < 7 or block[5] != checksum(block):
            raise ValueError(f"preset {number} in the presets dump fails its checksum")
        dump = "\r\n".join(block)
        try:
            state = decode(dump)
        except ValueError as error:
            raise ValueError(
                f"preset {number} in the presets dump is unreadable: {error}"
            ) from None
        presets[number] = StoredPreset(number=number, state=state, dump=dump)
    if not presets:
        raise ValueError("the presets dump holds no presets")
    return presets
