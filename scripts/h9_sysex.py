# /// script
# requires-python = ">=3.12"
# dependencies = ["python-rtmidi"]
# ///
"""Capture and probe the Eventide H9's SysEx (PRU-34 spike).

`pc`, `put`, `poke` and `sweep` change the pedal; the other commands only read from it. Each run appends
everything sent and received to a JSONL file in --out-dir.

    uv run scripts/h9_sysex.py ports
    uv run scripts/h9_sysex.py identity
    uv run scripts/h9_sysex.py program             # current preset, with checksum check
    uv run scripts/h9_sysex.py value 302           # system variable (302 = tempo * 100)
    uv run scripts/h9_sysex.py backup              # all stored presets, then system variables
    uv run scripts/h9_sysex.py listen --seconds 60 # act on the pedal while this runs
    uv run scripts/h9_sysex.py pc 2                # CHANGE: send program change for preset 2
    uv run scripts/h9_sysex.py put 10B 1           # CHANGE: set a system variable (hex)
    uv run scripts/h9_sysex.py poke 1 0x1234       # WRITE: set knob 1 via a modified dump
    uv run scripts/h9_sysex.py sweep 1:0 1         # WRITE: sweep knob 1 of module 1, algorithm 0 by
                                                   # CC over 0-127, reading the preset after each step

The port defaults to the first one with "H9" in its name. For DIN through an
interface, pass --in and --out.
"""

import argparse
import json
import re
import sys
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

HEADER = [0xF0, 0x1C, 0x70]

PROGRAM_DUMP = 0x4F
VALUE_WANT = 0x3B
VALUE_PUT = 0x2D
VALUE_DUMP = 0x2E
PRESETS_WANT = 0x48
PRESETS_DUMP = 0x49
SYSVARS_WANT = 0x4C
SYSVARS_DUMP = 0x4D
PROGRAM_WANT = 0x4E

KNOB_MAX = 0x7FE0
# Position of knobs 1-10 in the dump's knob line (reported order: algorithm,
# 7 8 9 10 6 5 4 3 2 1, expression).
KNOB_FIELD = {1: 10, 2: 9, 3: 8, 4: 7, 5: 6, 6: 5, 7: 1, 8: 2, 9: 3, 10: 4}
SWEEP_STEPS = 128  # all CC values 0-127; --steps picks an evenly spaced subset
CC_CHANNEL = 16  # the pedal receives on channel 16 (PRU-55 UAT)
CC_BASE = 21  # knob k is CC 21 + k, so knobs 1-10 are CC 22-31
SWEEP_SETTLE_SECONDS = (
    0.1  # pause after each CC before reading; not measured, tune if reads lag
)


def build(code: int, payload: bytes = b"", sysex_id: int = 0) -> list[int]:
    """Frame an Eventide message. sysex_id 0 addresses every unit."""
    return [*HEADER, sysex_id, code, *payload, 0xF7]


def parse(message: list[int]) -> tuple[int, int, bytes] | None:
    """Return (sysex_id, code, payload) for an Eventide message, else None."""
    if len(message) < 6 or message[:3] != HEADER or message[-1] != 0xF7:
        return None
    return message[3], message[4], bytes(message[5:-1])


def strip_realtime(message: list[int]) -> list[int]:
    """Drop real-time bytes (MIDI clock) interleaved into a SysEx message."""
    if not message or message[0] != 0xF0:
        return message
    return [byte for byte in message if byte < 0xF8]


def dump_lines(text: str) -> list[str]:
    return [
        line.strip() for line in text.replace("\0", "").split("\r\n") if line.strip()
    ]


def checksum(lines: list[str]) -> str:
    """Sum of the three hex lines and the (truncated) decimal line, mod 0x10000."""
    total = sum(int(field, 16) for line in lines[1:4] for field in line.split())
    total += sum(int(float(field)) for field in lines[4].split())
    return f"C_{total & 0xFFFF:x}"  # the pedal drops leading zeros


