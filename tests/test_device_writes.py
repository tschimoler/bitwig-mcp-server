"""
Tests for the device write tools.

Each write reads the cache, sends only what is needed, and confirms from the value
Bitwig pushes back. The fake below queues the pushes a client call causes; they land
when the tool waits, so a push can arrive late, and a push that never comes is never
delivered.
"""

from unittest.mock import MagicMock

import pytest

from bitwig_mcp_server.mcp.tools import execute_tool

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


def _param(slot, name, value, text):
    prefix = f"/device/param/{slot}"
    return {
        f"{prefix}/exists": 1,
        f"{prefix}/name": name,
        f"{prefix}/value": value,
        f"{prefix}/valueStr": text,
    }


def _chain_state():
    """Channel Filter, then HW Instrument, selected on the Comp page with 3 slots."""
    state = {
        "/device/exists": 1,
        "/device/name": "Channel Filter",
        "/device/bypass": 0,
        "/device/window": 0,
        "/device/page/selected/name": "Comp",
        "/device/param/3/exists": 0,
        "/device/layer/1/exists": 0,
        "/device/layer/2/exists": 0,
        "/device/layer/3/exists": 0,
    }
    state |= _param(1, "Input", 40, "-6.0 dB")
    state |= _param(2, "Threshold", 50, "-40.0 dB")
    state |= _param(4, "Attack", 10, "2 ms")
    state |= _sibling(1, "Channel Filter", selected=1)
    state |= _sibling(2, "HW Instrument")
    state |= _sibling(3)
    return state


class _Bitwig:
    """A controller over a dict of cached values, with pushes on client calls."""

    def __init__(self, state):
        self.state = state
        self.queued = []
        self.controller = _controller_with_messages(state)
        # Any time passes since the last change, so the wait for quiet ends at once
        self.controller.server.last_state_change = 0.0
        self.controller.server.wait_for_value.side_effect = self._wait_for_value
        self.controller.server.wait_until.side_effect = self._wait_until

    def _land(self):
        while self.queued:
            address, value = self.queued.pop(0)
            self.state[address] = value

    def _wait_for_value(self, address, predicate, _timeout):
        self._land()
        return predicate(self.state.get(address))

    def _wait_until(self, condition, _timeout):
        self._land()
        return condition()

    def pushes_on(self, method, pushes):
        """Make a client call push `pushes`: a list, or a function of the call's args."""

        def send(*args):
            self.queued.extend(pushes(*args) if callable(pushes) else pushes)

        getattr(self.controller.client, method).side_effect = send
        return getattr(self.controller.client, method)


async def _call(bitwig, tool, arguments=None):
    result = await execute_tool(bitwig.controller, tool, arguments or {})
    bitwig.controller.client.refresh.assert_not_called()
    return result[0].text


# ---- set_device_parameter


@pytest.mark.asyncio
async def test_empty_parameter_slot_is_refused():
    """The audit showed writes to an empty slot succeeding silently: refuse them."""
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "set_device_parameter", {"param_index": 3, "value": 100})

    assert text == (
        'Channel Filter has no parameter 3 on page "Comp". '
        "Parameters: 1 Input, 2 Threshold, 4 Attack."
    )
    bitwig.controller.client.set_device_parameter.assert_not_called()


@pytest.mark.asyncio
async def test_parameter_confirmed_by_pushed_value():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on(
        "set_device_parameter",
        lambda index, value: [
            (f"/device/param/{index}/value", value),
            (f"/device/param/{index}/valueStr", "-29.8 dB"),
        ],
    )

    text = await _call(bitwig, "set_device_parameter", {"param_index": 2, "value": 64})

    bitwig.controller.client.set_device_parameter.assert_called_once_with(2, 64)
    assert text == "Threshold = -29.8 dB (raw 64)"


@pytest.mark.asyncio
async def test_parameter_without_pushed_value_is_not_confirmed():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "set_device_parameter", {"param_index": 2, "value": 64})

    bitwig.controller.client.set_device_parameter.assert_called_once_with(2, 64)
    assert "not confirmed" in text
    assert "asked for raw 64" in text
    assert "Bitwig last reported 50" in text
    assert "Takeover Mode" in text


