"""
Tests for the Bitwig MCP Server tools module.
"""

import threading
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from bitwig_mcp_server.mcp.resources import _read_tracks_resource
from bitwig_mcp_server.mcp.tools import execute_tool, get_bitwig_tools
from bitwig_mcp_server.osc.server import BitwigOSCServer
from bitwig_mcp_server.settings import Settings


def test_get_bitwig_tools():
    """Test that get_bitwig_tools returns the expected tools."""
    tools = get_bitwig_tools()

    # Get all tool names
    tool_names = {tool.name for tool in tools}

    # Check that we have the expected transport and device tools
    expected_core_names = {
        # Basic transport and track tools
        "transport_play",
        "transport_stop",
        "transport_record",
        "transport_repeat",
        "set_tempo",
        "set_track_volume",
        "set_track_send_volume",
        "set_track_send_enabled",
        "set_track_pan",
        "toggle_track_mute",
        "set_track_record_arm",
        "set_track_solo",
        "select_track",
        "delete_track",
        "duplicate_track",
        "rename_track",
        "add_track",
        "new_project",
        "run_action",
        "activate_track",
        "deactivate_track",
        "list_tracks",
        "get_track_info",
        "check_levels",
        "list_fx_tracks",
        "set_fx_track_volume",
        "toggle_fx_track_mute",
        "set_track_record_quantization",
        "set_launcher_post_recording_action",
        "set_launcher_default_quantization",
        "setup_live_loop_track",
        "next_live_loop_take",
        "set_device_parameter",
        # Device tools
        "get_selected_device",
        "list_device_chain",
        "toggle_device_bypass",
        "select_device_sibling",
        "navigate_device",
        "enter_device_layer",
        "exit_device_layer",
        "toggle_device_window",
        "remove_device",
        "duplicate_device",
        "select_parameter_page",
        "set_device_parameter_by_name",
        "reset_device_parameter",
        "next_device_page",
        "previous_device_page",
        "insert_device",
        "load_preset",
        # H9 (no Bitwig needed)
        "h9_status",
        "h9_list_presets",
        "h9_select_preset",
        "h9_set_parameter",
        # Recipes
        "list_recipes",
        "apply_recipe",
        "apply_session",
    }

    # Check that we have browser-related tools
    expected_browser_names = {
        # Basic browser tools
        "browse_insert_device",
        "browse_device_presets",
        "commit_browser_selection",
        "cancel_browser",
        "navigate_browser_tab",
        "navigate_browser_filter",
        "reset_browser_filter",
        "navigate_browser_result",
        # Browser workflow tools
        "preset_browser_workflow",
        # Browser content tools
        "search_device_browser",
        "recommend_devices",
        "get_device_categories",
        "search_device_index",
        "get_browser_state",
    }

    # Verify that all expected tools are present
    for tool_name in expected_core_names:
        assert tool_name in tool_names, f"Missing core tool: {tool_name}"

    for tool_name in expected_browser_names:
        assert tool_name in tool_names, f"Missing browser tool: {tool_name}"

    # Check schema structure
    for tool in tools:
        assert hasattr(tool, "inputSchema")
        assert isinstance(tool.inputSchema, dict)
        assert "type" in tool.inputSchema
        assert tool.inputSchema["type"] == "object"


@pytest.mark.asyncio
async def test_execute_tool_set_tempo():
    """Test execute_tool with set_tempo tool."""
    # Create mock controller
    controller = MagicMock()
    controller.client = MagicMock()

    # Execute the tool
    result = await execute_tool(controller, "set_tempo", {"bpm": 120})

    # Check that the expected client method was called with correct arguments
    controller.client.set_tempo.assert_called_once_with(120)

    # Check the result
    assert len(result) == 1
    assert result[0].type == "text"
    assert "120 BPM" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_set_tempo_missing_arg():
    """Test execute_tool with set_tempo tool and missing argument."""
    # Create mock controller
    controller = MagicMock()

    # Execute the tool with missing argument
    result = await execute_tool(controller, "set_tempo", {})

    # Check that the result indicates an error
    assert len(result) == 1
    assert result[0].type == "text"
    assert "Error" in result[0].text
    assert "Missing required argument: bpm" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_set_track_volume():
    """Test execute_tool with set_track_volume tool."""
    # Create mock controller
    controller = MagicMock()
    controller.client = MagicMock()

    # Execute the tool
    result = await execute_tool(
        controller, "set_track_volume", {"track_index": 1, "volume": 64}
    )

    # Check that the expected client method was called with correct arguments
    controller.client.set_track_volume.assert_called_once_with(1, 64)

    # Check the result
    assert len(result) == 1
    assert result[0].type == "text"
    assert "Track 1 volume set to 64" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_transport_repeat():
    """Test execute_tool with transport_repeat tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    # Toggle (no state provided)
    result = await execute_tool(controller, "transport_repeat", {})
    controller.client.repeat.assert_called_with(None)
    assert result[0].text == "Repeat toggled"

    # Explicit enable
    result = await execute_tool(controller, "transport_repeat", {"state": True})
    controller.client.repeat.assert_called_with(True)
    assert result[0].text == "Repeat enabled"

    # Explicit disable
    result = await execute_tool(controller, "transport_repeat", {"state": False})
    controller.client.repeat.assert_called_with(False)
    assert result[0].text == "Repeat disabled"

    # Invalid state type
    result = await execute_tool(controller, "transport_repeat", {"state": "yes"})
    assert "Error" in result[0].text
    assert "Invalid state" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_set_track_send_volume():
    """Test execute_tool with set_track_send_volume tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(
        controller,
        "set_track_send_volume",
        {"track_index": 1, "send_index": 2, "volume": 100},
    )
    controller.client.set_track_send_volume.assert_called_once_with(1, 2, 100)
    assert "Track 1 send 2 volume set to 100" in result[0].text

    # Missing arguments
    result = await execute_tool(controller, "set_track_send_volume", {})
    assert "Error" in result[0].text
    assert "Missing required arguments" in result[0].text

    # Invalid track_index
    result = await execute_tool(
        controller,
        "set_track_send_volume",
        {"track_index": 0, "send_index": 1, "volume": 64},
    )
    assert "Invalid track_index" in result[0].text

    # Invalid send_index
    result = await execute_tool(
        controller,
        "set_track_send_volume",
        {"track_index": 1, "send_index": 0, "volume": 64},
    )
    assert "Invalid send_index" in result[0].text

    # Invalid volume
    result = await execute_tool(
        controller,
        "set_track_send_volume",
        {"track_index": 1, "send_index": 1, "volume": 200},
    )
    assert "Invalid volume" in result[0].text


def _send_controller(current, toggles=True):
    """A controller with one send that flips when toggled, as DrivenByMoss does."""
    address = "/track/1/send/2/activated"
    state = {} if current is None else {address: current}
    controller = _controller_with_messages(state)
    if toggles:
        controller.client.toggle_track_send_enabled.side_effect = (
            lambda track, send: state.update({address: int(not state[address])})
        )
    return controller


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "current, enabled, toggles",
    [(0, True, 1), (1, True, 0), (1, False, 1), (0, False, 0)],
)
async def test_execute_tool_set_track_send_enabled(current, enabled, toggles):
    """The send is toggled only when its state differs from the one asked for."""
    controller = _send_controller(current)

    result = await execute_tool(
        controller,
        "set_track_send_enabled",
        {"track_index": 1, "send_index": 2, "enabled": enabled},
    )

    assert controller.client.toggle_track_send_enabled.call_count == toggles
    state = "enabled" if enabled else "disabled"
    assert result[0].text == f"Track 1 send 2 {state}"
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
async def test_execute_tool_set_track_send_enabled_unconfirmed():
    controller = _send_controller(0, toggles=False)

    result = await execute_tool(
        controller,
        "set_track_send_enabled",
        {"track_index": 1, "send_index": 2, "enabled": True},
    )

    # One toggle only: a second would undo the first if it was merely late
    controller.client.toggle_track_send_enabled.assert_called_once_with(1, 2)
    assert "send 2 enabled sent, but Bitwig did not confirm" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_set_track_send_enabled_unknown_state():
    controller = _send_controller(None)

    result = await execute_tool(
        controller,
        "set_track_send_enabled",
        {"track_index": 1, "send_index": 2, "enabled": True},
    )

    controller.client.toggle_track_send_enabled.assert_not_called()
    assert "was not changed" in result[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, error",
    [
        ({}, "Missing required arguments"),
        ({"track_index": 1, "send_index": 1, "enabled": "yes"}, "Invalid enabled"),
    ],
)
async def test_execute_tool_set_track_send_enabled_invalid(arguments, error):
    controller = _controller_with_messages({})

    result = await execute_tool(controller, "set_track_send_enabled", arguments)

    assert error in result[0].text
    assert not controller.client.method_calls