def set_knob(text: str, knob: int, value: int) -> str:
    """Return the dump with one knob changed and the checksum recomputed."""
    if knob not in KNOB_FIELD:
        raise ValueError(f"knob must be 1-10, got {knob}")
    if not 0 <= value <= KNOB_MAX:
        raise ValueError(f"value must be 0-0x{KNOB_MAX:x}, got 0x{value:x}")
    lines = dump_lines(text)
    if len(lines) < 7 or lines[5] != checksum(lines):
        raise ValueError("unexpected dump layout or checksum; not writing it back")
    fields = lines[1].split()
    fields[KNOB_FIELD[knob]] = f"{value:x}"
    lines[1] = " ".join(fields)
    lines[5] = checksum(lines)
    body = [lines[0], *(f" {line}" for line in lines[1:5]), *lines[5:]]
    return "\r\n".join(body) + "\r\n\0"


def describe(message: list[int]) -> str:
    parsed = parse(message)
    if parsed is None:
        return " ".join(f"{byte:02X}" for byte in message)
    sysex_id, code, payload = parsed
    text = payload.decode("ascii", errors="backslashreplace").replace("\0", "\\0")
    head = f"Eventide id={sysex_id} code=0x{code:02X} ({len(payload)} bytes)"
    return f"{head}\n{text}" if text else head


def parse_target(text: str) -> tuple[int, int]:
    """Parse "module:algorithm", e.g. "1:0", into (module, algorithm)."""
    module, separator, algorithm = text.partition(":")
    if not separator or not module.isdigit() or not algorithm.isdigit():
        raise ValueError(
            f"target must look like module:algorithm, e.g. 1:0; got {text!r}"
        )
    return int(module), int(algorithm)


def knob_cc(knob: int) -> int:
    """The CC number that sets a knob: knob k is CC 21 + k."""
    if knob not in KNOB_FIELD:
        raise ValueError(f"knob must be 1-10, got {knob}")
    return CC_BASE + knob


def control_change(knob: int, value: int) -> list[int]:
    """A CC message that sets a knob to a value from 0 to 127, on the pedal's channel."""
    if not 0 <= value <= 127:
        raise ValueError(f"CC value must be 0-127, got {value}")
    return [0xB0 | (CC_CHANNEL - 1), knob_cc(knob), value]


