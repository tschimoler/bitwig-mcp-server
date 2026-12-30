"""
Tests for delete_track, duplicate_track and add_track (PRU-16).

Each of these moves the tracks after the one it changes, so the cached names by index
are wrong until Bitwig pushes the shifted names. The fake project below keeps a list of
track names and publishes it into the cache the way DrivenByMoss does. A test that
wants a push to be late or missing changes what the fake client does on a call.
"""

from unittest.mock import AsyncMock, patch

import pytest

from bitwig_mcp_server.mcp.resources import _read_track_resource
from bitwig_mcp_server.mcp.tools import execute_tool
from bitwig_mcp_server.osc.server import BitwigOSCServer

from .test_tools import _controller_with_messages

BANK = 16
TOOLS = "bitwig_mcp_server.mcp.tools"


@pytest.fixture(autouse=True)
def bitwig_in_front():
    """Stands in for osascript and the focus wait, so no test brings Bitwig forward."""
    with (
        patch(f"{TOOLS}.bring_bitwig_to_front", new_callable=AsyncMock) as front,
        patch(f"{TOOLS}.asyncio.sleep", new_callable=AsyncMock),
    ):
        yield front


class _Project:
    """A track list and the cache Bitwig's pushes would leave behind."""

    def __init__(self, names, bank=BANK):
        self.tracks = list(names)
        self.bank = bank
        self.messages = {}
        self.arrived = set()
        self.publish()
        self.controller = _controller_with_messages(self.messages)
        self.controller.server.reported_bank_size.return_value = bank
        self.controller.server.is_track_list_stale.return_value = False
        # Pushes land when the tool waits, so the wait is a check on the cache
        self.controller.server.wait_until.side_effect = lambda cond, timeout: cond()
        self.controller.server.last_state_change = 0.0
        self.controller.server.received_since.side_effect = (
            lambda address, since: address in self.arrived
        )

    def publish(self):
        """Push every slot as Bitwig would after a change.

        Like DrivenByMoss, only a value that differs from the last one is sent, so
        only those are marked as arrived.
        """
        before = dict(self.messages)
        self.messages.clear()
        for i in range(1, self.bank + 1):
            if i <= len(self.tracks):
                self.messages[f"/track/{i}/exists"] = 1
                self.messages[f"/track/{i}/name"] = self.tracks[i - 1]
            else:
                self.messages[f"/track/{i}/exists"] = 0
        for address, value in self.messages.items():
            if before.get(address) != value:
                self.arrived.add(address)


def _project_with_delete_pushes(names, bank=BANK):
    project = _Project(names, bank)

    def delete(index):
        project.tracks.pop(index - 1)
        project.publish()

    project.controller.client.delete_track.side_effect = delete
    return project


def _project_with_duplicate_pushes(names, bank=BANK):
    project = _Project(names, bank)

    def duplicate(index):
        project.tracks.insert(index, project.tracks[index - 1] + " 2")
        project.publish()

    project.controller.client.duplicate_track.side_effect = duplicate
    return project


async def _run(project, name, arguments):
    result = await execute_tool(project.controller, name, arguments)
    return result[0].text


# ---- delete_track


@pytest.mark.asyncio
async def test_delete_refused_on_wrong_name_and_nothing_sent():
    project = _project_with_delete_pushes(["Kick", "Euro 1", "Snare"])

    text = await _run(
        project, "delete_track", {"track_index": 2, "expected_name": "Euro 2"}
    )

    assert text == 'Track 2 is "Euro 1", not "Euro 2". Nothing deleted.'
    project.controller.client.delete_track.assert_not_called()
    assert project.tracks == ["Kick", "Euro 1", "Snare"]


@pytest.mark.asyncio
async def test_delete_refused_when_name_never_received():
    project = _Project(["Kick", "Snare"])
    del project.messages["/track/2/name"]
    project.controller.server.wait_until.side_effect = lambda cond, timeout: False

    text = await _run(
        project, "delete_track", {"track_index": 2, "expected_name": "Snare"}
    )

    assert "hasn't arrived from Bitwig" in text
    project.controller.client.delete_track.assert_not_called()


@pytest.mark.asyncio
async def test_delete_ignores_dash_and_quote_differences():
    project = _project_with_delete_pushes(["Kick", "Lead \u2013 Synth"])

    text = await _run(
        project, "delete_track", {"track_index": 2, "expected_name": "Lead - Synth"}
    )

    project.controller.client.delete_track.assert_called_once_with(2)
    assert text == 'Deleted track 2 "Lead \u2013 Synth". Any tracks below moved up one.'


