"""Tests for the H9 state service and tools (PRU-37). No MIDI and no Bitwig: a fake pedal answers from the capture.

The presets fixture is the 48/49 reply captured on Tom's pedal (99 presets, real checksums), minus the MIDI clock bytes.
"""

from collections import deque
from pathlib import Path

import pytest

from bitwig_mcp_server.h9 import tools as h9_tools
from bitwig_mcp_server.h9.params import HEX_KNOB_ORDER, RAW_MAX, lookup_algorithm
from bitwig_mcp_server.h9.service import H9NotConnected, H9Service, raw_for
from bitwig_mcp_server.h9.sysex import (
    HEADER,
    PRESETS_DUMP,
    PRESETS_WANT,
    PROGRAM_DUMP,
    PROGRAM_WANT,
    build,
    checksum,
    dump_lines,
    parse_presets,
    sound_fields,
    write_knob,
)

FIXTURE = Path(__file__).parent / "fixtures" / "h9_presets_dump.txt"
PROGRAM_CHANNEL_16 = 0xCF
DELAY_MIX_FIELD = (
    HEX_KNOB_ORDER.index(2) + 1
)  # knob 2 sits at position 9 of the first hex line
MIX_FIELD = (
    HEX_KNOB_ORDER.index(1) + 1
)  # knob 1 (Mix on Digital Delay) sits at position 10


def _load_stored():
    return parse_presets(FIXTURE.read_text(encoding="ascii"))


class FakePedal:
    """Answers the H9's SysEx requests from the captured presets, and keeps the loaded sound."""

    def __init__(self):
        self.stored = _load_stored()
        self.presets_body = FIXTURE.read_text(encoding="ascii").encode("ascii")
        self.sound = self.stored[1].dump  # the sound loaded now
        self.present = True  # False: the MIDI port is gone
        self.silent = False  # True: the port is there but the pedal doesn't answer
        self.replies: deque[list[int]] = deque()
        self.sent: list[bytes] = []

    def opener(self, name):
        if not self.present:
            raise H9NotConnected(f'H9 not connected (no MIDI port containing "{name}")')
        return FakePort(self)

    def handle(self, data: bytes) -> None:
        self.sent.append(data)
        if data == build(PROGRAM_WANT):
            if not self.silent:
                self._reply(PROGRAM_DUMP, self.sound.encode("ascii"))
        elif data == build(PRESETS_WANT):
            if not self.silent:
                self._reply(PRESETS_DUMP, self.presets_body)
        elif data[:5] == bytes([*HEADER, 0x00, PROGRAM_DUMP]):
            self.sound = data[5:-1].decode(
                "ascii"
            )  # a write-back: the whole sound, NUL included
        elif len(data) == 2 and data[0] == PROGRAM_CHANNEL_16:
            self.sound = self.stored[
                data[1] + 1
            ].dump  # loading a preset discards the sound

    def _reply(self, code: int, payload: bytes) -> None:
        message = [*HEADER, 0x01, code, *payload, 0xF7]
        message.insert(10, 0xF8)  # MIDI clock arrives inside SysEx on the real pedal
        self.replies.append(message)

    def count(self, message: bytes) -> int:
        return sum(1 for data in self.sent if data == message)


class FakePort:
    def __init__(self, pedal: FakePedal):
        self._pedal = pedal

    def send(self, data: bytes) -> None:
        self._pedal.handle(bytes(data))

    def read(self):
        return self._pedal.replies.popleft() if self._pedal.replies else None

    def close(self) -> None:
        pass


@pytest.fixture
def pedal():
    return FakePedal()


@pytest.fixture
def service(pedal):
    return H9Service(
        "Port 5",
        poll_interval=0,
        open_port=pedal.opener,
        reply_timeout=0.2,
        sleep=lambda _: None,
    )


# --- presets and framing --------------------------------------------------


def test_fixture_presets_all_decode_and_pass_their_checksums():
    presets = _load_stored()
    assert sorted(presets) == list(range(1, 100))
    assert presets[98].name == "TAPSLAP"
    assert presets[99].name == "LOOPER"
    assert presets[99].state.algorithm == "Looper"


def test_write_knob_refuses_a_bad_checksum():
    broken = FakePedal().stored[1].dump.replace("C_", "C_0", 1)
    with pytest.raises(ValueError, match="checksum"):
        write_knob(broken, DELAY_MIX_FIELD, 0x1000)


