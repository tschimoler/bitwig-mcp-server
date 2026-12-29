"""Tests for the H9 knob sweep in scripts/h9_sysex.py (PRU-55). No MIDI: the pedal is faked."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "h9_sysex.py"
_spec = importlib.util.spec_from_file_location("h9_sysex", SCRIPT)
assert _spec is not None and _spec.loader is not None
h9 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h9)

# The preset dump captured on Tom's pedal (docs/h9-sysex.md): Digital Delay, module 1, algorithm 0.
CAPTURED_DUMP = "\r\n".join(
    [
        "[1] 0 5 1",
        " 0 4400 7fe0 294e 6794 5d00 5aac 5179 34fa 421f 5ea0 0",
        " 0 0 0 0 0 0 0 0 0 50e0 0 46a0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
        " 0 2ee0 0 0 9 5 4 0",
        " 107.76 10 0.07 62 80 78 582 188 51.71 59.65 65000 65000",
        "C_faa3",
        "DUAL BIG WARM DI",
    ]
)


class FakePedal:
    """Stands in for h9.Pedal: holds one preset dump and applies dump write-backs to it.

    With decimal_updates, the knob's decimal value follows its raw value (0-100). Without it, the
    decimal line stays as it was, as docs/h9-sysex.md says the pedal's does after a write.
    """

    def __init__(
        self,
        dump: str,
        knob: int,
        *,
        decimal_updates: bool = True,
        fail_on_read: int | None = None,
    ) -> None:
        self.dump = dump
        self.knob = knob
        self.decimal_updates = decimal_updates
        self.fail_on_read = fail_on_read
        self.reads = 0
        self.sent: list[list[int]] = []
        self._original_decimal = h9.dump_lines(dump)[4]

    def send(self, message: list[int]) -> None:
        self.sent.append(message)
        parsed = h9.parse(message)
        if parsed is None or parsed[1] != h9.PROGRAM_DUMP:
            return
        lines = bytes(parsed[2]).decode("ascii").split("\r\n")
        if self.decimal_updates:
            raw = int(lines[1].split()[h9.KNOB_FIELD[self.knob]], 16)
            fields = lines[4].split()
            fields[h9.decimal_index(self.knob)] = f"{raw / h9.KNOB_MAX * 100:.2f}"
            lines[4] = " ".join(fields)
        else:
            lines[4] = self._original_decimal
        self.dump = "\r\n".join(lines)

    def request(
        self, message: list[int], reply_code: int, seconds: float = 5.0
    ) -> bytes:
        self.reads += 1
        if self.reads == self.fail_on_read:
            raise TimeoutError("no reply")
        assert reply_code == h9.PROGRAM_DUMP
        return self.dump.encode("ascii")


def test_parse_target_reads_module_and_algorithm():
    assert h9.parse_target("1:0") == (1, 0)
    assert h9.parse_target("4:12") == (4, 12)


@pytest.mark.parametrize("text", ["10", "1:", ":0", "a:0", "1:-1"])
def test_parse_target_rejects_malformed_text(text):
    with pytest.raises(ValueError, match="module:algorithm"):
        h9.parse_target(text)


def test_seventeen_steps_are_0_to_full_scale_in_sixteenths():
    values = h9.sweep_raw_values(17)
    assert len(values) == 17
    assert values[0] == 0
    assert values[1] == 0x7FE0 // 16 == 2046
    assert values[-1] == 0x7FE0
    assert values == [2046 * step for step in range(17)]


@pytest.mark.parametrize("steps", [2, 5, 9, 33])
def test_steps_span_the_full_range_in_order(steps):
    values = h9.sweep_raw_values(steps)
    assert values[0] == 0
    assert values[-1] == h9.KNOB_MAX
    assert values == sorted(values)
    assert all(0 <= value <= h9.KNOB_MAX for value in values)


def test_fewer_than_two_steps_is_rejected():
    with pytest.raises(ValueError, match="at least 2"):
        h9.sweep_raw_values(1)


def test_preset_algorithm_reads_module_and_algorithm_from_the_header():
    assert h9.preset_algorithm(CAPTURED_DUMP) == (1, 0)


def test_decimal_line_holds_knobs_1_and_2_in_their_confirmed_places():
    fields = h9.decimal_fields(CAPTURED_DUMP)
    assert fields[h9.decimal_index(1)] == "59.65"
    assert fields[h9.decimal_index(2)] == "51.71"


def test_decimal_index_rejects_a_knob_outside_1_to_10():
    with pytest.raises(ValueError, match="knob must be 1-10"):
        h9.decimal_index(11)


def test_sweep_writes_every_step_reads_it_back_and_restores_the_preset(capsys):
    pedal = FakePedal(CAPTURED_DUMP, knob=1)

    rows = h9.sweep(pedal, 1, 0, 1, 17)

    assert [row["raw_written"] for row in rows] == h9.sweep_raw_values(17)
    assert all(row["raw_read"] == row["raw_written"] for row in rows)
    values = [float(row["value"]) for row in rows]
    assert values == sorted(values)
    assert values[0] == 0.0
    assert values[-1] == 100.0
    # 17 step writes, then the restore write: 18 dump writes in all.
    dump_writes = [m for m in pedal.sent if h9.parse(m)[1] == h9.PROGRAM_DUMP]
    assert len(dump_writes) == 18
    assert h9.parse(pedal.sent[-1])[2] == CAPTURED_DUMP.encode("ascii")
    assert h9.dump_lines(pedal.dump)[1] == h9.dump_lines(CAPTURED_DUMP)[1]
    assert "read back unchanged" in capsys.readouterr().out


def test_sweep_warns_when_the_decimal_line_does_not_update(capsys):
    pedal = FakePedal(CAPTURED_DUMP, knob=1, decimal_updates=False)

    rows = h9.sweep(pedal, 1, 0, 1, 5)

    assert {row["value"] for row in rows} == {"59.65"}
    assert all(row["raw_read"] == row["raw_written"] for row in rows)
    assert "decimal line did not change" in capsys.readouterr().out


def test_sweep_restores_the_preset_when_a_read_fails_midway():
    pedal = FakePedal(CAPTURED_DUMP, knob=1, fail_on_read=4)

    with pytest.raises(TimeoutError):
        h9.sweep(pedal, 1, 0, 1, 17)

    assert h9.parse(pedal.sent[-1])[2] == CAPTURED_DUMP.encode("ascii")


def test_sweep_refuses_a_preset_that_uses_another_algorithm():
    pedal = FakePedal(CAPTURED_DUMP, knob=1)

    with pytest.raises(ValueError, match="uses module 1, algorithm 0"):
        h9.sweep(pedal, 1, 1, 1, 17)

    assert pedal.sent == []


def test_sweep_rejects_a_knob_outside_1_to_10_before_touching_the_pedal():
    pedal = FakePedal(CAPTURED_DUMP, knob=11)

    with pytest.raises(ValueError, match="knob must be 1-10"):
        h9.sweep(pedal, 1, 0, 11, 17)

    assert pedal.sent == []
    assert pedal.reads == 0