@pytest.mark.asyncio
async def test_execute_tool_set_track_record_arm():
    """Test execute_tool with set_track_record_arm tool."""
    state = {"/track/1/recarm": 0}
    controller = _controller_with_messages(state)
    controller.client.set_track_record_arm.side_effect = lambda i, on: state.update(
        {f"/track/{i}/recarm": int(on)}
    )

    result = await execute_tool(
        controller, "set_track_record_arm", {"track_index": 1, "armed": True}
    )
    controller.client.set_track_record_arm.assert_called_once_with(1, True)
    assert "Track 1 record armed" in result[0].text

    result = await execute_tool(
        controller, "set_track_record_arm", {"track_index": 1, "armed": False}
    )
    assert "Track 1 record disarmed" in result[0].text

    # Missing arguments
    result = await execute_tool(controller, "set_track_record_arm", {})
    assert "Missing required arguments" in result[0].text

    # Invalid track_index
    result = await execute_tool(
        controller, "set_track_record_arm", {"track_index": 0, "armed": True}
    )
    assert "Invalid track_index" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_set_track_solo():
    """Test execute_tool with set_track_solo tool."""
    state = {"/track/1/solo": 0}
    controller = _controller_with_messages(state)
    controller.client.set_track_solo.side_effect = lambda i, on: state.update(
        {f"/track/{i}/solo": int(on)}
    )

    result = await execute_tool(
        controller, "set_track_solo", {"track_index": 1, "solo": True}
    )
    controller.client.set_track_solo.assert_called_once_with(1, True)
    assert "Track 1 solo enabled" in result[0].text

    result = await execute_tool(
        controller, "set_track_solo", {"track_index": 1, "solo": False}
    )
    assert "Track 1 solo disabled" in result[0].text

    # Missing arguments
    result = await execute_tool(controller, "set_track_solo", {})
    assert "Missing required arguments" in result[0].text

    # Invalid track_index
    result = await execute_tool(
        controller, "set_track_solo", {"track_index": 0, "solo": True}
    )
    assert "Invalid track_index" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_select_track_that_does_not_move():
    controller = _controller_with_messages(
        {
            "/track/1/selected": 0,
            "/track/1/activated": 1,
            "/track/selected/name": "Chompi FX",
        }
    )

    result = await execute_tool(controller, "select_track", {"track_index": 1})

    controller.client.select_track.assert_called_once_with(1)
    assert "Track 1 was not selected: Bitwig did not confirm" in result[0].text
    assert "The selection is on Chompi FX." in result[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("set_track_volume", {"track_index": 7, "volume": 0.5}),
        ("set_track_send_volume", {"track_index": 7, "send_index": 1, "volume": 0.5}),
        (
            "set_track_send_enabled",
            {"track_index": 7, "send_index": 1, "enabled": True},
        ),
        ("set_track_pan", {"track_index": 7, "pan": 0}),
        ("toggle_track_mute", {"track_index": 7}),
        ("set_track_record_arm", {"track_index": 7, "armed": True}),
        ("set_track_solo", {"track_index": 7, "solo": True}),
        ("select_track", {"track_index": 7}),
        ("duplicate_track", {"track_index": 7}),
        ("rename_track", {"track_index": 7, "name": "Pad"}),
        ("set_track_record_quantization", {"track_index": 7, "quantization": "off"}),
        ("setup_live_loop_track", {"track_index": 7}),
        ("next_live_loop_take", {"current_track_index": 7}),
    ],
)
async def test_writes_to_inactive_track_are_refused_and_nothing_sent(tool, arguments):
    """Bitwig ignores a write to a deactivated track but reports it done."""
    controller = _controller_with_messages(
        {"/track/7/activated": 0, "/track/7/name": "NUSS"}
    )

    result = await execute_tool(controller, tool, arguments)

    assert result[0].text == (
        'Track 7 "NUSS" is deactivated, so Bitwig would ignore this. '
        "Activate it first (activate_track, or apply_recipe)."
    )
    assert controller.client.method_calls == []


@pytest.mark.asyncio
async def test_write_to_inactive_track_without_name_still_warns():
    controller = _controller_with_messages({"/track/7/activated": 0})

    result = await execute_tool(controller, "toggle_track_mute", {"track_index": 7})

    assert result[0].text.startswith("Track 7 is deactivated")
    controller.client.toggle_track_mute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("activated", [1, None])
async def test_write_to_active_or_unreported_track_is_sent(activated):
    """Only a track Bitwig reports deactivated is refused."""
    messages = {"/track/7/activated": activated} if activated is not None else {}
    controller = _controller_with_messages(messages)

    result = await execute_tool(controller, "toggle_track_mute", {"track_index": 7})

    controller.client.toggle_track_mute.assert_called_once_with(7)
    assert result[0].text == "Track 7 mute toggled"


@pytest.mark.asyncio
async def test_invalid_track_index_is_still_reported_as_invalid():
    controller = _controller_with_messages({})

    result = await execute_tool(controller, "toggle_track_mute", {"track_index": 0})

    assert "Invalid track_index" in result[0].text


def test_track_writes_say_they_are_refused_when_deactivated():
    tools = {tool.name: tool for tool in get_bitwig_tools()}

    assert "nothing sent" in tools["set_track_volume"].description
    assert "nothing sent" in tools["select_track"].description
    assert "nothing sent" not in tools["activate_track"].description
    assert "nothing sent" not in tools["delete_track"].description
    assert "can't be confirmed" not in tools["activate_track"].description
    assert "can't be confirmed" not in tools["deactivate_track"].description


@pytest.mark.asyncio
async def test_execute_tool_select_track():
    """Test execute_tool with select_track tool."""
    state = {"/track/3/selected": 0}
    controller = _controller_with_messages(state)
    controller.client.select_track.side_effect = lambda i: state.update(
        {f"/track/{i}/selected": 1}
    )

    result = await execute_tool(controller, "select_track", {"track_index": 3})
    controller.client.select_track.assert_called_once_with(3)
    assert "Track 3 selected" in result[0].text

    result = await execute_tool(controller, "select_track", {})
    assert "Missing required argument" in result[0].text

    result = await execute_tool(controller, "select_track", {"track_index": 0})
    assert "Invalid track_index" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_delete_track_validates_arguments():
    """delete_track needs the index and the exact name, and sends nothing without them."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(controller, "delete_track", {})
    assert "Missing required argument" in result[0].text

    result = await execute_tool(controller, "delete_track", {"track_index": 2})
    assert "Missing required argument: expected_name" in result[0].text

    result = await execute_tool(
        controller, "delete_track", {"track_index": 2, "expected_name": "  "}
    )
    assert "Invalid expected_name" in result[0].text

    result = await execute_tool(
        controller, "delete_track", {"track_index": 0, "expected_name": "Drums"}
    )
    assert "Invalid track_index" in result[0].text

    controller.client.delete_track.assert_not_called()


@pytest.mark.asyncio
async def test_execute_tool_duplicate_track():
    """Test execute_tool with duplicate_track tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(controller, "duplicate_track", {})
    assert "Missing required argument" in result[0].text

    result = await execute_tool(controller, "duplicate_track", {"track_index": 0})
    assert "Invalid track_index" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_rename_track():
    """Test execute_tool with rename_track tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(
        controller, "rename_track", {"track_index": 1, "name": "Bass"}
    )
    controller.client.rename_track.assert_called_once_with(1, "Bass")
    assert "Track 1 renamed to Bass" in result[0].text

    # Missing arguments
    result = await execute_tool(controller, "rename_track", {})
    assert "Missing required arguments" in result[0].text

    # Invalid name
    result = await execute_tool(
        controller, "rename_track", {"track_index": 1, "name": "   "}
    )
    assert "Invalid name" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_add_track():
    """Test execute_tool with add_track tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    for track_type in ("instrument", "audio", "effect"):
        controller.client.add_track.reset_mock()
        result = await execute_tool(controller, "add_track", {"track_type": track_type})
        controller.client.add_track.assert_called_once_with(track_type)
        assert f"Added {track_type} track" in result[0].text

    # Missing argument
    result = await execute_tool(controller, "add_track", {})
    assert "Missing required argument" in result[0].text

    # Invalid track_type
    result = await execute_tool(controller, "add_track", {"track_type": "bogus"})
    assert "Invalid track_type" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_set_track_record_quantization():
    """Test execute_tool with set_track_record_quantization tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(
        controller,
        "set_track_record_quantization",
        {"track_index": 1, "quantization": "off"},
    )
    controller.client.set_track_record_quantization.assert_called_once_with(1, "off")
    assert "Record quantization set to off" in result[0].text

    # Missing arguments
    result = await execute_tool(controller, "set_track_record_quantization", {})
    assert "Missing required arguments" in result[0].text

    # Invalid track_index
    result = await execute_tool(
        controller,
        "set_track_record_quantization",
        {"track_index": 0, "quantization": "off"},
    )
    assert "Invalid track_index" in result[0].text

    # Invalid quantization
    result = await execute_tool(
        controller,
        "set_track_record_quantization",
        {"track_index": 1, "quantization": "1/3"},
    )
    assert "Invalid quantization" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_set_launcher_post_recording_action():
    """Test execute_tool with set_launcher_post_recording_action tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(
        controller,
        "set_launcher_post_recording_action",
        {"action": "play_recorded"},
    )
    controller.client.set_launcher_post_recording_action.assert_called_once_with(
        "play_recorded"
    )
    assert "Post-recording action set to play_recorded" in result[0].text

    result = await execute_tool(controller, "set_launcher_post_recording_action", {})
    assert "Missing required argument" in result[0].text

    result = await execute_tool(
        controller, "set_launcher_post_recording_action", {"action": "bogus"}
    )
    assert "Invalid action" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_set_launcher_default_quantization():
    """Test execute_tool with set_launcher_default_quantization tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(
        controller, "set_launcher_default_quantization", {"quantization": "none"}
    )
    controller.client.set_launcher_default_quantization.assert_called_once_with("none")
    assert "Launch quantization set to none" in result[0].text

    result = await execute_tool(controller, "set_launcher_default_quantization", {})
    assert "Missing required argument" in result[0].text

    result = await execute_tool(
        controller, "set_launcher_default_quantization", {"quantization": "bogus"}
    )
    assert "Invalid quantization" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_setup_live_loop_track():
    """Test execute_tool with setup_live_loop_track tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(controller, "setup_live_loop_track", {"track_index": 3})

    controller.client.set_track_record_quantization.assert_called_once_with(3, "off")
    controller.client.set_launcher_post_recording_action.assert_called_once_with(
        "play_recorded"
    )
    controller.client.set_launcher_default_quantization.assert_called_once_with("none")
    controller.client.set_track_record_arm.assert_called_once_with(3, True)
    assert "Track 3 configured for live looping and armed" in result[0].text

    # Custom launch quantization
    controller.client.set_launcher_default_quantization.reset_mock()
    result = await execute_tool(
        controller,
        "setup_live_loop_track",
        {"track_index": 1, "launch_quantization": "1/4"},
    )
    controller.client.set_launcher_default_quantization.assert_called_once_with("1/4")

    # Missing argument
    result = await execute_tool(controller, "setup_live_loop_track", {})
    assert "Missing required argument" in result[0].text

    # Invalid track_index
    result = await execute_tool(controller, "setup_live_loop_track", {"track_index": 0})
    assert "Invalid track_index" in result[0].text

    # Invalid launch_quantization
    result = await execute_tool(
        controller,
        "setup_live_loop_track",
        {"track_index": 1, "launch_quantization": "bogus"},
    )
    assert "Invalid launch_quantization" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_next_live_loop_take():
    """Test execute_tool with next_live_loop_take tool."""
    controller = MagicMock()
    controller.client = MagicMock()

    result = await execute_tool(
        controller, "next_live_loop_take", {"current_track_index": 2}
    )

    controller.client.duplicate_track.assert_called_once_with(2)
    controller.client.select_track.assert_called_once_with(3)
    controller.client.set_track_record_arm.assert_any_call(3, True)
    controller.client.set_track_record_arm.assert_any_call(2, False)
    assert controller.client.set_track_record_arm.call_count == 2
    assert "New loop take armed on track 3" in result[0].text
    assert "duplicated from track 2" in result[0].text

    # disarm_previous=False should only arm the new track
    controller.client.set_track_record_arm.reset_mock()
    result = await execute_tool(
        controller,
        "next_live_loop_take",
        {"current_track_index": 2, "disarm_previous": False},
    )
    controller.client.set_track_record_arm.assert_called_once_with(3, True)

    # Missing argument
    result = await execute_tool(controller, "next_live_loop_take", {})
    assert "Missing required argument" in result[0].text

    # Invalid current_track_index
    result = await execute_tool(
        controller, "next_live_loop_take", {"current_track_index": 0}
    )
    assert "Invalid current_track_index" in result[0].text

    # Invalid disarm_previous type
    result = await execute_tool(
        controller,
        "next_live_loop_take",
        {"current_track_index": 1, "disarm_previous": "yes"},
    )
    assert "Invalid disarm_previous" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_invalid_arguments():
    """Test execute_tool with invalid arguments."""
    # Create mock controller
    controller = MagicMock()

    # Test cases for various invalid arguments
    test_cases = [
        (
            "set_track_volume",
            {"track_index": "not-a-number", "volume": 64},
            "Invalid track_index",
        ),
        (
            "set_track_volume",
            {"track_index": 0, "volume": 64},
            "must be a positive integer",
        ),
        ("set_track_volume", {"track_index": 1, "volume": 200}, "Invalid volume"),
        (
            "set_track_volume",
            {"track_index": 1, "volume": 129},
            "must be between 0 and 127",
        ),
        ("set_device_parameter", {"param_index": 1, "value": -10}, "Invalid value"),
        (
            "set_device_parameter",
            {"param_index": 1, "value": 129},
            "must be between 0 and 127",
        ),
    ]

    for tool_name, args, expected_error in test_cases:
        result = await execute_tool(controller, tool_name, args)

        # Check that the result indicates the expected error
        assert len(result) == 1
        assert result[0].type == "text"
        assert "Error" in result[0].text
        assert expected_error in result[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, arguments, method, sent, shown",
    [
        (
            "set_track_volume",
            {"track_index": 1, "volume": 128},
            "set_track_volume",
            (1, 127),
            "Track 1 volume set to 127",
        ),
        (
            "set_track_send_volume",
            {"track_index": 1, "send_index": 2, "volume": 128},
            "set_track_send_volume",
            (1, 2, 127),
            "Track 1 send 2 volume set to 127",
        ),
    ],
)
async def test_execute_tool_clamps_128_to_127(
    tool_name, arguments, method, sent, shown
):
    """DrivenByMoss reads 128 as 127, so 128 is clamped and the reply says 127."""
    controller = MagicMock()

    result = await execute_tool(controller, tool_name, arguments)

    getattr(controller.client, method).assert_called_once_with(*sent)
    assert result[0].text == shown


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, arguments",
    [
        ("set_track_volume", {"track_index": 1, "volume": 129}),
        ("set_track_send_volume", {"track_index": 1, "send_index": 1, "volume": 129}),
        ("set_device_parameter", {"param_index": 1, "value": 129}),
    ],
)
async def test_execute_tool_refuses_above_128(tool_name, arguments):
    """Above 128 is refused, not clamped, and nothing is sent to Bitwig."""
    controller = MagicMock()

    result = await execute_tool(controller, tool_name, arguments)

    assert result[0].text.startswith("Error:")
    assert "must be between 0 and 127" in result[0].text
    assert not controller.client.method_calls


