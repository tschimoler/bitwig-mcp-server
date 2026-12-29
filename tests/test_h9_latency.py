"""Tests for the H9 MIDI latency script (PRU-33). A fake port stands in for the pedal; no MIDI, no Bitwig."""

import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import h9_latency  # noqa: E402
from h9_sysex import VALUE_DUMP, VALUE_WANT, build, parse  # noqa: E402


class FakePort:
    """Records what is sent. Each send can queue a reply, which drain() then returns, stamped on arrival."""

    def __init__(self, reply: bool = True):
        self.sent: list[list[int]] = []
        self._queued: list[list[int]] = []
        self._reply = reply

    def send(self, message: list[int]) -> None:
        self.sent.append(message)
        if self._reply:
            self._queued.append(build(VALUE_DUMP, b"302 0"))

    def drain(self) -> list[tuple[list[int], float]]:
        arrived = [(message, time.perf_counter()) for message in self._queued]
        self._queued = []
        return arrived


def test_percentile_is_nearest_rank():
    values = [float(v) for v in range(1, 11)]
    assert h9_latency.percentile(values, 0.95) == 10.0
    assert h9_latency.percentile(values, 0.5) == 5.0
    assert h9_latency.percentile(values, 0.0) == 1.0


def test_summarize_counts_dropped_requests_and_times_the_rest():
    summary = h9_latency.summarize([10.0, None, 20.0, 30.0])

    assert summary["sent"] == 4
    assert summary["received"] == 3
    assert summary["dropped"] == 1
    assert summary["median_ms"] == 20.0
    assert summary["worst_ms"] == 30.0
    assert summary["best_ms"] == 10.0


def test_summarize_with_no_replies_has_no_timing():
    summary = h9_latency.summarize([None, None])

    assert summary == {"sent": 2, "received": 0, "dropped": 2}


def test_request_is_a_read_only_value_request_for_the_tempo_variable():
    message = h9_latency.request_message()
    parsed = parse(message)

    assert parsed is not None
    assert parsed[1] == VALUE_WANT
    assert parsed[2] == b"302"


def test_ramp_offsets_are_evenly_spaced_at_the_rate():
    offsets = h9_latency.ramp_offsets(rate=100, seconds=0.1)

    assert len(offsets) == 10
    assert offsets[0] == 0.0
    assert offsets[1] == pytest.approx(0.01)
    assert offsets[-1] == pytest.approx(0.09)


def test_ramp_value_is_a_sawtooth_over_0_to_127():
    assert h9_latency.ramp_value(0) == 0
    assert h9_latency.ramp_value(127) == 127
    assert h9_latency.ramp_value(128) == 0


@pytest.mark.parametrize(
    ("rate", "seconds", "cc", "channel", "message"),
    [
        (0, 10, 1, 1, "rate must be above 0"),
        (100, 0, 1, 1, "seconds must be above 0"),
        (100, 10, 128, 1, "cc must be 0-127"),
        (100, 10, 1, 0, "channel must be 1-16"),
        (0.5, 1, 1, 1, "at least one message"),
    ],
)
def test_validate_ramp_rejects_bad_arguments(rate, seconds, cc, channel, message):
    with pytest.raises(ValueError, match=message):
        h9_latency.validate_ramp(rate, seconds, cc, channel)


def test_validate_ramp_accepts_the_defaults_used_in_the_ticket():
    h9_latency.validate_ramp(rate=1000, seconds=10, cc=1, channel=1)


def test_validate_count_requires_at_least_one():
    with pytest.raises(ValueError, match="count must be at least 1"):
        h9_latency.validate_count(0)


def test_find_port_matches_by_substring_and_fails_clearly_when_missing():
    ports = ["Built-in Output", "MOTU micro lite"]

    assert h9_latency.find_port(ports, "micro lite", "output") == 1
    with pytest.raises(SystemExit, match="No MIDI output port matching 'H9'"):
        h9_latency.find_port(ports, "H9", "output")


def test_time_request_returns_milliseconds_when_the_reply_comes_back():
    elapsed = h9_latency.time_request(FakePort(reply=True), timeout=1.0)

    assert elapsed is not None
    assert elapsed >= 0.0


def test_time_request_returns_none_when_no_reply_comes_in_time():
    assert h9_latency.time_request(FakePort(reply=False), timeout=0.01) is None


def test_roundtrip_takes_one_sample_per_request():
    port = FakePort(reply=True)

    samples = h9_latency.roundtrip(port, count=3, gap=0.0)

    assert len(samples) == 3
    assert all(sample is not None for sample in samples)
    assert len(port.sent) == 3


def test_ramp_sends_the_sawtooth_on_the_chosen_channel_and_cc():
    port = FakePort(reply=False)

    result = h9_latency.ramp(port, rate=200, seconds=0.05, cc=7, channel=2)

    assert result["messages"] == 10
    assert port.sent == [[0xB1, 7, index] for index in range(10)]
    assert result["messages_back"] == 0
    assert result["send_lateness"]["worst_ms"] >= 0.0


def test_ramp_counts_messages_the_pedal_sends_back():
    port = FakePort(reply=True)

    result = h9_latency.ramp(port, rate=200, seconds=0.05, cc=1, channel=1)

    assert result["messages_back"] == 10


def test_save_writes_the_result_as_json_named_by_command(tmp_path: Path):
    result: dict[str, Any] = {"command": "roundtrip", "summary": {"sent": 1}}

    path = h9_latency.save(tmp_path / "captures", "roundtrip", result)

    assert path.parent == tmp_path / "captures"
    assert path.name.endswith("-latency-roundtrip.json")
    assert json.loads(path.read_text()) == result
