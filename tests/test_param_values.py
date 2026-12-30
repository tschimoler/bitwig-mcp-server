"""Tests for reading the value strings Bitwig shows for device parameters."""

import math

import pytest

from bitwig_mcp_server.utils.param_values import (
    Reading,
    distance,
    is_steady,
    parse_reading,
)


@pytest.mark.parametrize(
    "text, value, unit",
    [
        ("-18 dB", -18.0, "dB"),
        ("-18.0 dB", -18.0, "dB"),
        ("10 ms", 10.0, "ms"),
        ("1 s", 1000.0, "ms"),
        ("2 kHz", 2000.0, "Hz"),
        ("440 Hz", 440.0, "Hz"),
        ("50 %", 50.0, "%"),
        ("4.00:1", 4.0, ":1"),
        ("4:1", 4.0, ":1"),
        ("10 st", 10.0, "st"),
        ("-5 ct", -5.0, "ct"),
        ("0.50", 0.5, ""),
        ("  7  ", 7.0, ""),
    ],
)
def test_numbers_with_units_are_read_in_canonical_units(text, value, unit):
    assert parse_reading(text) == Reading(value, unit)


def test_infinite_ends_are_read():
    assert parse_reading("Infinity:1") == Reading(math.inf, ":1")
    assert parse_reading("-inf dB") == Reading(-math.inf, "dB")


@pytest.mark.parametrize("text", ["On", "Off", "Low Pass", "", "?", "1,5 dB", "10 sec"])
def test_text_without_a_number_is_not_a_reading(text):
    assert parse_reading(text) is None


def test_distance_treats_equal_infinities_as_the_same():
    assert distance(math.inf, math.inf) == 0.0
    assert distance(-18.0, -18.5) == pytest.approx(0.5)
    assert distance(math.inf, 5.0) == math.inf


def test_is_steady_accepts_rising_and_flat_runs():
    assert is_steady([0, 1, 1, 2], rising=True)
    assert is_steady([3, 2, 2, 0], rising=False)


def test_is_steady_refuses_a_run_that_turns_back():
    assert not is_steady([0, 31, 15, 51], rising=True)
    assert not is_steady([0, 1, 2], rising=False)
