"""Tests for the apply_recipe and apply_session tools."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bitwig_mcp_server.mcp import tools
from bitwig_mcp_server.mcp.tools import execute_tool
from bitwig_mcp_server.recipes import RecipeError, load_recipes
from bitwig_mcp_server.settings import Settings
from bitwig_mcp_server.utils.volume import (
    db_to_value,
    load_volume_table,
    send_db_to_value,
)

TRACKS = ["Grandmother", "NUSS", "Euro 1", "Euro 2", "Euro 3"]
TOOLS = "bitwig_mcp_server.mcp.tools"
EXAMPLE = Path(__file__).parent.parent / "docs" / "recipes.example.yaml"


def _db_text(value, send=False):
    return f"{load_volume_table(send=send)[value]} dB".replace("inf", "Inf")


def _bitwig():
    """A controller whose writes show up in the values Bitwig reports."""
    state = {}
    for i, name in enumerate(TRACKS, start=1):
        state.update(
            {
                f"/track/{i}/exists": 1,
                f"/track/{i}/name": name,
                f"/track/{i}/recarm": 0,
                f"/track/{i}/activated": 0,
                f"/track/{i}/volumeStr": "0.0 dB",
                f"/track/{i}/pan": 64,
                f"/track/{i}/send/1/volumeStr": "-Inf dB",
                f"/track/{i}/send/2/volumeStr": "-Inf dB",
                f"/track/{i}/send/1/name": "Chompi FX",
                f"/track/{i}/send/2/name": "H9",
                f"/track/{i}/send/1/activated": 0,
                f"/track/{i}/send/2/activated": 0,
            }
        )
    state[f"/track/{len(TRACKS) + 1}/exists"] = 0
    state["/project/engine"] = 1

    controller = MagicMock()
    controller.state = state
    server = controller.server
    server.fx_bank_active = None
    server.get_message.side_effect = state.get
    server.wait_until.return_value = True
    server.wait_for_quiet.return_value = True
    server.wait_for_value.side_effect = lambda address, predicate, _: predicate(
        state.get(address)
    )
    server.received_since.return_value = False
    server.recent_addresses.return_value = []

    client = controller.client
    client.set_audio_engine.side_effect = lambda on: state.update(
        {"/project/engine": int(on)}
    )
    client.rename_track.side_effect = lambda i, n: state.update({f"/track/{i}/name": n})
    client.set_track_volume.side_effect = lambda i, v: state.update(
        {f"/track/{i}/volumeStr": _db_text(v)}
    )
    client.set_track_pan.side_effect = lambda i, v: state.update({f"/track/{i}/pan": v})

    # As DrivenByMoss does it: "activated" toggles, and a new level enables the send
    def toggle_send(i, m):
        key = f"/track/{i}/send/{m}/activated"
        state[key] = int(not state.get(key))

    def set_send(i, m, v):
        prefix = f"/track/{i}/send/{m}"
        if state.get(f"{prefix}/volumeStr", "-Inf dB") != _db_text(v, send=True):
            state[f"{prefix}/activated"] = 1
        state[f"{prefix}/volumeStr"] = _db_text(v, send=True)

    client.toggle_track_send_enabled.side_effect = toggle_send
    client.set_track_send_volume.side_effect = set_send
    client.set_track_record_arm.side_effect = lambda i, on: state.update(
        {f"/track/{i}/recarm": int(on)}
    )

    def run_action(slot):
        if slot == 9:
            state.update({k: 0 for k in state if k.endswith("/recarm")})

    client.run_action.side_effect = run_action
    return controller, state


def _activated(controller, arguments, active, show_hidden=True):
    controller.state[f"/track/{arguments['track_index']}/activated"] = 1


@pytest.fixture(autouse=True)
def activate():
    """Stand in for activation (which drives the macOS window) and the file."""
    recipes = load_recipes(EXAMPLE)
    with (
        patch(f"{TOOLS}.load_recipes", return_value=recipes),
        patch(f"{TOOLS}._set_track_active", new_callable=AsyncMock) as activate,
        patch(f"{TOOLS}.asyncio.sleep", new_callable=AsyncMock),
    ):
        activate.side_effect = _activated
        yield activate


async def _run(controller, tool, **arguments):
    result = await execute_tool(controller, tool, arguments)
    return result[0].text


def _sent(controller, *methods):
    """The client calls to these methods, in order."""
    return [c for c in controller.client.method_calls if c[0] in methods]


@pytest.mark.asyncio
async def test_apply_recipe_finds_track_by_name_and_sets_it_up(activate):
    controller, state = _bitwig()

    text = await _run(controller, "apply_recipe", name="nuss")

    activate.assert_awaited_once_with(controller, {"track_index": 2}, active=True)
    controller.client.set_track_volume.assert_called_once_with(2, db_to_value(-6))
    controller.client.set_track_send_volume.assert_called_once_with(
        2, 2, send_db_to_value(-18)
    )
    # The level write enabled it, so no toggle that would switch it off again
    controller.client.toggle_track_send_enabled.assert_not_called()
    assert state["/track/2/send/2/activated"] == 1
    assert state["/track/2/recarm"] == 1
    assert '2 "NUSS": active, volume -6.' in text
    assert "send H9 -17.9 dB" in text
    assert "armed" in text
    assert "Failed" not in text
    controller.client.run_action.assert_not_called()
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
async def test_late_send_enable_is_not_toggled_off_again():
    """The level write enables the send, but that can be pushed after the level."""
    controller, state = _bitwig()
    pending = {}

    def set_send(i, m, v):
        state[f"/track/{i}/send/{m}/volumeStr"] = _db_text(v, send=True)
        pending[f"/track/{i}/send/{m}/activated"] = 1

    def wait_for_value(address, predicate, timeout):
        if address in pending:
            state[address] = pending.pop(address)
        return predicate(state.get(address))

    controller.client.set_track_send_volume.side_effect = set_send
    controller.server.wait_for_value.side_effect = wait_for_value

    text = await _run(controller, "apply_recipe", name="nuss")

    controller.client.toggle_track_send_enabled.assert_not_called()
    assert state["/track/2/send/2/activated"] == 1
    assert "Failed" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled, toggles", [(0, 1), (1, 0)])
async def test_apply_recipe_send_already_at_its_level_ends_up_enabled(enabled, toggles):
    controller, state = _bitwig()
    state["/track/2/send/2/volumeStr"] = _db_text(send_db_to_value(-18), send=True)
    state["/track/2/send/2/activated"] = enabled

    text = await _run(controller, "apply_recipe", name="nuss")

    assert state["/track/2/send/2/activated"] == 1
    assert controller.client.toggle_track_send_enabled.call_count == toggles
    assert "Failed" not in text


@pytest.mark.asyncio
async def test_apply_recipe_renames_to_the_label():
    controller, state = _bitwig()

    text = await _run(
        controller, "apply_recipe", name="euro", slot=3, label="Euro 3 - Plaits"
    )

    assert state["/track/5/name"] == "Euro 3 - Plaits"
    assert '5 "Euro 3 - Plaits": active, volume -6.0 dB' in text
    assert 'renamed from "Euro 3"' in text


@pytest.mark.asyncio
async def test_apply_recipe_reports_missing_track(activate):
    controller, _ = _bitwig()

    text = await _run(controller, "apply_recipe", name="labyrinth")

    assert text.startswith('Error: No track named "Labyrinth". Tracks seen: ')
    assert '"Grandmother"' in text
    activate.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_recipe_reports_missing_send_and_still_arms():
    controller, state = _bitwig()
    state["/track/2/send/2/name"] = "Reverb"

    text = await _run(controller, "apply_recipe", name="nuss")

    assert 'send to H9: no send to "H9" (sends seen: "Chompi FX", "Reverb")' in text
    controller.client.set_track_send_volume.assert_not_called()
    assert state["/track/2/recarm"] == 1


@pytest.mark.asyncio
async def test_apply_recipe_reports_a_send_level_bitwig_shows_differently():
    controller, state = _bitwig()
    controller.client.set_track_send_volume.side_effect = lambda i, m, v: state.update(
        {f"/track/{i}/send/{m}/volumeStr": "-30.0 dB"}
    )

    text = await _run(controller, "apply_recipe", name="nuss")

    assert "H9 send level not confirmed: asked for -18.0 dB" in text
    assert "Bitwig last reported -30.0 dB" in text


@pytest.mark.asyncio
async def test_apply_recipe_passes_the_recipe_error_through(activate):
    controller, _ = _bitwig()

    text = await _run(controller, "apply_recipe", name="euro", slot=5)

    assert text == "Error: `euro` slot 5 isn't one of 1, 2, 3, 4"
    activate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("apply_recipe", {}),
        ("apply_recipe", {"name": "euro", "slot": True}),
        ("apply_recipe", {"name": "euro", "slot": 1, "label": " "}),
        ("apply_session", {"name": "modular-jam", "new_project": "yes"}),
    ],
)
async def test_apply_tools_reject_bad_arguments(tool, arguments):
    controller, _ = _bitwig()

    text = await _run(controller, tool, **arguments)

    assert text.startswith("Error: ")
    assert controller.client.method_calls == []


@pytest.mark.asyncio
async def test_apply_session_arms_only_after_every_recipe_and_global_arm_off():
    controller, state = _bitwig()
    state["/track/2/recarm"] = 1  # armed, and not part of the session

    text = await _run(controller, "apply_session", name="modular-jam")

    calls = _sent(controller, "set_track_volume", "run_action", "set_track_record_arm")
    assert [c[0] for c in calls] == [
        "set_track_volume",
        "set_track_volume",
        "set_track_volume",
        "run_action",
        "set_track_record_arm",
        "set_track_record_arm",
        "set_track_record_arm",
    ]
    assert calls[3].args == (9,)
    armed = [i for i in range(1, len(TRACKS) + 1) if state[f"/track/{i}/recarm"]]
    assert armed == [1, 3, 4]
    assert "Failed" not in text


@pytest.mark.asyncio
async def test_apply_session_continues_past_a_failed_recipe():
    controller, state = _bitwig()
    state["/track/3/name"] = "Something else"

    text = await _run(controller, "apply_session", name="modular-jam")

    assert '4 "Euro 2": active' in text
    assert '1 "Grandmother": active' in text
    assert '- euro (track "Euro 1"): No track named "Euro 1"' in text


@pytest.mark.asyncio
async def test_apply_session_leaves_arm_alone_when_nothing_was_set_up(activate):
    controller, _ = _bitwig()
    activate.side_effect = RuntimeError("Bitwig didn't come to the front")

    text = await _run(controller, "apply_session", name="modular-jam")

    assert text.count("didn't come to the front") == 3
    controller.client.run_action.assert_not_called()
    controller.client.set_track_record_arm.assert_not_called()


@pytest.mark.asyncio
async def test_apply_session_reports_tracks_global_arm_off_left_armed():
    controller, state = _bitwig()
    state["/track/2/recarm"] = 1
    controller.client.run_action.side_effect = None

    text = await _run(controller, "apply_session", name="modular-jam")

    assert 'still armed after Global Arm Off: 2 "NUSS"' in text


@pytest.mark.asyncio
async def test_apply_session_opens_the_new_project_first():
    controller, _ = _bitwig()
    order = []

    with patch(f"{TOOLS}._new_project", new_callable=AsyncMock) as new_project:
        new_project.side_effect = lambda c: order.append("new") or "New project opened"
        controller.client.refresh.side_effect = lambda: order.append("refresh")
        text = await _run(
            controller, "apply_session", name="modular-jam", new_project=True
        )

    assert order[0] == "new"
    assert text.startswith("New project opened\n")


@pytest.mark.asyncio
async def test_apply_session_refuses_up_front_without_the_arm_off_slot():
    controller, _ = _bitwig()

    with patch(f"{TOOLS}._new_project", new_callable=AsyncMock) as new_project:
        with patch(f"{TOOLS}.get_settings") as settings:
            settings.return_value.mapped_action_slots = [1, 2]
            text = await _run(
                controller, "apply_session", name="modular-jam", new_project=True
            )

    assert "Action slot 9 isn't listed as mapped" in text
    new_project.assert_not_awaited()


async def _new_session(controller, ready_timeout=0.05):
    """apply_session with a new project, and a short wait for it to be ready."""
    with (
        patch(f"{TOOLS}._new_project", new_callable=AsyncMock) as new_project,
        patch(
            f"{TOOLS}.get_settings",
            return_value=Settings(
                project_ready_timeout=ready_timeout,
                confirm_timeout=0.01,
                new_project_settle_delay=0,
            ),
        ),
    ):
        new_project.return_value = "New project opened. Audio engine: still off."
        return await _run(
            controller, "apply_session", name="modular-jam", new_project=True
        )


@pytest.mark.asyncio
async def test_new_project_waits_for_tracks_before_activating(activate):
    controller, state = _bitwig()
    names = {
        k: state.pop(k) for k in list(state) if k.endswith("/name") and "send" not in k
    }
    polls = []

    async def sleep(seconds):
        polls.append(activate.await_count)
        if len(polls) == 4:  # the template's tracks are pushed late
            state.update(names)

    with patch(f"{TOOLS}.asyncio.sleep", side_effect=sleep):
        text = await _new_session(controller, ready_timeout=5)

    assert polls[:4] == [0, 0, 0, 0]
    assert activate.await_count == 3
    assert "Failed" not in text
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
async def test_new_project_turns_the_engine_on_first(activate):
    controller, state = _bitwig()
    state["/project/engine"] = 0

    text = await _new_session(controller)

    controller.client.set_audio_engine.assert_called_once_with(True)
    assert "The audio engine came on" in text
    assert activate.await_count == 3


@pytest.mark.asyncio
async def test_new_project_with_the_engine_stuck_off_activates_nothing(activate):
    controller, state = _bitwig()
    state["/project/engine"] = 0
    controller.client.set_audio_engine.side_effect = None

    text = await _new_session(controller)

    assert "the audio engine stayed off. Nothing was activated" in text
    assert "New project opened" in text
    activate.assert_not_awaited()
    controller.client.run_action.assert_not_called()


@pytest.mark.asyncio
async def test_new_project_goes_ahead_without_a_track_that_never_appears(activate):
    controller, state = _bitwig()
    state["/track/3/name"] = "Something else"

    text = await _new_session(controller)

    assert activate.await_count == 2
    assert '- euro (track "Euro 1"): No track named "Euro 1"' in text


@pytest.mark.asyncio
async def test_unconfirmed_arm_is_reported_and_not_sent_again():
    controller, _ = _bitwig()
    controller.client.set_track_record_arm.side_effect = None  # Bitwig says nothing

    text = await _run(controller, "apply_recipe", name="nuss")

    assert "didn't confirm the track is armed" in text
    controller.client.set_track_record_arm.assert_called_once_with(2, True)
    controller.client.refresh.assert_not_called()


@pytest.mark.parametrize("db, ok", [(0, True), ("-inf", True), (0.5, False)])
def test_recipe_sends_stop_at_0_db(tmp_path, db, ok):
    path = tmp_path / "recipes.yaml"
    path.write_text(
        "version: 1\ninstruments:\n  nuss:\n    track: NUSS\n    kind: hardware\n"
        f"    sends: {{H9: {db}}}\n"
    )

    if ok:
        load_recipes(path)
    else:
        with pytest.raises(
            RecipeError, match=r"sends\.H9.*above the send maximum of 0 dB"
        ):
            load_recipes(path)


def test_send_db_to_value_refuses_above_0_db():
    with pytest.raises(ValueError, match=r"^\+3 dB is above the send maximum of 0 dB$"):
        send_db_to_value(3)
    assert send_db_to_value(0) == 127


_real_set_track_active = tools._set_track_active


class _Window:
    """Bitwig's side of activation: a visibility toggle, a selection and actions.

    `dropped` holds the positions, counting from 0, of the actions Bitwig ignores.
    """

    def __init__(self, controller, dropped=(), showing=False):
        self.state = controller.state
        self.showing = showing
        self.dropped = set(dropped)
        self.actions = 0
        self.selected = None
        controller.client.select_track.side_effect = self.select
        controller.client.select_master_track.side_effect = self.select_master
        controller.client.run_action.side_effect = self.run_action

    def select(self, index):
        # A hidden track can't be selected, so the selection stays where it was
        if self.showing or self.state[f"/track/{index}/activated"]:
            self._select_in_state(index)

    def select_master(self):
        self._select_in_state(None)

    def _select_in_state(self, index):
        # Bitwig pushes the selected flag of the track that is now selected
        if self.selected:
            self.state[f"/track/{self.selected}/selected"] = 0
        self.selected = index
        if index:
            self.state[f"/track/{index}/selected"] = 1

    def run_action(self, slot):
        self.actions += 1
        if self.actions - 1 in self.dropped:
            return
        if slot == 17:
            self.showing = not self.showing
        elif slot == 5 and self.selected:
            self.state[f"/track/{self.selected}/activated"] = 1


async def _apply_with_window(controller, activate):
    activate.side_effect = _real_set_track_active
    with patch(f"{TOOLS}.bring_bitwig_to_front", new_callable=AsyncMock):
        return await _run(controller, "apply_recipe", name="nuss")


# Actions of a first attempt: 0 show, 1 focus headers, 2 activate, 3 hide
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dropped, showing",
    [
        ((), False),
        ((2, 3), False),  # seen live: only the show landed, so they stay showing
        ((2,), False),  # hidden again, but not activated
        ((1,), False),
        ((0, 1, 2, 3), False),  # everything dropped
        ((0,), False),  # the show is lost and the hide shows them
        ((), True),  # left showing by something earlier
    ],
)
async def test_activation_retries_and_leaves_tracks_hidden(activate, dropped, showing):
    controller, state = _bitwig()
    window = _Window(controller, dropped, showing)

    text = await _apply_with_window(controller, activate)

    assert state["/track/2/activated"] == 1
    assert window.showing is False
    assert '2 "NUSS": active, ' in text
    assert "Failed" not in text


@pytest.mark.asyncio
async def test_activation_that_keeps_failing_is_reported_and_not_armed(activate):
    controller, state = _bitwig()
    _Window(controller, dropped=range(100))

    text = await _apply_with_window(controller, activate)

    assert '2 "NUSS": NOT active' in text
    assert "activation failed after a retry" in text
    controller.client.set_track_record_arm.assert_not_called()


@pytest.mark.asyncio
async def test_inactive_track_after_failed_activation_gets_no_writes(activate):
    """Bitwig would ignore the writes and still report them, so none are sent."""
    controller, state = _bitwig()
    _Window(controller, dropped=range(100))

    text = await _apply_with_window(controller, activate)

    assert (
        "volume, pan, sends and label were not set, as the track is not active" in text
    )
    controller.client.set_track_volume.assert_not_called()
    controller.client.set_track_pan.assert_not_called()
    controller.client.rename_track.assert_not_called()


@pytest.mark.asyncio
async def test_active_track_is_not_activated_again(activate):
    controller, state = _bitwig()
    state["/track/2/activated"] = 1

    text = await _run(controller, "apply_recipe", name="nuss")

    activate.assert_not_awaited()
    assert '2 "NUSS": active, ' in text


@pytest.mark.asyncio
async def test_new_project_settles_before_the_first_activation(activate):
    controller, _ = _bitwig()
    order = []
    activate.side_effect = lambda c, a, active: order.append("activate") or _activated(
        c, a, active
    )

    with patch(f"{TOOLS}.asyncio.sleep", new_callable=AsyncMock) as sleep:
        sleep.side_effect = lambda seconds: order.append(seconds)
        with patch(f"{TOOLS}._new_project", new_callable=AsyncMock) as new_project:
            new_project.return_value = "New project opened"
            await _run(
                controller, "apply_session", name="modular-jam", new_project=True
            )

    assert order.index(3.0) < order.index("activate")


@pytest.mark.asyncio
async def test_rename_is_confirmed_when_bitwig_changes_the_punctuation():
    controller, state = _bitwig()
    controller.client.rename_track.side_effect = lambda i, n: state.update(
        {f"/track/{i}/name": "Euro 3 - Plaits's"}
    )

    text = await _run(
        controller,
        "apply_recipe",
        name="euro",
        slot=3,
        label=" Euro 3 \u2013 Plaits\u2019s ",
    )

    assert '5 "Euro 3 - Plaits\'s": active' in text
    assert 'renamed from "Euro 3" to "Euro 3 - Plaits\'s"' in text
    assert "Failed" not in text


@pytest.mark.asyncio
async def test_rename_comes_after_volume_and_sends():
    controller, _ = _bitwig()

    await _run(controller, "apply_recipe", name="euro", slot=3, label="Plaits")
    await _run(controller, "apply_recipe", name="nuss", label="Nuss 2")

    calls = _sent(
        controller, "set_track_volume", "set_track_send_volume", "rename_track"
    )
    assert [c[0] for c in calls] == [
        "set_track_volume",
        "rename_track",
        "set_track_volume",
        "set_track_send_volume",
        "rename_track",
    ]


def _recipes_with_pan(pan, default=0):
    """The example recipes, with nuss's pan and the default pan set as given."""
    recipes = load_recipes(EXAMPLE)
    recipes.instruments["nuss"].pan = pan
    recipes.defaults.pan = default
    return recipes


