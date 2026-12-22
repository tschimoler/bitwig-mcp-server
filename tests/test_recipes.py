"""Tests for loading and validating recipes."""

import math
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from bitwig_mcp_server.mcp.tools import execute_tool
from bitwig_mcp_server.recipes import RecipeError, describe_recipes, load_recipes
from bitwig_mcp_server.settings import Settings

EXAMPLE = Path(__file__).parent.parent / "docs" / "recipes.example.yaml"


def _data() -> dict:
    return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def _write(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "recipes.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _error(tmp_path: Path, data: object) -> str:
    with pytest.raises(RecipeError) as excinfo:
        load_recipes(_write(tmp_path, data))
    return str(excinfo.value)


def test_example_file_round_trips(tmp_path):
    recipes = load_recipes(EXAMPLE)
    again = load_recipes(_write_dumped(tmp_path, recipes))
    assert again == recipes
    assert [r.track for r in recipes.resolve_session("modular-jam")] == [
        "Euro 1",
        "Euro 2",
        "Grandmother",
    ]


def _write_dumped(tmp_path, recipes):
    data = recipes.model_dump(exclude_none=True)
    data["sessions"] = {
        name: [
            {e.pop("name"): e}
            for e in (entry.model_dump(exclude_none=True) for entry in entries)
        ]
        for name, entries in recipes.sessions.items()
    }
    return _write(tmp_path, data)


def test_defaults_fill_in_missing_values():
    recipes = load_recipes(EXAMPLE)
    grandmother = recipes.resolve("grandmother")
    assert (grandmother.arm, grandmother.volume_db, grandmother.sends) == (
        True,
        -6.0,
        {},
    )
    assert recipes.resolve("nuss").sends == {"H9": -18.0}
    assert recipes.resolve("mic").arm is False


def test_instrument_values_beat_defaults(tmp_path):
    data = _data()
    data["defaults"]["sends"] = {"H9": -12}
    data["instruments"]["mic"].update(volume_db=0, sends={})
    recipes = load_recipes(_write(tmp_path, data))
    assert recipes.resolve("mic").volume_db == 0.0
    assert recipes.resolve("mic").sends == {}
    assert recipes.resolve("dfam").sends == {"H9": -12.0}


def test_without_defaults_nothing_is_armed_or_changed(tmp_path):
    data = _data()
    del data["defaults"]
    recipe = load_recipes(_write(tmp_path, data)).resolve("grandmother")
    assert (recipe.arm, recipe.volume_db, recipe.sends) == (False, None, {})


def test_pan_defaults_to_centre():
    recipes = load_recipes(EXAMPLE)
    assert recipes.resolve("grandmother").pan == 0.0
    assert recipes.resolve("labyrinth").pan == -35.0


def test_pan_defaults_merge(tmp_path):
    data = _data()
    data["defaults"]["pan"] = 25
    data["instruments"]["mic"]["pan"] = 0  # explicit centre beats the default
    recipes = load_recipes(_write(tmp_path, data))
    assert recipes.resolve("dfam").pan == 25.0
    assert recipes.resolve("labyrinth").pan == -35.0
    assert recipes.resolve("mic").pan == 0.0


def test_without_defaults_pan_is_left_alone(tmp_path):
    data = _data()
    del data["defaults"]
    recipes = load_recipes(_write(tmp_path, data))
    assert recipes.resolve("dfam").pan is None
    assert recipes.resolve("mic").pan is None


@pytest.mark.parametrize("value", [-100, -100.0, -0.5, 0, 42.5, 100, 100.0])
def test_valid_pan(tmp_path, value):
    data = _data()
    data["instruments"]["mic"]["pan"] = value
    assert load_recipes(_write(tmp_path, data)).resolve("mic").pan == float(value)


def test_resolve_fills_slot_and_label():
    recipe = load_recipes(EXAMPLE).resolve("euro", slot=3, label="Euro 3 – Plaits")
    assert recipe.track == "Euro 3"
    assert recipe.label == "Euro 3 – Plaits"


@pytest.mark.parametrize(
    ("name", "slot", "message"),
    [
        ("euro", None, "`euro` needs a slot (1, 2, 3, 4)"),
        ("euro", 5, "`euro` slot 5 isn't one of 1, 2, 3, 4"),
        ("mic", 1, "`mic` doesn't take a slot"),
        ("theremin", None, "no instrument named `theremin`"),
    ],
)
def test_resolve_errors(name, slot, message):
    with pytest.raises(RecipeError) as excinfo:
        load_recipes(EXAMPLE).resolve(name, slot=slot)
    assert str(excinfo.value) == message


def test_unknown_session():
    with pytest.raises(RecipeError, match="no session named `nope`"):
        load_recipes(EXAMPLE).resolve_session("nope")


def test_unknown_instrument_field(tmp_path):
    data = _data()
    data["instruments"]["grandmother"]["chanel"] = 2
    assert _error(tmp_path, data) == (
        "recipes.yaml: instrument `grandmother`: unknown field `chanel`"
    )


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (
            {"euro": {"slot": 5}},
            "session `modular-jam`: `euro` slot 5 isn't one of 1, 2, 3, 4",
        ),
        ("euro", "session `modular-jam`: `euro` needs a slot"),
        ("theremin", "session `modular-jam`: no instrument named `theremin`"),
        (
            {"euro": {"slott": 1}},
            "session `modular-jam`: entry 1: unknown field `slott`",
        ),
        (7, "session `modular-jam`: entry 1 must be an instrument name"),
    ],
)
def test_bad_session_entries(tmp_path, entry, message):
    data = _data()
    data["sessions"]["modular-jam"] = [entry]
    assert message in _error(tmp_path, data)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"kind": "synth"}, "instrument `mic`: `kind`: Input should be"),
        ({"track": "Mic {slot}"}, "a `slot` list is required"),
        ({"slot": [1]}, "`track` doesn't contain {slot}"),
        ({"volume_db": 6.5}, "`volume_db`: must be a number up to +6, or -inf"),
        ({"volume_db": True}, "`volume_db`: must be a number"),
        ({"volume_db": float("nan")}, "`volume_db`: must be a number"),
        ({"volume_db": float("inf")}, "`volume_db`: must be a number"),
        ({"volume_db": "loud"}, "`volume_db`: must be a number"),
        ({"sends": {"H9": 12}}, "`sends.H9`: must be a number"),
        (
            {"pan": 100.5},
            "`pan`: must be a number from -100 (hard left) to +100 (hard right)",
        ),
        (
            {"pan": -100.5},
            "`pan`: must be a number from -100 (hard left) to +100 (hard right)",
        ),
        ({"pan": True}, "`pan`: must be a number from -100"),
        ({"pan": float("nan")}, "`pan`: must be a number from -100"),
        ({"pan": float("inf")}, "`pan`: must be a number from -100"),
        ({"pan": "left"}, "`pan`: must be a number from -100"),
    ],
)
def test_bad_instrument_values(tmp_path, change, message):
    data = _data()
    data["instruments"]["mic"].update(change)
    assert message in _error(tmp_path, data)


