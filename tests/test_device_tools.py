"""
Tests for the device and browser read tools.
"""

from unittest.mock import MagicMock

import pytest

from bitwig_mcp_server.mcp.tools import execute_tool
from bitwig_mcp_server.osc.server import BitwigOSCServer

from .test_tools import _controller_with_messages


def _sibling(slot, name=None, bypass=0, selected=0):
    """A device bank slot as DrivenByMoss reports it, empty without a name."""
    prefix = f"/device/sibling/{slot}"
    return {
        f"{prefix}/exists": int(name is not None),
        f"{prefix}/name": name or "",
        f"{prefix}/bypass": bypass,
        f"{prefix}/selected": selected,
    }


def _device_state():
    state = {
        "/track/selected/name": "Grandmother",
        "/track/1/exists": 1,
        "/track/1/selected": 0,
        "/track/2/exists": 1,
        "/track/2/selected": 1,
        "/device/exists": 1,
        "/device/name": "Channel Filter",
        "/device/bypass": 0,
        "/device/window": 1,
        "/device/page/1/exists": 1,
        "/device/page/1/name": "Main",
        "/device/page/1/selected": 1,
        "/device/page/selected/name": "Main",
        "/device/param/1/exists": 1,
        "/device/param/1/name": "Cutoff",
        "/device/param/1/value": 64,
        "/device/param/1/valueStr": "1.2 kHz",
        "/device/param/2/exists": 0,
    }
    state |= _sibling(1, "Channel Filter", selected=1)
    state |= _sibling(2, "HW Instrument", bypass=1)
    state |= _sibling(3)
    return state


async def _call(state, tool):
    controller = _controller_with_messages(state)
    result = await execute_tool(controller, tool, {})
    controller.client.refresh.assert_not_called()
    return result[0].text


@pytest.mark.asyncio
async def test_get_selected_device():
    text = await _call(_device_state(), "get_selected_device")

    assert "Track: Grandmother (track 2)" in text
    assert "Device: Channel Filter" in text
    assert "slot 1 " in text
    assert "Bypassed: no" in text
    assert "Window open: yes" in text
    assert "Parameter page: Main" in text
    assert "1: Cutoff = 1.2 kHz (raw 64)" in text
    assert "  2:" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_selected_device", "list_device_chain"])
async def test_no_device_selected(tool):
    """The cached name of an earlier device is not reported."""
    state = _device_state() | {"/device/exists": 0}

    text = await _call(state, tool)

    assert "No device is selected" in text
    assert "Track: Grandmother (track 2)" in text
    assert "Channel Filter" not in text


@pytest.mark.asyncio
async def test_list_device_chain():
    text = await _call(_device_state(), "list_device_chain")

    assert "1: Channel Filter [selected]" in text
    assert "2: HW Instrument (bypassed)" in text
    assert "  3:" not in text
    assert "Layers" not in text
    assert "Note:" not in text


@pytest.mark.asyncio
async def test_list_device_chain_with_layers():
    state = _device_state() | {
        "/device/layer/1/exists": 1,
        "/device/layer/1/name": "Saw",
        "/device/layer/1/selected": 1,
        "/device/layer/2/exists": 1,
        "/device/layer/2/name": "Sub",
        "/device/layer/2/activated": 0,
        "/device/layer/3/exists": 0,
    }

    text = await _call(state, "list_device_chain")

    assert "Layers of Channel Filter:" in text
    assert "1: Saw [selected]" in text
    assert "2: Sub (deactivated)" in text
    assert "  3:" not in text


@pytest.mark.asyncio
async def test_list_device_chain_page_that_misses_the_selected_device():
    """A selected flag on a different device's slot is not believed."""
    state = _device_state() | {"/device/name": "Reverb"}

    text = await _call(state, "list_device_chain")

    assert "[selected]" not in text
    assert "another part of the chain" in text


@pytest.mark.asyncio
async def test_list_device_chain_full_page():
    state = _device_state() | _sibling(3, "EQ+")

    text = await _call(state, "list_device_chain")

    assert "there may be more devices" in text


@pytest.mark.asyncio
async def test_get_browser_state_closed():
    """What is cached from the last time it was open is not reported."""
    state = {"/browser/isActive": 0, "/browser/result/1/exists": 1}

    assert await _call(state, "get_browser_state") == "Browser: closed"


@pytest.mark.asyncio
async def test_get_browser_state_open():
    state = {
        "/browser/isActive": 1,
        "/browser/tab": "Result",
        "/browser/filter/3/exists": 1,
        "/browser/filter/3/name": "Category",
        "/browser/filter/3/item/1/exists": 1,
        "/browser/filter/3/item/1/name": "Delay",
        "/browser/filter/3/item/1/isSelected": 1,
        "/browser/filter/7/exists": 1,
        "/browser/filter/7/name": "Device",
        "/browser/filter/7/wildcard": "Any Device",
        "/browser/result/1/exists": 1,
        "/browser/result/1/name": "Delay+",
        "/browser/result/2/exists": 1,
        "/browser/result/2/name": "Delay-4",
        "/browser/result/2/isSelected": 1,
    }

    text = await _call(state, "get_browser_state")

    assert "Browser: open" in text
    assert "Tab: not reported" in text
    assert "3: Category: Delay" in text
    assert "7: Device: no item marked selected (wildcard: Any Device)" in text
    assert "1: Delay+" in text
    assert "2: Delay-4 [Selected]" in text


@pytest.mark.asyncio
async def test_state_never_reported_asks_bitwig_once():
    controller = _controller_with_messages({})
    controller.server.last_state_change = 0.0

    result = await execute_tool(controller, "get_selected_device", {})

    controller.client.refresh.assert_called_once()
    assert "has not reported" in result[0].text


@pytest.mark.asyncio
async def test_selection_change_pushes_new_device():
    """What Bitwig pushes for another selection replaces the cached device."""
    server = BitwigOSCServer()
    controller = MagicMock()
    controller.server = server
    for address, value in _device_state().items():
        server._default_handler(address, value)

    before = await execute_tool(controller, "get_selected_device", {})
    for address, value in {
        "/device/name": "HW Instrument",
        "/device/bypass": 1,
        "/device/sibling/1/selected": 0,
        "/device/sibling/2/selected": 1,
        "/device/param/1/name": "Gain",
        "/device/param/1/valueStr": "-3.0 dB",
    }.items():
        server._default_handler(address, value)
    after = await execute_tool(controller, "get_selected_device", {})

    assert "Device: Channel Filter" in before[0].text
    assert "Device: HW Instrument" in after[0].text
    assert "slot 2 " in after[0].text
    assert "Bypassed: yes" in after[0].text
    assert "1: Gain = -3.0 dB" in after[0].text
    controller.client.refresh.assert_not_called()


def test_modulation_does_not_delay_reads():
    server = BitwigOSCServer()

    server._default_handler("/device/param/1/modulatedValue", 5)

    assert server.last_state_change == 0.0
