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

    text = await _call(bitwig, "navigate_device", {"direction": "next"})

    bitwig.controller.client.navigate_device.assert_called_once_with("next")
    assert "not confirmed" in text
    assert "still on Channel Filter" in text


def _full_page_state():
    """Eight devices D1..D8 on one bank page, with D8 selected."""
    state = _chain_state() | {"/device/name": "D8"}
    for slot in range(1, 9):
        state |= _sibling(slot, f"D{slot}", selected=int(slot == 8))
    return state


@pytest.mark.asyncio
async def test_previous_on_first_device_of_short_chain_sends_nothing():
    """Slot 1 with sibling slot 8 empty: the chain fits one page, so this is the first."""
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "navigate_device", {"direction": "previous"})

    assert text == "Already at the first device: Channel Filter"
    bitwig.controller.client.navigate_device.assert_not_called()


@pytest.mark.asyncio
async def test_previous_on_slot_one_with_slot_eight_present_is_sent():
    """Slot 8 is filled, so there may be earlier pages: send and wait, no refusal."""
    state = _chain_state() | _sibling(8, "Last")
    for slot in range(4, 8):
        state |= _sibling(slot)  # the bank page reports every slot, filled or not
    bitwig = _Bitwig(state)
    bitwig.pushes_on(
        "navigate_device",
        [
            ("/device/name", "Last"),
            ("/device/sibling/1/selected", 0),
            ("/device/sibling/8/name", "Last"),
            ("/device/sibling/8/selected", 1),
        ],
    )

    text = await _call(bitwig, "navigate_device", {"direction": "previous"})

    bitwig.controller.client.navigate_device.assert_called_once_with("previous")
    assert text == "Selected Last (slot 8)"


@pytest.mark.asyncio
async def test_next_on_last_device_of_full_page_is_not_refused():
    """Slot 8 is never judged as the last device, since more pages may follow."""
    bitwig = _Bitwig(_full_page_state())
    bitwig.pushes_on(
        "navigate_device",
        [
            ("/device/name", "D1"),
            ("/device/sibling/1/selected", 1),
            ("/device/sibling/8/selected", 0),
        ],
    )

    text = await _call(bitwig, "navigate_device", {"direction": "next"})

    bitwig.controller.client.navigate_device.assert_called_once_with("next")
    assert text == "Selected D1 (slot 1)"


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

    assert text == (
        "The cursor stayed on FX Layer: layer 1 is probably empty. "
        "Devices can't be inserted into an empty layer yet."
    )
    assert bitwig.controller.server.wait_until.call_args.args[1] == 3.0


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


# ---- remove_device


def _push_chain(*names, selected=None):
    """Pushes that make the device bank page show `names` in slot order."""
    pushes = []
    for slot in range(1, 4):
        name = names[slot - 1] if slot <= len(names) else None
        pushes.extend(_sibling(slot, name, selected=int(name == selected)).items())
    return pushes


@pytest.mark.asyncio
async def test_remove_with_a_different_name_sends_nothing():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "remove_device", {"expected_name": "EQ+"})

    assert text == (
        'Not removed: the selected device is "Channel Filter", not "EQ+". '
        "Check get_selected_device before retrying."
    )
    bitwig.controller.client.remove_device.assert_not_called()


@pytest.mark.asyncio
async def test_remove_first_device_selects_the_one_that_moved_up():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on(
        "remove_device", _push_chain("HW Instrument") + [("/device/exists", 0)]
    )
    bitwig.pushes_on(
        "select_device_sibling",
        [
            ("/device/name", "HW Instrument"),
            ("/device/sibling/1/selected", 1),
            ("/device/exists", 1),
        ],
    )

    text = await _call(bitwig, "remove_device", {"expected_name": "Channel Filter"})

    bitwig.controller.client.remove_device.assert_called_once_with()
    bitwig.controller.client.select_device_sibling.assert_called_once_with(1)
    assert text == (
        "Removed Channel Filter. Chain: 1 HW Instrument. Selected HW Instrument (slot 1)"
    )


@pytest.mark.asyncio
async def test_remove_later_device_selects_the_one_before_it():
    state = _chain_state() | {"/device/name": "HW Instrument"}
    state |= _sibling(1, "Channel Filter") | _sibling(2, "HW Instrument", selected=1)
    bitwig = _Bitwig(state)
    bitwig.pushes_on(
        "remove_device", _push_chain("Channel Filter") + [("/device/exists", 0)]
    )
    bitwig.pushes_on(
        "select_device_sibling",
        [
            ("/device/name", "Channel Filter"),
            ("/device/sibling/1/selected", 1),
            ("/device/exists", 1),
        ],
    )

    text = await _call(bitwig, "remove_device", {"expected_name": "HW Instrument"})

    bitwig.controller.client.select_device_sibling.assert_called_once_with(1)
    assert text == (
        "Removed HW Instrument. Chain: 1 Channel Filter. Selected Channel Filter (slot 1)"
    )


