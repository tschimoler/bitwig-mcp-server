"""Tests for the H9 state service and tools (PRU-37). No MIDI and no Bitwig: a fake pedal answers from the capture.

The presets fixture is the 49 reply captured on Tom's pedal (99 presets, real checksums), minus the MIDI clock bytes.
Time is faked: sleeping advances the clock, so the write gap can be checked on the wire.
"""

from collections import deque
from pathlib import Path

import pytest

from bitwig_mcp_server.h9 import tools as h9_tools
from bitwig_mcp_server.h9.params import HEX_KNOB_ORDER, RAW_MAX, lookup_algorithm
from bitwig_mcp_server.h9.service import (
    H9Busy,
    H9NoPresetList,
    H9NotConnected,
    H9Service,
    H9Unresponsive,
    raw_for,
)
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
)  # knob 2 (Delay Mix) is at position 9 of the first hex line
WRITE_HEADER = bytes([*HEADER, 0x00, PROGRAM_DUMP])


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakePedal:
    """Answers the H9's SysEx requests from the captured presets, and keeps the loaded sound."""

    def __init__(self, clock):
        self.clock = clock
        self.stored = parse_presets(FIXTURE.read_text(encoding="ascii"))
        self.presets_body = FIXTURE.read_text(encoding="ascii").encode("ascii")
        self.sound = self.stored[1].dump  # the sound loaded now
        self.present = True  # False: the MIDI port is gone
        self.silent = False  # True: the port is there but the pedal doesn't answer
        self.noise_60 = False  # True: H9 Control's function 0x60 traffic arrives around every reply and write
        self.empty_presets = (
            False  # True: the pedal answers the preset-list request with an empty dump
        )
        self.on_presets = (
            None  # called when the preset list is requested, before the reply
        )
        self.replies: deque[list[int]] = deque()
        self.sent: list[bytes] = []
        self.sent_at: list[float] = []

    def opener(self, name):
        if not self.present:
            raise H9NotConnected(f'H9 not connected (no MIDI port containing "{name}")')
        return FakePort(self)

    def handle(self, data: bytes) -> None:
        self.sent.append(data)
        self.sent_at.append(self.clock())
        if data == build(PROGRAM_WANT):
            if not self.silent:
                self._reply(PROGRAM_DUMP, self.sound.encode("ascii"))
        elif data == build(PRESETS_WANT):
            if self.on_presets is not None:
                self.on_presets()
            if not self.silent:
                self._reply(
                    PRESETS_DUMP, b"" if self.empty_presets else self.presets_body
                )
        elif data[:5] == WRITE_HEADER:
            self.sound = data[5:-1].decode(
                "ascii"
            )  # a write-back: the whole sound, NUL included
            if self.noise_60:
                self.replies.append(
                    [*HEADER, 0x01, 0x60, 0x01, 0x02, 0xF7]
                )  # the pedal's notice after a write
        elif len(data) == 2 and data[0] == PROGRAM_CHANNEL_16:
            self.sound = self.stored[
                data[1] + 1
            ].dump  # loading a preset discards the sound

    def _reply(self, code: int, payload: bytes) -> None:
        if self.noise_60:
            self.replies.append(
                [*HEADER, 0x01, 0x60, 0x0A, 0x0B, 0xF7]
            )  # H9 Control traffic, not our reply
        message = [*HEADER, 0x01, code, *payload, 0xF7]
        message.insert(10, 0xF8)  # MIDI clock arrives inside SysEx on the real pedal
        self.replies.append(message)

    def count(self, message: bytes) -> int:
        return sum(1 for data in self.sent if data == message)

    def writes(self) -> list[float]:
        return [
            t for data, t in zip(self.sent, self.sent_at) if data[:5] == WRITE_HEADER
        ]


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
def clock():
    return FakeClock()


@pytest.fixture
def pedal(clock):
    return FakePedal(clock)


@pytest.fixture
def make_service(pedal, clock):
    def make(**overrides):
        options = {
            "poll_interval": 0,  # no thread in tests; _poll_once is called directly
            "open_port": pedal.opener,
            "reply_timeout": 0.2,
            "presets_timeout": 5.0,
            "write_gap": 1.0,
            "clock": clock,
            "sleep": clock.sleep,
        }
        options.update(overrides)
        return H9Service("Port 5", **options)

    return make


@pytest.fixture
def service(make_service):
    return make_service()


# --- presets and framing --------------------------------------------------


def test_fixture_presets_all_decode_and_pass_their_checksums():
    presets = parse_presets(FIXTURE.read_text(encoding="ascii"))
    assert sorted(presets) == list(range(1, 100))
    assert presets[98].name == "TAPSLAP"
    assert presets[99].name == "LOOPER"
    assert presets[99].state.algorithm == "Looper"


def test_write_knob_refuses_a_bad_checksum(pedal):
    broken = pedal.stored[1].dump.replace("C_", "C_0", 1)
    with pytest.raises(ValueError, match="checksum"):
        write_knob(broken, DELAY_MIX_FIELD, 0x1000)