def test_write_knob_changes_one_field_and_recomputes_the_checksum():
    original = FakePedal().stored[1].dump
    edited = write_knob(original, DELAY_MIX_FIELD, 0x3FF0)
    lines = dump_lines(edited)
    assert lines[5] == checksum(lines)
    before, after = sound_fields(original), sound_fields(edited)
    assert [i for i, (a, b) in enumerate(zip(before, after)) if a != b] == [
        DELAY_MIX_FIELD
    ]
    assert after[DELAY_MIX_FIELD] == 0x3FF0


# --- reading --------------------------------------------------------------


def test_reply_with_clock_bytes_inside_is_read(service):
    state = service.refresh()
    assert state.preset == 1
    assert state.algorithm == "Digital Delay"
    assert (
        state.preset_name == "DDLY"
    )  # the pedal cuts names to 16 characters; this preset's name is short
    delay_mix = next(k for k in state.knobs if k.knob == 2)
    assert delay_mix.name == "Delay Mix"
    assert delay_mix.raw == 0x4080


def test_refresh_reuses_a_recent_read(service, pedal):
    service.refresh()
    service.refresh(max_age=5.0)
    assert pedal.count(build(PROGRAM_WANT)) == 1


def test_polling_reads_once_per_interval(pedal):
    class FakeStop:
        def __init__(self, results):
            self.results = list(results)
            self.waits = []

        def wait(self, timeout):
            self.waits.append(timeout)
            return self.results.pop(0)

    # Polling is off while the port opens, so no thread starts; the interval is set afterwards and the loop is run here.
    service = H9Service(
        "Port 5",
        poll_interval=0,
        open_port=pedal.opener,
        reply_timeout=0.2,
        sleep=lambda _: None,
    )
    service.refresh()  # opens the port
    service._poll_interval = 2.0
    stop = FakeStop([False, False, False, True])
    service._stop = stop
    service._poll_loop()
    assert stop.waits == [2.0, 2.0, 2.0, 2.0]
    assert (
        pedal.count(build(PROGRAM_WANT)) == 4
    )  # one tool read, then one poll per interval


def test_poll_does_nothing_while_the_port_is_closed(service, pedal):
    service._poll_once()
    assert pedal.sent == []


def test_silent_pedal_is_marked_lost_and_then_recovers(service, pedal):
    service.refresh()
    pedal.silent = True
    with pytest.raises(H9NotConnected, match="no reply"):
        service.refresh()
    assert service.lost_reason is not None
    assert (
        service.last_state is not None and service.last_state.preset == 1
    )  # kept, to report as stale
    pedal.silent = False
    service.refresh()
    assert service.lost_reason is None


def test_missing_port_reports_not_connected(service, pedal):
    pedal.present = False
    with pytest.raises(H9NotConnected, match='no MIDI port containing "Port 5"'):
        service.refresh()
    assert service.last_state is None


# --- setting knobs --------------------------------------------------------


def test_set_by_name_writes_the_whole_sound_and_confirms(service, pedal):
    service.refresh()
    before = sound_fields(pedal.sound)
    result = service.set_parameter(
        "delay mix", 50, None
    )  # name match is case-insensitive
    assert result.confirmed
    assert result.knob.raw == 0x3FF0
    after = sound_fields(pedal.sound)
    assert [i for i, (a, b) in enumerate(zip(before, after)) if a != b] == [
        DELAY_MIX_FIELD
    ]
    lines = dump_lines(pedal.sound)
    assert lines[5] == checksum(lines)
    # The write goes to the pedal before the confirming read
    writes = [
        i
        for i, data in enumerate(pedal.sent)
        if data[:5] == bytes([*HEADER, 0x00, PROGRAM_DUMP])
    ]
    reads = [i for i, data in enumerate(pedal.sent) if data == build(PROGRAM_WANT)]
    assert writes and reads[-1] > writes[-1]


def test_unknown_scale_knob_needs_percent_or_raw(service):
    service.refresh()
    with pytest.raises(ValueError, match="no known units"):
        service.set_parameter("Mix", 50, None)
    assert service.set_parameter("Mix", 50, "percent").knob.raw == 0x3FF0
    assert service.set_parameter("Mix", 0x3FF0, "raw").knob.raw == 0x3FF0


def _writes(pedal: FakePedal) -> int:
    return sum(
        1 for data in pedal.sent if data[:5] == bytes([*HEADER, 0x00, PROGRAM_DUMP])
    )