@pytest.mark.asyncio
async def test_remove_last_device_says_the_track_has_none_left():
    state = _chain_state() | _sibling(2)
    state["/device/name"] = "Channel Filter"
    bitwig = _Bitwig(state)
    bitwig.pushes_on("remove_device", _push_chain() + [("/device/exists", 0)])

    text = await _call(bitwig, "remove_device", {"expected_name": "Channel Filter"})

    assert text == "Removed Channel Filter. The track has no devices left."
    bitwig.controller.client.select_device_sibling.assert_not_called()


@pytest.mark.asyncio
async def test_remove_neighbour_selection_not_confirmed_is_not_resent():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on(
        "remove_device", _push_chain("HW Instrument") + [("/device/exists", 0)]
    )

    text = await _call(bitwig, "remove_device", {"expected_name": "Channel Filter"})

    bitwig.controller.client.select_device_sibling.assert_called_once_with(1)
    assert text.startswith(
        "Removed Channel Filter. Chain: 1 HW Instrument. Selecting HW Instrument"
    )
    assert "It was not sent again" in text


@pytest.mark.asyncio
async def test_remove_is_not_sent_again_when_unconfirmed():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "remove_device", {"expected_name": "Channel Filter"})

    bitwig.controller.client.remove_device.assert_called_once_with()
    assert "not confirmed" in text
    assert "It was not sent again" in text


@pytest.mark.asyncio
async def test_remove_matches_names_ignoring_fancy_dashes():
    state = _chain_state() | {"/device/name": "EQ\u2013+"}
    state |= _sibling(1, "EQ\u2013+", selected=1)
    bitwig = _Bitwig(state)
    bitwig.pushes_on("remove_device", _push_chain("HW Instrument"))

    text = await _call(bitwig, "remove_device", {"expected_name": "EQ-+"})

    assert text.startswith("Removed EQ")


# ---- duplicate_device


@pytest.mark.asyncio
async def test_duplicate_marks_the_copy_in_the_reply():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on(
        "duplicate_device",
        _push_chain("Channel Filter", "Channel Filter", "HW Instrument"),
    )

    text = await _call(bitwig, "duplicate_device")

    bitwig.controller.client.duplicate_device.assert_called_once_with()
    assert text == (
        "Duplicated Channel Filter. Chain: 1 Channel Filter, "
        "2 Channel Filter (copy), 3 HW Instrument"
    )


@pytest.mark.asyncio
async def test_duplicate_not_confirmed_is_not_resent():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "duplicate_device")

    bitwig.controller.client.duplicate_device.assert_called_once_with()
    assert "not confirmed" in text


@pytest.mark.asyncio
async def test_duplicate_with_no_device_sends_nothing():
    bitwig = _Bitwig({"/device/exists": 0})

    text = await _call(bitwig, "duplicate_device")

    assert "No device is selected" in text
    bitwig.controller.client.duplicate_device.assert_not_called()


# ---- select_parameter_page


def _pages(*names):
    """The parameter pages in the current bank, in slot order."""
    state = {}
    for slot in range(1, 9):
        name = names[slot - 1] if slot <= len(names) else None
        state[f"/device/page/{slot}/exists"] = int(name is not None)
        state[f"/device/page/{slot}/name"] = name or ""
        state[f"/device/page/{slot}/selected"] = int(name == "Comp")
    return state


@pytest.mark.asyncio
async def test_select_page_by_slot_number_is_sent_once():
    state = _chain_state() | _pages("Comp", "Filter")
    bitwig = _Bitwig(state)
    bitwig.pushes_on(
        "select_device_page",
        [("/device/page/selected/name", "Filter"), ("/device/page/2/selected", 1)],
    )

    text = await _call(bitwig, "select_parameter_page", {"page": 2})

    bitwig.controller.client.select_device_page.assert_called_once_with(2)
    assert "Device: Channel Filter" in text


@pytest.mark.asyncio
async def test_select_page_by_name_pages_the_bank_until_found():
    state = _chain_state() | _pages("Comp", "Filter")
    bitwig = _Bitwig(state)
    bitwig.pushes_on(
        "page_device_parameter_bank",
        [(f"/device/page/{s}/exists", 0) for s in range(1, 9)]
        + [("/device/page/1/exists", 1), ("/device/page/1/name", "9-16")],
    )
    bitwig.pushes_on(
        "select_device_page",
        [("/device/page/selected/name", "9-16")],
    )

    text = await _call(bitwig, "select_parameter_page", {"page": "9-16"})

    bitwig.controller.client.page_device_parameter_bank.assert_called_once_with("next")
    bitwig.controller.client.select_device_page.assert_called_once_with(1)
    assert "9-16" in text