@pytest.mark.asyncio
async def test_delete_with_right_name_reads_shifted_tracks_straight_away():
    project = _project_with_delete_pushes(["Kick", "Euro 1", "Snare", "Bass"])

    text = await _run(
        project, "delete_track", {"track_index": 2, "expected_name": "Euro 1"}
    )

    project.controller.client.delete_track.assert_called_once_with(2)
    assert text.startswith('Deleted track 2 "Euro 1"')
    assert project.messages["/track/2/name"] == "Snare"
    assert project.messages["/track/3/name"] == "Bass"
    assert project.messages["/track/4/exists"] == 0
    project.controller.server.mark_track_list_stale.assert_not_called()


@pytest.mark.asyncio
async def test_delete_of_last_track_confirms_on_the_slot_emptying():
    project = _project_with_delete_pushes(["Kick", "Snare", "Bass"])

    text = await _run(
        project, "delete_track", {"track_index": 3, "expected_name": "Bass"}
    )

    assert text.startswith('Deleted track 3 "Bass"')
    assert project.messages["/track/3/exists"] == 0


@pytest.mark.asyncio
async def test_delete_unconfirmed_is_not_resent_and_marks_list_stale():
    project = _Project(["Kick", "Euro 1", "Snare"])
    # The delete is sent, but no shifted name comes back
    project.controller.server.wait_until.side_effect = lambda cond, timeout: False

    text = await _run(
        project, "delete_track", {"track_index": 2, "expected_name": "Euro 1"}
    )

    project.controller.client.delete_track.assert_called_once_with(2)
    assert "did not confirm" in text
    assert "not resent" in text
    project.controller.server.mark_track_list_stale.assert_called_once()


@pytest.mark.asyncio
async def test_delete_refused_while_track_list_is_stale():
    project = _project_with_delete_pushes(["Kick", "Euro 1"])
    project.controller.server.is_track_list_stale.return_value = True

    text = await _run(
        project, "delete_track", {"track_index": 2, "expected_name": "Euro 1"}
    )

    assert text.startswith("Nothing deleted: the track list may have shifted")
    project.controller.client.delete_track.assert_not_called()


# ---- duplicate_track


@pytest.mark.asyncio
async def test_duplicate_reports_the_copy_from_the_pushed_name():
    project = _project_with_duplicate_pushes(["Kick", "Grandmother", "Snare"])

    text = await _run(project, "duplicate_track", {"track_index": 2})

    project.controller.client.duplicate_track.assert_called_once_with(2)
    assert text == 'Duplicated track 2: the copy is track 3 "Grandmother 2".'
    assert project.messages["/track/4/name"] == "Snare"


@pytest.mark.asyncio
async def test_duplicate_unconfirmed_is_not_resent():
    project = _Project(["Kick", "Grandmother", "Snare"])
    project.controller.server.wait_until.side_effect = lambda cond, timeout: False

    text = await _run(project, "duplicate_track", {"track_index": 2})

    project.controller.client.duplicate_track.assert_called_once_with(2)
    assert "did not confirm the copy" in text
    assert "not resent" in text
    project.controller.server.mark_track_list_stale.assert_called_once()


@pytest.mark.asyncio
async def test_duplicate_past_the_visible_bank_does_not_wait():
    project = _project_with_duplicate_pushes(["A"] * 4, bank=4)

    text = await _run(project, "duplicate_track", {"track_index": 4})

    project.controller.client.duplicate_track.assert_called_once_with(4)
    assert "past the visible track bank" in text
    project.controller.server.mark_track_list_stale.assert_not_called()


# ---- add_track


def _project_with_add_pushes(names, bank=BANK, pushes=True):
    project = _Project(names, bank)

    def add(track_type):
        project.tracks.append(f"{track_type.capitalize()} {len(project.tracks) + 1}")
        if pushes:
            project.publish()
            # The new slot's name is what Bitwig pushed for this add
            project.arrived.add(f"/track/{len(project.tracks)}/name")

    project.controller.client.add_track.side_effect = add
    return project


