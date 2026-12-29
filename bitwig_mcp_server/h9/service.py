"""The H9 state service: reads and sets the Eventide H9 over MIDI (PRU-37).

The service opens one MIDI in/out pair on first use and keeps the last decoded preset. While the port is open it polls
the preset every ``poll_interval`` seconds (0 turns polling off). Each request waits for its reply before the next one
starts, so replies can't interleave. Bitwig must not also send SysEx to the same port (see the README).

When the pedal stops answering, the state is kept but marked lost, the port is closed, and the next tool call tries to
open it again. No tool raises for a missing pedal: they report "H9 not connected".
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, TypeVar

from bitwig_mcp_server.h9.params import (
    HEX_KNOB_ORDER,
    RAW_MAX,
    H9State,
    KnobSpec,
    KnobState,
    decode,
    lookup_algorithm,
    value_to_raw,
)
from bitwig_mcp_server.h9.sysex import (
    PRESETS_DUMP,
    PRESETS_WANT,
    PROGRAM_DUMP,
    PROGRAM_WANT,
    StoredPreset,
    build,
    parse,
    parse_presets,
    sound_fields,
    strip_realtime,
    write_knob,
)

logger = logging.getLogger(__name__)

H9_TOOL_NAMES = frozenset(
    {"h9_status", "h9_list_presets", "h9_select_preset", "h9_set_parameter"}
)

MAX_PRESET = 99
REPLY_TIMEOUT = 1.0  # a current-preset reply took 193-330 ms on the pedal
PRESETS_TIMEOUT = 30.0  # the 99-preset dump is about 24 KB
SELECT_SETTLE = 0.5  # seconds after a program change before the pedal is read back
SELECT_CONFIRM = (
    3.0  # seconds to wait for the pedal to show the preset that was selected
)
PROGRAM_CHANNEL_16 = 0xCF  # program change on channel 16, where the pedal listens (system variable 203 = 17)

_T = TypeVar("_T")


class H9NotConnected(Exception):
    """The pedal can't be reached: its MIDI port is missing, or it stopped replying."""


class MidiPort(Protocol):
    """The part of a MIDI in/out pair the service uses."""

    def send(self, data: bytes) -> None: ...

    def read(self) -> list[int] | None:
        """Return the next complete MIDI message, or None when nothing is waiting."""
        ...

    def close(self) -> None: ...


PortOpener = Callable[[str], MidiPort]


def _port_index(ports: list[str], name: str) -> int:
    for index, port in enumerate(ports):
        if name.lower() in port.lower():
            return index
    raise H9NotConnected(f'H9 not connected (no MIDI port containing "{name}")')


class _RtMidiPort:
    """A MIDI in/out pair on python-rtmidi, found by a substring of the port name."""

    def __init__(self, name: str) -> None:
        import rtmidi  # type: ignore[import-untyped]  # python-rtmidi ships no stubs; imported here so the module loads anyway

        self._in = rtmidi.MidiIn()
        self._out = rtmidi.MidiOut()
        try:
            self._in.open_port(_port_index(self._in.get_ports(), name))
            self._out.open_port(_port_index(self._out.get_ports(), name))
        except H9NotConnected:
            self.close()
            raise
        self._in.ignore_types(sysex=False, timing=True, active_sense=True)

    def send(self, data: bytes) -> None:
        self._out.send_message(list(data))

    def read(self) -> list[int] | None:
        event = self._in.get_message()
        return None if event is None else list(event[0])

    def close(self) -> None:
        for port in (self._in, self._out):
            try:
                port.close_port()
            except Exception:  # already closed, or never opened
                logger.debug("closing a MIDI port failed", exc_info=True)


def open_rtmidi_port(name: str) -> MidiPort:
    return _RtMidiPort(name)


def raw_for(knob: KnobSpec, value: float, unit: str | None) -> int:
    """Return the raw knob value for a value given in units, as a percentage, or as a raw value.

    ``unit`` None means real units; the knob must have a known scale. ``"percent"`` is 0-100 of the knob's full
    range, and ``"raw"`` is the pedal's own 0-RAW_MAX. Raises ValueError when the value can't be used.
    """
    if not math.isfinite(value):
        raise ValueError(f"value must be a finite number, got {value}")
    if unit is None:
        if knob.scale != "linear":
            raise ValueError(
                f'{knob.name} has no known units on this pedal: give unit="percent" (0 to 100 of its range) '
                f'or unit="raw" (0 to {RAW_MAX})'
            )
        return value_to_raw(knob, value)
    if unit == "percent":
        if not 0 <= value <= 100:
            raise ValueError(f"percent must be 0 to 100, got {value:g}")
        return round(value / 100 * RAW_MAX)
    if unit == "raw":
        if value != int(value) or not 0 <= value <= RAW_MAX:
            raise ValueError(
                f"raw must be a whole number 0 to {RAW_MAX}, got {value:g}"
            )
        return int(value)
    raise ValueError(f'unit must be "percent", "raw", or left out, got "{unit}"')


