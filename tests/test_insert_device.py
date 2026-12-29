"""
Tests for insert_device and load_preset.

The rig plays Bitwig for one track: a device chain, and a browser that lists results
16 to a page. Each client call pushes what Bitwig would send back, and the pushes
land when the tool waits, as in test_device_writes.
"""

from unittest.mock import call

import pytest

from .test_device_writes import _Bitwig, _call, _sibling

SLOTS = 4


class _Rig:
    def __init__(
        self, chain=(), selected=None, results=(), track="Drums", kind="device"
    ):
        self.chain = list(chain)
        self.selected = selected  # 1-based slot of the cursor device, or None
        self.results = list(results)
        self.kind = kind
        self.pos = None  # 0-based index of the selected browser result
        self.browsing = False
        self.anchor_slot = None
        self.position = "after"
        self.loaded = None
        state = {
            **self._chain_pushes(),
            **self._browser_pushes(),
            "/track/selected/name": track or "",
        }
        self.bitwig = _Bitwig(state)
        self._wire()

    # What Bitwig pushes

    def _chain_pushes(self):
        name = self.chain[self.selected - 1] if self.selected else ""
        pushes = {
            "/device/exists": int(self.selected is not None),
            "/device/name": name,
        }
        for slot in range(1, SLOTS + 1):
            device = self.chain[slot - 1] if slot <= len(self.chain) else None
            pushes |= _sibling(slot, device, selected=int(slot == self.selected))
        return pushes

    def _browser_pushes(self):
        page = 0 if self.pos is None else self.pos // 16
        selected = None if self.pos is None else self.pos % 16 + 1
        # A filter column with a name, so the open browser isn't seeded again
        pushes = {
            "/browser/isActive": int(self.browsing),
            "/browser/filter/1/exists": 1,
        }
        pushes["/browser/filter/1/name"] = "Type"
        for slot in range(1, 17):
            index = page * 16 + slot - 1
            present = index < len(self.results)
            pushes[f"/browser/result/{slot}/exists"] = int(present)
            pushes[f"/browser/result/{slot}/name"] = (
                self.results[index] if present else ""
            )
            pushes[f"/browser/result/{slot}/isSelected"] = int(slot == selected)
        return pushes

    # What Bitwig does with each client call

    def _wire(self):
        bitwig = self.bitwig
        bitwig.pushes_on("select_device_sibling", self._select)
        bitwig.pushes_on("add_eq", self._add_eq)
        bitwig.pushes_on("remove_device", self._remove)
        bitwig.pushes_on("browse_for_device", self._open_device)
        bitwig.pushes_on("browse_for_preset", self._open_preset)
        bitwig.pushes_on("navigate_browser_result", self._move)
        bitwig.pushes_on("commit_browser_selection", self._commit)
        bitwig.pushes_on("cancel_browser", self._cancel)

    def _select(self, slot):
        self.selected = slot
        return list(self._chain_pushes().items())

    def _add_eq(self):
        self.chain.append("EQ+")
        self.selected = len(self.chain)
        return list(self._chain_pushes().items())

    def _remove(self):
        del self.chain[self.selected - 1]
        self.selected = None
        return list(self._chain_pushes().items())

    def _open(self, kind, position):
        self.kind = kind
        self.browsing = True
        self.pos = None
        self.position = position or "after"
        self.anchor_slot = self.selected
        return list(self._browser_pushes().items())

    def _open_device(self, position):
        return self._open("device", position)

    def _open_preset(self):
        return self._open("preset", None)

    def _move(self, direction):
        if direction == "+":
            new = 0 if self.pos is None else self.pos + 1
        elif self.pos:
            new = self.pos - 1
        else:
            return []
        if new >= len(self.results):
            return []  # Past the end: nothing changes, which is how a walk ends
        self.pos = new
        return list(self._browser_pushes().items())

    def _commit(self):
        name = self.results[self.pos]
        self.browsing = False
        if self.kind == "device":
            at = self.anchor_slot if self.position == "after" else self.anchor_slot - 1
            self.chain.insert(at, name)
            self.selected = at + 1
        else:
            self.loaded = name
        return list(self._chain_pushes().items()) + [("/browser/isActive", 0)]

    def _cancel(self):
        self.browsing = False
        return [("/browser/isActive", 0)]


DEVICES = [f"Effect {i:02d}" for i in range(35)] + ["FX Layer", "Zebra"]


@pytest.mark.asyncio
async def test_insert_after_last_device_on_the_first_page():
    rig = _Rig(
        chain=["HW Instrument"],
        selected=1,
        results=["Analog Filter", "Compressor", "Delay-2"],
    )

    text = await _call(rig.bitwig, "insert_device", {"name": "Compressor"})

    assert rig.chain == ["HW Instrument", "Compressor"]
    assert text == (
        "Inserted Compressor after HW Instrument. "
        "Chain: 1 HW Instrument, 2 Compressor"
    )
    rig.bitwig.controller.client.navigate_browser_result.assert_has_calls(
        [call("+"), call("+")]
    )
    assert rig.bitwig.controller.client.navigate_browser_result.call_count == 2


@pytest.mark.asyncio
async def test_a_name_on_the_third_page_is_found_by_stepping_through():
    rig = _Rig(chain=["HW Instrument"], selected=1, results=DEVICES)

    text = await _call(rig.bitwig, "insert_device", {"name": "FX Layer"})

    assert text.startswith("Inserted FX Layer after HW Instrument.")
    # 35 names come before it, so 36 steps, and no step back
    navigate = rig.bitwig.controller.client.navigate_browser_result
    assert navigate.call_args_list == [call("+")] * 36


