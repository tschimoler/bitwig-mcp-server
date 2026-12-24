"""Tests for the H9 algorithm catalogue and preset-dump decoding (PRU-36). No MIDI, no Bitwig."""

import pytest

from bitwig_mcp_server.h9.params import (
    HEX_KNOB_ORDER,
    RAW_MAX,
    decode,
    encode_knob,
    load_catalog,
    lookup_algorithm,
    value_to_raw,
)

# The preset dump captured on Tom's pedal (docs/h9-sysex.md, "Current preset dump"): Digital Delay, module 1.
CAPTURED_DUMP = "\r\n".join(
    [
        "[1] 0 5 1",
        " 0 4400 7fe0 294e 6794 5d00 5aac 5179 34fa 421f 5ea0 0",
        " 0 0 0 0 0 0 0 0 0 50e0 0 46a0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
        " 0 2ee0 0 0 9 5 4 0",
        " 107.76 10 0.07 62 80 78 582 188 51.71 59.65 65000 65000",
        "C_faa3",
        "DUAL BIG WARM DI",
    ]
)


def test_catalogue_has_all_52_algorithms_with_ten_knobs():
    catalog = load_catalog()
    assert len(catalog) == 52
    for spec in catalog.values():
        assert [k.knob for k in spec.knobs] == list(range(1, 11)), spec.name


def test_hex_knob_order_covers_all_ten_knobs_once():
    assert sorted(HEX_KNOB_ORDER) == list(range(1, 11))


@pytest.mark.parametrize(
    "module, index, name, knob1, knob2",
    [
        (1, 0, "Digital Delay", "Mix", "Delay Mix"),
        (1, 9, "Looper", "Mix", "Max Length"),
        (4, 0, "Hall", "Mix", "Decay"),
        (5, 9, "Tricerachorus", "Ch/Vib Mix", "Rate"),
    ],
)
def test_known_algorithms_name_their_knobs(module, index, name, knob1, knob2):
    spec = lookup_algorithm(module, index)
    assert spec.name == name
    assert spec.knobs[0].name == knob1
    assert spec.knobs[1].name == knob2


def test_unknown_algorithm_pair_is_rejected():
    with pytest.raises(ValueError, match="unknown H9 algorithm"):
        lookup_algorithm(1, 99)


def test_decode_captured_dump_names_algorithm_and_knobs():
    state = decode(CAPTURED_DUMP)

    assert state.preset == 1
    assert state.module == 1
    assert state.module_name == "TimeFactor"
    assert state.algorithm == "Digital Delay"
    assert state.preset_name == "DUAL BIG WARM DI"
    assert state.expression == 0
    assert [k.name for k in state.knobs][:2] == ["Mix", "Delay Mix"]


def test_decode_maps_hex_fields_to_h9_knob_numbers():
    state = decode(CAPTURED_DUMP)
    raw = {k.knob: k.raw for k in state.knobs}

    # Field order on the hex line is knobs 7 8 9 10 6 5 4 3 2 1; knob 1 (Mix) is the last knob field.
    assert raw[1] == 0x5EA0
    assert raw[2] == 0x421F
    assert raw[7] == 0x4400
    assert raw[8] == 0x7FE0


def test_decode_converts_linear_knobs_to_units():
    state = decode(CAPTURED_DUMP)
    delay_mix = state.knobs[1]

    assert delay_mix.scale == "linear"
    assert delay_mix.value == pytest.approx(51.71, abs=0.01)
    assert delay_mix.verified is True


def test_percent_knob_has_no_value_in_units():
    state = decode(CAPTURED_DUMP)
    mod_depth = state.knobs[7]

    assert mod_depth.name == "Mod Depth"
    assert mod_depth.scale == "unknown"
    assert mod_depth.value is None
    assert mod_depth.raw == RAW_MAX


def test_decode_rejects_header_and_hex_algorithm_mismatch():
    bad = CAPTURED_DUMP.replace("[1] 0 5 1", "[1] 3 5 1")
    with pytest.raises(ValueError, match="differ"):
        decode(bad)


def test_decode_rejects_unknown_algorithm_pair():
    # The dump's algorithm fields are hex: 99 decimal is 0x63.
    bad = CAPTURED_DUMP.replace("[1] 0 5 1", "[1] 99 5 1").replace(
        " 0 4400", " 63 4400"
    )
    with pytest.raises(ValueError, match="unknown H9 algorithm"):
        decode(bad)


def test_decode_rejects_missing_checksum_line():
    with pytest.raises(ValueError, match="checksum"):
        decode(
            "\r\n".join(
                ["[1] 0 5 1", " 0 4400 7fe0 294e 6794 5d00 5aac 5179 34fa 421f 5ea0 0"]
            )
        )


def test_encode_knob_round_trips_through_decode():
    state = decode(CAPTURED_DUMP)

    raw = encode_knob(state, 2, 51.71)
    # Writing that raw value back reads as the same value in units, to within one step of the knob.
    spec = lookup_algorithm(1, 0).knobs[1]
    one_step = (spec.max - spec.min) / RAW_MAX
    assert abs(spec.min + raw / RAW_MAX * (spec.max - spec.min) - 51.71) <= one_step


def test_encode_knob_endpoints_map_to_raw_extremes():
    state = decode(CAPTURED_DUMP)

    assert encode_knob(state, 2, 0) == 0
    assert encode_knob(state, 2, 100) == RAW_MAX


def test_encode_knob_refuses_unknown_scale():
    state = decode(CAPTURED_DUMP)
    with pytest.raises(ValueError, match="no known scale"):
        encode_knob(state, 8, 50)


def test_encode_knob_refuses_value_out_of_range():
    state = decode(CAPTURED_DUMP)
    with pytest.raises(ValueError, match="takes"):
        encode_knob(state, 2, 150)


def test_value_to_raw_clamps_to_full_scale_range():
    spec = lookup_algorithm(1, 0).knobs[1]  # Delay Mix, confirmed linear 0..100
    assert value_to_raw(spec, 100) == RAW_MAX
    assert value_to_raw(spec, 0) == 0


def test_mix_knob_is_rejected_by_the_pedal_and_has_no_value_in_units():
    # The pedal's dumps contradict a linear 0..100 Mix, so Mix is raw-only until a curve is derived.
    state = decode(CAPTURED_DUMP)
    mix = state.knobs[0]

    assert mix.scale == "unknown"
    assert mix.value is None
    with pytest.raises(ValueError, match="no known scale"):
        encode_knob(state, 1, 50)


def test_confirmed_knobs_are_marked_verified():
    delay_mix = lookup_algorithm(1, 0).knobs[1]
    assert delay_mix.verified is True