@pytest.mark.asyncio
async def test_parameter_already_at_value_is_not_sent_again():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "set_device_parameter", {"param_index": 2, "value": 50})

    bitwig.controller.client.set_device_parameter.assert_not_called()
    assert text == "Threshold = -40.0 dB (raw 50)"


@pytest.mark.asyncio
async def test_parameter_value_128_is_sent_as_127():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on(
        "set_device_parameter",
        lambda index, value: [(f"/device/param/{index}/value", value)],
    )

    text = await _call(bitwig, "set_device_parameter", {"param_index": 2, "value": 128})

    bitwig.controller.client.set_device_parameter.assert_called_once_with(2, 127)
    assert "(raw 127)" in text


@pytest.mark.asyncio
async def test_parameter_with_no_device_selected():
    state = _chain_state() | {"/device/exists": 0}
    bitwig = _Bitwig(state)

    text = await _call(bitwig, "set_device_parameter", {"param_index": 2, "value": 64})

    assert "No device is selected" in text
    bitwig.controller.client.set_device_parameter.assert_not_called()


# ---- navigate_device


@pytest.mark.asyncio
async def test_next_on_last_device_sends_nothing():
    state = _chain_state() | {"/device/name": "HW Instrument"}
    state |= _sibling(1, "Channel Filter") | _sibling(2, "HW Instrument", selected=1)
    bitwig = _Bitwig(state)

    text = await _call(bitwig, "navigate_device", {"direction": "next"})

    assert text == "Already at the last device: HW Instrument"
    bitwig.controller.client.navigate_device.assert_not_called()


@pytest.mark.asyncio
async def test_next_selects_the_pushed_device():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on(
        "navigate_device",
        [
            ("/device/name", "HW Instrument"),
            ("/device/sibling/1/selected", 0),
            ("/device/sibling/2/selected", 1),
        ],
    )

    text = await _call(bitwig, "navigate_device", {"direction": "next"})

    bitwig.controller.client.navigate_device.assert_called_once_with("next")
    assert text == "Selected HW Instrument (slot 2)"


@pytest.mark.asyncio
async def test_navigate_without_pushed_change_is_not_confirmed():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "navigate_device", {"direction": "previous"})

    bitwig.controller.client.navigate_device.assert_called_once_with("previous")
    assert "not confirmed" in text
    assert "still on Channel Filter" in text


@pytest.mark.asyncio
async def test_navigate_invalid_direction_is_refused():
    controller = MagicMock()

    result = await execute_tool(controller, "navigate_device", {"direction": "up"})

    assert "Invalid direction" in result[0].text
    assert not controller.client.method_calls


# ---- select_device_sibling


@pytest.mark.asyncio
async def test_sibling_with_no_device_is_refused():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "select_device_sibling", {"sibling_index": 3})

    assert text == (
        "No device in slot 3 of this chain. Devices: 1 Channel Filter, 2 HW Instrument."
    )
    bitwig.controller.client.select_device_sibling.assert_not_called()


@pytest.mark.asyncio
async def test_sibling_already_selected_sends_nothing():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "select_device_sibling", {"sibling_index": 1})

    assert text == "Channel Filter is already selected (slot 1)"
    bitwig.controller.client.select_device_sibling.assert_not_called()


@pytest.mark.asyncio
async def test_sibling_selected_by_pushed_flags():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on(
        "select_device_sibling",
        [
            ("/device/name", "HW Instrument"),
            ("/device/sibling/1/selected", 0),
            ("/device/sibling/2/selected", 1),
        ],
    )

    text = await _call(bitwig, "select_device_sibling", {"sibling_index": 2})

    bitwig.controller.client.select_device_sibling.assert_called_once_with(2)
    assert text == "Selected HW Instrument (slot 2)"


@pytest.mark.asyncio
async def test_sibling_not_confirmed_without_pushed_flags():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "select_device_sibling", {"sibling_index": 2})

    assert "Selecting HW Instrument (slot 2) not confirmed" in text
    assert "still on Channel Filter" in text


@pytest.mark.asyncio
async def test_sibling_invalid_index_is_refused():
    controller = MagicMock()

    result = await execute_tool(
        controller, "select_device_sibling", {"sibling_index": 9}
    )

    assert "Invalid sibling_index" in result[0].text
    assert not controller.client.method_calls


