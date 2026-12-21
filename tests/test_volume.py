"""Tests for dB conversion and the volume_db form of set_track_volume."""

import json
import math
from unittest.mock import AsyncMock, patch

import pytest

from bitwig_mcp_server.mcp.tools import execute_tool
from bitwig_mcp_server.utils import volume
from tests.test_tools import _controller_with_messages

# Values 0..4; a stand-in for the calibrated table
FAKE_TABLE = ["-Inf dB", "-30.0 dB", "-12.1 dB", "0.0 dB", "+6.0 dB"]


@pytest.fixture
def fake_table(tmp_path):
    (tmp_path / "volume_db_128.json").write_text(json.dumps({"volume_str": FAKE_TABLE}))
    volume.load_volume_table.cache_clear()
    with patch.object(volume, "DATA_DIR", tmp_path):
        yield
    volume.load_volume_table.cache_clear()


@pytest.mark.parametrize(
    "text, db",
    [
        ("-6.0 dB", -6.0),
        ("+6.0 dB", 6.0),
        ("0.0 dB", 0.0),
        ("\u22126.0 dB", -6.0),
        ("-inf dB", -math.inf),
        ("-Inf dB", -math.inf),
        ("-\u221e", -math.inf),
    ],
)
def test_parse_volume_str(text, db):
    assert volume.parse_volume_str(text) == db


def test_parse_volume_str_rejects_other_text():
    with pytest.raises(ValueError, match="Unrecognised volume text"):
        volume.parse_volume_str("50 %")


@pytest.mark.parametrize(
    "db, value",
    [(-math.inf, 0), (-200, 1), (-12, 2), (-1, 3), (6.0, 4)],
)
def test_db_to_value(fake_table, db, value):
    assert volume.db_to_value(db) == value


def test_db_to_value_refuses_above_maximum(fake_table):
    with pytest.raises(ValueError, match="maximum of 6.0 dB"):
        volume.db_to_value(6.1)


def test_missing_calibration_is_explained():
    with pytest.raises(ValueError, match="calibrate_volume"):
        volume.load_volume_table(999)


def test_saved_table_round_trips():
    volume.load_volume_table.cache_clear()
    table = volume.load_volume_table()

    assert len(table) == 128
    assert list(table) == sorted(table)
    assert table[0] == -math.inf
    for db in table:
        assert table[volume.db_to_value(db)] == db


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked, value, shown, expected",
    [
        (-12, 2, "-12.1 dB", "Track 1 volume -12.1 dB (asked for -12.0)"),
        ("-inf", 0, "-Inf dB", "Track 1 volume -inf dB (asked for -inf)"),
    ],
)
async def test_set_track_volume_db(fake_table, asked, value, shown, expected):
    controller = _controller_with_messages({"/track/1/volumeStr": shown})

    result = await execute_tool(
        controller, "set_track_volume", {"track_index": 1, "volume_db": asked}
    )

    controller.client.set_track_volume.assert_called_once_with(1, value)
    assert result[0].text == expected


@pytest.mark.asyncio
async def test_set_track_volume_db_unconfirmed(fake_table):
    controller = _controller_with_messages({"/track/1/volumeStr": "0.0 dB"})
    controller.server.wait_until.return_value = False

    with patch("bitwig_mcp_server.mcp.tools.asyncio.sleep", AsyncMock()):
        result = await execute_tool(
            controller, "set_track_volume", {"track_index": 1, "volume_db": -12}
        )

    assert "did not confirm" in result[0].text
    assert "Bitwig last reported 0.0 dB" in result[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, message",
    [
        ({}, "exactly one"),
        ({"volume": 64, "volume_db": 0}, "exactly one"),
        ({"volume_db": "-6"}, "number or"),
        ({"volume_db": True}, "number or"),
        ({"volume_db": 12}, "maximum"),
    ],
)
async def test_set_track_volume_db_invalid(fake_table, arguments, message):
    controller = _controller_with_messages({})

    result = await execute_tool(
        controller, "set_track_volume", {"track_index": 1, **arguments}
    )

    assert result[0].text.startswith("Error:")
    assert message in result[0].text
    controller.client.set_track_volume.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["list_tracks", "get_track_info"])
async def test_track_reads_show_db(tool):
    controller = _controller_with_messages(
        {
            "/track/1/name": "Drums",
            "/track/1/volume": 69,
            "/track/1/volumeStr": "-6.0 dB",
        }
    )

    result = await execute_tool(controller, tool, {"track_index": 1})

    assert "Volume: 69 (-6.0 dB)" in result[0].text


@pytest.mark.asyncio
async def test_set_track_volume_db_does_not_refresh_when_bitwig_pushes(fake_table):
    """A refresh would delay the pushed value, so none is sent if it arrives."""
    messages = {"/track/1/volumeStr": "0.0 dB"}
    controller = _controller_with_messages(messages)

    def push_arrives(condition, timeout):
        messages["/track/1/volumeStr"] = "-12.1 dB"
        return condition()

    controller.server.wait_until.side_effect = push_arrives

    result = await execute_tool(
        controller, "set_track_volume", {"track_index": 1, "volume_db": -12}
    )

    assert result[0].text == "Track 1 volume -12.1 dB (asked for -12.0)"
    controller.client.refresh.assert_not_called()