def sweep_cc_values(steps: int) -> list[int]:
    """Evenly spaced CC values from 0 to 127, rounded half up. 128 steps is every value."""
    if not 2 <= steps <= 128:
        raise ValueError(f"--steps must be 2-128, got {steps}")
    return [(127 * step + (steps - 1) // 2) // (steps - 1) for step in range(steps)]


def preset_algorithm(text: str) -> tuple[int, int]:
    """Return (module, algorithm) from the header line of a current-preset dump."""
    header = re.match(r"^\[(\d+)\]\s+(\d+)\s+\d+\s+(\d+)", dump_lines(text)[0])
    if header is None:
        raise ValueError(f"not a preset dump header: {dump_lines(text)[0]!r}")
    return int(header.group(3)), int(header.group(2))


def decimal_index(knob: int) -> int:
    """Position of a knob's value on the decimal (real-unit) line.

    Knob 1 is the 10th field and knob 2 the 9th (docs/h9-sysex.md). Knobs 3-10 follow the
    same pattern (knob 10 down to knob 1), which is inferred, not checked on the pedal.
    """
    if knob not in KNOB_FIELD:
        raise ValueError(f"knob must be 1-10, got {knob}")
    return 10 - knob


def decimal_fields(text: str) -> list[str]:
    """The fields of a dump's decimal line, as the pedal shows them."""
    fields = dump_lines(text)[4].split()
    if len(fields) != 12:
        raise ValueError(f"decimal line should have 12 fields, got {len(fields)}")
    return fields


class Pedal:
    def __init__(self, in_name: str, out_name: str, log_path: Path):
        import rtmidi

        self._in = rtmidi.MidiIn()
        self._out = rtmidi.MidiOut()
        self._in.open_port(_find_port(self._in.get_ports(), in_name, "input"))
        self._out.open_port(_find_port(self._out.get_ports(), out_name, "output"))
        self._in.ignore_types(sysex=False, timing=True, active_sense=True)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = log_path.open("a")
        self.log_path = log_path

    def _record(self, direction: str, message: list[int]) -> None:
        entry = {
            "time": time.time(),
            "dir": direction,
            "bytes": bytes(message).hex(" "),
        }
        self._log.write(json.dumps(entry) + "\n")
        self._log.flush()

    def send(self, message: list[int]) -> None:
        self._record("tx", message)
        self._out.send_message(message)

    def receive(self, seconds: float) -> Iterator[list[int]]:
        """Yield every message that arrives within the window."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            event = self._in.get_message()
            if event is None:
                time.sleep(0.002)
                continue
            self._record("rx", event[0])  # the log keeps the raw bytes
            yield strip_realtime(event[0])

    def request(
        self, message: list[int], reply_code: int, seconds: float = 5.0
    ) -> bytes:
        self.send(message)
        for reply in self.receive(seconds):
            parsed = parse(reply)
            if parsed and parsed[1] == reply_code:
                return parsed[2]
        raise TimeoutError(f"no 0x{reply_code:02X} reply within {seconds} s")


def _find_port(ports: list[str], name: str, kind: str) -> int:
    for index, port in enumerate(ports):
        if name.lower() in port.lower():
            return index
    raise SystemExit(f"No MIDI {kind} port matching {name!r}. Ports: {ports}")


def backup(pedal: Pedal) -> None:
    presets = pedal.request(build(PRESETS_WANT), PRESETS_DUMP, seconds=60)
    print(f"Presets dump: {len(presets)} bytes")
    sysvars = pedal.request(build(SYSVARS_WANT), SYSVARS_DUMP, seconds=30)
    print(f"System variables dump: {len(sysvars)} bytes")
    print(f"Saved in {pedal.log_path}")


def read_program(pedal: Pedal) -> str:
    return pedal.request(build(PROGRAM_WANT), PROGRAM_DUMP).decode("ascii")


def program(pedal: Pedal) -> str:
    text = read_program(pedal)
    print(text.replace("\0", ""))
    lines = dump_lines(text)
    if len(lines) >= 6:
        verdict = (
            "matches" if lines[5] == checksum(lines) else f"expected {checksum(lines)}"
        )
        print(f"Checksum {lines[5]}: {verdict}")
    return text


def poke(pedal: Pedal, knob: int, value: int) -> None:
    backup(pedal)
    before = program(pedal)
    changed = set_knob(before, knob, value)
    pedal.send(build(PROGRAM_DUMP, changed.encode("ascii")))
    for reply in pedal.receive(2):
        print(describe(reply))
    print("--- after ---")
    program(pedal)


def sweep(
    pedal: Pedal, module: int, algorithm: int, knob: int, steps: int
) -> list[dict[str, int | str]]:
    """Set a knob by CC through its range, read the preset after each step, then restore it.

    The pedal sets the knob itself when it gets the CC, so the preset it returns carries the raw
    value and the real-unit (decimal) value it computed. A dump write does not give real-unit
    data: the pedal keeps the decimal line as it was sent (PRU-55 UAT). Before running, quit the
    H9 Control app (it polls the pedal on the same port) and disable any Bitwig device sending CCs
    22-31. The preset must already use module:algorithm. The original dump is written back in a
    finally block, so an error mid-sweep still restores it.
    """
    cc_values = sweep_cc_values(steps)
    knob_cc(knob)  # rejects a bad knob before the pedal is touched
    original = read_program(pedal)
    current = preset_algorithm(original)
    if current != (module, algorithm):
        raise ValueError(
            f"the current preset uses module {current[0]}, algorithm {current[1]}, not "
            f"{module}:{algorithm}; select a preset that does first (e.g. pc N)"
        )

    rows: list[dict[str, int | str]] = []
    try:
        for step, cc_value in enumerate(cc_values):
            pedal.send(control_change(knob, cc_value))
            time.sleep(SWEEP_SETTLE_SECONDS)
            text = read_program(pedal)
            read_raw = int(dump_lines(text)[1].split()[KNOB_FIELD[knob]], 16)
            value = decimal_fields(text)[decimal_index(knob)]
            rows.append(
                {"step": step, "cc": cc_value, "raw_read": read_raw, "value": value}
            )
            print(
                f"step {step:3d}  cc {cc_value:3d}  raw 0x{read_raw:04x}  value {value}",
                flush=True,
            )
    finally:
        pedal.send(build(PROGRAM_DUMP, original.encode("ascii")))
        restored = read_program(pedal)
        if dump_lines(restored)[1] == dump_lines(original)[1]:
            print("Original preset written back and read back unchanged.")
        else:
            print("WARNING: the preset did not read back as it was before the sweep.")

    if len({row["raw_read"] for row in rows}) < 2:
        print("WARNING: the knob's raw value did not move; the CCs did not reach it.")
    if len({row["value"] for row in rows}) < 2:
        print(
            "WARNING: the decimal line did not change across steps; its values are not usable."
        )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "command",
        choices=[
            "ports",
            "identity",
            "program",
            "value",
            "backup",
            "listen",
            "pc",
            "put",
            "poke",
            "sweep",
        ],
    )
    parser.add_argument("args", nargs="*")
    parser.add_argument("--in", dest="in_name", default="H9")
    parser.add_argument("--out", dest="out_name", default="H9")
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--steps", type=int, default=SWEEP_STEPS)
    parser.add_argument("--out-dir", type=Path, default=Path("data/h9_captures"))
    options = parser.parse_args()

    if options.command == "ports":
        import rtmidi

        print("in: ", rtmidi.MidiIn().get_ports())
        print("out:", rtmidi.MidiOut().get_ports())
        return

    expected = {"value": 1, "pc": 1, "put": 2, "poke": 2, "sweep": 2}.get(
        options.command, 0
    )
    if len(options.args) != expected:
        parser.error(f"{options.command} takes {expected} argument(s)")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = options.out_dir / f"{stamp}-{options.command}.jsonl"
    pedal = Pedal(options.in_name, options.out_name, log_path)

    if options.command == "identity":
        pedal.send([0xF0, 0x7E, 0x7F, 0x06, 0x01, 0xF7])
        for reply in pedal.receive(3):
            print(bytes(reply).decode("ascii", errors="backslashreplace"))
    elif options.command == "program":
        program(pedal)
    elif options.command == "value":
        key = f"{int(options.args[0], 16):X}".encode("ascii")
        print(pedal.request(build(VALUE_WANT, key), VALUE_DUMP).decode("ascii"))
    elif options.command == "pc":
        # Assumes receive channel 1 and the default map (preset N = program N - 1).
        pedal.send([0xC0, int(options.args[0]) - 1])
        time.sleep(0.5)
        program(pedal)
    elif options.command == "put":
        payload = " ".join(f"{int(arg, 16):X}" for arg in options.args).encode("ascii")
        print(pedal.request(build(VALUE_PUT, payload), VALUE_DUMP).decode("ascii"))
    elif options.command == "backup":
        backup(pedal)
    elif options.command == "listen":
        print(f"Listening for {options.seconds:.0f} s...", flush=True)
        start = time.monotonic()
        for message in pedal.receive(options.seconds):
            print(f"[{time.monotonic() - start:7.2f}] {describe(message)}", flush=True)
    elif options.command == "sweep":
        module, algorithm = parse_target(options.args[0])
        sweep(pedal, module, algorithm, int(options.args[1]), options.steps)
    else:
        poke(pedal, int(options.args[0]), int(options.args[1], 0))


if __name__ == "__main__":
    try:
        main()
    except (TimeoutError, ValueError) as error:
        sys.exit(f"Error: {error}")