@pytest.mark.asyncio
async def test_execute_tool_unknown():
    """Test execute_tool with unknown tool."""
    # Create mock controller
    controller = MagicMock()

    # Execute with unknown tool name
    result = await execute_tool(controller, "unknown_tool", {})

    # Check that the result indicates the expected error
    assert len(result) == 1
    assert result[0].type == "text"
    assert "Error" in result[0].text
    assert "Unknown tool" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_select_device_sibling_invalid_arg():
    """Test execute_tool with select_device_sibling tool and invalid arguments."""
    # Create a mock controller
    controller = MagicMock()

    # Test missing required argument
    result = await execute_tool(controller, "select_device_sibling", {})
    assert "Missing required argument" in result[0].text

    # Test invalid argument value
    result = await execute_tool(
        controller, "select_device_sibling", {"sibling_index": 0}
    )
    assert "Invalid sibling_index" in result[0].text

    result = await execute_tool(
        controller, "select_device_sibling", {"sibling_index": 9}
    )
    assert "Invalid sibling_index" in result[0].text


# Browser tool tests


def _browser_controller(responds=True):
    """A closed browser that opens and closes as told, unless it doesn't respond."""
    state = {"/browser/isActive": 0}
    controller = _controller_with_messages(state)
    if responds:

        def set_open(is_open):
            return lambda *_: state.update({"/browser/isActive": is_open})

        controller.client.browse_for_device.side_effect = set_open(1)
        controller.client.browse_for_preset.side_effect = set_open(1)
        controller.client.cancel_browser.side_effect = set_open(0)
    return controller, state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, is_open, command",
    [
        ("browse_insert_device", 0, "open"),
        ("browse_device_presets", 0, "open"),
        ("cancel_browser", 1, "cancel"),
    ],
)
async def test_browser_write_not_confirmed(tool, is_open, command):
    controller, state = _browser_controller(responds=False)
    state["/browser/isActive"] = is_open

    result = await execute_tool(controller, tool, {})

    assert f"Browser {command} sent, but Bitwig did not confirm" in result[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["browse_insert_device", "browse_device_presets"])
async def test_browse_when_already_open(tool):
    controller, state = _browser_controller()
    state["/browser/isActive"] = 1

    result = await execute_tool(controller, tool, {})

    assert "already open" in result[0].text
    assert not controller.client.method_calls


_BROWSER_DATA = {
    "/browser/filter/1/exists": 1,
    "/browser/filter/1/name": "Category",
    "/browser/filter/1/item/1/exists": 1,
    "/browser/filter/1/item/1/name": "Instruments",
    "/browser/filter/1/item/1/isSelected": 1,
    "/browser/result/1/exists": 1,
    "/browser/result/1/name": "Grandmother",
}


def _browser_seeding_controller(*, device=True, data_on_refresh=True):
    """A browser that opens and closes, with a refresh that may bring browser data."""
    controller, state = _browser_controller()
    state["/device/exists"] = int(device)
    controller.client.refresh.side_effect = lambda: state.update(
        _BROWSER_DATA if data_on_refresh else {}
    )
    return controller, state


@pytest.mark.asyncio
async def test_browser_open_seeds_an_empty_cache_once():
    """A browser opened with no data seeds once, and a later open seeds nothing."""
    controller, _ = _browser_seeding_controller(data_on_refresh=False)

    await execute_tool(controller, "browse_insert_device", {})
    await execute_tool(controller, "cancel_browser", {})
    await execute_tool(controller, "browse_device_presets", {})

    controller.client.refresh.assert_called_once()


@pytest.mark.asyncio
async def test_browser_open_skips_seed_when_data_arrived():
    """Browser data already in the cache means nothing is refreshed."""
    controller, state = _browser_seeding_controller()
    state.update(_BROWSER_DATA)

    result = await execute_tool(controller, "browse_insert_device", {})

    controller.client.refresh.assert_not_called()
    assert "Browser opened to insert device after" in result[0].text
    assert not controller.server.browser_seeded


@pytest.mark.asyncio
async def test_browser_open_seeds_when_only_results_arrived():
    """Results that changed since the last session don't stop the seed for filters."""
    results_only = {k: v for k, v in _BROWSER_DATA.items() if "/result/" in k}
    controller, state = _browser_seeding_controller()
    state.update(results_only)

    await execute_tool(controller, "browse_insert_device", {})

    controller.client.refresh.assert_called_once()
    text = (await execute_tool(controller, "get_browser_state", {}))[0].text
    assert "1: Category: Instruments" in text
    controller.client.refresh.assert_called_once()


@pytest.mark.asyncio
async def test_browser_open_seeds_when_a_filter_has_no_name():
    """A filter that exists without its name is still missing data."""
    controller, state = _browser_seeding_controller()
    state.update(_BROWSER_DATA)
    del state["/browser/filter/1/name"]

    await execute_tool(controller, "browse_insert_device", {})

    controller.client.refresh.assert_called_once()


@pytest.mark.asyncio
async def test_browser_open_on_empty_track_says_so():
    """No browser data after the seed, and no device: the reply says why."""
    controller, _ = _browser_seeding_controller(device=False, data_on_refresh=False)

    result = await execute_tool(controller, "browse_insert_device", {})

    assert "Browser opened to insert device after" in result[0].text
    assert "sends no browser data when the track has no devices" in result[0].text
    assert "PRU-20" in result[0].text


@pytest.mark.asyncio
async def test_browser_open_with_device_but_no_data_has_no_note():
    """With a device on the track, missing data is not blamed on the track."""
    controller, _ = _browser_seeding_controller(device=True, data_on_refresh=False)

    result = await execute_tool(controller, "browse_device_presets", {})

    assert "has no devices" not in result[0].text