@pytest.mark.asyncio
async def test_duplicate_focuses_track_headers_before_sending(bitwig_in_front):
    """Bitwig ignores the duplicate unless it is in front with the headers focused."""
    project = _project_with_duplicate_pushes(["Kick", "Grandmother", "Snare"])
    calls = []
    bitwig_in_front.side_effect = lambda action: calls.append("front")
    project.controller.client.run_action.side_effect = lambda slot: calls.append(
        f"action {slot}"
    )
    sent = project.controller.client.duplicate_track.side_effect

    def duplicate(index):
        calls.append("duplicate")
        sent(index)

    project.controller.client.duplicate_track.side_effect = duplicate

    text = await _run(project, "duplicate_track", {"track_index": 2})

    assert calls == ["front", "action 16", "duplicate"]
    assert text == 'Duplicated track 2: the copy is track 3 "Grandmother 2".'


@pytest.mark.asyncio
async def test_duplicate_past_the_bank_still_focuses_first(bitwig_in_front):
    project = _Project([f"Track {i}" for i in range(1, BANK + 1)])

    text = await _run(project, "duplicate_track", {"track_index": BANK})

    bitwig_in_front.assert_awaited_once()
    project.controller.client.run_action.assert_called_once_with(16)
    project.controller.client.duplicate_track.assert_called_once_with(BANK)
    assert text.startswith(f"Track {BANK} duplicated. The copy is past")


@pytest.mark.asyncio
async def test_duplicate_not_sent_when_bitwig_cannot_come_front(bitwig_in_front):
    """If Bitwig stays behind, nothing is sent, so the copy is never silently lost."""
    project = _project_with_duplicate_pushes(["Kick", "Grandmother", "Snare"])
    bitwig_in_front.side_effect = RuntimeError(
        "Bitwig didn't come to the front, so the duplicate would be ignored."
    )

    text = await _run(project, "duplicate_track", {"track_index": 2})

    project.controller.client.run_action.assert_not_called()
    project.controller.client.duplicate_track.assert_not_called()
    assert text.startswith("Error: Bitwig didn't come to the front")
    assert project.tracks == ["Kick", "Grandmother", "Snare"]


@pytest.mark.asyncio
async def test_duplicate_unmapped_focus_slot_sends_nothing(
    bitwig_in_front, monkeypatch
):
    """Slot 16 unmapped would run Undo, so nothing is brought forward or sent."""
    mapped = [slot for slot in range(1, 18) if slot != 16]
    monkeypatch.setenv("BITWIG_MCP_MAPPED_ACTION_SLOTS", str(mapped))
    project = _project_with_duplicate_pushes(["Kick", "Grandmother", "Snare"])

    text = await _run(project, "duplicate_track", {"track_index": 2})

    assert "Action slot 16 isn't listed as mapped" in text
    bitwig_in_front.assert_not_called()
    project.controller.client.run_action.assert_not_called()
    project.controller.client.duplicate_track.assert_not_called()


@pytest.mark.asyncio
async def test_duplicate_invalid_index_brings_nothing_forward(bitwig_in_front):
    project = _project_with_duplicate_pushes(["Kick", "Grandmother", "Snare"])

    text = await _run(project, "duplicate_track", {"track_index": 0})

    assert "Invalid track_index" in text
    bitwig_in_front.assert_not_called()
    project.controller.client.run_action.assert_not_called()
    project.controller.client.duplicate_track.assert_not_called()


@pytest.mark.asyncio
async def test_add_reports_the_new_track_from_its_pushed_name():
    project = _project_with_add_pushes(["Kick", "Snare"])

    text = await _run(project, "add_track", {"track_type": "audio"})

    project.controller.client.add_track.assert_called_once_with("audio")
    assert text == 'Added audio track 3 "Audio 3"'


@pytest.mark.asyncio
async def test_add_waits_for_a_push_even_when_the_cache_had_the_same_name():
    """A name left in the cache for the slot doesn't count as the new track's name"""
    project = _project_with_add_pushes(["Kick", "Snare"])
    project.messages["/track/3/name"] = "Audio 3"  # left from a track deleted earlier
    project.messages["/track/3/exists"] = 0

    text = await _run(project, "add_track", {"track_type": "audio"})

    assert text == 'Added audio track 3 "Audio 3"'

    stale = _project_with_add_pushes(["Kick", "Snare"], pushes=False)
    stale.messages["/track/3/name"] = "Audio 3"
    stale.messages["/track/3/exists"] = 0
    text = await _run(stale, "add_track", {"track_type": "audio"})

    assert "did not push its name" in text
    stale.controller.client.add_track.assert_called_once_with("audio")
    stale.controller.server.mark_track_list_stale.assert_called_once()