# ---- toggle_device_bypass


@pytest.mark.asyncio
async def test_bypass_confirmed_by_pushed_state():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on("toggle_device_bypass", [("/device/bypass", 1)])

    text = await _call(bitwig, "toggle_device_bypass")

    bitwig.controller.client.toggle_device_bypass.assert_called_once()
    assert text == "Channel Filter bypassed"


@pytest.mark.asyncio
async def test_bypass_off_when_already_bypassed():
    bitwig = _Bitwig(_chain_state() | {"/device/bypass": 1})
    bitwig.pushes_on("toggle_device_bypass", [("/device/bypass", 0)])

    text = await _call(bitwig, "toggle_device_bypass")

    assert text == "Channel Filter active"


@pytest.mark.asyncio
async def test_bypass_not_confirmed_is_not_resent():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "toggle_device_bypass")

    bitwig.controller.client.toggle_device_bypass.assert_called_once()
    assert "not confirmed" in text
    assert "still active" in text


# ---- toggle_device_window


@pytest.mark.asyncio
async def test_window_confirmed_by_pushed_state():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on("toggle_device_window", [("/device/window", 1)])

    text = await _call(bitwig, "toggle_device_window")

    assert text == "Device window opened"


@pytest.mark.asyncio
async def test_window_that_never_changes_says_native_devices_have_none():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "toggle_device_window")

    assert "not confirmed" in text
    assert "Native Bitwig devices have no window" in text


# ---- enter_device_layer and exit_device_layer


def _layer_state():
    state = _chain_state() | {"/device/name": "FX Layer"}
    state |= {
        "/device/layer/1/exists": 1,
        "/device/layer/1/name": "Saw",
        "/device/layer/1/selected": 0,
        "/device/layer/2/exists": 1,
        "/device/layer/2/name": "Sub",
    }
    return state


@pytest.mark.asyncio
async def test_enter_nonexistent_layer_is_refused():
    bitwig = _Bitwig(_layer_state())

    text = await _call(bitwig, "enter_device_layer", {"layer_index": 3})

    assert text == "FX Layer has no layer 3. Layers: 1 Saw, 2 Sub."
    bitwig.controller.client.enter_device_layer.assert_not_called()


@pytest.mark.asyncio
async def test_enter_empty_layer_says_so():
    """The cursor stays on the parent, so the layer is empty."""
    bitwig = _Bitwig(_layer_state())
    bitwig.pushes_on("enter_device_layer", [("/device/layer/1/selected", 1)])

    text = await _call(bitwig, "enter_device_layer", {"layer_index": 1})

    assert text == (
        "Layer 1 of FX Layer is empty, so the cursor stayed on FX Layer. "
        "Devices can't be inserted into an empty layer yet."
    )


@pytest.mark.asyncio
async def test_enter_layer_replies_with_first_device():
    bitwig = _Bitwig(_layer_state())
    bitwig.pushes_on(
        "enter_device_layer",
        [("/device/layer/1/selected", 1), ("/device/name", "Saw")],
    )

    text = await _call(bitwig, "enter_device_layer", {"layer_index": 1})

    assert text == "Entered layer 1 of FX Layer. First device: Saw"


@pytest.mark.asyncio
async def test_enter_layer_without_pushed_change_is_not_confirmed():
    bitwig = _Bitwig(_layer_state())

    text = await _call(bitwig, "enter_device_layer", {"layer_index": 1})

    assert "Layer 1 of FX Layer not confirmed" in text


@pytest.mark.asyncio
async def test_exit_layer_replies_with_parent():
    bitwig = _Bitwig(_layer_state() | {"/device/name": "Saw"})
    bitwig.pushes_on("exit_device_layer", [("/device/name", "FX Layer")])

    text = await _call(bitwig, "exit_device_layer")

    assert text == "Exited to FX Layer"


@pytest.mark.asyncio
async def test_exit_layer_without_pushed_change_is_not_confirmed():
    bitwig = _Bitwig(_layer_state())

    text = await _call(bitwig, "exit_device_layer")

    assert "Exiting FX Layer not confirmed" in text
