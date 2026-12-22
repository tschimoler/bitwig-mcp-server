"""
Instrument and session recipes.

A recipes file (one per machine, see ``Settings.recipes_path``) says which template
track each instrument lives on and how to set it up. This module only loads and
validates it. See ``docs/recipes.example.yaml`` for the format.
"""

import math
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from bitwig_mcp_server.settings import get_settings

MAX_VOLUME_DB = 6.0
MAX_SEND_DB = 0.0
MAX_PAN = 100.0
_SLOT_PLACEHOLDER = "{slot}"


class RecipeError(ValueError):
    """The recipes file, or a request against it, is invalid."""


def _check_volume_db(value: Any) -> float:
    """Accept a number up to +6 dB, or -inf (which YAML reads as a string)."""
    if value == "-inf":
        return -math.inf
    # bool is a subclass of int; NaN fails the comparison
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value <= MAX_VOLUME_DB:
            return float(value)
    raise ValueError(f"must be a number up to +{MAX_VOLUME_DB:g}, or -inf")


VolumeDb = Annotated[float, BeforeValidator(_check_volume_db)]


def _check_send_db(value: Any) -> float:
    """Accept what a volume accepts, up to the send maximum of 0 dB."""
    db = _check_volume_db(value)
    if db > MAX_SEND_DB:
        raise ValueError(f"{db:+g} dB is above the send maximum of {MAX_SEND_DB:g} dB")
    return db


SendDb = Annotated[float, BeforeValidator(_check_send_db)]


def _check_pan(value: Any) -> float:
    """Accept a number from -100 (hard left) to +100 (hard right); 0 is centre."""
    # bool is a subclass of int; NaN and infinities fail the range check
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if -MAX_PAN <= value <= MAX_PAN:
            return float(value)
    raise ValueError(
        f"must be a number from -{MAX_PAN:g} (hard left) to +{MAX_PAN:g} (hard right)"
    )


