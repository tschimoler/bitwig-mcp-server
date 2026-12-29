"""Tests for set_device_parameter_by_name: finding a parameter and setting it in its units.

The fake device shows each parameter through a display function of its raw 0-127
value, as DrivenByMoss pushes valueStr. Pages come in banks of 8, as the device shows
them, and the device's page and bank state changes when the client pages it.
"""

from typing import Any, Callable, List, Optional, Tuple
from unittest.mock import call

import pytest

from bitwig_mcp_server.mcp.tools import execute_tool

from .test_device_writes import _Bitwig, _call

Page = Tuple[str, List[Tuple[str, Callable[[int], str]]]]


def _linear_db(raw: int) -> str:
    """-60 dB at raw 0, 0 dB at raw 127."""
    return f"{-60 + raw * 60 / 127:.1f} dB"


def _attack_ms(raw: int) -> str:
    """Exponential: 1.00 ms at raw 34, 70.8 ms at raw 127."""
    ms = 70.8 ** ((raw - 34) / 93)
    return f"{ms:.2f} ms" if ms < 10 else f"{ms:.1f} ms"


def _ratio(raw: int) -> str:
    return f"{1 + raw * 19 / 127:.2f}:1"


def _cutoff_hz(raw: int) -> str:
    """Logarithmic from 20 Hz to 20 kHz."""
    return f"{20 * 1000 ** (raw / 127):.0f} Hz"


def _percent(raw: int) -> str:
    return f"{raw / 127 * 100:.0f} %"


_FILTERS = [
    "Low Pass",
    "High Pass",
    "Band Pass",
    "Notch",
    "Low Shelf",
    "High Shelf",
    "Peak",
    "All Pass",
]


def _filter_type(raw: int) -> str:
    """Eight named steps, 16 raw values each."""
    return _FILTERS[min(raw // 16, 7)]


def _wobble(raw: int) -> str:
    """Goes up and down: not a curve a search can follow."""
    return f"{(raw * 37) % 100} dB"


COMP: Page = (
    "Comp",
    [("Threshold", _linear_db), ("Attack", _attack_ms), ("Ratio", _ratio)],
)
FILTER: Page = ("Filter", [("Filter Type", _filter_type), ("Cutoff", _cutoff_hz)])


class _Device:
    """A device whose parameter pages are shown in banks of 8, as DrivenByMoss does."""

    def __init__(self, pages: List[Page], page: int = 0):
        self.pages = pages
        self.page = page
        self.bank = 0
        self.raw: dict = {}
        self.bitwig: Optional[_Bitwig] = None

    def wire(self, bitwig: _Bitwig) -> None:
        self.bitwig = bitwig
        bitwig.state.update(self.render())
        client = bitwig.controller.client
        client.set_device_parameter.side_effect = self._set
        client.select_device_page.side_effect = self._select
        client.page_device_parameter_bank.side_effect = self._bank

    def render(self) -> List[Tuple[str, Any]]:
        """Every address the tools read, as Bitwig would push them now."""
        bank_pages = self.pages[self.bank * 8 : self.bank * 8 + 8]
        out: List[Tuple[str, Any]] = [
            ("/device/exists", 1),
            ("/device/name", "Compressor"),
            ("/device/page/selected/name", self.pages[self.page][0]),
        ]
        for slot in range(1, 9):
            exists = slot <= len(bank_pages)
            out.append((f"/device/page/{slot}/exists", int(exists)))
            out.append(
                (f"/device/page/{slot}/name", bank_pages[slot - 1][0] if exists else "")
            )
        params = self.pages[self.page][1]
        for i in range(1, 9):
            if i <= len(params):
                pname, shown = params[i - 1]
                raw = self.raw.get((self.page, i), 0)
                out += [
                    (f"/device/param/{i}/exists", 1),
                    (f"/device/param/{i}/name", pname),
                    (f"/device/param/{i}/value", raw),
                    (f"/device/param/{i}/valueStr", shown(raw)),
                ]
            else:
                out.append((f"/device/param/{i}/exists", 0))
        return out

    def _set(self, index: int, raw: float) -> None:
        self.raw[(self.page, index)] = int(raw)
        self.bitwig.queued.extend(self.render())

    def _select(self, slot: int) -> None:
        self.page = self.bank * 8 + slot - 1
        self.bitwig.queued.extend(self.render())

    def _bank(self, direction: str) -> None:
        banks = -(-len(self.pages) // 8)
        self.bank = (self.bank + 1) % banks
        self.bitwig.queued.extend(self.render())


def _wired(*pages: Page, page: int = 0) -> _Bitwig:
    bitwig = _Bitwig({})
    _Device(list(pages), page).wire(bitwig)
    return bitwig


# ---- finding and setting numbers


@pytest.mark.asyncio
async def test_linear_threshold_lands_on_the_exact_step():
    bitwig = _wired(COMP)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "threshold", "value": "-18 dB"}
    )

    assert text == "Threshold = -18.0 dB (raw 89)"
    bitwig.controller.client.set_device_parameter.assert_called_with(1, 89)


@pytest.mark.asyncio
async def test_threshold_between_two_steps_reports_the_nearest_one():
    bitwig = _wired(COMP)

    text = await _call(
        bitwig,
        "set_device_parameter_by_name",
        {"name": "Threshold", "value": "-18.5 dB"},
    )

    assert text == "Threshold = -18.4 dB (asked -18.5 dB; nearest step, raw 88)"


@pytest.mark.asyncio
async def test_log_attack_is_found_by_its_display_not_a_formula():
    bitwig = _wired(COMP)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Attack", "value": "10 ms"}
    )

    assert text == "Attack = 9.88 ms (asked 10 ms; nearest step, raw 84)"