@pytest.mark.asyncio
async def test_select_page_not_found_after_the_bank_wraps():
    state = _chain_state() | _pages("Comp", "Filter")
    bitwig = _Bitwig(state)
    # The first page of the bank is "Other", then paging wraps back to Comp and Filter
    banks = [_pages("Other"), _pages("Comp", "Filter")]
    bitwig.pushes_on(
        "page_device_parameter_bank",
        lambda _direction: [(k, v) for k, v in banks.pop(0).items()],
    )

    text = await _call(bitwig, "select_parameter_page", {"page": "Nope"})

    assert text == 'No parameter page "Nope". Pages in this bank: Comp, Filter.'
    assert bitwig.controller.client.page_device_parameter_bank.call_count == 2
    bitwig.controller.client.select_device_page.assert_not_called()


@pytest.mark.asyncio
async def test_select_page_out_of_range_is_refused():
    bitwig = _Bitwig(_chain_state() | _pages("Comp"))

    text = await _call(bitwig, "select_parameter_page", {"page": 9})

    assert "between 1 and 8" in text
    bitwig.controller.client.select_device_page.assert_not_called()


# ---- reset_device_parameter


@pytest.mark.asyncio
async def test_reset_empty_slot_is_refused():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "reset_device_parameter", {"param_index": 3})

    assert "has no parameter 3" in text
    bitwig.controller.client.reset_device_parameter.assert_not_called()


@pytest.mark.asyncio
async def test_reset_replies_with_the_new_display_value():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on(
        "reset_device_parameter",
        [("/device/param/2/value", 20), ("/device/param/2/valueStr", "-60.0 dB")],
    )

    text = await _call(bitwig, "reset_device_parameter", {"param_index": 2})

    bitwig.controller.client.reset_device_parameter.assert_called_once_with(2)
    assert text == "Threshold reset to -60.0 dB (raw 20)"


@pytest.mark.asyncio
async def test_reset_without_pushed_value_is_not_resent():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "reset_device_parameter", {"param_index": 2})

    bitwig.controller.client.reset_device_parameter.assert_called_once_with(2)
    assert "already be at its default" in text


# ---- next_device_page / previous_device_page


@pytest.mark.asyncio
async def test_next_device_page_replies_with_the_new_chain():
    bitwig = _Bitwig(_chain_state())
    bitwig.pushes_on("page_device_bank", [("/device/sibling/1/name", "EQ+")])

    text = await _call(bitwig, "next_device_page")

    bitwig.controller.client.page_device_bank.assert_called_once_with("next")
    assert text.startswith("Devices: 1 EQ+")


@pytest.mark.asyncio
async def test_previous_device_page_with_no_change_says_so():
    bitwig = _Bitwig(_chain_state())

    text = await _call(bitwig, "previous_device_page")

    bitwig.controller.client.page_device_bank.assert_called_once_with("previous")
    assert "did not change" in text
    assert "first page of devices" in text


# ---- nothing selected, but the chain still has devices


@pytest.mark.asyncio
async def test_navigate_selects_from_a_chain_when_nothing_is_selected():
    state = _chain_state() | {"/device/exists": 0}
    bitwig = _Bitwig(state)
    bitwig.pushes_on(
        "navigate_device",
        [
            ("/device/exists", 1),
            ("/device/name", "HW Instrument"),
            ("/device/sibling/2/selected", 1),
        ],
    )

    text = await _call(bitwig, "navigate_device", {"direction": "next"})

    bitwig.controller.client.navigate_device.assert_called_once_with("next")
    assert text == "Selected HW Instrument (slot 2)"


@pytest.mark.asyncio
async def test_sibling_selects_from_a_chain_when_nothing_is_selected():
    state = _chain_state() | {"/device/exists": 0}
    bitwig = _Bitwig(state)
    bitwig.pushes_on(
        "select_device_sibling",
        [
            ("/device/exists", 1),
            ("/device/name", "HW Instrument"),
            ("/device/sibling/2/selected", 1),
        ],
    )

    text = await _call(bitwig, "select_device_sibling", {"sibling_index": 2})

    bitwig.controller.client.select_device_sibling.assert_called_once_with(2)
    assert text == "Selected HW Instrument (slot 2)"


@pytest.mark.asyncio
async def test_navigate_on_an_empty_track_is_still_refused():
    bitwig = _Bitwig({"/device/exists": 0, "/device/sibling/1/exists": 0})

    text = await _call(bitwig, "navigate_device", {"direction": "next"})

    assert "No device is selected" in text
    bitwig.controller.client.navigate_device.assert_not_called()