def _nuss_line(text):
    return next(line for line in text.splitlines() if line.startswith('2 "NUSS"'))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pan, value",
    [(-100, 0), (0, 64), (100, 127), (-30, 45)],
)
async def test_apply_recipe_sends_pan_as_0_to_127(pan, value):
    controller, state = _bitwig()
    state["/track/2/pan"] = 10  # so that every case has something to send

    with patch(f"{TOOLS}.load_recipes", return_value=_recipes_with_pan(pan)):
        text = await _run(controller, "apply_recipe", name="nuss")

    controller.client.set_track_pan.assert_called_once_with(2, value)
    assert state["/track/2/pan"] == value
    assert "Failed" not in text


@pytest.mark.asyncio
async def test_apply_recipe_leaves_pan_alone_when_no_recipe_sets_it():
    controller, _ = _bitwig()

    with patch(f"{TOOLS}.load_recipes", return_value=_recipes_with_pan(None, None)):
        text = await _run(controller, "apply_recipe", name="nuss")

    controller.client.set_track_pan.assert_not_called()
    assert "pan" not in _nuss_line(text)
    assert "Failed" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("pan, shown", [(-30, "pan L30"), (20, "pan R20")])
async def test_apply_recipe_reports_pan_off_centre(pan, shown):
    controller, _ = _bitwig()

    with patch(f"{TOOLS}.load_recipes", return_value=_recipes_with_pan(pan)):
        text = await _run(controller, "apply_recipe", name="nuss")

    assert f"{shown}," in _nuss_line(text)
    assert "Failed" not in text
    controller.client.refresh.assert_not_called()