@pytest.mark.asyncio
async def test_browser_open_unsettled_seed_has_no_empty_track_note():
    """A seed that didn't settle can't show that the track is empty."""
    controller, _ = _browser_seeding_controller(device=False, data_on_refresh=False)
    controller.server.wait_for_quiet.return_value = False

    result = await execute_tool(controller, "browse_insert_device", {})

    assert "has no devices" not in result[0].text


@pytest.mark.asyncio
async def test_get_browser_state_seeds_open_browser_and_names_filters():
    """get_browser_state seeds an open browser once, then names filters and selections."""
    controller, state = _browser_seeding_controller()
    state["/browser/isActive"] = 1
    controller.client.refresh.side_effect = lambda: state.update(_BROWSER_DATA)

    result = await execute_tool(controller, "get_browser_state", {})

    controller.client.refresh.assert_called_once()
    assert "1: Category: Instruments" in result[0].text
    assert "Grandmother" in result[0].text

    await execute_tool(controller, "get_browser_state", {})
    controller.client.refresh.assert_called_once()


@pytest.mark.asyncio
async def test_get_browser_state_closed_does_not_seed():
    """A closed browser has nothing to seed."""
    controller, _ = _browser_seeding_controller()

    result = await execute_tool(controller, "get_browser_state", {})

    controller.client.refresh.assert_not_called()
    assert result[0].text == "Browser: closed"


@pytest.mark.asyncio
async def test_get_browser_state_open_empty_track_says_so():
    """get_browser_state gives the empty-track reason when the browser has no data."""
    controller, state = _browser_seeding_controller(device=False, data_on_refresh=False)
    state["/browser/isActive"] = 1

    result = await execute_tool(controller, "get_browser_state", {})

    assert "has no devices" in result[0].text


@pytest.mark.asyncio
async def test_browser_open_warm_cache_on_empty_track_says_so():
    """Cached data from earlier isn't live on a track with no devices, so the note shows."""
    controller, state = _browser_seeding_controller(device=False)
    state.update(_BROWSER_DATA)

    result = await execute_tool(controller, "browse_insert_device", {})

    controller.client.refresh.assert_not_called()
    assert "has no devices" in result[0].text


@pytest.mark.asyncio
async def test_get_browser_state_warm_empty_track_labels_cache():
    """On an empty track the cached filters and results are labelled as not live."""
    controller, state = _browser_seeding_controller(device=False)
    state.update(_BROWSER_DATA)
    state["/browser/isActive"] = 1

    text = (await execute_tool(controller, "get_browser_state", {}))[0].text

    assert "1: Category: Instruments" in text
    assert text.count("not live: cached from an earlier browser session") == 2
    assert "has no devices" in text


@pytest.mark.asyncio
async def test_get_browser_state_live_browser_has_no_label():
    """With a device on the track, the browser data is live and unlabelled."""
    controller, state = _browser_seeding_controller(device=True)
    state.update(_BROWSER_DATA)
    state["/browser/isActive"] = 1

    text = (await execute_tool(controller, "get_browser_state", {}))[0].text

    assert "not live" not in text
    assert "has no devices" not in text


@pytest.mark.asyncio
async def test_execute_tool_browse_insert_device():
    """Test execute_tool with browse_insert_device tool."""
    controller, state = _browser_controller()

    # Test with default position ("after")
    result = await execute_tool(controller, "browse_insert_device", {})
    controller.client.browse_for_device.assert_called_with("after")
    assert "Browser opened to insert device after" in result[0].text

    # Test with explicit position
    controller.client.browse_for_device.reset_mock()
    state["/browser/isActive"] = 0
    result = await execute_tool(
        controller, "browse_insert_device", {"position": "before"}
    )
    controller.client.browse_for_device.assert_called_with("before")
    assert "Browser opened to insert device before" in result[0].text

    # Test with invalid position - error is caught and returned as a text result
    result = await execute_tool(
        controller, "browse_insert_device", {"position": "invalid"}
    )
    assert "Error" in result[0].text
    assert "Invalid position" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_browse_device_presets():
    """Test execute_tool with browse_device_presets tool."""
    controller, _ = _browser_controller()

    # Execute the tool
    result = await execute_tool(controller, "browse_device_presets", {})

    # Check that the controller method was called
    controller.client.browse_for_preset.assert_called_once()

    # Check the result
    assert "Browser opened to browse device presets" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_browser_operations():
    """Test execute_tool with browser operation tools."""
    controller, state = _browser_controller()
    state["/browser/isActive"] = 1

    # Test commit_browser_selection
    controller.client.commit_browser_selection = MagicMock()
    result = await execute_tool(controller, "commit_browser_selection", {})
    controller.client.commit_browser_selection.assert_called_once()
    assert "Browser selection committed" in result[0].text

    # Test cancel_browser
    result = await execute_tool(controller, "cancel_browser", {})
    controller.client.cancel_browser.assert_called_once()
    assert "Browser session canceled" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_navigate_browser_tab():
    """Test execute_tool with navigate_browser_tab tool."""
    # Create a mock controller
    controller = MagicMock()
    controller.client.navigate_browser_tab = MagicMock()

    # Test navigate next
    result = await execute_tool(
        controller, "navigate_browser_tab", {"direction": "next"}
    )
    controller.client.navigate_browser_tab.assert_called_with("+")
    assert "Navigated to next browser tab" in result[0].text

    # Test navigate previous
    controller.client.navigate_browser_tab.reset_mock()
    result = await execute_tool(
        controller, "navigate_browser_tab", {"direction": "previous"}
    )
    controller.client.navigate_browser_tab.assert_called_with("-")
    assert "Navigated to previous browser tab" in result[0].text

    # Test missing direction
    result = await execute_tool(controller, "navigate_browser_tab", {})
    assert "Error" in result[0].text
    assert "Missing required argument" in result[0].text

    # Test invalid direction
    result = await execute_tool(
        controller, "navigate_browser_tab", {"direction": "invalid"}
    )
    assert "Error" in result[0].text
    assert "Invalid direction" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_navigate_browser_filter():
    """Test execute_tool with navigate_browser_filter tool."""
    # Create a mock controller
    controller = MagicMock()
    controller.client.navigate_browser_filter = MagicMock()

    # Test navigate next
    result = await execute_tool(
        controller, "navigate_browser_filter", {"filter_index": 1, "direction": "next"}
    )
    controller.client.navigate_browser_filter.assert_called_with(1, "+")
    assert "Navigated to next option in filter 1" in result[0].text

    # Test navigate previous
    controller.client.navigate_browser_filter.reset_mock()
    result = await execute_tool(
        controller,
        "navigate_browser_filter",
        {"filter_index": 2, "direction": "previous"},
    )
    controller.client.navigate_browser_filter.assert_called_with(2, "-")
    assert "Navigated to previous option in filter 2" in result[0].text

    # Test missing arguments
    result = await execute_tool(controller, "navigate_browser_filter", {})
    assert "Error" in result[0].text
    assert "Missing required arguments" in result[0].text

    # Test invalid filter_index
    result = await execute_tool(
        controller, "navigate_browser_filter", {"filter_index": 0, "direction": "next"}
    )
    assert "Error" in result[0].text
    assert "Invalid filter_index" in result[0].text

    # Test invalid direction
    result = await execute_tool(
        controller,
        "navigate_browser_filter",
        {"filter_index": 1, "direction": "invalid"},
    )
    assert "Error" in result[0].text
    assert "Invalid direction" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_reset_browser_filter():
    """Test execute_tool with reset_browser_filter tool."""
    # Create a mock controller
    controller = MagicMock()
    controller.client.reset_browser_filter = MagicMock()

    # Test reset filter
    result = await execute_tool(controller, "reset_browser_filter", {"filter_index": 1})
    controller.client.reset_browser_filter.assert_called_with(1)
    assert "Reset filter 1" in result[0].text

    # Test missing filter_index
    result = await execute_tool(controller, "reset_browser_filter", {})
    assert "Error" in result[0].text
    assert "Missing required argument" in result[0].text

    # Test invalid filter_index
    result = await execute_tool(controller, "reset_browser_filter", {"filter_index": 0})
    assert "Error" in result[0].text
    assert "Invalid filter_index" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_navigate_browser_result():
    """Test execute_tool with navigate_browser_result tool."""
    # Create a mock controller
    controller = MagicMock()
    controller.client.navigate_browser_result = MagicMock()

    # Test navigate next
    result = await execute_tool(
        controller, "navigate_browser_result", {"direction": "next"}
    )
    controller.client.navigate_browser_result.assert_called_with("+")
    assert "Navigated to next browser result" in result[0].text

    # Test navigate previous
    controller.client.navigate_browser_result.reset_mock()
    result = await execute_tool(
        controller, "navigate_browser_result", {"direction": "previous"}
    )
    controller.client.navigate_browser_result.assert_called_with("-")
    assert "Navigated to previous browser result" in result[0].text

    # Test missing direction
    result = await execute_tool(controller, "navigate_browser_result", {})
    assert "Error" in result[0].text
    assert "Missing required argument" in result[0].text

    # Test invalid direction
    result = await execute_tool(
        controller, "navigate_browser_result", {"direction": "invalid"}
    )
    assert "Error" in result[0].text
    assert "Invalid direction" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_preset_browser_workflow():
    """Test execute_tool with preset_browser_workflow tool."""
    # Create a mock controller
    controller = MagicMock()
    controller.client.browse_for_preset = MagicMock()
    controller.client.navigate_browser_filter = MagicMock()
    controller.client.navigate_browser_result = MagicMock()
    controller.client.commit_browser_selection = MagicMock()

    # Test with basic parameters
    result = await execute_tool(
        controller,
        "preset_browser_workflow",
        {
            "filter_navigations": [{"filter_index": 1, "steps": 2}],
            "result_navigations": 3,
        },
    )

    # Check that all required methods were called
    controller.client.browse_for_preset.assert_called_once()
    assert controller.client.navigate_browser_filter.call_count == 2
    assert controller.client.navigate_browser_result.call_count == 3
    controller.client.commit_browser_selection.assert_called_once()

    # Check the result
    assert "Preset browser workflow completed successfully" in result[0].text