Pan = Annotated[float, BeforeValidator(_check_pan)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Defaults(_Model):
    """Values used by any instrument that doesn't set its own."""

    arm: bool = False
    volume_db: Optional[VolumeDb] = None  # None leaves the track's volume alone
    pan: Optional[Pan] = None  # None means centre (0)
    sends: Dict[str, SendDb] = Field(default_factory=dict)


class Instrument(_Model):
    """One instrument, as written in the file."""

    track: str = Field(min_length=1)
    kind: Literal["hardware", "eurorack", "audio", "fx"]
    slot: Optional[List[int]] = Field(default=None, min_length=1)
    label: Optional[Literal["optional"]] = None
    arm: Optional[bool] = None
    volume_db: Optional[VolumeDb] = None
    pan: Optional[Pan] = None
    sends: Optional[Dict[str, SendDb]] = None
    notes: Optional[str] = None


class SessionEntry(_Model):
    """One member of a session."""

    name: str
    slot: Optional[int] = None
    label: Optional[str] = None


class ResolvedRecipe(_Model):
    """An instrument with defaults, slot and label applied."""

    name: str
    track: str
    kind: str
    arm: bool
    volume_db: Optional[float]
    pan: float
    sends: Dict[str, float]
    label: Optional[str] = None


def _first_set(*values: Optional[float]) -> float:
    """Return the first value that isn't None, so an explicit 0 still wins."""
    return next(v for v in values if v is not None)


class Recipes(_Model):
    """A validated recipes file."""

    version: Literal[1]
    defaults: Defaults = Field(default_factory=Defaults)
    instruments: Dict[str, Instrument]
    sessions: Dict[str, List[SessionEntry]] = Field(default_factory=dict)

    def resolve(
        self, name: str, slot: Optional[int] = None, label: Optional[str] = None
    ) -> ResolvedRecipe:
        """Apply defaults, slot and label to one instrument.

        Raises:
            RecipeError: If the instrument is unknown or the slot doesn't fit it
        """
        instrument = self.instruments.get(name)
        if instrument is None:
            raise RecipeError(f"no instrument named `{name}`")

        track = instrument.track
        if instrument.slot is None:
            if slot is not None:
                raise RecipeError(f"`{name}` doesn't take a slot")
        else:
            allowed = ", ".join(str(s) for s in instrument.slot)
            if slot is None:
                raise RecipeError(f"`{name}` needs a slot ({allowed})")
            if slot not in instrument.slot:
                raise RecipeError(f"`{name}` slot {slot} isn't one of {allowed}")
            track = track.replace(_SLOT_PLACEHOLDER, str(slot))

        defaults = self.defaults
        sends = defaults.sends if instrument.sends is None else instrument.sends
        return ResolvedRecipe(
            name=name,
            track=track,
            kind=instrument.kind,
            arm=defaults.arm if instrument.arm is None else instrument.arm,
            volume_db=(
                defaults.volume_db
                if instrument.volume_db is None
                else instrument.volume_db
            ),
            pan=_first_set(instrument.pan, defaults.pan, 0.0),
            sends=dict(sends),
            label=label,
        )

    def resolve_session(self, name: str) -> List[ResolvedRecipe]:
        """Resolve every member of a session, in order.

        Raises:
            RecipeError: If the session is unknown or a member doesn't resolve
        """
        entries = self.sessions.get(name)
        if entries is None:
            raise RecipeError(f"no session named `{name}`")
        try:
            return [self.resolve(e.name, e.slot, e.label) for e in entries]
        except RecipeError as e:
            raise RecipeError(f"session `{name}`: {e}") from e


def _normalise_sessions(data: Dict[str, Any]) -> None:
    """Turn `name` and `{name: {slot, label}}` entries into SessionEntry fields."""
    sessions = data.get("sessions")
    if not isinstance(sessions, dict):
        return  # the model reports a wrong type

    for session, entries in sessions.items():
        if not isinstance(entries, list):
            continue
        for i, entry in enumerate(entries):
            if isinstance(entry, str):
                entries[i] = {"name": entry}
                continue
            if isinstance(entry, dict) and len(entry) == 1:
                name, options = next(iter(entry.items()))
                options = {} if options is None else options
                if isinstance(options, dict) and "name" not in options:
                    entries[i] = {"name": name, **options}
                    continue
            raise RecipeError(
                f"session `{session}`: entry {i + 1} must be an instrument name "
                "or `name: {slot: n, label: ...}`"
            )


def _describe_error(error: Any) -> str:
    """Turn one pydantic error into "place: problem"."""
    loc = [str(part) for part in error["loc"]]
    place = []
    if len(loc) >= 2 and loc[0] in ("instruments", "sessions"):
        place.append(f"{loc[0][:-1]} `{loc[1]}`")
        loc = loc[2:]
        if place[0].startswith("session") and loc:
            place.append(f"entry {int(loc[0]) + 1}")
            loc = loc[1:]

    if error["type"] == "extra_forbidden":
        problem = f"unknown field `{loc.pop()}`"
    elif error["type"] == "missing":
        problem = f"missing field `{loc.pop()}`"
    else:
        problem = error["msg"].removeprefix("Value error, ")
    if loc:
        place.append(f"`{'.'.join(loc)}`")
    return ": ".join([*place, problem])


def _check_references(recipes: Recipes) -> None:
    """Checks that span more than one field."""
    for name, instrument in recipes.instruments.items():
        has_placeholder = _SLOT_PLACEHOLDER in instrument.track
        if has_placeholder and instrument.slot is None:
            raise RecipeError(
                f"instrument `{name}`: `track` contains {{slot}}, "
                "so a `slot` list is required"
            )
        if instrument.slot is not None and not has_placeholder:
            raise RecipeError(
                f"instrument `{name}`: has a `slot` list, "
                "but `track` doesn't contain {slot}"
            )
    for session in recipes.sessions:
        recipes.resolve_session(session)


def load_recipes(path: Optional[Path] = None) -> Recipes:
    """Read and validate a recipes file.

    Args:
        path: File to read; defaults to the `recipes_path` setting

    Returns:
        The validated recipes

    Raises:
        RecipeError: Naming the file, the place in it and the problem
    """
    path = Path(path or get_settings().recipes_path).expanduser()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise RecipeError(f"no recipes file at {path}") from e
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise RecipeError(f"{path.name}: can't read it: {e}") from e

    try:
        if not isinstance(data, dict):
            raise RecipeError("expected `version`, `instruments` and `sessions`")
        _normalise_sessions(data)
        recipes = Recipes.model_validate(data)
        _check_references(recipes)
    except ValidationError as e:
        problems = "; ".join(_describe_error(error) for error in e.errors())
        raise RecipeError(f"{path.name}: {problems}") from e
    except RecipeError as e:
        raise RecipeError(f"{path.name}: {e}") from e
    return recipes


def describe_recipes(recipes: Recipes) -> str:
    """Format the instruments and sessions as text."""
    lines = ["", "Instruments:"]
    for name, instrument in recipes.instruments.items():
        # Any allowed slot will do: only the defaults are read from the result
        slot = instrument.slot[0] if instrument.slot else None
        resolved = recipes.resolve(name, slot)
        volume = (
            "unchanged" if resolved.volume_db is None else f"{resolved.volume_db:g} dB"
        )
        pan = ""
        if resolved.pan != 0:
            side = "left" if resolved.pan < 0 else "right"
            pan = f", pan {abs(resolved.pan):g} {side}"
        slots = (
            f" (slots {', '.join(map(str, instrument.slot))})"
            if instrument.slot
            else ""
        )
        lines.append(
            f'- {name}: track "{instrument.track}"{slots}, {instrument.kind}, '
            f"arm {'on' if resolved.arm else 'off'}, volume {volume}{pan}"
        )

    lines += ["", "Sessions:"]
    for name, entries in recipes.sessions.items():
        members = []
        for entry in entries:
            details = [f"slot {entry.slot}"] if entry.slot is not None else []
            if entry.label:
                details.append(f'"{entry.label}"')
            suffix = f" ({', '.join(details)})" if details else ""
            members.append(entry.name + suffix)
        lines.append(f"- {name}: {', '.join(members) or '(empty)'}")
    if not recipes.sessions:
        lines.append("(none)")
    return "\n".join(lines)
