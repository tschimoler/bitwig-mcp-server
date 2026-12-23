"""
Tests for the FX (effect) track bank: caching, switching and tools.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bitwig_mcp_server.mcp import tools
from bitwig_mcp_server.mcp.tools import execute_tool, fx_bank, restore_instrument_bank
from bitwig_mcp_server.osc.server import BitwigOSCServer

FX_TRACKS = {
    "/fxtrack/1/exists": 1,
    "/fxtrack/1/name": "Chompi FX",
    "/fxtrack/1/type": "effect",
    "/fxtrack/1/volume": 101,
    "/fxtrack/1/pan": 64,
    "/fxtrack/1/mute": 0,
    "/fxtrack/2/exists": 1,
    "/fxtrack/2/name": "H9",
    "/fxtrack/2/type": "effect",
    "/fxtrack/2/vu": 40,
    "/fxtrack/3/exists": 0,
}


def _fx_controller(messages=None, confirm_switch=(True, True)):
    """Controller mock whose bank switches succeed or fail as listed."""
    controller = MagicMock()
    server = controller.server
    values = dict(FX_TRACKS if messages is None else messages)
    server.fx_bank_active = None
    server.get_message.side_effect = values.get
    server.wait_for_quiet.return_value = True
    server.wait_until.return_value = True
    server.received_since.return_value = False
    server.recent_addresses.return_value = []
    results = iter(confirm_switch)

    def wait_for_value(address, predicate, timeout):
        if address != "/track/toggleBank":
            return predicate(values.get(address))
        confirmed = next(results)
        if confirmed:
            server.fx_bank_active = predicate(1)
        return confirmed

    server.wait_for_value.side_effect = wait_for_value
    controller.values = values
    return controller


async def _run(controller, name, arguments=None):
    with patch("bitwig_mcp_server.mcp.tools.asyncio.sleep", AsyncMock()):
        result = await execute_tool(controller, name, arguments or {})
    return result[0].text


def test_server_files_effect_bank_separately():
    server = BitwigOSCServer()
    server._default_handler("/track/1/name", "Drums")
    server._default_handler("/track/toggleBank", 1)
    server._default_handler("/track/1/name", "Reverb")

    assert server.get_message("/track/1/name") == "Drums"
    assert server.get_message("/fxtrack/1/name") == "Reverb"
    assert server.get_message("/track/toggleBank") == 1

    server._default_handler("/track/toggleBank", 0)
    server._default_handler("/track/1/name", "Bass")
    assert server.get_message("/track/1/name") == "Bass"
    assert server.get_message("/fxtrack/1/name") == "Reverb"


def test_clear_prefix_keeps_bank_flag():
    server = BitwigOSCServer()
    server._default_handler("/track/toggleBank", 0)
    server._default_handler("/track/1/name", "Drums")
    server._default_handler("/tempo/raw", 120)

    server.clear_prefix("/track/")

    assert server.get_message("/track/1/name") is None
    assert server.get_message("/track/toggleBank") == 0
    assert server.get_message("/tempo/raw") == 120


@pytest.mark.asyncio
async def test_fx_bank_toggles_in_and_out_under_the_lock():
    controller = _fx_controller()

    async with fx_bank(controller) as settled:
        assert settled
        assert tools.bank_lock.locked()
        assert controller.server.fx_bank_active is True
        assert controller.client.toggle_track_bank.call_count == 1

    assert not tools.bank_lock.locked()
    assert controller.client.toggle_track_bank.call_count == 2
    assert controller.server.fx_bank_active is False
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
async def test_fx_bank_restores_when_the_body_raises():
    controller = _fx_controller()

    with pytest.raises(KeyError):
        async with fx_bank(controller):
            raise KeyError("boom")

    assert controller.client.toggle_track_bank.call_count == 2
    assert controller.server.fx_bank_active is False


@pytest.mark.asyncio
async def test_fx_bank_raises_when_switch_back_is_not_confirmed():
    controller = _fx_controller(confirm_switch=(True, False, False))

    with pytest.raises(RuntimeError, match="may still be on FX tracks"):
        async with fx_bank(controller):
            pass

    assert not tools.bank_lock.locked()


@pytest.mark.asyncio
async def test_fx_bank_does_not_toggle_back_if_the_switch_never_happened():
    controller = _fx_controller(
        {"/track/1/type": "hybrid"}, confirm_switch=(False, False)
    )

    with pytest.raises(RuntimeError, match="switch to the FX tracks"):
        async with fx_bank(controller):
            pass

    assert controller.client.toggle_track_bank.call_count == 1


@pytest.mark.asyncio
async def test_fx_bank_does_not_toggle_in_when_already_on_fx():
    controller = _fx_controller({"/track/1/type": "effect"}, confirm_switch=(True,))

    async with fx_bank(controller):
        controller.client.toggle_track_bank.assert_not_called()

    controller.client.toggle_track_bank.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("track_type, toggles", [("effect", 1), ("hybrid", 0)])
async def test_restore_instrument_bank(track_type, toggles):
    controller = _fx_controller({"/track/1/type": track_type}, confirm_switch=(True,))

    await restore_instrument_bank(controller)

    assert controller.client.toggle_track_bank.call_count == toggles


@pytest.mark.asyncio
async def test_list_fx_tracks():
    controller = _fx_controller()

    text = await _run(controller, "list_fx_tracks")

    assert "FX Track 1: Chompi FX" in text
    assert "  Volume: 101\n  Pan: centre (64)\n  Mute: False" in text
    assert "FX Track 2: H9\n  Type: effect\n  VU: 40" in text
    assert "FX Track 3" not in text
    assert controller.client.toggle_track_bank.call_count == 2


@pytest.mark.asyncio
async def test_list_fx_tracks_reports_unconfirmed_switch():
    controller = _fx_controller({}, confirm_switch=(False, False))

    text = await _run(controller, "list_fx_tracks")

    assert text.startswith("Error: Bitwig did not confirm")


@pytest.mark.asyncio
async def test_set_fx_track_volume():
    controller = _fx_controller()
    controller.client.set_track_volume.side_effect = lambda i, v: (
        controller.values.update({f"/fxtrack/{i}/volume": v})
    )

    text = await _run(controller, "set_fx_track_volume", {"fx_index": 2, "volume": 90})

    assert text == "FX track 2 volume set to 90"
    controller.client.set_track_volume.assert_called_once_with(2, 90)


@pytest.mark.asyncio
async def test_set_fx_track_volume_clamps_128_to_127():
    controller = _fx_controller()
    controller.client.set_track_volume.side_effect = lambda i, v: (
        controller.values.update({f"/fxtrack/{i}/volume": v})
    )

    text = await _run(controller, "set_fx_track_volume", {"fx_index": 2, "volume": 128})

    assert text == "FX track 2 volume set to 127"
    controller.client.set_track_volume.assert_called_once_with(2, 127)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "muted, expected", [(0, "FX track 1 muted"), (1, "FX track 1 unmuted")]
)
async def test_toggle_fx_track_mute(muted, expected):
    controller = _fx_controller(FX_TRACKS | {"/fxtrack/1/mute": muted})
    controller.client.toggle_track_mute.side_effect = lambda i: (
        controller.values.update({f"/fxtrack/{i}/mute": 1 - muted})
    )

    assert await _run(controller, "toggle_fx_track_mute", {"fx_index": 1}) == expected
    controller.client.toggle_track_mute.assert_called_once_with(1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, arguments",
    [
        ("set_fx_track_volume", {"fx_index": 3, "volume": 90}),
        ("toggle_fx_track_mute", {"fx_index": 3}),
    ],
)
async def test_fx_index_out_of_range(name, arguments):
    controller = _fx_controller()

    text = await _run(controller, name, arguments)

    assert text == "Error: FX track 3 not found: valid values are 1-2"
    controller.client.set_track_volume.assert_not_called()
    controller.client.toggle_track_mute.assert_not_called()
    assert controller.client.toggle_track_bank.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, arguments",
    [
        ("set_fx_track_volume", {"fx_index": 0, "volume": 90}),
        ("set_fx_track_volume", {"fx_index": 1, "volume": 200}),
        ("set_fx_track_volume", {"fx_index": 1}),
        ("toggle_fx_track_mute", {}),
    ],
)
async def test_fx_bad_arguments_do_not_switch_banks(name, arguments):
    controller = _fx_controller()

    assert (await _run(controller, name, arguments)).startswith("Error:")
    controller.client.toggle_track_bank.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, arguments",
    [
        ("set_fx_track_volume", {"fx_index": 1, "volume": 90}),
        ("toggle_fx_track_mute", {"fx_index": 1}),
    ],
)
async def test_fx_change_not_confirmed(name, arguments):
    controller = _fx_controller()

    text = await _run(controller, name, arguments)

    assert "did not confirm" in text
    assert controller.client.toggle_track_bank.call_count == 2


@pytest.mark.asyncio
async def test_track_tools_wait_for_the_instrument_bank():
    controller = _fx_controller()

    async with fx_bank(controller):
        task = asyncio.create_task(
            execute_tool(
                controller, "set_track_volume", {"track_index": 1, "volume": 64}
            )
        )
        await asyncio.sleep(0.01)
        controller.client.set_track_volume.assert_not_called()

    await task
    controller.client.set_track_volume.assert_called_once_with(1, 64)


@pytest.mark.asyncio
async def test_fx_bank_resyncs_and_leaves_when_the_flag_is_lost():
    controller = _fx_controller(confirm_switch=(False, True))
    server = controller.server
    # The refresh sends the flag again, showing that the toggle did happen
    controller.client.refresh.side_effect = lambda: setattr(
        server, "fx_bank_active", True
    )

    with pytest.raises(RuntimeError, match="switch to the FX tracks"):
        async with fx_bank(controller):
            pass

    controller.client.refresh.assert_called_once()
    assert controller.client.toggle_track_bank.call_count == 2
    assert server.fx_bank_active is False


class _DrivenByMoss:
    """Two track banks behind the same addresses, sending only what changes."""

    def __init__(self, server):
        self.server = server
        self.fx = False
        self.sent = {}
        self.tracks = {"name": "Drums", "type": "instrument", "mute": 0, "pan": 64}
        self.effects = {"name": "Reverb", "type": "effect", "mute": 0, "pan": 64}

    def flush(self):
        bank = self.effects if self.fx else self.tracks
        values = {f"/track/1/{key}": value for key, value in bank.items()}
        values["/track/1/exists"] = 1
        values["/track/toggleBank"] = int(self.fx)  # after the tracks, as sent
        for address, value in values.items():
            if self.sent.get(address) != value:
                self.sent[address] = value
                self.server._default_handler(address, value)

    def toggle(self):
        self.fx = not self.fx
        self.flush()


@pytest.mark.asyncio
async def test_bank_switch_files_unchanged_values_without_a_refresh():
    """A switch sends only the values that differ between the two banks."""
    controller = MagicMock()
    server = controller.server = BitwigOSCServer()
    bitwig = _DrivenByMoss(server)
    bitwig.flush()
    controller.client.toggle_track_bank.side_effect = bitwig.toggle

    for _ in range(2):
        async with fx_bank(controller):
            assert server.get_message("/fxtrack/1/name") == "Reverb"
            assert server.get_message("/fxtrack/1/pan") == 64
            assert server.get_message("/fxtrack/1/mute") == 0

        assert server.get_message("/track/1/name") == "Drums"
        assert server.get_message("/track/1/type") == "instrument"
        assert server.get_message("/track/1/pan") == 64

    controller.client.refresh.assert_not_called()


def test_reported_bank_size_counts_empty_slots():
    server = BitwigOSCServer()
    assert server.reported_bank_size() is None

    for i in range(1, 17):
        server._default_handler(f"/track/{i}/exists", int(i < 3))

    assert server.reported_bank_size() == 16

    server.clear_prefix("/fxtrack/")
    assert server.reported_bank_size() == 16
    server.clear_prefix("/track/")
    assert server.reported_bank_size() is None

    server._default_handler("/track/8/exists", 0)
    assert server.reported_bank_size() == 8
    server.clear_messages()
    assert server.reported_bank_size() is None