def test_write_knob_changes_one_field_and_recomputes_the_checksum(pedal):
    original = pedal.stored[1].dump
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


def test_polling_reads_once_per_interval(pedal, make_service):
    class FakeStop:
        def __init__(self, results):
            self.results = list(results)
            self.waits = []

        def wait(self, timeout):
            self.waits.append(timeout)
            return self.results.pop(0)

    # Polling is off while the port opens, so no thread starts; the interval is set afterwards and the loop run here.
    service = make_service()
    service.refresh()
    service._poll_interval = 2.0
    stop = FakeStop([False, False, False, True])
    service._stop = stop
    service._poll_loop()
    assert stop.waits == [2.0, 2.0, 2.0, 2.0]
    assert (
        pedal.count(build(PROGRAM_WANT)) == 4
    )  # one tool read, then one poll per interval


def test_poll_reopens_a_closed_port_and_reads(service, pedal):
    service._poll_once()
    assert service.last_state is not None
    assert pedal.count(build(PROGRAM_WANT)) == 1


def test_unanswered_request_keeps_the_port_and_polling_recovers(service, pedal):
    service.refresh()
    pedal.silent = True
    with pytest.raises(H9Unresponsive, match="didn't answer"):
        service.refresh()
    assert service._port is not None  # the port stays open: the pedal may just be busy
    assert service.lost_reason is not None
    assert (
        service.last_state is not None and service.last_state.preset == 1
    )  # kept, to report as stale

    pedal.silent = False
    service._poll_once()  # the next poll succeeds and updates the state
    assert service.lost_reason is None


def test_missing_port_reports_not_connected(service, pedal):
    pedal.present = False
    with pytest.raises(H9NotConnected, match='no MIDI port containing "Port 5"'):
        service.refresh()
    assert service.last_state is None


def test_h9_control_traffic_is_skipped_not_taken_as_a_reply(service, pedal):
    pedal.noise_60 = True
    state = service.refresh()
    assert state.preset == 1
    service.set_parameter("Delay Mix", 50, None)
    assert service.refresh().knobs[1].raw == 0x3FF0


def test_empty_preset_list_says_what_to_do(service, pedal):
    pedal.empty_presets = True
    with pytest.raises(H9NoPresetList, match="power-cycle"):
        service.load_presets(refresh=True)


def test_nothing_else_is_answered_while_the_preset_list_is_read(service, pedal):
    seen = {}

    def during_the_list():
        with pytest.raises(H9Busy):
            service.refresh()
        before = pedal.count(build(PROGRAM_WANT))
        service._poll_once()  # polls skip while busy
        seen["polled"] = pedal.count(build(PROGRAM_WANT)) - before

    pedal.on_presets = during_the_list
    service.load_presets(refresh=True)
    assert seen["polled"] == 0
    assert service.busy_reason is None
    assert service.refresh().preset == 1  # answers again once the list is in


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
    writes = [i for i, data in enumerate(pedal.sent) if data[:5] == WRITE_HEADER]
    reads = [i for i, data in enumerate(pedal.sent) if data == build(PROGRAM_WANT)]
    assert writes and reads[-1] > writes[-1]


def test_unknown_scale_knob_needs_percent_or_raw(service):
    service.refresh()
    with pytest.raises(ValueError, match="no known units"):
        service.set_parameter("Mix", 50, None)
    assert service.set_parameter("Mix", 50, "percent").knob.raw == 0x3FF0
    assert service.set_parameter("Mix", 0x3FF0, "raw").knob.raw == 0x3FF0


def test_back_to_back_writes_are_at_least_the_gap_apart_on_the_wire(service, pedal):
    service.refresh()
    service.set_parameter("Delay Mix", 40, None)
    service.set_parameter("Delay Mix", 60, None)
    first, second = pedal.writes()
    assert second - first >= 1.0


def test_first_write_after_a_preset_change_waits_out_the_gap(service, pedal):
    service.refresh()
    service.select_preset(2)
    service.set_parameter("Delay Mix", 40, None)
    change = pedal.sent_at[pedal.sent.index(bytes([PROGRAM_CHANNEL_16, 1]))]
    assert pedal.writes()[0] - change >= 1.0


def test_refused_settings_send_nothing(service, pedal):
    service.refresh()
    writes_before = len(pedal.writes())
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
    assert len(pedal.writes()) == writes_before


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


def test_select_never_asks_the_pedal_for_the_preset_list(service, pedal):
    service.refresh()
    result = service.select_preset(2)
    assert pedal.count(build(PRESETS_WANT)) == 0
    assert result.unsaved is None  # not checked: the list isn't loaded


def test_select_by_name_needs_the_list_loaded(service):
    service.refresh()
    with pytest.raises(ValueError, match="h9_list_presets"):
        service.select_preset("tapslap")