@pytest.mark.asyncio
async def test_apply_recipe_reports_nothing_for_centre_pan():
    controller, _ = _bitwig()

    with patch(f"{TOOLS}.load_recipes", return_value=_recipes_with_pan(0)):
        text = await _run(controller, "apply_recipe", name="nuss")

    # Already centred, so nothing to send
    controller.client.set_track_pan.assert_not_called()
    assert "pan" not in _nuss_line(text)
    assert "Failed" not in text


@pytest.mark.asyncio
async def test_apply_recipe_reports_unconfirmed_pan_and_carries_on():
    controller, state = _bitwig()
    # Bitwig takes the write but reports a different position
    controller.client.set_track_pan.side_effect = lambda i, v: state.update(
        {f"/track/{i}/pan": 10}
    )

    with patch(f"{TOOLS}.load_recipes", return_value=_recipes_with_pan(-30)):
        text = await _run(controller, "apply_recipe", name="nuss")

    assert "pan not confirmed: asked for L30, Bitwig last reported 10" in text
    assert "pan L30" not in _nuss_line(text)
    # The steps after pan still ran
    controller.client.set_track_send_volume.assert_called_once_with(
        2, 2, send_db_to_value(-18)
    )
    assert state["/track/2/recarm"] == 1
    assert "armed" in _nuss_line(text)


@pytest.mark.asyncio
async def test_apply_recipe_pan_error_is_reported_and_carries_on():
    controller, state = _bitwig()
    controller.client.set_track_pan.side_effect = RuntimeError("OSC send failed")

    with patch(f"{TOOLS}.load_recipes", return_value=_recipes_with_pan(-30)):
        text = await _run(controller, "apply_recipe", name="nuss")

    assert "pan: OSC send failed" in text
    controller.client.set_track_send_volume.assert_called_once()
    assert state["/track/2/recarm"] == 1