@pytest.mark.asyncio
async def test_ratio_is_found_by_its_display():
    bitwig = _wired(COMP)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Ratio", "value": "4:1"}
    )

    assert text == "Ratio = 3.99:1 (asked 4:1; nearest step, raw 20)"


@pytest.mark.asyncio
async def test_percent_is_found_by_its_display():
    page: Page = ("Mix", [("Mix", _percent)])
    bitwig = _wired(page)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Mix", "value": "50 %"}
    )

    assert text == "Mix = 50 % (raw 63)"


@pytest.mark.asyncio
async def test_kilohertz_is_compared_in_hertz():
    bitwig = _wired(FILTER)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Cutoff", "value": "1 kHz"}
    )

    assert text == "Cutoff = 1004 Hz (asked 1 kHz; nearest step, raw 72)"


# ---- named values


@pytest.mark.asyncio
async def test_named_value_is_found_by_stepping_through_the_labels():
    bitwig = _wired(FILTER)

    text = await _call(
        bitwig,
        "set_device_parameter_by_name",
        {"name": "Filter Type", "value": "notch"},
    )

    assert text == "Filter Type = Notch (raw 48)"


@pytest.mark.asyncio
async def test_named_value_that_no_step_shows_lists_the_labels():
    bitwig = _wired(FILTER)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Filter Type", "value": "Comb"}
    )

    assert text.startswith(
        'Filter Type has no value "Comb". Values it shows: Low Pass, '
    )
    assert "All Pass" in text
    assert "Put back to raw 0." in text


@pytest.mark.asyncio
async def test_a_name_for_a_numeric_parameter_is_refused():
    bitwig = _wired(COMP)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Threshold", "value": "On"}
    )

    assert "Threshold shows numbers" in text
    assert "Give the value with its unit." in text


# ---- refusals


@pytest.mark.asyncio
async def test_value_outside_the_range_is_refused_with_the_range_and_restored():
    bitwig = _wired(COMP)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Threshold", "value": "5 dB"}
    )

    assert 'Threshold ranges from "-60.0 dB" at raw 0, "0.0 dB" at raw 127' in text
    assert "5 dB is outside that. Not set. Put back to raw 0." in text
    assert bitwig.controller.client.set_device_parameter.call_args == call(1, 0)


@pytest.mark.asyncio
async def test_unit_the_parameter_does_not_have_is_refused():
    bitwig = _wired(COMP)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Threshold", "value": "4:1"}
    )

    assert "Threshold is shown as" in text
    assert "not in :1. Not set." in text
    assert bitwig.controller.client.set_device_parameter.call_args == call(1, 0)


@pytest.mark.asyncio
async def test_display_that_turns_back_is_refused_and_not_guessed_at():
    page: Page = ("Wobble", [("Wobble", _wobble)])
    bitwig = _wired(page)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Wobble", "value": "50 dB"}
    )

    assert "does not rise steadily" in text
    assert "Not set." in text


@pytest.mark.asyncio
async def test_empty_name_is_refused_by_the_tool():
    bitwig = _wired(COMP)

    result = await execute_tool(
        bitwig.controller, "set_device_parameter_by_name", {"name": " ", "value": "1"}
    )

    assert result[0].text == "Error: Missing required argument: name"
    bitwig.controller.client.set_device_parameter.assert_not_called()


@pytest.mark.asyncio
async def test_parameter_name_on_two_places_on_one_page_is_ambiguous():
    page: Page = ("Comp", [("Gain", _linear_db), ("Gain", _percent)])
    bitwig = _wired(page)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Gain", "value": "-3 dB"}
    )

    assert '"Gain" matches 2 parameters on this page (1 Gain, 2 Gain)' in text
    bitwig.controller.client.set_device_parameter.assert_not_called()


# ---- finding the parameter


@pytest.mark.asyncio
async def test_name_not_on_the_selected_page_is_found_on_another_page():
    bitwig = _wired(COMP, FILTER)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Cutoff", "value": "1 kHz"}
    )

    assert text == "Cutoff = 1004 Hz (asked 1 kHz; nearest step, raw 72)"
    bitwig.controller.client.select_device_page.assert_called_with(2)


@pytest.mark.asyncio
async def test_name_on_a_later_bank_is_found_after_paging_the_bank():
    pages: List[Page] = [(f"Page {k}", [(f"Knob {k}", _percent)]) for k in range(1, 9)]
    pages.append(("Wet", [("Mix", _percent)]))
    bitwig = _wired(*pages)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Mix", "value": "50 %"}
    )

    assert text == "Mix = 50 % (raw 63)"
    bitwig.controller.client.page_device_parameter_bank.assert_called_once_with("next")
    bitwig.controller.client.select_device_page.assert_called_with(1)


@pytest.mark.asyncio
async def test_name_not_found_lists_the_parameters_and_returns_to_the_page():
    bitwig = _wired(COMP, FILTER)

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Drive", "value": "3 dB"}
    )

    assert text.startswith('No parameter "Drive" on this device. Parameters by page: ')
    assert "Comp: 1 Threshold, 2 Attack, 3 Ratio" in text
    assert "Filter: 1 Filter Type, 2 Cutoff" in text
    assert bitwig.controller.client.select_device_page.call_args_list[-1] == call(1)
    bitwig.controller.client.set_device_parameter.assert_not_called()


@pytest.mark.asyncio
async def test_no_device_selected_is_refused():
    bitwig = _Bitwig({"/device/exists": 0})

    text = await _call(
        bitwig, "set_device_parameter_by_name", {"name": "Threshold", "value": "-18 dB"}
    )

    bitwig.controller.client.set_device_parameter.assert_not_called()
    assert "No device is selected" in text
