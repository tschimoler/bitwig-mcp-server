"""Pan conversions between -100..+100 (0 centre) and DrivenByMoss's 0..127 (64 centre)."""

from unittest.mock import MagicMock

import pytest

from bitwig_mcp_server.mcp.resources import _read_track_resource, _read_tracks_resource
from bitwig_mcp_server.utils.pan import (
    pan_reached,
    pan_text,
    pan_to_value,
    pan_with_raw_text,
    value_to_pan,
)

# A pan, and the 0..127 value DrivenByMoss uses for it
PAN_VALUES = [(-100, 0), (-30, 45), (0, 64), (25, 80), (100, 127)]


@pytest.mark.parametrize("pan, value", PAN_VALUES)
def test_pan_to_value(pan, value):
    assert pan_to_value(pan) == value


@pytest.mark.parametrize("pan, value", PAN_VALUES)
def test_value_to_pan_round_trips(pan, value):
    assert value_to_pan(value) == pan
    assert pan_to_value(value_to_pan(value)) == value


@pytest.mark.parametrize(
    "pan, text",
    [(-100, "L100"), (-30, "L30"), (0, "centre"), (25, "R25"), (100, "R100")],
)
def test_pan_text(pan, text):
    assert pan_text(pan) == text


@pytest.mark.parametrize(
    "value, text",
    [
        (0, "L100 (0)"),
        (45, "L30 (45)"),
        (64, "centre (64)"),
        (64.0, "centre (64)"),
        (80, "R25 (80)"),
        (127, "R100 (127)"),
    ],
)
def test_pan_with_raw_text(value, text):
    assert pan_with_raw_text(value) == text


def test_pan_with_raw_text_passes_odd_values_through():
    assert pan_with_raw_text(None) == "None"
    assert pan_with_raw_text("n/a") == "n/a"


@pytest.mark.parametrize(
    "reported, reached",
    [(80, True), (79, True), (81, True), (82, False), (None, False), (True, False)],
)
def test_pan_reached_allows_one_step(reported, reached):
    assert pan_reached(reported, 80) is reached


def test_read_tracks_resource_shows_pan_with_raw_value():
    controller = MagicMock()
    values = {"/track/1/name": "Keys", "/track/1/pan": 80, "/track/1/volume": 101}
    controller.server.get_message.side_effect = values.get

    text = _read_tracks_resource(controller, bank_size=1)

    assert "  Pan: R25 (80)" in text


def test_read_track_resource_shows_pan_with_raw_value():
    controller = MagicMock()
    values = {"/track/1/name": "Keys", "/track/1/pan": 45}
    controller.server.get_message.side_effect = values.get

    text = _read_track_resource(controller, 1)

    assert "Pan: L30 (45)" in text