def _controller_with_messages(messages):
    """Controller mock whose OSC server returns values from a dict."""
    controller = MagicMock()
    controller.client = MagicMock()
    controller.server.fx_bank_active = None
    controller.server.browser_seeded = False
    controller.server.get_message.side_effect = messages.get
    controller.server.wait_for_quiet.return_value = True
    controller.server.wait_until.return_value = True
    controller.server.wait_for_address.return_value = True
    controller.server.wait_for_value.side_effect = lambda address, predicate, _: (
        predicate(messages.get(address))
    )
    controller.server.received_since.return_value = False
    controller.server.recent_addresses.return_value = []
    return controller


@pytest.mark.asyncio
async def test_execute_tool_list_tracks():
    """list_tracks answers from the cache and lists only tracks that exist."""
    controller = _controller_with_messages(
        {
            "/track/1/exists": 1,
            "/track/1/name": "Drums",
            "/track/1/volume": 100,
            "/track/1/mute": 0,
            "/track/2/name": "Bass",
            "/track/2/solo": 1,
        }
    )

    result = await execute_tool(controller, "list_tracks", {})

    controller.client.refresh.assert_not_called()
    text = result[0].text
    assert "Track 1: Drums" in text
    assert "Volume: 100" in text
    assert "Mute: False" in text
    assert "Track 2: Bass" in text
    assert "Solo: True" in text
    assert "Track 3" not in text


@pytest.mark.asyncio
async def test_execute_tool_list_tracks_beyond_old_32_limit():
    """list_tracks reaches tracks past 32 in the default track bank."""
    controller = _controller_with_messages(
        {
            "/track/40/name": "Late Track",
            "/track/40/exists": 1,
        }
    )

    result = await execute_tool(controller, "list_tracks", {})

    assert "Track 40: Late Track" in result[0].text


@pytest.mark.asyncio
async def test_execute_tool_list_tracks_skips_deleted_track():
    """A track reported as non-existent is skipped even if its name is still cached."""
    controller = _controller_with_messages(
        {
            "/track/1/name": "Live Track",
            "/track/1/exists": 1,
            "/track/2/name": "Stale Name",
            "/track/2/exists": 0,
        }
    )

    result = await execute_tool(controller, "list_tracks", {})

    assert "Stale Name" not in result[0].text
    assert "Track 2" not in result[0].text
    assert "Track 1: Live Track" in result[0].text


def test_read_tracks_resource_respects_bank_size():
    """_read_tracks_resource only reads tracks up to the given bank size."""
    controller = _controller_with_messages(
        {
            "/track/4/name": "Inside Bank",
            "/track/5/name": "Outside Bank",
        }
    )

    text = _read_tracks_resource(controller, bank_size=4)

    assert "Track 4: Inside Bank" in text
    assert "Track 5" not in text


@pytest.mark.asyncio
async def test_execute_tool_list_tracks_empty():
    """list_tracks reports when no tracks are visible."""
    controller = _controller_with_messages({})

    result = await execute_tool(controller, "list_tracks", {})

    assert result[0].text == "No tracks found"


@pytest.mark.asyncio
async def test_list_tracks_and_track_info_show_active_state():
    """Active is yes or no once Bitwig has said, and unknown before that."""
    controller = _controller_with_messages(
        {
            "/track/1/exists": 1,
            "/track/1/name": "Drums",
            "/track/1/activated": 1,
            "/track/2/exists": 1,
            "/track/2/name": "NUSS",
            "/track/2/activated": 0,
            "/track/3/exists": 1,
            "/track/3/name": "Pad",
        }
    )

    text = (await execute_tool(controller, "list_tracks", {}))[0].text
    assert "Track 1: Drums\n  Active: yes" in text
    assert "Track 2: NUSS\n  Active: no" in text
    assert "Track 3: Pad\n  Active: unknown" in text

    info = (await execute_tool(controller, "get_track_info", {"track_index": 2}))[
        0
    ].text
    assert "Index: 2\nActive: no" in info


@pytest.mark.asyncio
async def test_execute_tool_get_track_info():
    """get_track_info returns track details plus its sends."""
    controller = _controller_with_messages(
        {
            "/track/2/name": "Bass",
            "/track/2/pan": 64,
            "/track/2/recarm": 1,
            "/track/2/send/1/name": "Reverb",
            "/track/2/send/1/volume": 40,
            "/track/2/send/1/activated": 1,
        }
    )

    result = await execute_tool(controller, "get_track_info", {"track_index": 2})

    controller.client.refresh.assert_not_called()
    text = result[0].text
    assert "Track: Bass" in text
    assert "Pan: centre (64)" in text
    assert "Record Armed: True" in text
    assert "Send 1: Reverb - Volume: 40, Enabled: True" in text