@dataclass(frozen=True)
class SelectResult:
    state: H9State  # what the pedal shows after the program change
    confirmed: bool  # the pedal shows the preset that was asked for
    unsaved: bool  # the sound loaded before the switch differed from its stored preset, so it is gone now


@dataclass(frozen=True)
class SetResult:
    knob: KnobState  # the knob as the pedal reads it back
    raw_sent: int
    confirmed: bool  # the read-back value is the one sent


class H9Service:
    """Reads and sets one H9 on a MIDI port whose name contains ``port_name``."""

    def __init__(
        self,
        port_name: str,
        *,
        poll_interval: float = 2.0,
        open_port: PortOpener = open_rtmidi_port,
        reply_timeout: float = REPLY_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._port_name = port_name
        self._poll_interval = poll_interval
        self._open_port = open_port
        self._reply_timeout = reply_timeout
        self._sleep = sleep
        self._lock = threading.RLock()
        self._port: MidiPort | None = None
        self._stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._state: H9State | None = None
        self._dump = ""
        self._read_at = 0.0
        self._lost: str | None = (
            None  # why the pedal stopped answering; None while it answers
        )
        self._presets: dict[int, StoredPreset] | None = None

    # --- reading -----------------------------------------------------------

    @property
    def last_state(self) -> H9State | None:
        """The last preset read, even if the pedal has since stopped answering."""
        return self._state

    @property
    def lost_reason(self) -> str | None:
        return self._lost

    def age(self) -> float:
        """Seconds since the last successful read."""
        return time.monotonic() - self._read_at

    def refresh(self, max_age: float = 0.0) -> H9State:
        """Return the current preset, reading the pedal unless the last read is younger than ``max_age`` seconds."""
        with self._lock:
            if (
                self._state is not None
                and self._lost is None
                and max_age > 0
                and self.age() < max_age
            ):
                return self._state
            return self._read_state()

    def presets(self, refresh: bool = False) -> dict[int, StoredPreset]:
        """The stored presets, keyed by number. Read from the pedal once, unless ``refresh`` is set."""
        with self._lock:
            if self._presets is None or refresh:
                payload = self._call(
                    lambda port: self._request(
                        port, build(PRESETS_WANT), PRESETS_DUMP, PRESETS_TIMEOUT
                    )
                )
                self._presets = parse_presets(payload.decode("ascii", errors="replace"))
            return self._presets

    # --- changing the pedal -----------------------------------------------

    def select_preset(self, target: int | str) -> SelectResult:
        """Load a stored preset by number or name, then read the pedal back to confirm it.

        Loading a preset discards the unsaved sound, so the sound is read first and flagged if it differs from its
        stored preset.
        """
        with self._lock:
            number = self._preset_number(target)
            before = self._read_state()
            stored = self.presets().get(before.preset)
            unsaved = stored is not None and sound_fields(stored.dump) != sound_fields(
                self._dump
            )
            self._call(lambda port: port.send(bytes([PROGRAM_CHANNEL_16, number - 1])))
            after = self._settle(number)
            return SelectResult(
                state=after, confirmed=after.preset == number, unsaved=unsaved
            )

    def set_parameter(self, name: str, value: float, unit: str | None) -> SetResult:
        """Set one knob of the current algorithm by name, by writing the whole preset back and reading it again.

        The pedal sends no reply to a write, so the read-back is the only confirmation. Nothing is resent.
        """
        with self._lock:
            state = self._read_state()
            spec = lookup_algorithm(state.module, state.algorithm_index)
            wanted = name.strip().lower()
            matches = [knob for knob in state.knobs if knob.name.lower() == wanted]
            if not matches:
                names = ", ".join(knob.name for knob in state.knobs)
                raise ValueError(
                    f'{state.algorithm} has no knob named "{name}". Its knobs are: {names}'
                )
            knob = matches[0]
            raw = raw_for(
                next(k for k in spec.knobs if k.knob == knob.knob), value, unit
            )
            text = write_knob(self._dump, HEX_KNOB_ORDER.index(knob.knob) + 1, raw)
            payload = text.encode("ascii")
            self._call(lambda port: port.send(build(PROGRAM_DUMP, payload)))
            after = self._read_state()
            read_back = next(k for k in after.knobs if k.knob == knob.knob)
            return SetResult(
                knob=read_back, raw_sent=raw, confirmed=read_back.raw == raw
            )

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            self._drop_port()

    # --- internals ---------------------------------------------------------

    def _preset_number(self, target: int | str) -> int:
        if isinstance(target, int) and not isinstance(target, bool):
            number = target
        else:
            text = str(target).strip()
            if not text:
                raise ValueError(
                    "preset must be a number 1 to 99 or a stored preset name"
                )
            if not text.isdigit():
                return self._number_by_name(text)
            number = int(text)
        if not 1 <= number <= MAX_PRESET:
            raise ValueError(f"preset number must be 1 to {MAX_PRESET}, got {number}")
        return number

    def _number_by_name(self, text: str) -> int:
        """Find a stored preset by name. Names are cut to 16 characters, so the full name also matches its first 16."""
        key = text.upper()
        presets = list(self.presets().values())
        # An exact name (or the first 16 characters of the given name) wins over a partial match.
        matches = [p for p in presets if p.name.upper() in {key, key[:16]}]
        if not matches:
            matches = [p for p in presets if key in p.name.upper()]
        if not matches:
            raise ValueError(f'no stored preset is called "{text}"')
        if len(matches) > 1:
            numbers = ", ".join(str(p.number) for p in matches)
            raise ValueError(
                f'"{text}" matches several presets ({numbers}); give the number'
            )
        return matches[0].number

    def _settle(self, number: int) -> H9State:
        self._sleep(SELECT_SETTLE)
        state = self._read_state()
        deadline = time.monotonic() + SELECT_CONFIRM
        while state.preset != number and time.monotonic() < deadline:
            self._sleep(0.25)
            state = self._read_state()
        return state

    def _read_state(self) -> H9State:
        """Read and decode the current preset. The caller holds the lock."""
        payload = self._call(
            lambda port: self._request(
                port, build(PROGRAM_WANT), PROGRAM_DUMP, self._reply_timeout
            )
        )
        text = payload.decode("ascii", errors="replace")
        state = decode(text)
        previous = self._state
        if previous is not None and (
            previous.preset,
            previous.module,
            previous.algorithm_index,
        ) != (
            state.preset,
            state.module,
            state.algorithm_index,
        ):
            logger.info(
                "H9 preset changed: %d %s -> %d %s",
                previous.preset,
                previous.algorithm,
                state.preset,
                state.algorithm,
            )
        self._state, self._dump, self._read_at, self._lost = (
            state,
            text,
            time.monotonic(),
            None,
        )
        return state

    def _request(
        self, port: MidiPort, message: bytes, reply_code: int, timeout: float
    ) -> bytes:
        while port.read() is not None:  # drop anything left over from before
            pass
        port.send(message)
        deadline = time.monotonic() + timeout
        while True:
            reply = self._next_sysex(port, deadline)
            if reply is None:
                raise TimeoutError(f"no 0x{reply_code:02X} reply in {timeout:g} s")
            parsed = parse(reply)
            if parsed is not None and parsed[1] == reply_code:
                return parsed[2]

    def _next_sysex(self, port: MidiPort, deadline: float) -> list[int] | None:
        """Return the next complete SysEx message, or None at the deadline."""
        buffer: list[int] = []
        in_sysex = False
        while time.monotonic() < deadline:
            chunk = port.read()
            if chunk is None:
                self._sleep(0.002)
                continue
            data = strip_realtime(chunk)
            if data[:1] == [0xF0]:
                buffer, in_sysex = [], True
            if not in_sysex:
                continue
            buffer.extend(data)
            if buffer[-1:] == [0xF7]:
                return buffer
        return None

    def _call(self, action: Callable[[MidiPort], _T]) -> _T:
        """Run one action on the port, opening it if needed. A failure marks the pedal lost and raises H9NotConnected."""
        with self._lock:
            try:
                return action(self._ensure_port())
            except H9NotConnected as error:
                self._mark_lost(str(error))
                raise
            except (TimeoutError, OSError) as error:
                reason = f'H9 not connected (no reply from the pedal on the MIDI port matching "{self._port_name}": {error})'
                self._mark_lost(reason)
                raise H9NotConnected(reason) from error

    def _ensure_port(self) -> MidiPort:
        if self._port is None:
            self._port = self._open_port(self._port_name)
            logger.info("H9 MIDI port opened (matching %r)", self._port_name)
            self._start_polling()
        return self._port

    def _mark_lost(self, reason: str) -> None:
        self._lost = reason
        self._drop_port()
        logger.warning("H9 lost: %s", reason)

    def _drop_port(self) -> None:
        if self._port is not None:
            try:
                self._port.close()
            finally:
                self._port = None

    def _start_polling(self) -> None:
        if self._poll_interval > 0 and self._poll_thread is None:
            self._poll_thread = threading.Thread(
                target=self._poll_loop, name="h9-poll", daemon=True
            )
            self._poll_thread.start()

    def _poll_loop(self) -> None:
        while not self._stop.wait(self._poll_interval):
            self._poll_once()

    def _poll_once(self) -> None:
        with self._lock:
            if (
                self._port is None
            ):  # not open: nothing to poll until a tool call opens it
                return
            try:
                self._read_state()
            except (H9NotConnected, ValueError) as error:
                logger.warning("H9 poll failed: %s", error)


_service: H9Service | None = None
_service_lock = threading.Lock()


def get_h9_service() -> H9Service:
    """The process-wide service, built from settings on first use."""
    global _service
    with _service_lock:
        if _service is None:
            from bitwig_mcp_server.settings import get_settings

            settings = get_settings()
            _service = H9Service(
                settings.h9_midi_port, poll_interval=settings.h9_poll_interval
            )
        return _service


__all__ = [
    "H9_TOOL_NAMES",
    "H9NotConnected",
    "H9Service",
    "MidiPort",
    "SelectResult",
    "SetResult",
    "get_h9_service",
    "raw_for",
]
