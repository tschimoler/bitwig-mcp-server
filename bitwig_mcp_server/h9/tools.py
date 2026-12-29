"""The four H9 tools: argument checks and the text they reply with (PRU-37).

These tools don't need Bitwig. Each one talks to the H9 through the state service and reports "H9 not connected"
when the pedal can't be reached, rather than raising.
"""

from __future__ import annotations

from typing import Any

from bitwig_mcp_server.h9.params import RAW_MAX, H9State, KnobState
from bitwig_mcp_server.h9.service import (
    H9NotConnected,
    H9Service,
    SelectResult,
    SetResult,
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
            return _list_presets(service)
        if name == "h9_select_preset":
            return _select_preset(service, arguments)
        if name == "h9_set_parameter":
            return _set_parameter(service, arguments)
    except H9NotConnected as error:
        return _not_connected(service, error)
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


def _not_connected(service: H9Service, error: H9NotConnected) -> str:
    last = service.last_state
    if last is None:
        return str(error)
    return f"{error}\nLast known state, read {service.age():.0f} s ago:\n{format_state(last)}"


def _list_presets(service: H9Service) -> str:
    presets = service.presets(refresh=True)
    lines = [f"{len(presets)} stored presets (names are cut to 16 characters):"]
    for number in sorted(presets):
        preset = presets[number]
        lines.append(
            f"{number:>2}  {preset.name:<16}  {preset.state.algorithm} ({preset.state.module_name})"
        )
    return "\n".join(lines)


def _select_preset(service: H9Service, arguments: dict[str, Any]) -> str:
    target = arguments.get("preset")
    if isinstance(target, bool) or not isinstance(target, (int, str)):
        raise ValueError("preset must be a number 1 to 99 or a stored preset name")
    result = service.select_preset(target)
    return _select_text(result)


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
    if result.unsaved:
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
    result = service.set_parameter(name, float(value), unit)
    return _set_text(result)


def _set_text(result: SetResult) -> str:
    knob = result.knob
    if not result.confirmed:
        return (
            f"Sent {knob.name} as raw 0x{result.raw_sent:04x}, but the pedal reads raw 0x{knob.raw:04x}. "
            "Not confirmed; check the pedal."
        )
    return f"Set {knob.name} to {_describe_knob(knob)}. Read back from the pedal, confirmed."