@pytest.mark.asyncio
async def test_execute_tool_get_track_info_errors():
    """get_track_info validates its argument and reports missing tracks."""
    controller = _controller_with_messages({})

    result = await execute_tool(controller, "get_track_info", {})
    assert "Missing required argument: track_index" in result[0].text

    result = await execute_tool(controller, "get_track_info", {"track_index": 0})
    assert "Invalid track_index" in result[0].text

    result = await execute_tool(controller, "get_track_info", {"track_index": 5})
    assert "Track 5 not found" in result[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("settled", [True, False])
@pytest.mark.parametrize(
    "name, arguments",
    [("list_tracks", {}), ("get_track_info", {"track_index": 1})],
)
async def test_track_reads_seed_an_empty_cache_once(name, arguments, settled):
    """A read refreshes only for data never received, and notes a slow seed."""
    messages = {}
    controller = _controller_with_messages(messages)
    controller.client.refresh.side_effect = lambda: messages.update(
        {"/track/1/exists": 1, "/track/1/name": "Drums"}
    )
    controller.server.wait_for_quiet.return_value = settled

    result = await execute_tool(controller, name, arguments)

    note = "Note: Bitwig was still sending updates after 15s"
    assert (note in result[0].text) is not settled
    assert "Drums" in result[0].text

    await execute_tool(controller, name, arguments)
    controller.client.refresh.assert_called_once()


_FLAGS = [
    ("set_track_record_arm", "armed", "recarm", ("record armed", "record disarmed")),
    ("set_track_solo", "solo", "solo", ("solo enabled", "solo disabled")),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name, argument, flag, command", _FLAGS)
@pytest.mark.parametrize("value", [True, False])
async def test_track_flag_waits_for_the_push(name, argument, flag, command, value):
    """A late push still confirms, and nothing is refreshed."""
    address = f"/track/7/{flag}"
    controller = _pushing_controller({address: int(not value)})
    _push_later(controller, name, (address, int(value)))

    result = await execute_tool(controller, name, {"track_index": 7, argument: value})

    assert result[0].text == f"Track 7 {command[0] if value else command[1]}"
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("name, argument, flag, command", _FLAGS)
async def test_track_flag_never_pushed(monkeypatch, name, argument, flag, command):
    monkeypatch.setenv("BITWIG_MCP_CONFIRM_TIMEOUT", "0.1")
    controller = _pushing_controller({f"/track/7/{flag}": 0})

    result = await execute_tool(controller, name, {"track_index": 7, argument: True})

    assert result[0].text.startswith(
        f"Track 7 {command[0]} sent, but Bitwig did not confirm within 0.1s."
    )
    # Sent once, not again
    getattr(controller.client, name).assert_called_once_with(7, True)
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("name, argument, flag, command", _FLAGS)
async def test_track_flag_already_set_sends_nothing(name, argument, flag, command):
    controller = _pushing_controller({f"/track/7/{flag}": 1})

    result = await execute_tool(controller, name, {"track_index": 7, argument: True})

    assert result[0].text == f"Track 7 {command[0]}"
    assert controller.client.method_calls == []


@pytest.mark.asyncio
async def test_still_updating_note_names_busy_addresses():
    """A timed-out seed lists what Bitwig was still sending."""
    controller = _controller_with_messages({})
    controller.server.wait_for_quiet.return_value = False
    controller.server.recent_addresses.return_value = [("/foo", 42), ("/bar", 17)]

    result = await execute_tool(controller, "list_tracks", {})

    assert result[0].text.endswith("Still sending: /foo (42), /bar (17)")


def _levels_controller(captured):
    """Four tracks, 1-3 armed, plus a deleted slot that still looks armed."""
    messages = {f"/track/{i}/name": f"Synth {i}" for i in range(1, 6)}
    messages.update({f"/track/{i}/recarm": 1 for i in (1, 2, 3, 5)})
    messages["/track/5/exists"] = 0
    controller = _controller_with_messages(messages)
    controller.server.stop_meter_capture.return_value = captured
    return controller


async def _run_check_levels(controller, arguments):
    with patch("bitwig_mcp_server.mcp.tools.asyncio.sleep", AsyncMock()) as sleep:
        result = await execute_tool(controller, "check_levels", arguments)
    return result[0].text, sleep


@pytest.mark.asyncio
async def test_check_levels_reports_armed_tracks():
    controller = _levels_controller(
        {"/track/1/vu": [0, 72, 21], "/track/2/vu": [0], "/track/3/vu": [120]}
    )

    text, sleep = await _run_check_levels(controller, {})

    assert text.splitlines() == [
        'Track 1 "Synth 1": peak 72, avg 31 (n=3) OK',
        'Track 2 "Synth 2": peak 0, avg 0 (n=1) SILENT',
        'Track 3 "Synth 3": peak 120, avg 120 (n=1) HOT',
        "3 tracks: 1 OK, 1 HOT, 1 SILENT",
    ]
    sleep.assert_awaited_once_with(3)
    controller.client.refresh.assert_called_once()
    controller.server.start_meter_capture.assert_called_once()


@pytest.mark.asyncio
async def test_check_levels_explicit_tracks_and_no_data():
    controller = _levels_controller({})

    text, sleep = await _run_check_levels(
        controller, {"track_indices": [4, 4], "seconds": 0.5}
    )

    assert text == 'Track 4 "Synth 4": NO DATA\n1 track: 1 NO DATA'
    sleep.assert_awaited_once_with(0.5)
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
async def test_check_levels_refreshes_for_uncached_track():
    messages = {}
    controller = _controller_with_messages(messages)
    controller.client.refresh.side_effect = lambda: messages.update(
        {"/track/1/name": "Drums"}
    )
    controller.server.stop_meter_capture.return_value = {"/track/1/vu": [50]}

    text, _ = await _run_check_levels(controller, {"track_indices": [1]})

    assert text.startswith('Track 1 "Drums": peak 50')
    controller.client.refresh.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("peak,status", [(20, "SILENT"), (21, "OK"), (118, "HOT")])
async def test_check_levels_thresholds(peak, status):
    controller = _levels_controller({"/track/1/vu": [peak]})

    text, _ = await _run_check_levels(controller, {"track_indices": [1]})

    assert text.splitlines()[0].endswith(status)


@pytest.mark.asyncio
async def test_check_levels_steady_signal_without_messages():
    """A meter that doesn't change sends nothing, so the cached value counts."""
    server = BitwigOSCServer()
    server._default_handler("/track/1/name", "Drone")
    server._default_handler("/track/1/vu", 50)
    controller = MagicMock()
    controller.server = server

    text, _ = await _run_check_levels(controller, {"track_indices": [1]})

    assert text.splitlines()[0] == 'Track 1 "Drone": peak 50, avg 50 (n=1) OK'


@pytest.mark.asyncio
async def test_check_levels_no_armed_tracks():
    controller = _controller_with_messages({"/track/1/name": "Drums"})

    text, sleep = await _run_check_levels(controller, {})

    assert text == "No armed tracks to check"
    sleep.assert_not_awaited()


def _new_project_controller(
    cached_name="Old", opens=True, engine_on=True, same_name=False, engine_delay=0.0
):
    """A mock controller backed by a real, unstarted server and a fake Bitwig.

    Like Bitwig, the fake pushes values when they change.
    `cached_name=None` means no project was open and nothing is cached.

    Args:
        opens: Whether the New project action does anything
        engine_on: Whether activating the engine works
        same_name: The new project has the same name as the cached one
        engine_delay: Seconds by which the new engine state trails the name
    """
    server = BitwigOSCServer()
    bitwig = {}
    if cached_name is not None:
        bitwig = {"/project/name": cached_name, "/project/engine": 1}
    for address, value in bitwig.items():
        server._default_handler(address, value)
    server.last_state_change = 0.0

    def send(address, value):
        bitwig[address] = value
        server._default_handler(address, value)

    def run_action(slot):
        if slot == 1 and opens:
            send("/project/name", cached_name if same_name else "New 4")
            if engine_delay:
                threading.Timer(engine_delay, send, ("/project/engine", 0)).start()
            else:
                send("/project/engine", 0)
            send("/track/1/exists", 1)
        elif slot == 2 and engine_on:
            send("/project/engine", 1)

    def refresh():
        for address, value in list(bitwig.items()):
            send(address, value)

    controller = MagicMock()
    controller.server = server
    controller.client.run_action.side_effect = run_action
    controller.client.refresh.side_effect = refresh
    controller.client.set_audio_engine.side_effect = lambda _: run_action(2)
    return controller


@pytest.fixture
def short_timeouts(monkeypatch):
    for name in ("NEW_PROJECT", "REFRESH", "CONFIRM"):
        monkeypatch.setenv(f"BITWIG_MCP_{name}_TIMEOUT", "0.5")


_OPENED = 'New project "New 4" opened from the template. Audio engine: on'


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_slot", [2, 0])
async def test_new_project(monkeypatch, short_timeouts, engine_slot):
    """new_project opens the template and turns the engine on."""
    monkeypatch.setenv("BITWIG_MCP_ACTIVATE_ENGINE_ACTION_SLOT", str(engine_slot))
    controller = _new_project_controller()

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text == _OPENED
    slots = [c.args[0] for c in controller.client.run_action.call_args_list]
    if engine_slot:
        assert slots == [1, engine_slot]
        controller.client.set_audio_engine.assert_not_called()
    else:
        assert slots == [1]
        controller.client.set_audio_engine.assert_called_once_with(True)
    assert controller.server.get_message("/track/1/exists") == 1


@pytest.mark.asyncio
async def test_new_project_no_cached_name(short_timeouts):
    """With no project open there is no name to compare the new one with."""
    controller = _new_project_controller(cached_name=None)

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text == _OPENED


@pytest.mark.asyncio
async def test_new_project_same_name_as_cached(short_timeouts):
    """A name that arrives after the action counts, even if it matches a stale one."""
    controller = _new_project_controller(cached_name="New 4", same_name=True)

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text == _OPENED


@pytest.mark.asyncio
async def test_new_project_engine_arrives_late(short_timeouts):
    """The old project's engine state is not mistaken for the new project's."""
    controller = _new_project_controller(engine_delay=0.3)

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text == _OPENED
    slots = [c.args[0] for c in controller.client.run_action.call_args_list]
    assert slots == [1, 2]


@pytest.mark.asyncio
async def test_new_project_engine_slow_to_start(monkeypatch, short_timeouts):
    """Engine 1 (old project), then 0, then 1 some time after the action is "on"."""
    monkeypatch.setenv("BITWIG_MCP_NEW_PROJECT_TIMEOUT", "1.0")
    # Longer than the confirm timeout, so only new_project_timeout can cover it
    monkeypatch.setenv("BITWIG_MCP_CONFIRM_TIMEOUT", "0.1")
    controller = _new_project_controller()
    server = controller.server
    open_project = controller.client.run_action.side_effect

    def run_action(slot):
        if slot == 1:
            open_project(slot)
        else:
            threading.Timer(
                0.3, server._default_handler, ("/project/engine", 1)
            ).start()

    controller.client.run_action.side_effect = run_action

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text == _OPENED
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
async def test_new_project_engine_already_on(short_timeouts):
    """Bitwig pushes no unchanged engine state: the cached one stands."""
    controller = _new_project_controller()
    controller.server._default_handler("/track/1/exists", 1)

    def run_action(slot):
        controller.server._default_handler("/project/name", "New 4")

    controller.client.run_action.side_effect = run_action

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text.startswith(_OPENED)
    controller.client.run_action.assert_called_once_with(1)
    controller.client.set_audio_engine.assert_not_called()


@pytest.mark.asyncio
async def test_new_project_tracks_not_loaded(short_timeouts):
    """new_project says so when track 1 does not arrive."""
    controller = _new_project_controller()

    def run_action(slot):
        controller.server._default_handler("/project/name", "New 4")
        controller.server._default_handler("/project/engine", 1)

    controller.client.run_action.side_effect = run_action

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text.startswith(_OPENED)
    assert "Call list_tracks again" in result[0].text


@pytest.mark.asyncio
async def test_new_project_timeout(short_timeouts):
    """No new project name means the action did not open one."""
    controller = _new_project_controller(opens=False)

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text == (
        "New project action sent, but Bitwig didn't report a new project within 0.5s. "
        "Check that DrivenByMoss Action 1 is set to Bitwig's New project action."
    )
    controller.client.run_action.assert_called_once_with(1)


@pytest.mark.asyncio
async def test_new_project_engine_still_off(short_timeouts):
    """new_project says so when the engine does not come on."""
    controller = _new_project_controller(engine_on=False)

    result = await execute_tool(controller, "new_project", {})

    assert result[0].text == (
        'New project "New 4" opened from the template. '
        "Audio engine: still off. Turn it on in Bitwig."
    )


@pytest.mark.asyncio
async def test_new_project_refuses_unmapped_engine_slot(monkeypatch):
    """Nothing is opened if the engine action slot would run Undo."""
    monkeypatch.setenv("BITWIG_MCP_MAPPED_ACTION_SLOTS", "[1]")
    controller = _new_project_controller()

    result = await execute_tool(controller, "new_project", {})

    assert "Action slot 2 isn't listed as mapped" in result[0].text
    controller.client.run_action.assert_not_called()


@pytest.mark.asyncio
async def test_run_action():
    """run_action sends a mapped slot."""
    controller = _controller_with_messages({})

    result = await execute_tool(controller, "run_action", {"slot": 3})

    assert result[0].text == "Action 3 sent"
    controller.client.run_action.assert_called_once_with(3)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments,message",
    [
        ({"seconds": 0.1}, "Invalid seconds"),
        ({"seconds": 31}, "Invalid seconds"),
        ({"seconds": "3"}, "Invalid seconds"),
        ({"track_indices": []}, "Invalid track_indices"),
        ({"track_indices": [0]}, "Invalid track_indices"),
        ({"track_indices": 1}, "Invalid track_indices"),
        ({"track_indices": [5]}, "Track 5 not found"),
        ({"track_indices": [9]}, "Track 9 not found"),
    ],
)
async def test_check_levels_invalid_arguments(arguments, message):
    controller = _levels_controller({})

    text, _ = await _run_check_levels(controller, arguments)

    assert message in text
    controller.server.start_meter_capture.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, message",
    [
        ({}, "Missing required argument: slot"),
        ({"slot": 0}, "Invalid slot"),
        ({"slot": 21}, "Invalid slot"),
        ({"slot": "3"}, "Invalid slot"),
        ({"slot": True}, "Invalid slot"),
        (
            {"slot": 18},
            "Action slot 18 isn't listed as mapped. Unmapped slots default to Undo "
            "in DrivenByMoss. Map it, then add it to BITWIG_MCP_MAPPED_ACTION_SLOTS.",
        ),
    ],
)
async def test_run_action_refused(arguments, message):
    """Invalid and unmapped slots are never sent."""
    controller = _controller_with_messages({})

    result = await execute_tool(controller, "run_action", arguments)

    assert message in result[0].text
    controller.client.run_action.assert_not_called()


def _pushing_controller(cached):
    """A mock client beside a real OSC cache. Nothing is pushed by itself."""
    controller = MagicMock()
    controller.server = BitwigOSCServer()
    for address, value in cached.items():
        controller.server._default_handler(address, value)
    return controller


