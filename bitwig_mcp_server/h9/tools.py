"""The four H9 tools: argument checks and the text they reply with (PRU-37).

These tools don't need Bitwig. Each one talks to the H9 through the state service. Problems with the pedal come back as
text that says what happened (missing port, no answer, busy, empty list), with the last known state where there is one.
Only bad arguments raise.
"""

from __future__ import annotations

from typing import Any

from bitwig_mcp_server.h9.params import RAW_MAX, H9State, KnobState
from bitwig_mcp_server.h9.service import (
    H9Error,
    H9Service,
    PresetList,
    SelectResult,
    SetResult,
    describe_saved_at,
    get_h9_service,
)

# A status request reuses a read this recent, so a burst of calls doesn't hammer the pedal.
STATUS_MAX_AGE = 0.5


def run_h9_tool(name: str, arguments: dict[str, Any]) -> str:
    """Run one H9 tool and return its reply text. Raises ValueError for bad arguments."""
    service = get_h9_service()
    try:
        if name == "h9_status":
            return format_state(service.refresh(max_age=STATUS_MAX_AGE))
        if name == "h9_list_presets":
            return _list_presets(service, arguments)
        if name == "h9_select_preset":
            return _select_preset(service, arguments)
        if name == "h9_set_parameter":
            return _set_parameter(service, arguments)
    except H9Error as error:
        return _unavailable(service, error)
    raise ValueError(f"unknown H9 tool: {name}")


def format_state(state: H9State) -> str:
    lines = [
        f'Preset {state.preset} "{state.preset_name}", algorithm {state.algorithm} ({state.module_name}).',
    ]
    lines += [
        f"  {knob.knob} {knob.name}: {_describe_knob(knob)}" for knob in state.knobs
    ]
    return "\n".join(lines)


def _describe_knob(knob: KnobState) -> str:
    if knob.value is not None:
        unit = f" {knob.unit}" if knob.unit else ""
        note = "" if knob.verified else " (scale not yet verified on the pedal)"
        return f"{knob.value:g}{unit} (raw 0x{knob.raw:04x}){note}"
    percent = knob.raw / RAW_MAX * 100
    return f"raw 0x{knob.raw:04x}, {percent:.1f} % of range (no known units)"


def _unavailable(service: H9Service, error: H9Error) -> str:
    """The pedal's problem as text, with the last known state (and its age) when there is one."""
    last = service.last_state
    if last is None:
        return str(error)
    return f"{error}\nLast known state, read {service.age():.0f} s ago:\n{format_state(last)}"


def _list_presets(service: H9Service, arguments: dict[str, Any]) -> str:
    refresh = arguments.get("refresh", False)
    if not isinstance(refresh, bool):
        raise ValueError("refresh must be true or false")
    presets = service.load_presets(refresh=refresh)
    return _presets_text(presets)


def _presets_text(presets: PresetList) -> str:
    listed = presets.presets
    lines = [
        f"{len(listed)} stored presets, read from the pedal {describe_saved_at(presets.saved_at)} "
        "(names are cut to 16 characters):"
    ]
    for number in sorted(listed):
        preset = listed[number]
        lines.append(
            f"{number:>2}  {preset.name:<16}  {preset.state.algorithm} ({preset.state.module_name})"
        )
    return "\n".join(lines)


def _select_preset(service: H9Service, arguments: dict[str, Any]) -> str:
    target = arguments.get("preset")
    if isinstance(target, bool) or not isinstance(target, (int, str)):
        raise ValueError("preset must be a number 1 to 99 or a stored preset name")
    return _select_text(service.select_preset(target))


def _select_text(result: SelectResult) -> str:
    state = result.state
    if result.confirmed:
        text = (
            f'Selected preset {state.preset} "{state.preset_name}", algorithm {state.algorithm}. '
            "Read back from the pedal."
        )
    else:
        text = (
            f'Sent the program change, but the pedal reads preset {state.preset} "{state.preset_name}". '
            "Not confirmed; check the pedal."
        )
    if result.unsaved is None:
        text += (
            "\nNote: couldn't check for unsaved edits, because the preset list isn't loaded. "
            "Run h9_list_presets once to enable the check."
        )
    elif result.unsaved:
        text += (
            "\nNote: the sound loaded before the switch differed from its stored preset, so its unsaved "
            "edits are gone."
        )
    return text


def _set_parameter(service: H9Service, arguments: dict[str, Any]) -> str:
    name = arguments.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError('name must be the knob name, e.g. "Delay Mix"')
    value = arguments.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("value must be a number")
    unit = arguments.get("unit")
    if unit is not None and not isinstance(unit, str):
        raise ValueError('unit must be "percent" or "raw"')
    return _set_text(service.set_parameter(name, float(value), unit))


def _set_text(result: SetResult) -> str:
    knob = result.knob
    if not result.confirmed:
        return (
            f"Sent {knob.name} as raw 0x{result.raw_sent:04x}, but the pedal reads raw 0x{knob.raw:04x}. "
            "Not confirmed; check the pedal."
        )
    # The read-back confirms the value the pedal stores. It does not show that the audio changed.
    return (
        f"Set {knob.name} to {_describe_knob(knob)}. The pedal's stored value reads back as sent; "
        "this does not check the audio."
    )