@pytest.mark.parametrize("value", ["-inf", float("-inf")])
def test_silent_volume(tmp_path, value):
    data = _data()
    data["instruments"]["mic"]["volume_db"] = value
    recipes = load_recipes(_write(tmp_path, data))
    assert recipes.resolve("mic").volume_db == -math.inf


def test_bad_pan_in_defaults_names_defaults(tmp_path):
    data = _data()
    data["defaults"]["pan"] = -101
    assert _error(tmp_path, data) == (
        "recipes.yaml: `defaults.pan`: must be a number from -100 (hard left) "
        "to +100 (hard right)"
    )


def test_describe_recipes_shows_pan_only_when_off_centre(tmp_path):
    data = _data()
    data["instruments"]["dfam"]["pan"] = 100
    data["instruments"]["mic"]["pan"] = 0  # centre: nothing shown
    lines = describe_recipes(load_recipes(_write(tmp_path, data))).split("\n")
    by_name = {line.split(":")[0]: line for line in lines if line.startswith("- ")}
    assert by_name["- dfam"].endswith("volume -6 dB, pan 100 right")
    assert by_name["- labyrinth"].endswith("volume -6 dB, pan 35 left")
    assert by_name["- grandmother"].endswith("volume -6 dB")
    assert by_name["- mic"].endswith("arm off, volume -6 dB")


def test_missing_field_and_wrong_version(tmp_path):
    data = _data()
    del data["instruments"]["mic"]["track"]
    data["version"] = 2
    message = _error(tmp_path, data)
    assert "instrument `mic`: missing field `track`" in message
    assert "`version`" in message


def test_missing_file(tmp_path):
    path = tmp_path / "recipes.yaml"
    with pytest.raises(RecipeError) as excinfo:
        load_recipes(path)
    assert str(excinfo.value) == f"no recipes file at {path}"


@pytest.mark.parametrize(
    ("text", "message"),
    [("", "expected `version`"), ("a: [", "can't read it")],
)
def test_unusable_file(tmp_path, text, message):
    path = tmp_path / "recipes.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(RecipeError, match=message):
        load_recipes(path)


def test_path_comes_from_environment(monkeypatch):
    monkeypatch.setenv("BITWIG_MCP_RECIPES_PATH", str(EXAMPLE))
    assert Settings().recipes_path == EXAMPLE
    assert "euro" in load_recipes().instruments


@pytest.mark.asyncio
async def test_list_recipes_tool(monkeypatch):
    monkeypatch.setenv("BITWIG_MCP_RECIPES_PATH", str(EXAMPLE))
    text = (await execute_tool(MagicMock(), "list_recipes", {}))[0].text
    assert f"Recipes file: {EXAMPLE}" in text
    assert (
        '- euro: track "Euro {slot}" (slots 1, 2, 3, 4), eurorack, arm on, volume -6 dB'
        in text
    )
    assert "- mic:" in text and "arm off" in text
    assert "- modular-jam: euro (slot 1), euro (slot 2), grandmother" in text
    assert (
        '- labyrinth: track "Labyrinth", hardware, arm on, volume -6 dB, pan 35 left'
        in text
    )
    assert (
        '- euro: track "Euro {slot}" (slots 1, 2, 3, 4), eurorack, arm on, volume -6 dB\n'
        in text
    )


@pytest.mark.asyncio
async def test_list_recipes_tool_shows_load_error(monkeypatch, tmp_path):
    path = tmp_path / "recipes.yaml"
    monkeypatch.setenv("BITWIG_MCP_RECIPES_PATH", str(path))
    text = (await execute_tool(MagicMock(), "list_recipes", {}))[0].text
    assert text == f"Recipes file: {path}\nError: no recipes file at {path}"