def _push_later(controller, method, *messages, delay=0.1):
    """Have Bitwig push `messages` a while after a client method is called."""

    def push():
        for address, value in messages:
            controller.server._default_handler(address, value)

    getattr(controller.client, method).side_effect = lambda *_: threading.Timer(
        delay, push
    ).start()


def _track(index, name):
    return {
        f"/track/{index}/exists": int(bool(name)),
        f"/track/{index}/name": name,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, arguments",
    [("list_tracks", {}), ("check_levels", {"track_indices": [1, 3]})],
)
async def test_reads_ignore_cached_tracks_after_the_last_one(name, arguments):
    """Slots after the first missing track are empty, so they aren't read."""
    controller = _pushing_controller(
        {
            **_track(1, "Drums"),
            "/track/2/exists": 0,
            "/track/3/exists": 0,
            "/track/3/name": "",
            "/track/3/recarm": 1,
        }
    )

    result = await execute_tool(controller, name, arguments)

    assert "Track 3:" not in result[0].text
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
async def test_reads_use_the_bank_size_bitwig_reported(monkeypatch):
    monkeypatch.setenv("BITWIG_MCP_TRACK_BANK_SIZE", "2")
    cached = {}
    for i in range(1, 5):
        cached.update(_track(i, f"Synth {i}"))
    controller = _pushing_controller(cached)

    result = await execute_tool(controller, "list_tracks", {})

    assert "Track 4: Synth 4" in result[0].text


def _transport(playing, recording, obeys=("/play", "/record"), delay=0.05):
    """A Bitwig transport: /record toggles, /play sets, addresses in `obeys` push."""
    controller = _pushing_controller({"/play": int(playing), "/record": int(recording)})
    server = controller.server

    def push(address, value):
        if address in obeys:
            threading.Timer(delay, server._default_handler, (address, value)).start()

    controller.client.record.side_effect = lambda: push(
        "/record", 1 - server.get_message("/record")
    )
    controller.client.play.side_effect = lambda on: push("/play", int(on))
    return controller


async def _run_transport(controller, tool):
    """Run a transport tool, returning its reply and everything it sent."""
    with patch(
        "bitwig_mcp_server.mcp.tools.get_settings",
        return_value=Settings(confirm_timeout=0.3),
    ):
        result = await execute_tool(controller, tool, {})
    return result[0].text, controller.client.method_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "playing, recording, sent_calls",
    [
        (False, False, [call.record(), call.play(True)]),
        (True, False, [call.record()]),
        # Sending /record again would switch it off
        (False, True, [call.play(True)]),
        (True, True, []),
    ],
)
async def test_transport_record_sends_only_what_differs(playing, recording, sent_calls):
    text, sent = await _run_transport(
        _transport(playing, recording), "transport_record"
    )

    assert sent == sent_calls
    assert text == "Recording: record on, transport playing"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "obeys, expected",
    [
        (("/record",), "record on, Bitwig did not confirm the transport playing"),
        (("/play",), "Bitwig did not confirm record on, transport playing"),
    ],
)
async def test_transport_record_names_the_part_not_confirmed(obeys, expected):
    controller = _transport(False, False, obeys=obeys)

    text, sent = await _run_transport(controller, "transport_record")

    assert text.startswith(f"Recording not confirmed: {expected}. ")
    assert "check the transport before retrying" in text
    assert sent == [call.record(), call.play(True)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, playing, sent_calls, expected",
    [
        ("transport_play", False, [call.play(True)], "Transport playing"),
        ("transport_play", True, [], "Transport is already playing"),
        ("transport_stop", True, [call.play(False)], "Transport stopped"),
        ("transport_stop", False, [], "Transport was not playing"),
    ],
)
async def test_transport_play_and_stop(tool, playing, sent_calls, expected):
    text, sent = await _run_transport(_transport(playing, False), tool)

    assert sent == sent_calls
    assert text == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, playing", [("transport_play", False), ("transport_stop", True)]
)
async def test_transport_play_and_stop_unconfirmed(tool, playing):
    controller = _transport(playing, False, obeys=())

    text, sent = await _run_transport(controller, tool)

    assert "did not confirm" in text
    assert "check the transport before retrying" in text
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_transport_stop_waits_for_bitwig_to_turn_record_off():
    """Bitwig switches arranger record off on stop, after reporting the stop."""
    controller = _transport(True, True)
    server = controller.server

    def stop(on):
        for delay, address in ((0.05, "/play"), (0.3, "/record")):
            threading.Timer(delay, server._default_handler, (address, 0)).start()

    controller.client.play.side_effect = stop

    text, sent = await _run_transport(controller, "transport_stop")

    assert text == "Transport stopped, record off"
    assert sent == [call.play(False)]


@pytest.mark.asyncio
async def test_transport_stop_says_record_is_still_on():
    text, _ = await _run_transport(_transport(True, True), "transport_stop")

    assert text == (
        "Transport stopped. Record is still on, so playing again will record"
    )


@pytest.mark.asyncio
async def test_transport_sends_nothing_without_bitwigs_state():
    controller = _controller_with_messages({})

    result = await execute_tool(controller, "transport_record", {})

    assert "did not report the transport state" in result[0].text
    controller.client.record.assert_not_called()
    controller.client.play.assert_not_called()


def _track_active_controller(
    monkeypatch,
    returncode=0,
    stderr=b"",
    frontmost=(b"true",),
    disarms=True,
    start_active=False,
    confirms=True,
    showing=None,
    selects=True,
):
    """Controller, osascript and sleep fakes that record calls in one list.

    frontmost holds the answer to each frontmost check; the last one repeats.
    start_active is the state Bitwig reports before the action. confirms=False
    means Bitwig never pushes the new state after the action (slot 5 or 6).
    showing=None: every selection works. A bool is whether the deactivated tracks
    start shown. The show/hide toggle (slot 17) flips it, and a hidden track can't
    be selected: the selection lands on track 2 instead, as seen live. selects=False
    means Bitwig never pushes a selection of track 1. The state is controller.view.
    """
    calls = []
    answers = list(frontmost)
    messages = {
        "/track/1/exists": 1,
        "/track/1/name": "Grandmother",
        # What Bitwig reports after the disarm is sent
        "/track/1/recarm": 0 if disarms else 1,
        "/track/1/activated": 1 if start_active else 0,
        "/track/1/selected": 0,
        "/track/2/selected": 0,
    }
    view = {"showing": bool(showing)}
    controller = _controller_with_messages(messages)
    controller.view = view
    controller.client.set_track_record_arm.side_effect = lambda i, armed: calls.append(
        f"arm {i} {armed}"
    )

    def run_action(slot):
        calls.append(slot)
        if slot == 17 and showing is not None:
            view["showing"] = not view["showing"]
        # Bitwig pushes the new state for the track's activation action, which goes
        # to the selected track
        if confirms and slot in (5, 6) and messages["/track/1/selected"]:
            messages["/track/1/activated"] = 1 if slot == 5 else 0

    def select_track(i):
        calls.append(f"select {i}")
        if not selects:
            return
        if showing is not None and not view["showing"]:
            messages["/track/1/selected"] = 0
            messages["/track/2/selected"] = 1
            return
        messages["/track/1/selected"] = 1 if i == 1 else 0
        messages["/track/2/selected"] = 1 if i == 2 else 0

    controller.client.run_action.side_effect = run_action
    controller.client.select_track.side_effect = select_track

    async def osascript(*args, **kwargs):
        output = b""
        if "frontmost" in args[2]:
            calls.append("check")
            output = answers.pop(0) if len(answers) > 1 else answers[0]
        else:
            calls.append("front")
        process = MagicMock(returncode=returncode)
        process.communicate = AsyncMock(return_value=(output, stderr))
        return process

    monkeypatch.setattr(
        "bitwig_mcp_server.macos.asyncio.create_subprocess_exec", osascript
    )
    sleep = AsyncMock(side_effect=lambda s: calls.append(f"sleep {s}"))
    monkeypatch.setattr("bitwig_mcp_server.mcp.tools.asyncio.sleep", sleep)
    return controller, calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, verb, slot",
    [("activate_track", "Activate", 5), ("deactivate_track", "Deactivate", 6)],
)
async def test_set_track_active(monkeypatch, tool, verb, slot):
    """Bitwig comes forward, hidden tracks are shown, then hidden again."""
    controller, calls = _track_active_controller(monkeypatch, start_active=slot == 6)

    result = await execute_tool(controller, tool, {"track_index": 1})

    assert result[0].text == (
        'Track 1 "Grandmother" activated'
        if slot == 5
        else 'Track 1 "Grandmother" deactivated (and disarmed)'
    )
    disarm = [] if slot == 5 else ["arm 1 False"]
    assert calls == [
        "front",
        "sleep 0.5",
        "check",
        17,
        "sleep 0.3",
        "select 1",
        "sleep 0.3",
        *disarm,
        16,
        "sleep 1.0",
        slot,
        "sleep 0.5",
        17,
    ]


@pytest.mark.asyncio
async def test_set_track_active_hides_tracks_after_error(monkeypatch):
    """The toggle is sent again when a middle step raises."""
    controller, calls = _track_active_controller(monkeypatch)
    controller.client.select_track.side_effect = ConnectionError("send failed")

    result = await execute_tool(controller, "activate_track", {"track_index": 1})

    assert result[0].text == "Error: send failed"
    assert [c for c in calls if isinstance(c, int)] == [17, 17]


@pytest.mark.asyncio
async def test_set_track_active_missing_track(monkeypatch):
    """No action is fired for a track that isn't there."""
    controller, calls = _track_active_controller(monkeypatch)

    result = await execute_tool(controller, "deactivate_track", {"track_index": 9})

    assert result[0].text == "Error: Track 9 not found"
    assert [c for c in calls if isinstance(c, int)] == [17, 17]