@pytest.mark.asyncio
async def test_a_unique_prefix_walks_back_to_its_result():
    rig = _Rig(
        chain=["HW Instrument"],
        selected=1,
        results=["Compressor", "Delay-2", "Limiter", "Reverb"],
    )

    text = await _call(rig.bitwig, "insert_device", {"name": "Limit"})

    assert text.startswith("Inserted Limiter after HW Instrument.")
    # Four results, then one more "+" that changes nothing: the end of the list.
    # Then one step back to Limiter.
    navigate = rig.bitwig.controller.client.navigate_browser_result
    assert navigate.call_args_list == [call("+")] * 5 + [call("-")]


@pytest.mark.asyncio
async def test_an_ambiguous_prefix_cancels_and_names_the_matches():
    rig = _Rig(
        chain=["HW Instrument"],
        selected=1,
        results=["Compressor", "Delay-2", "Delay-4"],
    )

    text = await _call(rig.bitwig, "insert_device", {"name": "Delay"})

    assert text == (
        'Nothing was changed: "Delay" matches more than one device: Delay-2, Delay-4. '
        "Use the full name."
    )
    rig.bitwig.controller.client.commit_browser_selection.assert_not_called()
    rig.bitwig.controller.client.cancel_browser.assert_called_once_with()
    assert rig.chain == ["HW Instrument"]


@pytest.mark.asyncio
async def test_a_missing_name_cancels_and_suggests_the_closest():
    rig = _Rig(chain=["HW Instrument"], selected=1, results=["Compressor", "Delay-2"])

    text = await _call(rig.bitwig, "insert_device", {"name": "Compresor"})

    assert text.startswith('Nothing was changed: no device named "Compresor".')
    assert "Closest: Compressor" in text
    rig.bitwig.controller.client.commit_browser_selection.assert_not_called()
    rig.bitwig.controller.client.cancel_browser.assert_called_once_with()


@pytest.mark.asyncio
async def test_insert_on_an_empty_track_adds_an_eq_and_removes_it_after():
    rig = _Rig(chain=[], selected=None, results=["Delay-2", "Reverb"])

    text = await _call(rig.bitwig, "insert_device", {"name": "Delay-2"})

    assert rig.chain == ["Delay-2"]
    client = rig.bitwig.controller.client
    client.add_eq.assert_called_once_with()
    client.remove_device.assert_called_once_with()
    assert "Inserted Delay-2 after EQ+." in text
    assert "Removed EQ+." in text


@pytest.mark.asyncio
async def test_after_device_and_before_position_pick_the_anchor():
    rig = _Rig(
        chain=["Channel Filter", "HW Instrument"],
        selected=2,
        results=["Compressor"],
    )

    text = await _call(
        rig.bitwig,
        "insert_device",
        {"name": "Compressor", "after_device": "channel filter", "position": "before"},
    )

    assert rig.chain == ["Compressor", "Channel Filter", "HW Instrument"]
    assert text.startswith("Inserted Compressor before Channel Filter.")


@pytest.mark.asyncio
async def test_unknown_after_device_sends_nothing():
    rig = _Rig(chain=["HW Instrument"], selected=1, results=["Compressor"])

    text = await _call(
        rig.bitwig, "insert_device", {"name": "Compressor", "after_device": "Nope"}
    )

    assert text == (
        'Nothing was inserted. No device named "Nope" on this track. '
        "Devices: 1 HW Instrument."
    )
    rig.bitwig.controller.client.browse_for_device.assert_not_called()


@pytest.mark.asyncio
async def test_insert_with_no_track_selected_sends_nothing():
    rig = _Rig(results=["Compressor"], track=None)

    text = await _call(rig.bitwig, "insert_device", {"name": "Compressor"})

    assert text == (
        "No track is selected, so there is nowhere to insert. Call select_track first."
    )
    rig.bitwig.controller.client.add_eq.assert_not_called()
    rig.bitwig.controller.client.browse_for_device.assert_not_called()


@pytest.mark.asyncio
async def test_load_preset_walks_the_preset_browser_and_reports_the_device():
    rig = _Rig(
        chain=["Compressor"],
        selected=1,
        results=["Hard Limit", "Soft Compression"],
        kind="preset",
    )

    text = await _call(rig.bitwig, "load_preset", {"name": "Soft Compression"})

    rig.bitwig.controller.client.browse_for_preset.assert_called_once_with()
    rig.bitwig.controller.client.commit_browser_selection.assert_called_once_with()
    assert rig.loaded == "Soft Compression"
    assert rig.chain == ["Compressor"]
    assert text.startswith("Loaded Soft Compression onto Compressor.")


@pytest.mark.asyncio
async def test_load_preset_with_no_device_selected_sends_nothing():
    rig = _Rig(chain=[], selected=None, results=["Soft Compression"], kind="preset")

    text = await _call(rig.bitwig, "load_preset", {"name": "Soft Compression"})

    assert "No device is selected" in text
    rig.bitwig.controller.client.browse_for_preset.assert_not_called()


@pytest.mark.asyncio
async def test_insert_device_requires_a_name():
    rig = _Rig()

    text = await _call(rig.bitwig, "insert_device", {})

    assert "Missing required argument: name" in text
    rig.bitwig.controller.client.browse_for_device.assert_not_called()