@pytest.mark.asyncio
async def test_add_unconfirmed_is_not_resent():
    project = _project_with_add_pushes(["Kick", "Snare"], pushes=False)

    text = await _run(project, "add_track", {"track_type": "instrument"})

    project.controller.client.add_track.assert_called_once_with("instrument")
    assert "did not push its name" in text
    assert "not resent" in text


@pytest.mark.asyncio
async def test_add_past_the_visible_bank_does_not_wait():
    project = _project_with_add_pushes(["A", "B", "C", "D"], bank=4)

    text = await _run(project, "add_track", {"track_type": "effect"})

    project.controller.client.add_track.assert_called_once_with("effect")
    assert "past the visible track bank" in text
    project.controller.server.mark_track_list_stale.assert_not_called()


# ---- reads while the list is stale


def test_track_read_notes_a_possibly_shifted_list():
    controller = _controller_with_messages({"/track/2/name": "Snare"})
    controller.server.is_track_list_stale.return_value = True

    text = _read_track_resource(controller, 2)

    assert "Note: track list may have shifted, check in Bitwig" in text


def test_track_read_has_no_note_when_the_list_is_settled():
    controller = _controller_with_messages({"/track/2/name": "Snare"})

    text = _read_track_resource(controller, 2)

    assert "may have shifted" not in text


# ---- the server clears the stale flag when the shifted names arrive


def test_stale_flag_clears_on_the_pushed_shift_only():
    server = BitwigOSCServer()
    server._default_handler("/track/2/name", "Euro 1")

    server.mark_track_list_stale(lambda: server.get_message("/track/2/name") == "Snare")
    assert server.is_track_list_stale()

    server._default_handler("/track/5/name", "Bass")  # unrelated push, still stale
    assert server.is_track_list_stale()

    server._default_handler("/track/2/name", "Snare")
    assert not server.is_track_list_stale()


def test_stale_flag_not_set_when_the_shift_already_arrived():
    server = BitwigOSCServer()
    server._default_handler("/track/2/name", "Snare")

    server.mark_track_list_stale(lambda: server.get_message("/track/2/name") == "Snare")

    assert not server.is_track_list_stale()


# ---- default names renumber, and duplicates share a name (PRU-16 UAT, 2026-12-29)


def _renumbering(tracks):
    """Default names ("Audio N") take their position, as Bitwig renumbers them"""
    return [
        f"Audio {i}" if t.startswith("Audio ") else t
        for i, t in enumerate(tracks, start=1)
    ]


@pytest.mark.asyncio
async def test_delete_confirms_on_the_count_when_renumbering_keeps_the_name():
    """Deleting "Audio 2" renumbers "Audio 3" to "Audio 2": the name at 2 doesn't change"""
    project = _Project(["Audio 1", "Audio 2", "Audio 3"])

    def delete(index):
        project.tracks.pop(index - 1)
        project.tracks = _renumbering(project.tracks)
        project.publish()

    project.controller.client.delete_track.side_effect = delete

    text = await _run(
        project, "delete_track", {"track_index": 2, "expected_name": "Audio 2"}
    )

    assert text == 'Deleted track 2 "Audio 2". Any tracks below moved up one.'
    assert project.messages["/track/2/name"] == "Audio 2"
    assert project.messages["/track/3/exists"] == 0
    project.controller.server.mark_track_list_stale.assert_not_called()


@pytest.mark.asyncio
async def test_duplicate_of_a_name_shared_with_the_next_track_confirms_on_the_count():
    """The copy is "Grandmother" and so is track 2, so the name at 2 doesn't change"""
    project = _Project(["Grandmother", "Grandmother", "Snare"])

    def duplicate(index):
        project.tracks.insert(index, project.tracks[index - 1])
        project.publish()

    project.controller.client.duplicate_track.side_effect = duplicate

    text = await _run(project, "duplicate_track", {"track_index": 1})

    assert text == 'Duplicated track 1: the copy is track 2 "Grandmother".'
    project.controller.server.mark_track_list_stale.assert_not_called()


@pytest.mark.asyncio
async def test_add_of_a_default_name_confirms_on_the_count():
    """Adding "Audio 3" to a list whose slot 3 cached "Audio 3" from a deleted track"""
    project = _Project(["Audio 1", "Audio 2"])
    project.messages["/track/3/name"] = "Audio 3"  # left from a track deleted earlier

    def add(track_type):
        project.tracks.append("Audio 3")
        project.publish()

    project.controller.client.add_track.side_effect = add

    text = await _run(project, "add_track", {"track_type": "audio"})

    assert text == 'Added audio track 3 "Audio 3"'