def test_refused_settings_send_nothing(service, pedal):
    service.refresh()
    writes_before = _writes(pedal)
    cases = [
        ("Nope", 5, None, 'no knob named "Nope"'),
        ("Delay Mix", 150, None, "takes"),
        ("Mix", 120, "percent", "percent must be 0 to 100"),
        ("Mix", 0x8000, "raw", "raw must be a whole number"),
        ("Mix", 5, "db", 'unit must be "percent"'),
    ]
    for name, value, unit, message in cases:
        with pytest.raises(ValueError, match=message):
            service.set_parameter(name, value, unit)
    assert _writes(pedal) == writes_before


def test_raw_for_uses_the_known_range_for_units():
    knob = next(
        k for k in lookup_algorithm(1, 0).knobs if k.knob == 2
    )  # Delay Mix, 0 to 100
    assert raw_for(knob, 0, None) == 0
    assert raw_for(knob, 100, None) == RAW_MAX
    assert raw_for(knob, 50, None) == round(RAW_MAX / 2)


# --- presets --------------------------------------------------------------


def test_select_by_number_sends_the_program_change_on_channel_16(service, pedal):
    service.refresh()
    result = service.select_preset(2)
    assert bytes([PROGRAM_CHANNEL_16, 1]) in pedal.sent
    assert result.confirmed
    assert result.state.preset == 2
    assert result.unsaved is False


def test_select_by_name_resolves_the_stored_preset(service, pedal):
    service.refresh()
    result = service.select_preset("tapslap")
    assert bytes([PROGRAM_CHANNEL_16, 97]) in pedal.sent
    assert result.state.preset == 98


def test_select_flags_an_unsaved_sound_that_will_be_lost(service, pedal):
    pedal.sound = write_knob(
        pedal.stored[1].dump, DELAY_MIX_FIELD, 0x1234
    )  # edited, not saved
    service.refresh()
    result = service.select_preset(2)
    assert result.unsaved is True


def test_select_refuses_bad_numbers_and_names(service):
    service.refresh()
    with pytest.raises(ValueError, match="1 to 99"):
        service.select_preset(100)
    with pytest.raises(ValueError, match="1 to 99"):
        service.select_preset(0)
    with pytest.raises(ValueError, match='no stored preset is called "NOPE"'):
        service.select_preset("NOPE")


# --- the tools ------------------------------------------------------------


@pytest.fixture
def tool_service(service, monkeypatch):
    monkeypatch.setattr(h9_tools, "get_h9_service", lambda: service)
    return service


def test_status_tool_lists_knobs_by_name(tool_service):
    text = h9_tools.run_h9_tool("h9_status", {})
    assert text.startswith('Preset 1 "DDLY", algorithm Digital Delay')
    assert "  2 Delay Mix: " in text
    assert "  1 Mix: raw 0x36c9" in text


def test_status_tool_reports_not_connected_with_last_known_state(tool_service, pedal):
    h9_tools.run_h9_tool("h9_status", {})
    pedal.silent = True  # the port is still open but the pedal has stopped answering
    tool_service._read_at = (
        -1000.0
    )  # the cached read is old, so the next status asks the pedal
    text = h9_tools.run_h9_tool("h9_status", {})
    assert text.startswith("H9 not connected")
    assert "Last known state" in text


def test_list_presets_tool(tool_service):
    text = h9_tools.run_h9_tool("h9_list_presets", {})
    assert text.startswith("99 stored presets")
    assert "TAPSLAP" in text


def test_set_parameter_tool_reports_the_read_back(tool_service):
    text = h9_tools.run_h9_tool("h9_set_parameter", {"name": "Delay Mix", "value": 50})
    assert (
        text == "Set Delay Mix to 50 (raw 0x3ff0). Read back from the pedal, confirmed."
    )


def test_select_tool_reports_the_new_preset(tool_service):
    text = h9_tools.run_h9_tool("h9_select_preset", {"preset": 2})
    assert text.startswith('Selected preset 2 "')


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("h9_select_preset", {"preset": True}),
        ("h9_select_preset", {"preset": 2.0}),
        ("h9_set_parameter", {"name": "Delay Mix", "value": "5"}),
        ("h9_set_parameter", {"name": "", "value": 5}),
        ("h9_set_parameter", {"name": "Delay Mix", "value": True}),
    ],
)
def test_bad_tool_arguments_raise(tool_service, name, arguments):
    with pytest.raises(ValueError):
        h9_tools.run_h9_tool(name, arguments)
