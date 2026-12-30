"""Tests for the H9 knob sweep in scripts/h9_sysex.py (PRU-55). No MIDI: the pedal is faked."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "h9_sysex.py"
_spec = importlib.util.spec_from_file_location("h9_sysex", SCRIPT)
assert _spec is not None and _spec.loader is not None
h9 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h9)

CC_STATUS = 0xBF  # control change on channel 16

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


@pytest.fixture(autouse=True)
def no_settle(monkeypatch):
    monkeypatch.setattr(h9, "SWEEP_SETTLE_SECONDS", 0)


class FakePedal:
    """Stands in for h9.Pedal: one preset, with the pedal's behaviour for CCs and dump writes.

    A CC on channel 16 sets the knob the way the pedal does: its raw value and the real-unit value
    it computes both change (the real-unit value here is raw / full scale * 100). A dump write
    replaces the preset with the dump as sent. ignore_ccs models a pedal that doesn't react.
    """

    def __init__(
        self,
        dump: str,
        knob: int,
        *,
        ignore_ccs: bool = False,
        fail_on_read: int | None = None,
    ) -> None:
        self.dump = dump
        self.knob = knob
        self.ignore_ccs = ignore_ccs
        self.fail_on_read = fail_on_read
        self.reads = 0
        self.sent: list[list[int]] = []

    def send(self, message: list[int]) -> None:
        self.sent.append(message)
        if len(message) == 3 and message[0] == CC_STATUS:
            if not self.ignore_ccs:
                self._apply_cc(message[1], message[2])
            return
        parsed = h9.parse(message)
        if parsed is not None and parsed[1] == h9.PROGRAM_DUMP:
            self.dump = bytes(parsed[2]).decode("ascii")

    def _apply_cc(self, cc: int, value: int) -> None:
        assert cc == 21 + self.knob
        raw = round(value * h9.KNOB_MAX / 127)
        lines = self.dump.split("\r\n")
        hex_fields = lines[1].split()
        hex_fields[h9.KNOB_FIELD[self.knob]] = f"{raw:x}"
        lines[1] = " ".join(hex_fields)
        decimal = lines[4].split()
        decimal[h9.decimal_index(self.knob)] = f"{raw / h9.KNOB_MAX * 100:.2f}"
        lines[4] = " ".join(decimal)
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


def test_default_sweep_visits_every_cc_value_from_0_to_127():
    assert h9.sweep_cc_values(h9.SWEEP_STEPS) == list(range(128))


@pytest.mark.parametrize("steps", [2, 5, 17, 33])
def test_steps_span_0_to_127_in_strict_order(steps):
    values = h9.sweep_cc_values(steps)
    assert len(values) == steps
    assert values[0] == 0
    assert values[-1] == 127
    assert values == sorted(set(values))


@pytest.mark.parametrize("steps", [1, 129])
def test_steps_outside_2_to_128_are_rejected(steps):
    with pytest.raises(ValueError, match="2-128"):
        h9.sweep_cc_values(steps)


def test_control_change_targets_knob_k_as_cc_21_plus_k_on_channel_16():
    assert h9.control_change(1, 5) == [0xBF, 22, 5]
    assert h9.control_change(10, 127) == [0xBF, 31, 127]


def test_control_change_rejects_values_and_knobs_out_of_range():
    with pytest.raises(ValueError, match="0-127"):
        h9.control_change(1, 128)
    with pytest.raises(ValueError, match="knob must be 1-10"):
        h9.control_change(11, 0)


def test_preset_algorithm_reads_module_and_algorithm_from_the_header():
    assert h9.preset_algorithm(CAPTURED_DUMP) == (1, 0)


def test_decimal_line_holds_knobs_1_and_2_in_their_confirmed_places():
    fields = h9.decimal_fields(CAPTURED_DUMP)
    assert fields[h9.decimal_index(1)] == "59.65"
    assert fields[h9.decimal_index(2)] == "51.71"


def test_decimal_index_rejects_a_knob_outside_1_to_10():
    with pytest.raises(ValueError, match="knob must be 1-10"):
        h9.decimal_index(11)


def test_sweep_sets_each_cc_value_reads_the_pedal_and_restores_the_preset(capsys):
    pedal = FakePedal(CAPTURED_DUMP, knob=1)

    rows = h9.sweep(pedal, 1, 0, 1, h9.SWEEP_STEPS)

    cc_sent = [m[2] for m in pedal.sent if m[0] == CC_STATUS]
    assert cc_sent == list(range(128))
    assert [row["cc"] for row in rows] == list(range(128))
    raw = [row["raw_read"] for row in rows]
    assert raw == sorted(set(raw))
    assert raw[0] == 0
    assert raw[-1] == h9.KNOB_MAX
    values = [float(row["value"]) for row in rows]
    assert values == sorted(set(values))
    assert values[0] == 0.0
    assert values[-1] == 100.0
    # The only dump write is the restore, and it is the last message sent.
    dump_writes = [
        m for m in pedal.sent if h9.parse(m) and h9.parse(m)[1] == h9.PROGRAM_DUMP
    ]
    assert len(dump_writes) == 1
    assert h9.parse(pedal.sent[-1])[2] == CAPTURED_DUMP.encode("ascii")
    assert h9.dump_lines(pedal.dump)[1] == h9.dump_lines(CAPTURED_DUMP)[1]
    assert "read back unchanged" in capsys.readouterr().out


def test_sweep_warns_when_the_knob_does_not_move(capsys):
    pedal = FakePedal(CAPTURED_DUMP, knob=1, ignore_ccs=True)

    rows = h9.sweep(pedal, 1, 0, 1, 5)

    assert {row["raw_read"] for row in rows} == {0x5EA0}
    out = capsys.readouterr().out
    assert "raw value did not move" in out
    assert "decimal line did not change" in out


def test_sweep_restores_the_preset_when_a_read_fails_midway():
    pedal = FakePedal(CAPTURED_DUMP, knob=1, fail_on_read=4)

    with pytest.raises(TimeoutError):
        h9.sweep(pedal, 1, 0, 1, h9.SWEEP_STEPS)

    assert h9.parse(pedal.sent[-1])[1] == h9.PROGRAM_DUMP
    assert h9.parse(pedal.sent[-1])[2] == CAPTURED_DUMP.encode("ascii")


def test_sweep_refuses_a_preset_that_uses_another_algorithm():
    pedal = FakePedal(CAPTURED_DUMP, knob=1)

    with pytest.raises(ValueError, match="uses module 1, algorithm 0"):
        h9.sweep(pedal, 1, 1, 1, h9.SWEEP_STEPS)

    assert pedal.sent == []


def test_sweep_rejects_a_knob_outside_1_to_10_before_touching_the_pedal():
    pedal = FakePedal(CAPTURED_DUMP, knob=11)

    with pytest.raises(ValueError, match="knob must be 1-10"):
        h9.sweep(pedal, 1, 0, 11, h9.SWEEP_STEPS)

    assert pedal.sent == []
    assert pedal.reads == 0