@pytest.mark.asyncio
@pytest.mark.parametrize("showing", [True, False])
@pytest.mark.parametrize(
    "tool, start_active, slot, reply",
    [
        ("activate_track", False, 5, 'Track 1 "Grandmother" activated'),
        (
            "deactivate_track",
            True,
            6,
            'Track 1 "Grandmother" deactivated (and disarmed)',
        ),
    ],
)
async def test_set_track_active_leaves_the_view_as_found(
    monkeypatch, tool, start_active, slot, reply, showing
):
    """Visible tracks stay visible, hidden ones stay hidden, and the action is sent once.

    A visible start means the first toggle hides the tracks, so the target isn't
    selected and the toggle is sent again. The action then goes to the selected track.
    """
    controller, calls = _track_active_controller(
        monkeypatch, start_active=start_active, showing=showing
    )

    result = await execute_tool(controller, tool, {"track_index": 1})

    assert result[0].text == reply
    assert calls.count(slot) == 1
    assert calls.count("select 1") == (2 if showing else 1)
    # Two toggles in total whichever way it started, so the view ends as it was
    assert [c for c in calls if isinstance(c, int) and c == 17] == [17, 17]
    assert controller.view["showing"] is showing


@pytest.mark.asyncio
@pytest.mark.parametrize("showing", [True, False])
@pytest.mark.parametrize(
    "tool, start_active", [("activate_track", False), ("deactivate_track", True)]
)
async def test_set_track_active_sends_nothing_when_the_selection_never_lands(
    monkeypatch, tool, start_active, showing
):
    """Without a confirmed selection, no action or disarm is sent, and the view is put back."""
    controller, calls = _track_active_controller(
        monkeypatch, start_active=start_active, showing=showing, selects=False
    )

    result = await execute_tool(controller, tool, {"track_index": 1})

    assert result[0].text == 'couldn\'t select track 1 "Grandmother"; nothing changed'
    assert calls.count("select 1") == 2
    assert not any(isinstance(c, int) and c in (5, 6, 16) for c in calls)
    assert not any(isinstance(c, str) and c.startswith("arm") for c in calls)
    assert [c for c in calls if isinstance(c, int)] == [17, 17]
    assert controller.view["showing"] is showing


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, unmapped",
    [
        ("activate_track", 5),
        ("deactivate_track", 6),
        ("activate_track", 16),
        ("activate_track", 17),
    ],
)
async def test_set_track_active_unmapped_slot(monkeypatch, tool, unmapped):
    """Nothing is sent, not even to osascript, if a needed slot isn't mapped."""
    mapped = [slot for slot in range(1, 18) if slot != unmapped]
    monkeypatch.setenv("BITWIG_MCP_MAPPED_ACTION_SLOTS", str(mapped))
    controller, calls = _track_active_controller(monkeypatch)

    result = await execute_tool(controller, tool, {"track_index": 1})

    assert f"Action slot {unmapped} isn't listed as mapped" in result[0].text
    assert calls == []


@pytest.mark.asyncio
async def test_set_track_active_osascript_failure(monkeypatch):
    """A failed osascript is reported and nothing is sent to Bitwig."""
    controller, calls = _track_active_controller(
        monkeypatch, returncode=1, stderr=b"the application is not running (-2700)\n"
    )

    result = await execute_tool(controller, "activate_track", {"track_index": 1})

    assert result[0].text.startswith(
        "Error: Couldn't bring Bitwig Studio to the front: the application is not "
        "running (-2700). Check that Bitwig is running"
    )
    assert calls == ["front"]


@pytest.mark.asyncio
async def test_set_track_active_without_osascript(monkeypatch):
    """Off macOS there is no osascript to run."""
    controller, calls = _track_active_controller(monkeypatch)
    monkeypatch.setattr(
        "bitwig_mcp_server.macos.asyncio.create_subprocess_exec",
        AsyncMock(side_effect=FileNotFoundError("osascript")),
    )

    result = await execute_tool(controller, "activate_track", {"track_index": 1})

    assert "this needs macOS" in result[0].text
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{}, {"track_index": 0}, {"track_index": True}])
async def test_set_track_active_invalid_arguments(monkeypatch, arguments):
    controller, calls = _track_active_controller(monkeypatch)

    result = await execute_tool(controller, "activate_track", arguments)

    assert "track_index" in result[0].text
    assert calls == []


@pytest.mark.asyncio
async def test_set_track_active_waits_for_frontmost(monkeypatch):
    """The frontmost check is retried before giving up."""
    controller, calls = _track_active_controller(
        monkeypatch, frontmost=(b"false", b"true\n")
    )

    result = await execute_tool(controller, "activate_track", {"track_index": 1})

    assert result[0].text == 'Track 1 "Grandmother" activated'
    assert calls[:6] == ["front", "sleep 0.5", "check", "sleep 0.1", "check", 17]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, verb", [("activate_track", "Activate"), ("deactivate_track", "Deactivate")]
)
async def test_set_track_active_not_frontmost(monkeypatch, tool, verb):
    """Nothing is sent to Bitwig if it doesn't come to the front."""
    controller, calls = _track_active_controller(
        monkeypatch, frontmost=(b"false",), start_active=tool == "deactivate_track"
    )

    result = await execute_tool(controller, tool, {"track_index": 1})

    assert result[0].text == (
        f"Error: Bitwig didn't come to the front, so {verb} would be ignored. Put "
        "Bitwig in a window on the same desktop as Claude (not full screen) and try "
        "again."
    )
    assert calls.count("check") == 6
    assert not controller.client.mock_calls


@pytest.mark.asyncio
async def test_deactivate_track_unconfirmed_disarm(monkeypatch):
    """A track that may still be armed is not deactivated."""
    controller, calls = _track_active_controller(
        monkeypatch, disarms=False, start_active=True
    )

    result = await execute_tool(controller, "deactivate_track", {"track_index": 1})

    assert "disarmed, so it wasn't deactivated" in result[0].text
    assert [c for c in calls if isinstance(c, int)] == [17, 17]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, start_active, reply",
    [
        ("activate_track", True, "Track 1 is already activated"),
        ("deactivate_track", False, "Track 1 is already deactivated"),
    ],
)
async def test_set_track_active_already_in_state(
    monkeypatch, tool, start_active, reply
):
    """If the cache already shows the wanted state, nothing is sent at all."""
    controller, calls = _track_active_controller(monkeypatch, start_active=start_active)

    result = await execute_tool(controller, tool, {"track_index": 1})

    assert result[0].text == reply
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, slot, reply",
    [
        (
            "activate_track",
            5,
            'Track 1 "Grandmother": activate sent, not confirmed, check in Bitwig',
        ),
        (
            "deactivate_track",
            6,
            'Track 1 "Grandmother": deactivate sent, not confirmed, check in Bitwig',
        ),
    ],
)
async def test_set_track_active_unconfirmed_is_not_resent(
    monkeypatch, tool, slot, reply
):
    """Bitwig never pushes the new state: the reply says so, and the action runs once."""
    controller, calls = _track_active_controller(
        monkeypatch, start_active=slot == 6, confirms=False
    )

    result = await execute_tool(controller, tool, {"track_index": 1})

    assert result[0].text == reply
    assert calls.count(slot) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pan, shown, value",
    [
        (-100, "L100", 0),
        (-30, "L30", 45),
        (0, "centre", 64),
        (25, "R25", 80),
        (100, "R100", 127),
    ],
)
async def test_set_track_pan_takes_minus_100_to_100(pan, shown, value):
    """set_track_pan converts -100..+100 to 0..127 and says where the pan landed."""
    messages = {"/track/7/pan": 10}  # not already there, so a value is sent
    controller = _controller_with_messages(messages)
    controller.client.set_track_pan.side_effect = lambda i, v: messages.update(
        {f"/track/{i}/pan": v}
    )

    result = await execute_tool(
        controller, "set_track_pan", {"track_index": 7, "pan": pan}
    )

    controller.client.set_track_pan.assert_called_once_with(7, value)
    assert result[0].text == f"Track 7 pan set to {shown}"


@pytest.mark.asyncio
async def test_set_track_pan_sends_nothing_when_already_there():
    controller = _controller_with_messages({"/track/7/pan": 80})

    result = await execute_tool(
        controller, "set_track_pan", {"track_index": 7, "pan": 25}
    )

    controller.client.set_track_pan.assert_not_called()
    assert result[0].text == "Track 7 pan set to R25"


@pytest.mark.asyncio
async def test_set_track_pan_reports_unconfirmed():
    """Bitwig not confirming the pan is reported, not called a success."""
    controller = _controller_with_messages({"/track/7/pan": 64})

    result = await execute_tool(
        controller, "set_track_pan", {"track_index": 7, "pan": 25}
    )

    controller.client.set_track_pan.assert_called_once_with(7, 80)
    text = result[0].text
    assert "pan R25 sent, but Bitwig did not confirm" in text
    assert "Bitwig last reported 64" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pan",
    [
        101,
        -101,
        128,
        1000,
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        False,
        "25",
        [25],
    ],
)
async def test_set_track_pan_refuses_bad_pan(pan):
    """Out-of-range and non-numeric pans are refused, and nothing is sent."""
    controller = _controller_with_messages({"/track/7/pan": 64})

    result = await execute_tool(
        controller, "set_track_pan", {"track_index": 7, "pan": pan}
    )

    controller.client.set_track_pan.assert_not_called()
    assert result[0].text.startswith("Error:")
    assert "Invalid pan: must be a number from -100" in result[0].text


@pytest.mark.asyncio
async def test_set_track_pan_sends_when_one_step_away():
    """A cached value one step from the target is not a match: 64 is still sent."""
    messages = {"/track/7/pan": 65}
    controller = _controller_with_messages(messages)
    controller.client.set_track_pan.side_effect = lambda i, v: messages.update(
        {f"/track/{i}/pan": v}
    )

    result = await execute_tool(
        controller, "set_track_pan", {"track_index": 7, "pan": 0}
    )

    controller.client.set_track_pan.assert_called_once_with(7, 64)
    assert result[0].text == "Track 7 pan set to centre"


@pytest.mark.asyncio
async def test_set_track_pan_sends_nothing_on_exact_match_at_centre():
    controller = _controller_with_messages({"/track/7/pan": 64})

    result = await execute_tool(
        controller, "set_track_pan", {"track_index": 7, "pan": 0}
    )

    controller.client.set_track_pan.assert_not_called()
    assert result[0].text == "Track 7 pan set to centre"