def test_select_by_name_once_the_list_is_loaded(service, pedal):
    service.load_presets(refresh=True)
    result = service.select_preset("tapslap")
    assert bytes([PROGRAM_CHANNEL_16, 97]) in pedal.sent
    assert result.state.preset == 98


def test_select_flags_an_unsaved_sound_that_will_be_lost(service, pedal):
    service.load_presets(refresh=True)
    pedal.sound = write_knob(
        pedal.stored[1].dump, DELAY_MIX_FIELD, 0x1234
    )  # edited, not saved
    service.refresh()
    assert service.select_preset(2).unsaved is True


def test_select_reports_a_matching_sound_as_saved(service, pedal):
    service.load_presets(refresh=True)
    service.refresh()
    assert service.select_preset(2).unsaved is False


def test_select_refuses_bad_numbers_and_names(service):
    service.load_presets(refresh=True)
    service.refresh()
    with pytest.raises(ValueError, match="1 to 99"):
        service.select_preset(100)
    with pytest.raises(ValueError, match="1 to 99"):
        service.select_preset(0)
    with pytest.raises(ValueError, match='no stored preset is called "NOPE"'):
        service.select_preset("NOPE")


def test_preset_list_is_read_once_then_kept_in_memory(service, pedal):
    service.load_presets()
    service.load_presets()
    assert pedal.count(build(PRESETS_WANT)) == 1


def test_preset_list_is_saved_and_reloaded_without_the_pedal(
    make_service, pedal, tmp_path
):
    path = tmp_path / "h9-presets.json"
    make_service(presets_path=path).load_presets(refresh=True)
    assert path.exists()
    assert pedal.count(build(PRESETS_WANT)) == 1

    reloaded = make_service(presets_path=path)
    listed = reloaded.cached_presets()
    assert listed is not None and listed.presets[98].name == "TAPSLAP"
    reloaded.load_presets()  # from the saved copy
    assert pedal.count(build(PRESETS_WANT)) == 1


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


def test_status_tool_reports_an_unanswering_pedal_with_last_known_state(
    tool_service, pedal
):
    h9_tools.run_h9_tool("h9_status", {})
    pedal.silent = True
    tool_service._read_at = (
        -1000.0
    )  # the cached read is old, so the next status asks the pedal
    text = h9_tools.run_h9_tool("h9_status", {})
    assert text.startswith("The H9 didn't answer")
    assert "Last known state" in text


def test_status_tool_reports_a_missing_port_as_not_connected(tool_service, pedal):
    pedal.present = False
    text = h9_tools.run_h9_tool("h9_status", {})
    assert text.startswith("H9 not connected")


def test_status_during_the_preset_list_answers_at_once_with_busy(tool_service, pedal):
    h9_tools.run_h9_tool("h9_status", {})
    texts = {}

    def during_the_list():
        texts["status"] = h9_tools.run_h9_tool("h9_status", {})

    pedal.on_presets = during_the_list
    h9_tools.run_h9_tool("h9_list_presets", {"refresh": True})
    assert texts["status"].startswith("The H9 is busy sending its preset list")
    assert "Last known state" in texts["status"]


def test_list_presets_tool_uses_the_saved_list_unless_refreshed(tool_service, pedal):
    text = h9_tools.run_h9_tool("h9_list_presets", {})
    assert text.startswith("99 stored presets, read from the pedal")
    assert "TAPSLAP" in text
    h9_tools.run_h9_tool("h9_list_presets", {})
    assert pedal.count(build(PRESETS_WANT)) == 1
    h9_tools.run_h9_tool("h9_list_presets", {"refresh": True})
    assert pedal.count(build(PRESETS_WANT)) == 2


def test_list_presets_tool_says_what_to_do_about_an_empty_list(tool_service, pedal):
    pedal.empty_presets = True
    text = h9_tools.run_h9_tool("h9_list_presets", {"refresh": True})
    assert "power-cycle" in text


def test_set_parameter_tool_reports_the_read_back(tool_service):
    text = h9_tools.run_h9_tool("h9_set_parameter", {"name": "Delay Mix", "value": 50})
    assert text.startswith("Set Delay Mix to 50 (raw 0x3ff0).")
    assert "does not check the audio" in text


def test_select_tool_says_when_the_unsaved_check_could_not_run(tool_service):
    text = h9_tools.run_h9_tool("h9_select_preset", {"preset": 2})
    assert text.startswith('Selected preset 2 "')
    assert "couldn't check for unsaved edits" in text


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("h9_select_preset", {"preset": True}),
        ("h9_select_preset", {"preset": 2.0}),
        ("h9_set_parameter", {"name": "Delay Mix", "value": "5"}),
        ("h9_set_parameter", {"name": "", "value": 5}),
        ("h9_set_parameter", {"name": "Delay Mix", "value": True}),
        ("h9_list_presets", {"refresh": "yes"}),
    ],
)
def test_bad_tool_arguments_raise(tool_service, name, arguments):
    with pytest.raises(ValueError):
        h9_tools.run_h9_tool(name, arguments)
