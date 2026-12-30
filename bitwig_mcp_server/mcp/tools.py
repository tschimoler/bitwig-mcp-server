"""
Bitwig MCP Tools

This module provides MCP tools for controlling Bitwig Studio.
"""

import asyncio
import difflib
import logging
import math
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from mcp.types import TextContent, Tool

from bitwig_mcp_server.h9.service import H9_TOOL_NAMES
from bitwig_mcp_server.h9.tools import run_h9_tool
from bitwig_mcp_server.macos import bring_bitwig_to_front
from bitwig_mcp_server.mcp.resources import (
    _FILTER_COLUMNS,
    _no_device_text,
    browser_is_live,
    _read_browser_state,
    _read_device_chain,
    _read_selected_device,
    _read_track_resource,
    _read_track_sends_resource,
    _read_tracks_resource,
    _siblings,
    track_active,
    track_bank_size,
    track_list_stale,
)
from bitwig_mcp_server.osc.controller import BitwigOSCController
from bitwig_mcp_server.osc.server import TRACK_BANK_ADDRESS
from bitwig_mcp_server.recipes import (
    RecipeError,
    ResolvedRecipe,
    describe_recipes,
    load_recipes,
)
from bitwig_mcp_server.settings import Settings, get_settings
from bitwig_mcp_server.utils.device_recommender import BitwigDeviceRecommender
from bitwig_mcp_server.utils.param_values import (
    Reading,
    distance,
    is_steady,
    parse_reading,
)
from bitwig_mcp_server.utils.pan import (
    pan_reached,
    pan_text,
    pan_to_value,
    pan_with_raw_text,
    value_to_pan,
)
from bitwig_mcp_server.utils.volume import (
    db_to_value,
    format_db,
    load_volume_table,
    parse_volume_str,
    send_db_to_value,
)

# Set up logging
logger = logging.getLogger(__name__)

# Held by anything that fires actions, so two action sequences can't interleave
_action_lock = asyncio.Lock()

# Held while the track bank may be on the effect tracks, and by everything else that
# talks to Bitwig: the switch is global, so /track/ addresses mean other tracks
bank_lock = asyncio.Lock()
# The bank flag queues behind whatever Bitwig is still sending, and a /refresh can
# take over 4s to send
_BANK_SWITCH_TIMEOUT = 10.0
# Bitwig can silently drop a toggle or a change sent while it is still sending, so
# the FX tools wait for this much silence first. A dump can pause for 0.5s
_QUIET = 1.0
_QUIET_TIMEOUT = 15.0
_PUSH_TIMEOUT = 2.0  # A change Bitwig is about to push arrives well within this
_PROJECT_POLL = 1.0  # Between looks at a project that is still opening
_ACTIVATE_CONFIRM_TIMEOUT = 5.0
_ACTIVATE_RETRY_DELAY = 2.0
_FX_TOOLS = frozenset({"list_fx_tracks", "set_fx_track_volume", "toggle_fx_track_mute"})

# DrivenByMoss action slots used to activate and deactivate tracks
_ACTIVATE_SLOT = 5
_DEACTIVATE_SLOT = 6
_GLOBAL_ARM_OFF_SLOT = 9
_FOCUS_TRACK_HEADERS_SLOT = 16
_TOGGLE_DEACTIVATED_TRACKS_SLOT = 17
_MAX_SENDS = 8  # Sends searched for an FX track's name


def get_bitwig_tools() -> List[Tool]:
    """Get all available Bitwig tools

    Returns:
        List of Tool objects
    """
    tools = [
        Tool(
            name="h9_status",
            description=(
                "Read the Eventide H9 over MIDI (no Bitwig needed): the current preset, its "
                "algorithm, and the ten knobs by name, in real units where the scale is known"
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="h9_list_presets",
            description=(
                "List the H9's 99 stored presets with their names (cut to 16 characters) and "
                "algorithms. The list is saved, so later calls are instant. Reading it from the "
                "pedal takes about 40 s over DIN, and the pedal answers nothing else meanwhile: "
                "don't use it during a performance. refresh=true re-reads it from the pedal"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "refresh": {
                        "type": "boolean",
                        "description": "Re-read the list from the pedal (about 40 s) instead of using the saved copy",
                    }
                },
            },
        ),
        Tool(
            name="h9_select_preset",
            description=(
                "Load a stored preset on the H9 by number (1-99), or by name once the list is loaded "
                "(see h9_list_presets), then read the pedal back to confirm it. Loading discards the "
                "unsaved sound; the reply says if it was unsaved, or that the check couldn't run "
                "because the list isn't loaded"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "preset": {
                        "type": ["integer", "string"],
                        "description": "Preset number 1-99, or a stored preset's name",
                    }
                },
                "required": ["preset"],
            },
        ),
        Tool(
            name="h9_set_parameter",
            description=(
                'Set one knob of the H9\'s current algorithm by name (e.g. "Delay Mix"), in its '
                "real units where the pedal's scale is known. For knobs with no known scale (e.g. "
                '"Mix" on Digital Delay), give unit="percent" (0-100 of the knob\'s range) or '
                'unit="raw" (0-32736). The whole preset is written back and read again to '
                "confirm; the change is in the sound and does not save the preset"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": 'Knob name in the current algorithm, e.g. "Delay Mix"',
                    },
                    "value": {
                        "type": "number",
                        "description": "Value in the knob's units, or a percentage or raw value with unit",
                    },
                    "unit": {
                        "type": "string",
                        "enum": ["percent", "raw"],
                        "description": "Leave out for real units; use percent or raw for knobs with no known scale",
                    },
                },
                "required": ["name", "value"],
            },
        ),
        Tool(
            name="list_recipes",
            description=(
                "List the instrument and session recipes in this machine's recipes file, "
                "or show why the file can't be loaded"
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="apply_recipe",
            description=(
                "Set up one instrument from the recipes file in the open project: "
                "activate its template track, then set its label, volume, pan, sends "
                "and arm. Brings Bitwig to the front (macOS only). Reports anything "
                "Bitwig didn't confirm."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Instrument name, as shown by list_recipes",
                    },
                    "slot": {
                        "type": "integer",
                        "description": "Which slot, for instruments that have them",
                    },
                    "label": {
                        "type": "string",
                        "description": "New name for the track",
                    },
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="apply_session",
            description=(
                "Set up every instrument of a session from the recipes file, then "
                "disarm all tracks and arm the ones whose recipe says so. Brings "
                "Bitwig to the front (macOS only). Takes a while: allow several "
                "seconds per instrument."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Session name, as shown by list_recipes",
                    },
                    "new_project": {
                        "type": "boolean",
                        "description": "Open a new project from the template first",
                    },
                },
                "required": ["name"],
            },
        ),
        # Browser content discovery tools
        Tool(
            name="search_device_browser",
            description="Search for devices in the Bitwig browser using semantic search",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query (e.g., 'delay with filtering')",
                    },
                    "num_results": {
                        "type": "integer",
                        "description": "Number of results to return",
                        "default": 5,
                    },
                    "category": {
                        "type": "string",
                        "description": "Filter by device category",
                    },
                    "type": {
                        "type": "string",
                        "description": "Filter by device type",
                    },
                    "creator": {
                        "type": "string",
                        "description": "Filter by device creator",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="recommend_devices",
            description="Recommend devices based on a natural language description of the desired sound or effect",
            inputSchema={
                "type": "object",
                "properties": {
                    "description": {
                        "type": "string",
                        "description": "Description of the desired sound or effect (e.g., 'make the bass sound fatter and warmer')",
                    },
                    "num_results": {
                        "type": "integer",
                        "description": "Number of results to return",
                        "default": 5,
                    },
                    "category": {
                        "type": "string",
                        "description": "Filter by device category",
                    },
                },
                "required": ["description"],
            },
        ),
        Tool(
            name="get_device_categories",
            description="Get a list of all device categories",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="search_device_index",
            description=(
                "Look up a device by name in the offline device index. This does "
                "not read Bitwig: for the device on the selected track, use "
                "get_selected_device or list_device_chain."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "device_name": {
                        "type": "string",
                        "description": "Name of the device to look up",
                    },
                },
                "required": ["device_name"],
            },
        ),
        Tool(
            name="transport_play",
            description="Start playback in Bitwig and confirm that the transport is playing",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="transport_stop",
            description="Stop playback and confirm that the transport stopped",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="transport_record",
            description=(
                "Start recording in the arranger: enables record and starts the "
                "transport, then confirms both"
            ),
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="transport_repeat",
            description="Enable, disable, or toggle repeat/loop",
            inputSchema={
                "type": "object",
                "properties": {
                    "state": {
                        "type": "boolean",
                        "description": "True to enable, False to disable, omit to toggle",
                    }
                },
            },
        ),
        Tool(
            name="set_tempo",
            description="Set the tempo of the Bitwig project",
            inputSchema={
                "type": "object",
                "properties": {
                    "bpm": {
                        "type": "number",
                        "description": "Tempo in beats per minute (0-666)",
                    }
                },
                "required": ["bpm"],
            },
        ),
        Tool(
            name="set_track_volume",
            description="Set the volume of a track. Prefer volume_db (dB, as Bitwig shows it); or give a raw fader value (volume, 0-127, where about 101 = 0 dB and 127 = +6 dB). Give exactly one. Requires Bitwig Settings → Controllers → Takeover Mode = Immediate; in pickup modes Bitwig ignores the value.",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "volume": {
                        "type": "number",
                        "description": "Raw fader value (0-127, not linear in dB; about 101 = 0 dB, 127 = +6 dB)",
                    },
                    "volume_db": {
                        "anyOf": [
                            {"type": "number"},
                            {"type": "string", "enum": ["-inf"]},
                        ],
                        "description": 'Volume in dB as Bitwig shows it, or "-inf" for silent',
                    },
                },
                "required": ["track_index"],
            },
        ),
        Tool(
            name="set_track_send_volume",
            description="Set the send level from a track to a send channel. Requires Bitwig Settings → Controllers → Takeover Mode = Immediate; in pickup modes Bitwig ignores the value.",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "send_index": {
                        "type": "integer",
                        "description": "Send index (1-based)",
                    },
                    "volume": {
                        "type": "number",
                        "description": "Send volume (0-127; 127 = 0 dB (maximum), about 101 = -6 dB)",
                    },
                },
                "required": ["track_index", "send_index", "volume"],
            },
        ),
        Tool(
            name="set_track_send_enabled",
            description="Set whether a track's send to a send channel is enabled. Sets the state (does not toggle): asking for the current state changes nothing. Changing a disabled send's level also enables it.",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "send_index": {
                        "type": "integer",
                        "description": "Send index (1-based)",
                    },
                    "enabled": {
                        "type": "boolean",
                        "description": "True to enable, False to disable",
                    },
                },
                "required": ["track_index", "send_index", "enabled"],
            },
        ),
        Tool(
            name="set_track_pan",
            description="Set the pan of a track. −100 = full left, 0 = centre, +100 = full right. Requires Takeover Mode = Immediate.",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "pan": {
                        "type": "number",
                        "description": "Pan from -100 (full left) to +100 (full right), 0 is centre",
                    },
                },
                "required": ["track_index", "pan"],
            },
        ),
        Tool(
            name="toggle_track_mute",
            description="Toggle mute state of a track",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    }
                },
                "required": ["track_index"],
            },
        ),
        Tool(
            name="set_track_record_arm",
            description="Set record arm state of a track",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "armed": {
                        "type": "boolean",
                        "description": "True to arm for recording, False to disarm",
                    },
                },
                "required": ["track_index", "armed"],
            },
        ),
        Tool(
            name="set_track_solo",
            description="Set solo state of a track",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "solo": {
                        "type": "boolean",
                        "description": "True to solo, False to disable solo",
                    },
                },
                "required": ["track_index", "solo"],
            },
        ),
        Tool(
            name="list_tracks",
            description=(
                "List all tracks visible to the OSC track bank (size set by DrivenByMoss's "
                "bank page size, default config 64) with their 1-based index, name, volume, "
                "pan, mute, solo, record-arm and VU level. Use this to find a track's index "
                "before calling other track tools."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_track_info",
            description=(
                "Get detailed state for one track: name, type, volume, pan, mute, solo, "
                "record-arm, color, VU level and its sends"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based), as shown by list_tracks",
                    }
                },
                "required": ["track_index"],
            },
        ),
        Tool(
            name="check_levels",
            description=(
                "Measure input levels before recording: peak and average VU per track, "
                "with a status of OK, SILENT, HOT or NO DATA. Levels are on the 0-127 "
                "meter scale (not dB) and are read before mute. This plays nothing "
                "itself: the instruments must be making sound while it listens."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "seconds": {
                        "type": "number",
                        "description": "How long to listen",
                        "default": 3,
                        "minimum": 0.5,
                        "maximum": 30,
                    },
                    "track_indices": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "description": "Tracks to check (1-based). Defaults to all armed tracks",
                    },
                },
            },
        ),
        Tool(
            name="select_track",
            description="Select a track by index (needed before get_selected_device or list_device_chain for that track)",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    }
                },
                "required": ["track_index"],
            },
        ),
        Tool(
            name="delete_track",
            description=(
                "Delete a track from the project. This is destructive — it can only be "
                "undone via Bitwig's own undo (Ctrl+Z), not through this tool. List the "
                "tracks first, then pass the exact name of the track in expected_name: "
                "the delete is refused if that isn't the name at track_index, and it is "
                "never resent. Tracks below the deleted one move up one. A duplicate "
                "has the same name as its original, so the name can't tell them apart."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "expected_name": {
                        "type": "string",
                        "description": (
                            "The exact current name of the track, as list_tracks shows it"
                        ),
                    },
                },
                "required": ["track_index", "expected_name"],
            },
        ),
        Tool(
            name="duplicate_track",
            description=(
                "Duplicate a track. Brings Bitwig to the front and focuses its track "
                "headers first (macOS), since Bitwig ignores the duplicate otherwise, "
                "then reports the copy from the track list."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    }
                },
                "required": ["track_index"],
            },
        ),
        Tool(
            name="rename_track",
            description="Rename a track",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "name": {
                        "type": "string",
                        "description": "New name for the track",
                    },
                },
                "required": ["track_index", "name"],
            },
        ),
        Tool(
            name="add_track",
            description="Add a new track to the project (appended to the end of the track list)",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_type": {
                        "type": "string",
                        "enum": ["instrument", "audio", "effect"],
                        "description": "Type of track to create",
                    },
                },
                "required": ["track_type"],
            },
        ),
        # Project and action tools
        Tool(
            name="activate_track",
            description=(
                "Activate a track, including one hidden because it is deactivated."
                " Brings Bitwig to the front (macOS only), so Bitwig must be "
                "a window on the same desktop as Claude, not in a full-screen space. "
                "Bitwig's report confirms the change; if it doesn't, the reply says so "
                "and nothing is resent."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Track index (1-based), counting deactivated tracks"
                        ),
                    },
                },
                "required": ["track_index"],
            },
        ),
        Tool(
            name="deactivate_track",
            description=(
                "Deactivate a track, including one hidden because it is deactivated."
                " Disarms it first. Brings Bitwig to the front (macOS only), so Bitwig must be "
                "a window on the same desktop as Claude, not in a full-screen space. "
                "Bitwig's report confirms the change; if it doesn't, the reply says so "
                "and nothing is resent."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Track index (1-based), counting deactivated tracks"
                        ),
                    },
                },
                "required": ["track_index"],
            },
        ),
        Tool(
            name="new_project",
            description=(
                "Open a new project from Bitwig's default template and turn its "
                "audio engine on. The current project stays open."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="run_action",
            description=(
                "Run a DrivenByMoss action slot. Which Bitwig action each slot runs "
                "is configured in DrivenByMoss's OSC settings. Slots not listed as "
                "mapped are refused, because DrivenByMoss runs Undo for them."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "slot": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "description": "Action slot number",
                    },
                },
                "required": ["slot"],
            },
        ),
        # FX (effect) track tools
        Tool(
            name="list_fx_tracks",
            description=(
                "List the FX (effect/return) tracks with volume, pan, mute and VU. "
                "These are not part of list_tracks and have their own numbering."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="set_fx_track_volume",
            description=(
                "Set the volume of an FX (effect/return) track. Requires Bitwig "
                "Settings → Controllers → Takeover Mode = Immediate; in pickup modes "
                "Bitwig ignores the value."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "fx_index": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "FX track index (1-based), from list_fx_tracks",
                    },
                    "volume": {
                        "type": "number",
                        "description": "Volume value (0-127; about 101 = 0 dB, 127 = +6 dB)",
                    },
                },
                "required": ["fx_index", "volume"],
            },
        ),
        Tool(
            name="toggle_fx_track_mute",
            description="Toggle mute on an FX (effect/return) track",
            inputSchema={
                "type": "object",
                "properties": {
                    "fx_index": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "FX track index (1-based), from list_fx_tracks",
                    },
                },
                "required": ["fx_index"],
            },
        ),
        # Clip launcher / live looping tools
        Tool(
            name="set_track_record_quantization",
            description=(
                "Set record quantization for a track's MIDI input. Note: Bitwig "
                "treats this as a single global preference despite the per-track "
                "address, so it affects the whole project."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "quantization": {
                        "type": "string",
                        "enum": ["off", "1/32", "1/16", "1/8", "1/4"],
                        "description": "Record quantization grid, or 'off'",
                    },
                },
                "required": ["track_index", "quantization"],
            },
        ),
        Tool(
            name="set_launcher_post_recording_action",
            description="Set the action the clip launcher takes immediately after recording a clip",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "off",
                            "play_recorded",
                            "record_next_free_slot",
                            "stop",
                            "return_to_arrangement",
                            "return_to_previous_clip",
                            "play_random",
                        ],
                        "description": "Post-recording action ('play_recorded' starts playback immediately when recording ends)",
                    },
                },
                "required": ["action"],
            },
        ),
        Tool(
            name="set_launcher_default_quantization",
            description="Set the default clip launch quantization (how clip playback is aligned when triggered)",
            inputSchema={
                "type": "object",
                "properties": {
                    "quantization": {
                        "type": "string",
                        "enum": [
                            "none",
                            "1",
                            "2",
                            "4",
                            "8",
                            "1/2",
                            "1/4",
                            "1/8",
                            "1/16",
                        ],
                        "description": "Launch quantization grid, or 'none' for immediate (zero-lag) triggering",
                    },
                },
                "required": ["quantization"],
            },
        ),
        Tool(
            name="setup_live_loop_track",
            description=(
                "Configure a track for live looping: turns record quantization off, "
                "sets the clip launcher to start playback immediately when recording "
                "ends, sets launch quantization (default 'none' for zero-lag "
                "triggering), and arms the track for recording. Place the track in a "
                "group beforehand (Bitwig has no OSC command to create/assign groups) "
                "so future takes created with next_live_loop_take stay grouped."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index to configure and arm (1-based)",
                    },
                    "launch_quantization": {
                        "type": "string",
                        "enum": [
                            "none",
                            "1",
                            "2",
                            "4",
                            "8",
                            "1/2",
                            "1/4",
                            "1/8",
                            "1/16",
                        ],
                        "description": "Launch quantization to apply (default 'none')",
                        "default": "none",
                    },
                },
                "required": ["track_index"],
            },
        ),
        Tool(
            name="next_live_loop_take",
            description=(
                "Advance a live looping session to a new take: duplicates the "
                "current loop track (Bitwig places the duplicate immediately after "
                "the source and keeps it in the same group), arms the new track, "
                "and by default disarms the previous one. Assumes the new track "
                "lands at current_track_index + 1, matching Bitwig's standard "
                "duplicate placement."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "current_track_index": {
                        "type": "integer",
                        "description": "Index of the currently armed loop track (1-based)",
                    },
                    "disarm_previous": {
                        "type": "boolean",
                        "description": "Whether to disarm the previous loop track (default true)",
                        "default": True,
                    },
                },
                "required": ["current_track_index"],
            },
        ),
        Tool(
            name="get_selected_device",
            description=(
                "Read the device selected on the selected track: name, chain "
                "position, bypass, window, and the current parameter page with "
                "displayed values. Follows the selection in Bitwig: call "
                "select_track (and navigate_device) first."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="list_device_chain",
            description=(
                "List the devices on the selected track in order, with the selected "
                "one marked, bypass states, and its layers if it has any. Follows "
                "the selection in Bitwig: call select_track first."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_browser_state",
            description=(
                "Read Bitwig's browser: whether it is open, each filter's selected "
                "item and the current page of results. Open it first with "
                "browse_insert_device or browse_device_presets."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="set_device_parameter",
            description="Set value of a device parameter. Requires Bitwig Settings → Controllers → Takeover Mode = Immediate; in pickup modes Bitwig ignores the value.",
            inputSchema={
                "type": "object",
                "properties": {
                    "param_index": {
                        "type": "integer",
                        "description": "Parameter index (1-based)",
                    },
                    "value": {
                        "type": "number",
                        "description": "Parameter value (0-127)",
                    },
                },
                "required": ["param_index", "value"],
            },
        ),
        Tool(
            name="toggle_device_bypass",
            description="Toggle bypass state of the currently selected device",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="select_device_sibling",
            description="Select a sibling device (in the same chain as current device)",
            inputSchema={
                "type": "object",
                "properties": {
                    "sibling_index": {
                        "type": "integer",
                        "description": "Index of the sibling device (1-8)",
                    },
                },
                "required": ["sibling_index"],
            },
        ),
        Tool(
            name="navigate_device",
            description="Navigate to next/previous device",
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["next", "previous"],
                        "description": "Navigation direction",
                    },
                },
                "required": ["direction"],
            },
        ),
        Tool(
            name="enter_device_layer",
            description="Enter a device layer/chain",
            inputSchema={
                "type": "object",
                "properties": {
                    "layer_index": {
                        "type": "integer",
                        "description": "Index of the layer to enter (1-8)",
                    },
                },
                "required": ["layer_index"],
            },
        ),
        Tool(
            name="exit_device_layer",
            description="Exit current device layer (go to parent)",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="toggle_device_window",
            description="Toggle device window visibility",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="remove_device",
            description=(
                "Remove the selected device from its chain. Give the name you expect it to "
                "have: nothing is removed if the selected device has a different name. "
                "Not undone by this tool (use Bitwig's undo)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "expected_name": {
                        "type": "string",
                        "description": 'The selected device\'s name, e.g. "Compressor"',
                    }
                },
                "required": ["expected_name"],
            },
        ),
        Tool(
            name="duplicate_device",
            description="Duplicate the selected device. The copy is placed after it and marked in the reply.",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="select_parameter_page",
            description=(
                'Select a parameter page of the selected device, by name (e.g. "Comp" or '
                '"9-16") or by its slot number 1-8 in the current page bank. A name is '
                "searched for by paging the bank. Replies with the page's parameters."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "page": {
                        "type": ["string", "integer"],
                        "description": "Page name, or slot number 1-8 in the current bank",
                    }
                },
                "required": ["page"],
            },
        ),
        Tool(
            name="reset_device_parameter",
            description=(
                "Reset a parameter of the selected device to Bitwig's own default for "
                "that parameter (what double-clicking its knob gives), not the values the "
                "device had when inserted."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "param_index": {
                        "type": "integer",
                        "description": "Parameter index on the current page (1-8)",
                    }
                },
                "required": ["param_index"],
            },
        ),
        Tool(
            name="set_device_parameter_by_name",
            description=(
                "Set a parameter of the selected device by name, in the units Bitwig shows: "
                'name "Threshold" with value "-18 dB", "Attack" "10 ms", "Ratio" "4:1", '
                '"Mix" "50 %", or a named value such as "On" or a filter type. Looks on the '
                "current page first, then the device's other pages; if the parameter is on "
                "another page, the device is left on that page. Bitwig's display is read back, "
                "so the reply gives what was reached; if the exact value is not a step, the "
                "nearest one is used and the reply says so. Requires Takeover Mode = Immediate."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Parameter name as the device shows it (case ignored)",
                    },
                    "value": {
                        "type": "string",
                        "description": (
                            'Value with its unit, e.g. "-18 dB", "10 ms", "4:1", "50 %", '
                            'or a named value such as "On"'
                        ),
                    },
                },
                "required": ["name", "value"],
            },
        ),
        Tool(
            name="next_device_page",
            description="Show the next page of devices in the selected track's chain (8 at a time)",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="previous_device_page",
            description="Show the previous page of devices in the selected track's chain (8 at a time)",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        # Browser tools
        Tool(
            name="browse_insert_device",
            description="Open browser to insert a device after the selected device",
            inputSchema={
                "type": "object",
                "properties": {
                    "position": {
                        "type": "string",
                        "enum": ["after", "before"],
                        "description": "Position to insert device (before or after selected device)",
                        "default": "after",
                    },
                },
            },
        ),
        Tool(
            name="browse_device_presets",
            description="Open browser to browse presets for the selected device",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="commit_browser_selection",
            description="Commit the current selection in the browser",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="cancel_browser",
            description="Cancel the current browser session",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="navigate_browser_tab",
            description="Navigate to next or previous browser tab",
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["next", "previous"],
                        "description": "Navigation direction",
                    },
                },
                "required": ["direction"],
            },
        ),
        Tool(
            name="navigate_browser_filter",
            description="Navigate through filter options in the browser",
            inputSchema={
                "type": "object",
                "properties": {
                    "filter_index": {
                        "type": "integer",
                        "description": "Index of the filter column (1-6)",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["next", "previous"],
                        "description": "Navigation direction",
                    },
                },
                "required": ["filter_index", "direction"],
            },
        ),
        Tool(
            name="reset_browser_filter",
            description="Reset a browser filter column",
            inputSchema={
                "type": "object",
                "properties": {
                    "filter_index": {
                        "type": "integer",
                        "description": "Index of the filter column to reset (1-6)",
                    },
                },
                "required": ["filter_index"],
            },
        ),
        Tool(
            name="navigate_browser_result",
            description="Navigate through browser results",
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["next", "previous"],
                        "description": "Navigation direction",
                    },
                },
                "required": ["direction"],
            },
        ),
        Tool(
            name="preset_browser_workflow",
            description="Complete workflow for browsing and loading a preset",
            inputSchema={
                "type": "object",
                "properties": {
                    "filter_navigations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "filter_index": {
                                    "type": "integer",
                                    "description": "Index of the filter column (1-6)",
                                },
                                "steps": {
                                    "type": "integer",
                                    "description": "Number of navigation steps (+ for next, - for previous)",
                                },
                            },
                            "required": ["filter_index", "steps"],
                        },
                        "description": "List of filter navigation operations",
                    },
                    "result_navigations": {
                        "type": "integer",
                        "description": "Number of result navigations (+ for next, - for previous)",
                        "default": 0,
                    },
                },
            },
        ),
        Tool(
            name="insert_device",
            description=(
                "Insert a device by name after the track's last device, or after "
                "after_device. On a track with no devices, adds an EQ+ to give the browser "
                "something to insert after, then removes it. Walks Bitwig's device browser "
                "one result at a time, so a long list takes several seconds."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "Device name as Bitwig lists it, e.g. 'Compressor' or "
                            "'FX Layer'. Exact match first, then case-insensitive, then "
                            "a prefix only one device has."
                        ),
                    },
                    "position": {
                        "type": "string",
                        "enum": ["after", "before"],
                        "description": "Insert after or before the anchor. Default: after.",
                    },
                    "after_device": {
                        "type": "string",
                        "description": (
                            "Name of the device on the track to insert relative to. "
                            "Default: the last device in the chain."
                        ),
                    },
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="load_preset",
            description=(
                "Load a preset by name onto the selected device, through Bitwig's preset "
                "browser. Bitwig does not report preset names, so the reply gives the "
                "parameter values to check."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "Preset name as Bitwig lists it. Same matching as insert_device."
                        ),
                    },
                },
                "required": ["name"],
            },
        ),
    ]
    return [_with_inactive_note(tool) for tool in tools]


_STRAGGLER_DELAY = 0.05  # For messages still being handled on other threads
_PUSH_QUIET = 0.15  # A gap this long ends the updates pushed after a change
_PUSH_TIMEOUT = 2.0

# Tools that read pushed state: the address that shows it has arrived, and reader
_STATE_READERS = {
    "get_selected_device": ("/device/exists", _read_selected_device),
    "list_device_chain": ("/device/exists", _read_device_chain),
    "get_browser_state": ("/browser/isActive", _read_browser_state),
}


def _incomplete_note(
    controller: BitwigOSCController, timeout: Optional[float] = None
) -> str:
    """The note for a read that timed out, naming what Bitwig was still sending."""
    note = (
        f"\n\nNote: Bitwig was still sending updates after {timeout or _QUIET_TIMEOUT:g}s; "
        "this may be incomplete. Call again to re-check."
    )
    busy = controller.server.recent_addresses()
    if busy:
        listed = ", ".join(f"{address} ({count})" for address, count in busy)
        note += f" Still sending: {listed}"
    return note


# Bitwig pushes every change by itself, so the cache is the state. A /refresh
# resends the whole bank, and everything else queues behind it in both
# directions, so it is only for what has never arrived.


async def _seed(controller: BitwigOSCController) -> bool:
    """Ask for the full state and wait until Bitwig has finished sending it.

    Returns False if Bitwig didn't answer, or was still sending when the wait timed
    out.
    """
    server = controller.server
    since = time.monotonic()
    controller.client.refresh()
    # Give up early if nothing comes back, e.g. while the receive port is taken
    if not await _wait_until(
        controller,
        lambda: server.last_state_change > since,
        get_settings().refresh_timeout,
    ):
        return False
    return await asyncio.to_thread(
        server.wait_for_quiet,
        since,
        quiet=_QUIET,
        timeout=_QUIET_TIMEOUT,
    )


async def _ensure_received(controller: BitwigOSCController, address: str) -> bool:
    """Seed the cache if an address has never arrived.

    Returns False if a seed was needed and didn't finish in time.
    """
    if controller.server.get_message(address) is not None:
        return True
    return await _seed(controller)


async def _wait_until(
    controller: BitwigOSCController, condition: Callable[[], bool], timeout: float
) -> bool:
    """Wait for pushed updates to make a condition on the cache true."""
    return await asyncio.to_thread(controller.server.wait_until, condition, timeout)


async def _wait_for_value(
    controller: BitwigOSCController,
    address: str,
    predicate: Callable[[Any], bool],
    timeout: Optional[float] = None,
) -> bool:
    """Wait up to `timeout` (default confirm_timeout) for Bitwig to push a value."""
    return await asyncio.to_thread(
        controller.server.wait_for_value,
        address,
        predicate,
        timeout or get_settings().confirm_timeout,
    )


async def _write(
    controller: BitwigOSCController,
    address: str,
    predicate: Callable[[Any], bool],
    send: Callable[[], None],
    timeout: Optional[float] = None,
) -> bool:
    """Send a command unless the cache already shows its result, then confirm it.

    Sending nothing on a match matters: several commands are toggles, and Bitwig
    pushes nothing for a value that doesn't change. A command that isn't confirmed
    is not sent again, as it may still take effect.
    """
    await _ensure_received(controller, address)
    if predicate(controller.server.get_message(address)):
        return True
    send()
    return await _wait_for_value(controller, address, predicate, timeout)


def _is_flag(expected: bool) -> Callable[[Any], bool]:
    return lambda v: v is not None and bool(v) == expected


def _last_track(controller: BitwigOSCController) -> int:
    """The track before the first slot reported empty, else the last in the bank."""
    bank_size = track_bank_size(controller)
    for i in range(1, bank_size + 1):
        if controller.server.get_message(f"/track/{i}/exists") in (0, False):
            return i - 1
    return bank_size


def _unconfirmed_text(track_index: int, command: str) -> str:
    timeout = get_settings().confirm_timeout
    return (
        f"Track {track_index} {command} sent, but Bitwig did not confirm within "
        f"{timeout:g}s. It may still take effect, so check the track before "
        "retrying. The track may be inactive (e.g. in a deactivated group) or "
        "Bitwig is lagging."
    )


# Tools that write to one track, and the argument that names it. Bitwig ignores a
# write to a deactivated track but still reports it done, so these are refused
# instead. Not here: activate_track and deactivate_track, which must work on a
# deactivated track; delete_track; and the FX tools, which take fx_index.
_INACTIVE_REFUSED = {
    "set_track_volume": "track_index",
    "set_track_send_volume": "track_index",
    "set_track_send_enabled": "track_index",
    "set_track_pan": "track_index",
    "toggle_track_mute": "track_index",
    "set_track_record_arm": "track_index",
    "set_track_solo": "track_index",
    "select_track": "track_index",
    "duplicate_track": "track_index",
    "rename_track": "track_index",
    "set_track_record_quantization": "track_index",
    "setup_live_loop_track": "track_index",
    "next_live_loop_take": "current_track_index",
}


def _inactive_warning(controller: BitwigOSCController, track_index: int) -> str | None:
    """The refusal for a write to a track Bitwig reports deactivated, else None.

    A track whose state was never reported is not refused: the write is sent.
    """
    if track_active(controller, track_index) is not False:
        return None
    name = controller.server.get_message(f"/track/{track_index}/name")
    label = f'Track {track_index} "{name}"' if name else f"Track {track_index}"
    return (
        f"{label} is deactivated, so Bitwig would ignore this. "
        "Activate it first (activate_track, or apply_recipe)."
    )


def _refuse_inactive_track(
    controller: BitwigOSCController, name: str, arguments: Dict[str, Any]
) -> str | None:
    key = _INACTIVE_REFUSED.get(name)
    if key is None:
        return None
    track_index = arguments.get(key)
    # Anything else is left for the tool to reject with its own message
    if type(track_index) is not int or track_index < 1:
        return None
    return _inactive_warning(controller, track_index)


def _with_inactive_note(tool: Tool) -> Tool:
    if tool.name not in _INACTIVE_REFUSED:
        return tool
    note = (
        "Refused with a warning, and nothing sent, while Bitwig reports the "
        "track deactivated."
    )
    base = (tool.description or "").rstrip(".")
    description = f"{base}. {note}" if base else note
    return tool.model_copy(update={"description": description})


# ---- track list changes: delete, duplicate and add shift the indexes after them
#
# Bitwig renumbers default names by position ("Audio 17" becomes "Audio 16" when
# track 16 goes), so a name can read the same before and after a change. The track
# count is the reliable signal: the last slot empties on a delete and fills on an
# add or duplicate. A name that changed is a second signal.


async def _wait_for_shift(
    controller: BitwigOSCController, settled: Callable[[], bool]
) -> bool:
    """Wait for Bitwig to push the shifted track list, without asking for it.

    If it doesn't arrive in time the track list is marked stale until it does.
    """
    if await _wait_until(controller, settled, get_settings().confirm_timeout):
        return True
    controller.server.mark_track_list_stale(settled)
    return False


_STALE_NOTE = "the track list may have shifted, check in Bitwig"


def _deleted(
    controller: BitwigOSCController, index: int, old_name: Any, last: int
) -> Callable[[], bool]:
    """True once a delete at `index` has shifted the list, `last` being its last track"""
    get = controller.server.get_message

    def shifted() -> bool:
        name = get(f"/track/{index}/name")
        if name is not None and name != old_name:
            return True
        return get(f"/track/{last}/exists") in (0, False)

    return shifted


def _grew(
    controller: BitwigOSCController,
    slot: int,
    name_index: int,
    name_before: Any,
    since: float,
) -> Callable[[], bool]:
    """True once `slot` holds a track and `name_index` shows the name Bitwig sent.

    A name equal to the cached one sends nothing, and the cache is right already. A
    slot past the visible bank can't be seen, so only the name is waited for.
    """
    server = controller.server
    name_address = f"/track/{name_index}/name"

    def grew() -> bool:
        if slot <= track_bank_size(controller) and server.get_message(
            f"/track/{slot}/exists"
        ) not in (1, True):
            return False
        name = server.get_message(name_address)
        return name is not None and (
            server.received_since(name_address, since) or name == name_before
        )

    return grew


async def _delete_track(
    controller: BitwigOSCController, track_index: int, expected_name: str
) -> str:
    """Delete a track only if the name at its index is the one the caller gave.

    The name is checked against the cache, so a list read before a delete can't
    send the delete to a track that has moved. Sent once: never resent.
    """
    if track_list_stale(controller):
        return f"Nothing deleted: {_STALE_NOTE}. Track indexes may have moved."

    cached, matches = await _name_at(
        controller, f"/track/{track_index}/name", expected_name
    )
    if cached is None:
        return (
            f"Nothing deleted: Track {track_index}'s name hasn't arrived from Bitwig. "
            "Check the track list, then try again."
        )
    if not matches:
        return f'Track {track_index} is "{cached}", not "{expected_name}". Nothing deleted.'

    last = _last_track(controller)
    controller.client.delete_track(track_index)
    shifted = await _wait_for_shift(
        controller, _deleted(controller, track_index, cached, last)
    )
    if shifted:
        return f'Deleted track {track_index} "{cached}". Any tracks below moved up one.'
    timeout = get_settings().confirm_timeout
    return (
        f'Track {track_index} "{cached}" delete sent, but Bitwig did not confirm it '
        f"within {timeout:g}s. It may still take effect, so check in Bitwig before "
        f"retrying. The delete was not resent, and {_STALE_NOTE}."
    )


async def _duplicate_track(controller: BitwigOSCController, track_index: int) -> str:
    """Bring Bitwig forward, then duplicate the track and report the copy.

    Bitwig ignores the duplicate while another app is in front, and also while
    focus is outside the track headers (after editing a device, for example). So
    the track-header focus action is sent after Bitwig comes forward, as
    _set_track_active does. Nothing is sent unless both steps are possible.
    """
    settings = get_settings()
    # Checked first, so an unmapped slot can't run Undo
    _require_mapped_slot(_FOCUS_TRACK_HEADERS_SLOT, settings)
    async with _action_lock:
        await bring_bitwig_to_front("the duplicate")
        controller.client.run_action(_FOCUS_TRACK_HEADERS_SLOT)
        await asyncio.sleep(settings.focus_track_header_delay)
        return await _send_duplicate_track(controller, track_index)


async def _send_duplicate_track(
    controller: BitwigOSCController, track_index: int
) -> str:
    """Send the duplicate and report the copy from what Bitwig sent for it."""
    copy_index = track_index + 1
    if copy_index > track_bank_size(controller):
        controller.client.duplicate_track(track_index)
        return (
            f"Track {track_index} duplicated. The copy is past the visible track bank, "
            "so its index and name can't be read here. Check in Bitwig."
        )

    last = _last_track(controller)
    name_before = controller.server.get_message(f"/track/{copy_index}/name")
    since = time.monotonic()
    controller.client.duplicate_track(track_index)
    grew = _grew(controller, last + 1, copy_index, name_before, since)

    if await _wait_for_shift(controller, grew):
        name = controller.server.get_message(f"/track/{copy_index}/name")
        return (
            f'Duplicated track {track_index}: the copy is track {copy_index} "{name}".'
        )
    timeout = get_settings().confirm_timeout
    return (
        f"Track {track_index} duplicate sent, but Bitwig did not confirm the copy "
        f"within {timeout:g}s. It may still take effect, so check in Bitwig before "
        f"retrying. The duplicate was not resent, and {_STALE_NOTE}."
    )


async def _add_track(controller: BitwigOSCController, track_type: str) -> str:
    """Add a track at the end and report its index and name from what Bitwig sent."""
    new_index = _last_track(controller) + 1
    if new_index > track_bank_size(controller):
        controller.client.add_track(track_type)
        return (
            f"Added {track_type} track. It is past the visible track bank, so its "
            "index and name can't be read here. Check in Bitwig."
        )

    name_before = controller.server.get_message(f"/track/{new_index}/name")
    since = time.monotonic()
    controller.client.add_track(track_type)
    grew = _grew(controller, new_index, new_index, name_before, since)

    if await _wait_for_shift(controller, grew):
        name = controller.server.get_message(f"/track/{new_index}/name")
        return f'Added {track_type} track {new_index} "{name}"'
    timeout = get_settings().confirm_timeout
    return (
        f"Added {track_type} track sent, but Bitwig did not push its name within "
        f"{timeout:g}s. It may still have been added, so check in Bitwig before "
        f"adding another. The add was not resent, and {_STALE_NOTE}."
    )


# ---- selection and browser


async def _select_track(controller: BitwigOSCController, track_index: int) -> str:
    """Select a track, and report whether Bitwig says the selection moved."""
    moved = await _write(
        controller,
        f"/track/{track_index}/selected",
        _is_flag(True),
        lambda: controller.client.select_track(track_index),
    )
    get = controller.server.get_message
    deactivated = get(f"/track/{track_index}/activated") in (0, False)
    activate = "Activate it first with activate_track or apply_recipe."
    if moved:
        note = f" (it is deactivated. {activate})" if deactivated else ""
        return f"Track {track_index} selected{note}"
    if deactivated:
        reason = f"it is deactivated. {activate}"
    else:
        timeout = get_settings().confirm_timeout
        reason = f"Bitwig did not confirm within {timeout:g}s."
    current = get("/track/selected/name")
    where = f" The selection is on {current}." if current else ""
    return f"Track {track_index} was not selected: {reason}{where}"


async def _set_browser(
    controller: BitwigOSCController, is_open: bool, send: Callable[[], None]
) -> bool:
    """Send a command that opens or closes the browser, and confirm it."""
    address = "/browser/isActive"
    await _ensure_received(controller, address)
    send()
    return await _wait_for_value(controller, address, _is_flag(is_open))


def _browser_data_missing(controller: BitwigOSCController) -> bool:
    """Whether the cached browser is missing filters or results since the server connected.

    DrivenByMoss resends only what changed, so the filters and the results can
    arrive separately. Any gap counts: no filter name, a filter that exists without
    its name, or no result.
    """
    get = controller.server.get_message
    filters = range(1, _FILTER_COLUMNS + 1)
    no_filter_names = all(get(f"/browser/filter/{i}/name") is None for i in filters)
    unnamed_filter = any(
        get(f"/browser/filter/{i}/exists") and get(f"/browser/filter/{i}/name") is None
        for i in filters
    )
    no_results = all(get(f"/browser/result/{i}/exists") is None for i in range(1, 17))
    return no_filter_names or unnamed_filter or no_results


async def _seed_browser_once(controller: BitwigOSCController) -> bool:
    """Seed the browser's filters and results once per server run, if they are missing.

    DrivenByMoss sends the browser only when it opens, and then only what changed
    since it last sent it. Values from before a restart never arrive, so an open
    browser can stay empty. The flag is set only when a seed runs, so a skipped
    check doesn't use up the run's one seed. Returns False only if a seed ran and
    didn't settle.
    """
    server = controller.server
    if server.browser_seeded or not _browser_data_missing(controller):
        return True
    server.browser_seeded = True
    return await _seed(controller)


def _empty_track_text(controller: BitwigOSCController) -> Optional[str]:
    """Explain an open browser on a track with no devices.

    DrivenByMoss isn't attached to the browser then, so cached data isn't live,
    whether or not it arrived earlier.
    """
    if browser_is_live(controller):
        return None
    return (
        "The browser is open in Bitwig, but DrivenByMoss sends no browser data when "
        "the track has no devices. Add a device first (see PRU-20)."
    )


async def _open_browser(
    controller: BitwigOSCController, send: Callable[[], None], done: str
) -> str:
    await _ensure_received(controller, "/browser/isActive")
    # An open browser would confirm at once, whatever the command did
    if controller.server.get_message("/browser/isActive"):
        return "The browser is already open, so nothing was sent. Use cancel_browser first."
    if not await _set_browser(controller, True, send):
        return _unconfirmed_browser_text("open")
    settled = await _seed_browser_once(controller)
    note = _empty_track_text(controller) if settled else None
    return f"{done}. {note}" if note else done


async def _browser_state(controller: BitwigOSCController) -> str:
    """get_browser_state, seeding an open browser's data once if it never arrived."""
    await _ensure_received(controller, "/browser/isActive")
    if not controller.server.get_message("/browser/isActive"):
        return await _read_pushed_state(controller, "get_browser_state")
    settled = await _seed_browser_once(controller)
    text = await _read_pushed_state(controller, "get_browser_state")
    note = _empty_track_text(controller) if settled else None
    return f"{text}\n{note}" if note else text


def _unconfirmed_browser_text(command: str) -> str:
    timeout = get_settings().confirm_timeout
    return (
        f"Browser {command} sent, but Bitwig did not confirm within {timeout:g}s. "
        "It may still take effect, so check get_browser_state before retrying."
    )


# ---- transport


async def _read_transport(
    controller: BitwigOSCController,
) -> Optional[tuple[bool, bool]]:
    """Whether Bitwig is playing and whether record is on, or None if unknown."""
    await _ensure_received(controller, "/play")
    await _ensure_received(controller, "/record")
    playing = controller.server.get_message("/play")
    recording = controller.server.get_message("/record")
    if playing is None or recording is None:
        return None
    return bool(playing), bool(recording)


_NO_TRANSPORT_STATE = (
    "Bitwig did not report the transport state, so nothing was sent. "
    "Check that Bitwig is running with the DrivenByMoss OSC extension."
)
_CHECK_TRANSPORT = (
    ". The command was sent and may still take effect, so check the transport "
    "before retrying: sending it again could undo it."
)


async def _transport_play(controller: BitwigOSCController) -> str:
    state = await _read_transport(controller)
    if state is None:
        return _NO_TRANSPORT_STATE
    playing, _ = state
    if playing:
        return "Transport is already playing"
    controller.client.play(True)
    if not await _wait_for_value(controller, "/play", _is_flag(True)):
        return (
            "Play sent, but Bitwig did not confirm that the transport is playing"
            + _CHECK_TRANSPORT
        )
    return "Transport playing"


async def _transport_stop(controller: BitwigOSCController) -> str:
    state = await _read_transport(controller)
    if state is None:
        return _NO_TRANSPORT_STATE
    playing, recording = state
    if playing:
        # Not /stop, which rewinds to the start if the transport is not playing
        controller.client.play(False)
        if not await _wait_for_value(controller, "/play", _is_flag(False)):
            return (
                "Stop sent, but Bitwig did not confirm that the transport stopped"
                + _CHECK_TRANSPORT
            )
        if recording:
            # Bitwig turns arranger record off on stop, and may push that after /play
            if await _wait_for_value(
                controller, "/record", _is_flag(False), _PUSH_TIMEOUT
            ):
                return "Transport stopped, record off"
    text = "Transport stopped" if playing else "Transport was not playing"
    if recording:
        text += ". Record is still on, so playing again will record"
    return text


async def _transport_record(controller: BitwigOSCController) -> str:
    state = await _read_transport(controller)
    if state is None:
        return _NO_TRANSPORT_STATE
    playing, recording = state
    # Record first, so that nothing plays before it is on. /record is a toggle.
    if not recording:
        controller.client.record()
    if not playing:
        controller.client.play(True)

    record_on = await _wait_for_value(controller, "/record", _is_flag(True))
    is_playing = await _wait_for_value(controller, "/play", _is_flag(True))
    if record_on and is_playing:
        return "Recording: record on, transport playing"
    record_text = "record on" if record_on else "Bitwig did not confirm record on"
    play_text = (
        "transport playing"
        if is_playing
        else "Bitwig did not confirm the transport playing"
    )
    return f"Recording not confirmed: {record_text}, {play_text}{_CHECK_TRANSPORT}"


def _on_fx_bank(controller: BitwigOSCController) -> bool:
    """Whether the track bank is on the effect tracks, as far as we can tell.

    Bitwig sends the track data before the flag, so effect tracks under /track/
    count too.
    """
    server = controller.server
    return (
        server.fx_bank_active is True or server.get_message("/track/1/type") == "effect"
    )


async def _settle(controller: BitwigOSCController) -> None:
    """Wait until Bitwig has stopped sending."""
    server = controller.server
    await _wait_until(
        controller,
        lambda: time.monotonic() - server.last_state_change >= _QUIET,
        _QUIET_TIMEOUT,
    )


async def _switch_bank(controller: BitwigOSCController, to_fx: bool) -> bool:
    """Toggle the track bank and wait for Bitwig to report the new state.

    The flag arrives after the values that differ between the banks, and the server
    then files the whole bank under its new names.
    """
    server = controller.server
    # Forget the old flag so that only a new report confirms the switch
    server.received_messages.pop(TRACK_BANK_ADDRESS, None)
    controller.client.toggle_track_bank()
    confirmed = await _wait_for_value(
        controller, TRACK_BANK_ADDRESS, _is_flag(to_fx), _BANK_SWITCH_TIMEOUT
    )
    if confirmed:
        await asyncio.to_thread(time.sleep, _STRAGGLER_DELAY)
    return confirmed


async def _resync_tracks(controller: BitwigOSCController) -> bool:
    """Drop everything cached for both banks and ask Bitwig again.

    For when a switch wasn't confirmed, so we don't know which bank is active.
    """
    controller.server.fx_bank_active = None
    controller.server.clear_prefix("/track/")
    controller.server.clear_prefix("/fxtrack/")
    return await _seed(controller)


async def _leave_fx_bank(controller: BitwigOSCController) -> None:
    """Switch back to the instrument tracks.

    Raises:
        RuntimeError: If Bitwig doesn't confirm the switch
    """
    if not await _switch_bank(controller, to_fx=False):
        await _resync_tracks(controller)
        raise RuntimeError(
            "Bitwig did not confirm the switch back from the FX tracks. The track "
            "bank may still be on FX tracks: check it in Bitwig before using track "
            "tools."
        )


@asynccontextmanager
async def fx_bank(controller: BitwigOSCController) -> AsyncIterator[bool]:
    """Point the track bank at the effect tracks, and switch back afterwards.

    Inside, the effect tracks are cached under /fxtrack/{n}/... while commands are
    still sent to /track/{n}/...

    Yields:
        False if the FX tracks had to be asked for and didn't all arrive in time

    Raises:
        RuntimeError: If Bitwig doesn't confirm a switch
    """
    async with bank_lock:
        if _on_fx_bank(controller):
            controller.server.show_bank(True)
        elif not await _switch_bank(controller, to_fx=True):
            await _resync_tracks(controller)
            # The toggle may have worked and only the report got lost
            if _on_fx_bank(controller):
                controller.server.show_bank(True)
                await _leave_fx_bank(controller)
            raise RuntimeError("Bitwig did not confirm the switch to the FX tracks")

        try:
            yield await _ensure_received(controller, "/fxtrack/1/exists")
        finally:
            await _leave_fx_bank(controller)


async def restore_instrument_bank(controller: BitwigOSCController) -> None:
    """At startup, switch back if an earlier run left the bank on the FX tracks."""
    async with bank_lock:
        await asyncio.to_thread(
            controller.server.wait_until,
            lambda: controller.server.get_message("/track/1/type") is not None,
            get_settings().refresh_timeout,
        )
        if _on_fx_bank(controller):
            logger.warning("Track bank was left on the FX tracks, switching back")
            await _leave_fx_bank(controller)


def _fx_track_indices(controller: BitwigOSCController) -> List[int]:
    """The effect tracks cached by the current fx_bank block."""
    get = controller.server.get_message
    indices: List[int] = []
    for i in range(1, track_bank_size(controller) + 1):
        prefix = f"/fxtrack/{i}/"
        # The type check guards against instrument tracks, should the bank not
        # be where we think it is
        if get(prefix + "exists") in (0, False) or get(prefix + "type") != "effect":
            break
        indices.append(i)
    return indices


def _require_fx_track(controller: BitwigOSCController, fx_index: int) -> None:
    indices = _fx_track_indices(controller)
    if fx_index not in indices:
        valid = f"valid values are 1-{indices[-1]}" if indices else "there are none"
        raise ValueError(f"FX track {fx_index} not found: {valid}")


def _read_fx_tracks(controller: BitwigOSCController) -> str:
    get = controller.server.get_message
    tracks = []
    for i in _fx_track_indices(controller):
        prefix = f"/fxtrack/{i}/"
        lines = [f"FX Track {i}: {get(prefix + 'name')}"]
        for key, label in (
            ("type", "Type"),
            ("volume", "Volume"),
            ("pan", "Pan"),
            ("mute", "Mute"),
            ("vu", "VU"),
        ):
            value = get(prefix + key)
            if value is None:
                continue
            if key == "mute":
                value = bool(value)
            elif key == "pan":
                value = pan_with_raw_text(value)
            lines.append(f"  {label}: {value}")
        tracks.append("\n".join(lines))
    if not tracks:
        return "No FX tracks found"
    return "FX Tracks:\n\n" + "\n\n".join(tracks)


async def _execute_fx_tool(
    controller: BitwigOSCController, name: str, arguments: Dict[str, Any]
) -> str:
    """Run one of the FX track tools. Arguments are checked before switching banks."""
    if name == "list_fx_tracks":
        async with fx_bank(controller) as settled:
            text = _read_fx_tracks(controller)
            if not settled:
                text += _incomplete_note(controller)
        return text

    fx_index = arguments.get("fx_index")
    if fx_index is None:
        raise ValueError("Missing required argument: fx_index")
    if type(fx_index) is not int or fx_index < 1:
        raise ValueError("Invalid fx_index: must be a positive integer")

    if name == "set_fx_track_volume":
        volume = arguments.get("volume")
        if volume is None:
            raise ValueError("Missing required argument: volume")
        volume = _fader_value("volume", volume)

        async with fx_bank(controller):
            _require_fx_track(controller, fx_index)
            # Bitwig reports whole numbers, and 127 at most
            confirmed = await _write(
                controller,
                f"/fxtrack/{fx_index}/volume",
                lambda v: v is not None and abs(v - volume) < 1,
                lambda: controller.client.set_track_volume(fx_index, volume),
            )
        done = f"FX track {fx_index} volume set to {volume}"
    else:
        async with fx_bank(controller):
            _require_fx_track(controller, fx_index)
            address = f"/fxtrack/{fx_index}/mute"
            muted = bool(controller.server.get_message(address))
            controller.client.toggle_track_mute(fx_index)
            confirmed = await _wait_for_value(controller, address, _is_flag(not muted))
        done = f"FX track {fx_index} {'unmuted' if muted else 'muted'}"

    if confirmed:
        return done
    command = "volume" if name == "set_fx_track_volume" else "mute toggle"
    return (
        f"FX track {fx_index} {command} sent, but Bitwig did not confirm it. "
        "It may still take effect: check with list_fx_tracks before retrying."
    )


def _fader_value(name: str, value: Any) -> float:
    """Check a 0-127 OSC value and return the value to send.

    DrivenByMoss reads 128 as 127, so 128 is clamped to 127 rather than refused,
    to keep existing callers working. Anything above 128 or below 0 is refused.
    """
    if not isinstance(value, (int, float)) or value < 0 or value > 128:
        raise ValueError(f"Invalid {name}: must be between 0 and 127")
    return min(value, 127)


def _shows_level(expected: float) -> Callable[[Any], bool]:
    """Whether a volumeStr value is the expected dB."""

    def shows_expected(text: Any) -> bool:
        try:
            return text is not None and parse_volume_str(text) == expected
        except ValueError:
            return False

    return shows_expected


async def _write_level(
    controller: BitwigOSCController,
    address: str,
    write: Callable[[], None],
    expected: float,
) -> bool:
    """Set a level and wait for Bitwig to show the expected dB at `address`."""
    return await _write(controller, address, _shows_level(expected), write)


async def _set_track_volume_db(
    controller: BitwigOSCController, track_index: int, volume_db: Any
) -> str:
    """Set a track's volume in dB and report the dB Bitwig shows afterwards."""
    if volume_db == "-inf":
        db = -math.inf
    elif isinstance(volume_db, (int, float)) and not isinstance(volume_db, bool):
        db = float(volume_db)
    else:
        raise ValueError('Invalid volume_db: must be a number or "-inf"')

    value = db_to_value(db)
    expected = load_volume_table()[value]
    address = f"/track/{track_index}/volumeStr"

    if await _write_level(
        controller,
        address,
        lambda: controller.client.set_track_volume(track_index, value),
        expected,
    ):
        return (
            f"Track {track_index} volume {format_db(expected)} dB "
            f"(asked for {format_db(db)})"
        )
    text = _unconfirmed_text(track_index, f"volume {format_db(expected)} dB")
    reported = controller.server.get_message(address)
    if reported is not None:
        text += f" Bitwig last reported {reported}."
    return text


def _level_line(label: str, values: List[float]) -> tuple[str, str]:
    """A check_levels report line for one track, and its status."""
    if not values:
        return f"{label}: NO DATA", "NO DATA"
    settings = get_settings()
    peak = max(values)
    if peak <= settings.level_silent_threshold:
        status = "SILENT"
    elif peak >= settings.level_hot_threshold:
        status = "HOT"
    else:
        status = "OK"
    average = round(sum(values) / len(values))
    return f"{label}: peak {peak}, avg {average} (n={len(values)}) {status}", status


async def _check_levels(
    controller: BitwigOSCController, arguments: Dict[str, Any]
) -> str:
    """Listen to the VU meters of some tracks and report on each."""
    seconds = arguments.get("seconds", 3)
    if not isinstance(seconds, (int, float)) or not 0.5 <= seconds <= 30:
        raise ValueError("Invalid seconds: must be a number from 0.5 to 30")

    indices = arguments.get("track_indices")
    if indices is not None and (
        not isinstance(indices, list)
        or not indices
        or not all(isinstance(i, int) and i >= 1 for i in indices)
    ):
        raise ValueError(
            "Invalid track_indices: must be a non-empty list of positive integers"
        )

    get = controller.server.get_message
    settled = True

    def exists(index: int) -> bool:
        return get(f"/track/{index}/exists") not in (0, False) and bool(
            get(f"/track/{index}/name")
        )

    if indices is None:
        settled = await _ensure_received(controller, "/track/1/exists")
        indices = [
            i
            for i in range(1, _last_track(controller) + 1)
            if exists(i) and get(f"/track/{i}/recarm")
        ]
        if not indices:
            text = "No armed tracks to check"
            return text if settled else text + _incomplete_note(controller)
    else:
        indices = list(dict.fromkeys(indices))
        # A slot Bitwig reported as empty has a name of "", not None
        bank_size = track_bank_size(controller)
        if any(i <= bank_size and get(f"/track/{i}/name") is None for i in indices):
            settled = await _seed(controller)
        for i in indices:
            if not exists(i):
                raise ValueError(f"Track {i} not found")

    controller.server.start_meter_capture()
    try:
        await asyncio.sleep(seconds)
    finally:
        captured = controller.server.stop_meter_capture()

    lines = []
    statuses = []
    for i in indices:
        name = get(f"/track/{i}/name")
        line, status = _level_line(
            f'Track {i} "{name}"', captured.get(f"/track/{i}/vu", [])
        )
        lines.append(line)
        statuses.append(status)

    counts = ", ".join(
        f"{statuses.count(status)} {status}"
        for status in ("OK", "HOT", "SILENT", "NO DATA")
        if status in statuses
    )
    plural = "" if len(indices) == 1 else "s"
    lines.append(f"{len(indices)} track{plural}: {counts}")
    text = "\n".join(lines)
    return text if settled else text + _incomplete_note(controller)


def _require_mapped_slot(slot: int, settings: Settings) -> None:
    """Refuse to fire an action slot that would run Undo."""
    if slot not in settings.mapped_action_slots:
        raise ValueError(
            f"Action slot {slot} isn't listed as mapped. Unmapped slots default to "
            "Undo in DrivenByMoss. Map it, then add it to "
            "BITWIG_MCP_MAPPED_ACTION_SLOTS."
        )


async def _set_track_active(
    controller: BitwigOSCController,
    arguments: Dict[str, Any],
    active: bool,
    show_hidden: bool = True,
    confirm: bool = False,
) -> str:
    """Activate or deactivate a track through Bitwig's own actions.

    Bitwig ignores these actions unless it is the frontmost app, and hidden
    (deactivated) tracks can't be selected, so they are shown for the duration.
    Pass show_hidden=False to leave the show/hide toggle alone.

    The selection must be pushed as the target before the action is sent. If it
    isn't, and the toggle is in use, the toggle is sent again and the selection
    retried once. If the target still isn't selected, no action is sent, and the
    view is still put back.

    With confirm=True, nothing is sent if the cache already shows the wanted state,
    and the reply says whether Bitwig pushed the new state. The action is never
    resent: a retry could undo it. Without it, the reply only says the action was sent.
    """
    track_index = arguments.get("track_index")

    if track_index is None:
        raise ValueError("Missing required argument: track_index")

    if type(track_index) is not int or track_index < 1:
        raise ValueError("Invalid track_index: must be a positive integer")

    settings = get_settings()
    action_slot = _ACTIVATE_SLOT if active else _DEACTIVATE_SLOT
    # Check every slot before sending anything
    for slot in (
        action_slot,
        _FOCUS_TRACK_HEADERS_SLOT,
        _TOGGLE_DEACTIVATED_TRACKS_SLOT,
    ):
        _require_mapped_slot(slot, settings)

    get = controller.server.get_message

    def exists() -> bool:
        return get(f"/track/{track_index}/exists") not in (0, False) and bool(
            get(f"/track/{track_index}/name")
        )

    verb = "Activate" if active else "Deactivate"
    address = f"/track/{track_index}/activated"
    if confirm:
        await _ensure_received(controller, address)
        if _is_flag(active)(get(address)):
            state = "activated" if active else "deactivated"
            return f"Track {track_index} is already {state}"

    confirmed = False
    async with _action_lock:
        # Nothing is sent unless Bitwig is in front, so the toggle stays in step
        await bring_bitwig_to_front(verb)

        # Each toggle flips the show/hide state. The count decides how the finally
        # block leaves the view.
        toggles = 0

        def toggle() -> None:
            nonlocal toggles
            toggles += 1
            controller.client.run_action(_TOGGLE_DEACTIVATED_TRACKS_SLOT)

        if show_hidden:
            toggle()
        try:
            await asyncio.sleep(settings.show_tracks_delay)
            controller.client.select_track(track_index)
            await asyncio.sleep(settings.select_track_delay)

            # Selecting a missing track does nothing, so the action would hit
            # whichever track was selected before
            if not exists():
                await _ensure_received(controller, f"/track/{track_index}/name")
                # Showing the hidden tracks can still be moving others into place
                await _wait_until(controller, exists, _PUSH_TIMEOUT)
                if not exists():
                    raise ValueError(f"Track {track_index} not found")
            # Read now: the index only means this track while all are showing
            track_name = get(f"/track/{track_index}/name")

            # Never act on a selection Bitwig hasn't pushed as the target: the action
            # would hit whichever track is selected instead
            selected_address = f"/track/{track_index}/selected"
            selected = await _wait_for_value(
                controller, selected_address, _is_flag(True)
            )
            if not selected and show_hidden:
                # Usually the first toggle hid tracks that were visible, so the target
                # couldn't be selected. Show them again and select once more.
                toggle()
                await asyncio.sleep(settings.show_tracks_delay)
                controller.client.select_track(track_index)
                await asyncio.sleep(settings.select_track_delay)
                selected = await _wait_for_value(
                    controller, selected_address, _is_flag(True)
                )
            if not selected:
                return (
                    f'couldn\'t select track {track_index} "{track_name}"; '
                    "nothing changed"
                )

            if not active:
                # Selecting can arm a track, and arm can't be cleared once it's
                # deactivated
                # Sent even if the cache says disarmed, as the arm that selecting
                # caused may not have been reported yet
                controller.client.set_track_record_arm(track_index, False)
                if not await _wait_for_value(
                    controller, f"/track/{track_index}/recarm", _is_flag(False)
                ):
                    raise ValueError(
                        f"Bitwig didn't confirm that track {track_index} is disarmed, "
                        "so it wasn't deactivated"
                    )

            controller.client.run_action(_FOCUS_TRACK_HEADERS_SLOT)
            await asyncio.sleep(settings.focus_track_header_delay)
            controller.client.run_action(action_slot)
            if confirm:
                # Bitwig pushes the new state; the action is not sent again if it doesn't
                confirmed = await _confirm_active(controller, track_index, active)
        finally:
            # Bitwig can drop an action sent right after the previous one
            try:
                await asyncio.sleep(settings.hide_tracks_delay)
            finally:
                # With confirm, the tool leaves the view as it found it: an even
                # number of toggles in total. Otherwise they end hidden, as
                # _activate_confirmed expects.
                if show_hidden and (toggles % 2 or not confirm):
                    toggle()

    if not confirm:
        return (
            f'{verb} sent to track {track_index} ("{track_name}"). '
            "list_tracks shows whether Bitwig reports the track active."
        )
    label = f'Track {track_index} "{track_name}"'
    if not confirmed:
        return f"{label}: {verb.lower()} sent, not confirmed, check in Bitwig"
    if active:
        return f"{label} activated"
    return f"{label} deactivated (and disarmed)"


async def _wait_for_first_track(controller: BitwigOSCController) -> bool:
    """Wait until track 1 exists: Bitwig can still be loading a new project."""
    return await _wait_until(
        controller,
        lambda: bool(controller.server.get_message("/track/1/exists")),
        get_settings().refresh_timeout,
    )


async def _new_project(controller: BitwigOSCController) -> str:
    """Open a project from the default template and turn its audio engine on."""
    settings = get_settings()
    slot = settings.new_project_action_slot
    engine_slot = settings.activate_engine_action_slot
    # Check both before opening anything
    _require_mapped_slot(slot, settings)
    if engine_slot:
        _require_mapped_slot(engine_slot, settings)

    server = controller.server
    old = server.get_message("/project/name")
    if old is None:
        # Without the current name, any reply would look like a new project
        await _seed(controller)
        old = server.get_message("/project/name")

    def reported() -> bool:
        # The cached name can be stale, so the new one may not differ from it
        name = server.get_message("/project/name")
        return bool(name) and (
            name != old or server.received_since("/project/name", since)
        )

    timeout = settings.new_project_timeout
    since = time.monotonic()
    controller.client.run_action(slot)
    if not await asyncio.to_thread(server.wait_until, reported, timeout):
        return (
            "New project action sent, but Bitwig didn't report a new project within "
            f"{timeout:g}s. Check that DrivenByMoss Action {slot} is set to Bitwig's "
            "New project action."
        )

    # The name can arrive first, with the old project's engine state still cached
    await asyncio.to_thread(
        server.wait_for_quiet, since, quiet=_QUIET, timeout=settings.refresh_timeout
    )
    name = server.get_message("/project/name")

    engine_on = bool(server.get_message("/project/engine"))
    if not engine_on:
        if engine_slot:
            controller.client.run_action(engine_slot)
        else:
            controller.client.set_audio_engine(True)
        engine_on = await _wait_for_value(controller, "/project/engine", bool, timeout)

    engine = "on" if engine_on else "still off. Turn it on in Bitwig."
    text = f'New project "{name}" opened from the template. Audio engine: {engine}'
    if not await _wait_for_first_track(controller):
        text += (
            "\n\nNote: Bitwig hasn't reported the new project's tracks yet. "
            "Call list_tracks again in a few seconds."
        )
    return text


def _track_names(controller: BitwigOSCController, last: int) -> Dict[int, str]:
    """The cached names of the existing tracks up to `last`, by index."""
    get = controller.server.get_message
    return {
        i: str(get(f"/track/{i}/name"))
        for i in range(1, last + 1)
        if get(f"/track/{i}/exists") not in (0, False) and get(f"/track/{i}/name")
    }


async def _find_track(controller: BitwigOSCController, track_name: str) -> int:
    """The index of the one track with exactly this name.

    Raises:
        ValueError: If there is no such track, or more than one
    """
    settled = await _ensure_received(controller, "/track/1/exists")
    names = _track_names(controller, _last_track(controller))
    found = [i for i, name in names.items() if name == track_name]
    if len(found) == 1:
        return found[0]
    if found:
        indices = ", ".join(map(str, found))
        raise ValueError(f'More than one track is named "{track_name}" ({indices})')

    seen = ", ".join(f'"{name}"' for name in names.values()) or "none"
    text = f'No track named "{track_name}". Tracks seen: {seen}'
    if not settled:
        text += " (Bitwig was still sending, so this list may be incomplete)"
    raise ValueError(text)


async def _find_send(
    controller: BitwigOSCController, track_index: int, fx_name: str
) -> int:
    """The index of the send that goes to the named FX track.

    Raises:
        ValueError: If the track has no such send
    """

    def names() -> List[Any]:
        return [
            controller.server.get_message(f"/track/{track_index}/send/{m}/name")
            for m in range(1, _MAX_SENDS + 1)
        ]

    if fx_name not in names():
        if None in names()[: track_bank_size(controller)]:
            await _seed(controller)
        # A track's sends can arrive after the rest of it
        await _wait_until(controller, lambda: fx_name in names(), _PUSH_TIMEOUT)
    found = names()
    if fx_name not in found:
        seen = ", ".join(f'"{name}"' for name in found if name) or "none"
        raise ValueError(f'no send to "{fx_name}" (sends seen: {seen})')
    return found.index(fx_name) + 1


async def _set_send_enabled(
    controller: BitwigOSCController, track_index: int, send: int, enabled: bool
) -> bool:
    """Bring a send to the wanted state and wait for Bitwig to confirm it.

    DrivenByMoss can only toggle a send, so toggle only if the state differs.

    Raises:
        ValueError: If Bitwig reports no state for the send, so nothing was sent
    """
    address = f"/track/{track_index}/send/{send}/activated"
    await _ensure_received(controller, address)
    if controller.server.get_message(address) is None:
        raise ValueError(
            f"Bitwig hasn't reported send {send} of track {track_index}, "
            "so it was not changed"
        )
    return await _write(
        controller,
        address,
        _is_flag(enabled),
        lambda: controller.client.toggle_track_send_enabled(track_index, send),
    )


async def _apply_send(
    controller: BitwigOSCController, track_index: int, fx_name: str, db: float
) -> tuple[str, List[str]]:
    """Enable one send and set its level.

    Returns:
        What was set, and what Bitwig didn't confirm
    """
    send = await _find_send(controller, track_index, fx_name)
    prefix = f"/track/{track_index}/send/{send}"
    value = send_db_to_value(db)
    expected = load_volume_table(send=True)[value]
    await _ensure_received(controller, f"{prefix}/volumeStr")
    before = controller.server.get_message(f"{prefix}/volumeStr")
    changes_level = before is not None and not _shows_level(expected)(before)

    if not await _write_level(
        controller,
        f"{prefix}/volumeStr",
        lambda: controller.client.set_track_send_volume(track_index, send, value),
        expected,
    ):
        reported = controller.server.get_message(f"{prefix}/volumeStr")
        problem = (
            f"{fx_name} send level not confirmed: asked for {format_db(db)} dB, "
            f"Bitwig last reported {reported}"
        )
        return f"{fx_name} level unconfirmed", [problem]

    if changes_level:
        # Changing the level of a disabled send enables it. Only wait for that:
        # toggling before it is reported would switch the send off again.
        enabled = await _wait_for_value(
            controller, f"{prefix}/activated", _is_flag(True)
        )
    else:
        enabled = await _set_send_enabled(controller, track_index, send, True)
    if not enabled:
        problem = f"Bitwig didn't confirm the {fx_name} send is enabled"
        return f"{fx_name} {format_db(expected)} dB", [problem]
    return f"{fx_name} {format_db(expected)} dB", []


async def _confirm_active(
    controller: BitwigOSCController, track_index: int, active: bool = True
) -> bool:
    """Wait for Bitwig to push whether the track is active (or, if not, inactive)."""
    return await _wait_for_value(
        controller,
        f"/track/{track_index}/activated",
        _is_flag(active),
        _ACTIVATE_CONFIRM_TIMEOUT,
    )


async def _activate_confirmed(
    controller: BitwigOSCController, track_index: int
) -> bool:
    """Activate a track and check that Bitwig did it, retrying once.

    Bitwig can drop actions, including either show/hide toggle, and whether the
    deactivated tracks are showing can't be read. A hidden track can't be activated,
    so the retry first tries without the toggle: if that works they were showing,
    and one toggle hides them again. Otherwise it runs the usual show and hide.

    Returns:
        Whether Bitwig reports the track active
    """
    address = f"/track/{track_index}/activated"
    get = controller.server.get_message
    arguments = {"track_index": track_index}
    await _ensure_received(controller, address)
    # An active track must not reach the retry: it would look like proof of showing
    if get(address):
        return True

    await _set_track_active(controller, arguments, active=True)
    if await _confirm_active(controller, track_index):
        return True

    await asyncio.sleep(_ACTIVATE_RETRY_DELAY)
    if get(address):
        return True

    if get(address) is not None:
        # The first attempt may have left this track selected, and it could then be
        # activated while hidden. From the master, which is always showing, a hidden
        # track can't be selected, and activating the master changes nothing
        controller.client.select_master_track()
        await asyncio.sleep(get_settings().select_track_delay)
        await _set_track_active(controller, arguments, active=True, show_hidden=False)
        if await _confirm_active(controller, track_index):
            await asyncio.sleep(get_settings().hide_tracks_delay)
            controller.client.run_action(_TOGGLE_DEACTIVATED_TRACKS_SLOT)
            return True

    await _set_track_active(controller, arguments, active=True)
    return await _confirm_active(controller, track_index)


class _AppliedTrack:
    """What applying one recipe did to its track."""

    def __init__(self, recipe: ResolvedRecipe, index: int) -> None:
        self.recipe = recipe
        self.index = index
        self.name = recipe.track
        self.active = False
        self.done: List[str] = []
        self.problems: List[str] = []

    @property
    def title(self) -> str:
        return f'{self.index} "{self.name}"'

    def line(self) -> str:
        return f"{self.title}: {', '.join(self.done)}"


_NAME_CHARS = str.maketrans(
    {
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)


def _plain_name(name: Any) -> str:
    """A track name without what Bitwig may change: fancy dashes, quotes, edges."""
    return str(name).translate(_NAME_CHARS).strip()


async def _name_at(
    controller: BitwigOSCController, address: str, expected_name: str
) -> tuple[Any, bool]:
    """The cached name at `address`, and whether it is `expected_name`.

    Seeds the cache first if the name never arrived. The comparison ignores dash and
    quote differences, so a guard on a name never refuses over those alone.
    """
    await _ensure_received(controller, address)
    current = controller.server.get_message(address)
    return current, current is not None and (
        _plain_name(current) == _plain_name(expected_name)
    )


async def _rename_applied(
    controller: BitwigOSCController, applied: "_AppliedTrack", label: str
) -> None:
    """Rename a recipe's track and note the name Bitwig shows for it."""
    address = f"/track/{applied.index}/name"
    if controller.server.get_message(address) != label:
        controller.client.rename_track(applied.index, label)
        if not await _wait_for_value(
            controller,
            address,
            lambda v: v is not None and _plain_name(v) == _plain_name(label),
        ):
            applied.problems.append(f'Bitwig didn\'t confirm the rename to "{label}"')
            return

    applied.name = str(controller.server.get_message(address))
    shown = "" if applied.name == label else f' to "{applied.name}"'
    applied.done.append(f'renamed from "{applied.recipe.track}"{shown}')


def _pan_input(pan: Any) -> float:
    """Check a -100..+100 pan (0 centre) from a tool call."""
    if (
        isinstance(pan, bool)
        or not isinstance(pan, (int, float))
        or not math.isfinite(pan)
        or not -100 <= pan <= 100
    ):
        raise ValueError(
            "Invalid pan: must be a number from -100 (full left) to +100 "
            "(full right), where 0 is centre"
        )
    return float(pan)


async def _set_track_pan(
    controller: BitwigOSCController, track_index: int, pan: Any
) -> str:
    """Set a track's pan from -100..+100 and report the pan Bitwig shows afterwards."""
    pan = _pan_input(pan)
    value = pan_to_value(pan)
    address = f"/track/{track_index}/pan"
    # Whole steps, as Bitwig reports them: the pan the track is left at
    shown = pan_text(value_to_pan(value))

    await _ensure_received(controller, address)
    # Skipped only on an exact match, as in _apply_track: a value one step away
    # must still be sent, or the reply would claim a pan Bitwig doesn't have.
    # Confirmation accepts a step either way, as Bitwig may push nothing for so
    # small a change.
    if controller.server.get_message(address) != value:
        controller.client.set_track_pan(track_index, value)
    if await _wait_for_value(controller, address, lambda v: pan_reached(v, value)):
        return f"Track {track_index} pan set to {shown}"
    text = _unconfirmed_text(track_index, f"pan {shown}")
    reported = controller.server.get_message(address)
    if reported is not None:
        text += f" Bitwig last reported {reported}."
    return text


async def _apply_track(
    controller: BitwigOSCController, recipe: ResolvedRecipe
) -> _AppliedTrack:
    """Activate a recipe's track and set its volume, sends and label, but not arm.

    A step that fails is noted on the result and the later steps still run.

    Raises:
        ValueError, RuntimeError: If the track can't be found or activated
    """
    index = await _find_track(controller, recipe.track)
    applied = _AppliedTrack(recipe, index)
    applied.active = await _activate_confirmed(controller, index)
    if applied.active:
        applied.done.append("active")
    else:
        applied.done.append("NOT active")
        applied.problems.append(
            "activation failed after a retry. Deactivated tracks may be left "
            f"showing: run_action {_TOGGLE_DEACTIVATED_TRACKS_SLOT} toggles them"
            + (", and it wasn't armed" if recipe.arm else "")
        )

    if not applied.active:
        # Bitwig ignores writes to a deactivated track but reports them as done,
        # so none are sent
        applied.problems.append(
            "volume, pan, sends and label were not set, as the track is not active"
        )
        return applied

    if recipe.volume_db is not None:
        try:
            value = db_to_value(recipe.volume_db)
            expected = load_volume_table()[value]
            if await _write_level(
                controller,
                f"/track/{index}/volumeStr",
                lambda: controller.client.set_track_volume(index, value),
                expected,
            ):
                applied.done.append(f"volume {format_db(expected)} dB")
            else:
                reported = controller.server.get_message(f"/track/{index}/volumeStr")
                applied.problems.append(
                    f"volume not confirmed: asked for {format_db(recipe.volume_db)} "
                    f"dB, Bitwig last reported {reported}"
                )
        except Exception as e:
            applied.problems.append(f"volume: {e}")

    if recipe.pan is not None:
        try:
            value = pan_to_value(recipe.pan)
            address = f"/track/{index}/pan"
            # Skipped only on an exact match. A value within a step confirms at once,
            # as Bitwig may push nothing for so small a change
            if controller.server.get_message(address) != value:
                controller.client.set_track_pan(index, value)
            if await _wait_for_value(
                controller, address, lambda v: pan_reached(v, value)
            ):
                if recipe.pan != 0:
                    applied.done.append(f"pan {pan_text(recipe.pan)}")
            else:
                reported = controller.server.get_message(address)
                applied.problems.append(
                    f"pan not confirmed: asked for {pan_text(recipe.pan)}, "
                    f"Bitwig last reported {reported}"
                )
        except Exception as e:
            applied.problems.append(f"pan: {e}")

    for fx_name, db in recipe.sends.items():
        try:
            done, problems = await _apply_send(controller, index, fx_name, db)
            applied.done.append(f"send {done}")
            applied.problems.extend(problems)
        except Exception as e:
            applied.problems.append(f"send to {fx_name}: {e}")

    # Last, so that the steps above can report the track by the name it was found by
    if recipe.label is not None:
        try:
            await _rename_applied(controller, applied, recipe.label)
        except Exception as e:
            applied.problems.append(f"rename: {e}")

    return applied


async def _arm_track(controller: BitwigOSCController, applied: _AppliedTrack) -> None:
    try:
        armed = await _write(
            controller,
            f"/track/{applied.index}/recarm",
            _is_flag(True),
            lambda: controller.client.set_track_record_arm(applied.index, True),
            get_settings().arm_confirm_timeout,
        )
        if armed:
            applied.done.append("armed")
        else:
            applied.problems.append("Bitwig didn't confirm the track is armed")
    except Exception as e:
        applied.problems.append(f"arm: {e}")


def _recipe_report(
    applied: List[_AppliedTrack], failures: List[str], notes: List[str]
) -> str:
    """One line per track, then everything that failed or wasn't confirmed."""
    lines = list(notes)
    lines += [track.line() for track in applied]
    failed = failures + [
        f"{track.title}: {problem}" for track in applied for problem in track.problems
    ]
    if failed:
        lines += ["", "Failed or not confirmed:", *(f"- {f}" for f in failed)]
    return "\n".join(lines)


def _require_name(arguments: Dict[str, Any]) -> str:
    name = arguments.get("name")
    if name is None:
        raise ValueError("Missing required argument: name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Invalid name: must be a non-empty string")
    return name


async def _apply_recipe(
    controller: BitwigOSCController, arguments: Dict[str, Any]
) -> str:
    """Set up one instrument in the open project."""
    name = _require_name(arguments)
    slot = arguments.get("slot")
    label = arguments.get("label")
    if slot is not None and type(slot) is not int:
        raise ValueError("Invalid slot: must be an integer")
    if label is not None and (not isinstance(label, str) or not label.strip()):
        raise ValueError("Invalid label: must be a non-empty string")

    recipe = load_recipes().resolve(name, slot, label)
    applied = await _apply_track(controller, recipe)
    # Arm can't be cleared on a deactivated track
    if recipe.arm and applied.active:
        await _arm_track(controller, applied)
    return _recipe_report([applied], [], [])


async def _disarm_all(controller: BitwigOSCController) -> List[str]:
    """Fire Global Arm Off and check that it left nothing armed.

    Returns:
        What went wrong
    """
    get = controller.server.get_message

    def armed() -> List[str]:
        return [
            f'{i} "{get(f"/track/{i}/name")}"'
            for i in range(1, track_bank_size(controller) + 1)
            if get(f"/track/{i}/exists") not in (0, False) and get(f"/track/{i}/recarm")
        ]

    # Let arm changes still on their way arrive, before and after the action
    await _settle(controller)
    controller.client.run_action(_GLOBAL_ARM_OFF_SLOT)
    await _settle(controller)
    # A stale "armed" would pass for the arming that follows
    await _wait_until(controller, lambda: not armed(), get_settings().confirm_timeout)
    still = armed()
    if still:
        return [f"still armed after Global Arm Off: {', '.join(still)}"]
    return []


async def _wait_for_project(
    controller: BitwigOSCController, track_names: List[str]
) -> None:
    """Wait until a new project can take actions.

    Bitwig drops actions while it is still opening a project, which leaves the
    deactivated tracks showing. Ready means the audio engine is on, the tracks are
    listed and Bitwig has gone quiet. At the timeout, some of the tracks are enough:
    the missing ones then fail on their own.

    Raises:
        RuntimeError: If the engine stays off, or none of the tracks appear
    """
    wanted = set(track_names)
    timeout = get_settings().project_ready_timeout
    deadline = time.monotonic() + timeout
    while True:
        await _ensure_received(controller, "/project/engine")
        engine_on = bool(controller.server.get_message("/project/engine"))
        if not engine_on:
            # A value, not an action, so it works with Bitwig in the background
            controller.client.set_audio_engine(True)
            engine_on = await _wait_for_value(controller, "/project/engine", bool)

        missing = wanted
        if engine_on:
            names = _track_names(controller, _last_track(controller))
            missing = wanted - set(names.values())

        expired = time.monotonic() >= deadline
        if engine_on and (not missing or (expired and missing != wanted)):
            break
        if expired:
            reason = (
                "none of the session's tracks appeared"
                if engine_on
                else "the audio engine stayed off"
            )
            raise RuntimeError(
                f"The new project wasn't ready after {timeout:g}s: {reason}. Nothing "
                "was activated. Once it has opened, call apply_session without "
                "new_project."
            )
        await asyncio.sleep(_PROJECT_POLL)

    # The engine can still be starting when OSC has already gone quiet
    await asyncio.sleep(get_settings().new_project_settle_delay)
    await _settle(controller)


async def _apply_session(
    controller: BitwigOSCController, arguments: Dict[str, Any]
) -> str:
    """Set up every instrument of a session, then the arm states."""
    name = _require_name(arguments)
    new_project = arguments.get("new_project", False)
    if not isinstance(new_project, bool):
        raise ValueError("Invalid new_project: must be a boolean")

    recipes = load_recipes().resolve_session(name)
    _require_mapped_slot(_GLOBAL_ARM_OFF_SLOT, get_settings())

    notes = []
    if new_project:
        # A failed report isn't fatal: the tracks are looked up afresh below
        notes.append(await _new_project(controller))
        try:
            await _wait_for_project(controller, [recipe.track for recipe in recipes])
        except RuntimeError as e:
            raise RuntimeError(f"{e}\n{notes[0]}") from e
        if "still off" in notes[0]:
            notes.append("The audio engine came on while waiting for the project.")

    applied: List[_AppliedTrack] = []
    failures = []
    for recipe in recipes:
        try:
            applied.append(await _apply_track(controller, recipe))
        except Exception as e:
            logger.exception(f"Error applying recipe {recipe.name}: {e}")
            failures.append(f'{recipe.name} (track "{recipe.track}"): {e}')

    # With nothing set up, leave the arm states of the open project alone
    if any(track.active for track in applied):
        try:
            failures += await _disarm_all(controller)
        except Exception as e:
            failures.append(f"Global Arm Off: {e}")
        for track in applied:
            if track.recipe.arm and track.active:
                await _arm_track(controller, track)

    return _recipe_report(applied, failures, notes)


async def _await_quiet(
    controller: BitwigOSCController, quiet: float = _PUSH_QUIET
) -> bool:
    """Wait for the updates pushed after a change to stop arriving."""
    server = controller.server
    return await _wait_until(
        controller,
        lambda: time.monotonic() - server.last_state_change >= quiet,
        _PUSH_TIMEOUT,
    )


async def _read_pushed_state(controller: BitwigOSCController, name: str) -> str:
    """Answer a device or browser read from the cache.

    The write tools for these don't wait, so let their updates finish arriving.
    """
    address, reader = _STATE_READERS[name]
    settled = await _ensure_received(controller, address)
    if not await _await_quiet(controller):
        settled = False
    if controller.server.get_message(address) is None:
        return (
            "Bitwig has not reported this state. Check that Bitwig is running with "
            "the DrivenByMoss OSC extension."
        )
    text = reader(controller)
    if not settled:
        text += _incomplete_note(controller, _PUSH_TIMEOUT)
    return text


# ---- device writes
#
# Each write reads the cache first and sends only what's needed, then waits for the
# value Bitwig pushes back. A write that isn't confirmed says so, and isn't resent.

_PARAM_TOLERANCE = 0.5  # Raw parameter values are 0-127; Bitwig may round them


def _device_key(controller: BitwigOSCController) -> tuple[Any, Optional[int]]:
    """The cursor device's name, and the chain slot Bitwig flags as selected."""
    name = controller.server.get_message("/device/name")
    slot = next(
        (s for s, n, _, sel in _siblings(controller) if sel and n == name), None
    )
    return name, slot


async def _no_device(controller: BitwigOSCController) -> Optional[str]:
    """The reply when no device is selected, or None if one is."""
    await _ensure_received(controller, "/device/exists")
    if controller.server.get_message("/device/exists"):
        return None
    return _no_device_text(controller)


async def _no_selection_but_chain(controller: BitwigOSCController) -> Optional[str]:
    """Like _no_device, but nothing selected on a track with devices is not refused.

    After a removal Bitwig may leave nothing selected while the chain still has
    devices; these tools can select one of them again.
    """
    await _ensure_received(controller, "/device/exists")
    if controller.server.get_message("/device/exists") or _siblings(controller):
        return None
    return _no_device_text(controller)


def _chain_snapshot(controller: BitwigOSCController) -> List[tuple[int, Any]]:
    """The (slot, name) pairs in the device bank page, to see a chain change."""
    return [(slot, name) for slot, name, _, _ in _siblings(controller)]


def _chain_list(
    controller: BitwigOSCController, copy_slot: Optional[int] = None
) -> str:
    """The devices beside the cursor, as "slot name" pairs."""
    listed = ", ".join(
        f"{slot} {name}" + (" (copy)" if slot == copy_slot else "")
        for slot, name, _, _ in _siblings(controller)
    )
    return listed or "none"


def _numbered(controller: BitwigOSCController, prefix: str, what: str) -> str:
    """The existing items under `prefix` (parameters or layers), as "index name" pairs."""
    get = controller.server.get_message
    items = []
    index = 1
    while get(f"{prefix}/{index}/exists") is not None:
        if get(f"{prefix}/{index}/exists"):
            items.append(f"{index} {get(f'{prefix}/{index}/name')}")
        index += 1
    return ", ".join(items) or f"no {what} on this page"


def _raw(value: Any) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def _near(target: float) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, (int, float)) and abs(v - target) <= _PARAM_TOLERANCE


async def _set_device_parameter(
    controller: BitwigOSCController, param_index: int, value: float
) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    prefix = f"/device/param/{param_index}"
    await _ensure_received(controller, f"{prefix}/exists")
    get = controller.server.get_message
    if not get(f"{prefix}/exists"):
        return _missing_parameter_text(controller, param_index)

    name = get(f"{prefix}/name")
    confirmed = await _write(
        controller,
        f"{prefix}/value",
        _near(value),
        lambda: controller.client.set_device_parameter(param_index, value),
    )
    if not confirmed:
        return (
            f"{name} parameter {param_index} not confirmed: asked for raw {_raw(value)}, "
            f"Bitwig last reported {_raw(get(f'{prefix}/value'))}. It may still take "
            "effect (Takeover Mode must be Immediate), so check get_selected_device "
            "before retrying."
        )
    await _await_quiet(controller)
    shown = get(f"{prefix}/valueStr") or "?"
    return f"{name} = {shown} (raw {_raw(get(f'{prefix}/value'))})"


def _chain_fits_one_page(controller: BitwigOSCController) -> bool:
    """True when sibling slot 8 is empty, so the bank page holds the whole chain.

    Only then is a selected slot 1 the first device. An unreported slot 8 counts as
    empty once slot 1 is reported. Bank pages aren't tracked, so this is a heuristic:
    a partly filled later page also has an empty slot 8.
    """
    get = controller.server.get_message
    if get("/device/sibling/1/exists") is None:
        return False
    return get("/device/sibling/8/exists") in (0, False, None)


async def _navigate_device(controller: BitwigOSCController, direction: str) -> str:
    missing = await _no_selection_but_chain(controller)
    if missing:
        return missing
    before = _device_key(controller)
    name, slot = before
    # The bank page is contiguous, so an empty slot after the cursor's means the end.
    # A full page (slot 8) may hide more devices, so it is not judged here.
    if (
        direction == "next"
        and slot is not None
        and slot < 8
        and controller.server.get_message(f"/device/sibling/{slot + 1}/exists")
        in (0, False)
    ):
        return f"Already at the last device: {name}"
    if direction == "previous" and slot == 1 and _chain_fits_one_page(controller):
        return f"Already at the first device: {name}"

    controller.client.navigate_device(direction)
    timeout = get_settings().confirm_timeout
    moved = await _wait_until(
        controller,
        lambda: _device_key(controller) != before
        and _device_key(controller)[0] is not None,
        timeout,
    )
    if not moved:
        return (
            f"Navigating to the {direction} device not confirmed within {timeout:g}s: "
            f"still on {name}. If it is the first or last device, Bitwig stays put. "
            "Check get_selected_device before retrying."
        )
    await _await_quiet(controller)
    new_name, new_slot = _device_key(controller)
    where = f" (slot {new_slot})" if new_slot is not None else ""
    return f"Selected {new_name}{where}"


async def _select_device_sibling(
    controller: BitwigOSCController, sibling_index: int
) -> str:
    missing = await _no_selection_but_chain(controller)
    if missing:
        return missing
    prefix = f"/device/sibling/{sibling_index}"
    await _ensure_received(controller, f"{prefix}/exists")
    get = controller.server.get_message
    if not get(f"{prefix}/exists"):
        return (
            f"No device in slot {sibling_index} of this chain. "
            f"Devices: {_chain_list(controller)}."
        )

    target = get(f"{prefix}/name")
    before = _device_key(controller)
    if before == (target, sibling_index):
        return f"{target} is already selected (slot {sibling_index})"

    controller.client.select_device_sibling(sibling_index)
    timeout = get_settings().confirm_timeout
    if await _wait_until(
        controller,
        lambda: _device_key(controller) == (target, sibling_index),
        timeout,
    ):
        return f"Selected {target} (slot {sibling_index})"
    return (
        f"Selecting {target} (slot {sibling_index}) not confirmed within {timeout:g}s: "
        f"still on {before[0]}. Check get_selected_device before retrying."
    )


async def _toggle_device_bypass(controller: BitwigOSCController) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    address = "/device/bypass"
    await _ensure_received(controller, address)
    name = controller.server.get_message("/device/name")
    current = controller.server.get_message(address)
    if current is None:
        return f"Bitwig has not reported the bypass state of {name}, so it was not toggled."

    was_bypassed = bool(current)
    # A toggle is never resent: if it isn't confirmed it may still take effect
    controller.client.toggle_device_bypass()
    if await _wait_for_value(
        controller, address, lambda v: v is not None and bool(v) != was_bypassed
    ):
        return f"{name} active" if was_bypassed else f"{name} bypassed"
    state = "bypassed" if was_bypassed else "active"
    timeout = get_settings().confirm_timeout
    return (
        f"Bypass of {name} not confirmed within {timeout:g}s: it is still {state}. "
        "It may still take effect, so check get_selected_device before retrying."
    )


async def _toggle_device_window(controller: BitwigOSCController) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    address = "/device/window"
    await _ensure_received(controller, address)
    was_open = bool(controller.server.get_message(address))
    controller.client.toggle_device_window()
    if await _wait_for_value(
        controller, address, lambda v: v is not None and bool(v) != was_open
    ):
        return "Device window closed" if was_open else "Device window opened"
    timeout = get_settings().confirm_timeout
    return (
        f"Device window not confirmed within {timeout:g}s. Native Bitwig devices have "
        "no window, and only plugins do, so this device may not have one."
    )


# A real layer entry answers almost at once, so a short wait is enough to tell an
# empty layer (where the cursor stays put) from a slow one.
_LAYER_ENTER_TIMEOUT = 3.0


async def _enter_device_layer(controller: BitwigOSCController, layer_index: int) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    prefix = f"/device/layer/{layer_index}"
    await _ensure_received(controller, f"{prefix}/exists")
    get = controller.server.get_message
    parent = get("/device/name")
    if not get(f"{prefix}/exists"):
        return (
            f"{parent} has no layer {layer_index}. "
            f"Layers: {_numbered(controller, '/device/layer', 'layers')}."
        )

    before = _device_key(controller)
    was_selected = bool(get(f"{prefix}/selected"))
    controller.client.enter_device_layer(layer_index)
    timeout = _LAYER_ENTER_TIMEOUT

    def entered() -> bool:
        if _device_key(controller) != before:
            return True
        return not was_selected and bool(get(f"{prefix}/selected"))

    if not await _wait_until(controller, entered, timeout):
        return (
            f"The cursor stayed on {parent}: layer {layer_index} is probably empty. "
            "Devices can't be inserted into an empty layer yet."
        )
    await _await_quiet(controller)
    name = get("/device/name")
    if name == parent:
        return (
            f"Layer {layer_index} of {parent} is empty, so the cursor stayed on {parent}. "
            "Devices can't be inserted into an empty layer yet."
        )
    return f"Entered layer {layer_index} of {parent}. First device: {name}"


async def _exit_device_layer(controller: BitwigOSCController) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    before = _device_key(controller)
    controller.client.exit_device_layer()
    timeout = get_settings().confirm_timeout
    if not await _wait_until(
        controller, lambda: _device_key(controller) != before, timeout
    ):
        return (
            f"Exiting {before[0]} not confirmed within {timeout:g}s: the cursor is still "
            "on it. It may not be inside a layer."
        )
    await _await_quiet(controller)
    return f"Exited to {_device_key(controller)[0]}"


def _missing_parameter_text(controller: BitwigOSCController, param_index: int) -> str:
    """The reply for a parameter slot with nothing in it on the current page."""
    get = controller.server.get_message
    page = get("/device/page/selected/name")
    return (
        f'{get("/device/name")} has no parameter {param_index} on page "{page}". '
        f"Parameters: {_numbered(controller, '/device/param', 'parameters')}."
    )


def _moved(before: Any) -> Callable[[Any], bool]:
    """A value that differs from `before` by more than the parameter tolerance."""
    return lambda v: v is not None and (before is None or not _near(before)(v))


async def _remove_device(controller: BitwigOSCController, expected_name: str) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    current, matches = await _name_at(controller, "/device/name", expected_name)
    if not matches:
        return (
            f'Not removed: the selected device is "{current}", not "{expected_name}". '
            "Check get_selected_device before retrying."
        )

    siblings = _siblings(controller)
    before = [(slot, name) for slot, name, _, _ in siblings]
    removed_at = next(
        (i for i, (_, n, _, sel) in enumerate(siblings) if sel and n == current),
        next((i for i, (_, n, _, _) in enumerate(siblings) if n == current), 0),
    )
    controller.client.remove_device()
    timeout = get_settings().confirm_timeout
    if not await _wait_until(
        controller, lambda: _chain_snapshot(controller) != before, timeout
    ):
        return (
            f"Removing {current} not confirmed within {timeout:g}s. It may still take "
            "effect, so check list_device_chain before retrying. It was not sent again."
        )
    await _await_quiet(controller)

    # Bitwig leaves nothing selected after a removal. Select the device before the
    # removed one, or the one that moved into its place if it was the first.
    remaining = _siblings(controller)
    if not remaining:
        return f"Removed {current}. The track has no devices left."
    neighbour = remaining[removed_at - 1] if removed_at > 0 else remaining[0]
    slot, target, _, _ = neighbour
    chain = _chain_list(controller)
    key = (target, slot)
    if _device_key(controller) != key:
        controller.client.select_device_sibling(slot)
        if not await _wait_until(
            controller, lambda: _device_key(controller) == key, timeout
        ):
            return (
                f"Removed {current}. Chain: {chain}. Selecting {target} (slot {slot}) "
                f"not confirmed within {timeout:g}s. It was not sent again; check "
                "get_selected_device."
            )
        await _await_quiet(controller)
    return f"Removed {current}. Chain: {chain}. Selected {target} (slot {slot})"


async def _duplicate_device(controller: BitwigOSCController) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    name = controller.server.get_message("/device/name")
    before = _chain_snapshot(controller)
    controller.client.duplicate_device()
    timeout = get_settings().confirm_timeout
    if not await _wait_until(
        controller, lambda: _chain_snapshot(controller) != before, timeout
    ):
        return (
            f"Duplicating {name} not confirmed within {timeout:g}s. It may still take "
            "effect, so check list_device_chain before retrying. It was not sent again."
        )
    await _await_quiet(controller)
    # The copy is the first slot where the chain now differs from before. With two
    # identical neighbours the mark can land on the other one.
    after = _chain_snapshot(controller)
    copy_slot = next(
        (
            slot
            for i, (slot, copied) in enumerate(after)
            if i >= len(before) or copied != before[i][1]
        ),
        None,
    )
    return f"Duplicated {name}. Chain: {_chain_list(controller, copy_slot)}"


def _visible_pages(controller: BitwigOSCController) -> List[tuple[int, str]]:
    """The parameter pages in the current bank, as (slot, name) for slots 1-8."""
    get = controller.server.get_message
    return [
        (i, str(get(f"/device/page/{i}/name")))
        for i in range(1, 9)
        if get(f"/device/page/{i}/exists")
    ]


def _page_names(controller: BitwigOSCController) -> tuple[str, ...]:
    return tuple(name for _, name in _visible_pages(controller))


async def _select_parameter_page(controller: BitwigOSCController, page: Any) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    await _ensure_received(controller, "/device/page/1/exists")
    timeout = get_settings().confirm_timeout

    # A slot number selects from the current bank. A name may need the bank paged.
    seen: List[tuple[str, ...]] = []
    while True:
        pages = _visible_pages(controller)
        if isinstance(page, int):
            slot = page if any(s == page for s, _ in pages) else None
        else:
            wanted = _plain_name(page).lower()
            slot = next((s for s, n in pages if _plain_name(n).lower() == wanted), None)
        if slot is not None:
            break

        names = _page_names(controller)
        if isinstance(page, int) or names in seen or len(seen) >= 16:
            shown = ", ".join(n for _, n in pages) or "none"
            return f'No parameter page "{page}". Pages in this bank: {shown}.'
        seen.append(names)
        controller.client.page_device_parameter_bank("next")
        if not await _wait_until(
            controller, lambda: _page_names(controller) != names, timeout
        ):
            return (
                f'No parameter page "{page}" found, and the next pages were not sent '
                f"within {timeout:g}s. Check get_selected_device before retrying."
            )

    name = dict(_visible_pages(controller))[slot]
    confirmed = await _write(
        controller,
        "/device/page/selected/name",
        lambda v: v is not None and _plain_name(v) == _plain_name(name),
        lambda: controller.client.select_device_page(slot),
    )
    if not confirmed:
        return (
            f'Page "{name}" not confirmed within {timeout:g}s. It was not sent again, '
            "so check get_selected_device before retrying."
        )
    await _await_quiet(controller)
    return _read_selected_device(controller)


async def _reset_device_parameter(
    controller: BitwigOSCController, param_index: int
) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    prefix = f"/device/param/{param_index}"
    await _ensure_received(controller, f"{prefix}/exists")
    get = controller.server.get_message
    if not get(f"{prefix}/exists"):
        return _missing_parameter_text(controller, param_index)

    name = get(f"{prefix}/name")
    before = get(f"{prefix}/value")
    controller.client.reset_device_parameter(param_index)
    timeout = get_settings().confirm_timeout
    if not await _wait_until(
        controller, _moved_from(lambda: get(f"{prefix}/value"), before), timeout
    ):
        return (
            f"{name} reset sent, but Bitwig pushed no new value within {timeout:g}s. "
            "It may already be at its default. Check get_selected_device; it was not "
            "sent again."
        )
    await _await_quiet(controller)
    shown = get(f"{prefix}/valueStr") or "?"
    return f"{name} reset to {shown} (raw {_raw(get(f'{prefix}/value'))})"


def _moved_from(read: Callable[[], Any], before: Any) -> Callable[[], bool]:
    """A condition that is true once the value read differs from `before`."""
    moved = _moved(before)
    return lambda: moved(read())


# ---- set a device parameter by name, in its own units
#
# A value is written as raw 0-127 and read back from the display string Bitwig pushes
# for it. A number is found by binary search over the raw range, which assumes the
# display rises (or falls) steadily; a named value is found by stepping through all 128
# raw values once. A refusal after writing puts the parameter back where it was.

_PARAM_BANK_LIMIT = 16  # Bank pages searched for a name, as a guard against a loop
_BANK_SIZE = 8
_LABEL_LIST_LIMIT = 24


def _params_on_page(controller: BitwigOSCController) -> List[tuple[int, Any]]:
    """The parameters on the selected page, as (index, name) for slots 1-8."""
    get = controller.server.get_message
    return [
        (i, get(f"/device/param/{i}/name"))
        for i in range(1, _BANK_SIZE + 1)
        if get(f"/device/param/{i}/exists")
    ]


def _selected_page(controller: BitwigOSCController) -> Optional[tuple[int, str]]:
    """The selected parameter page, as (slot, name), if it is in the current bank."""
    selected = controller.server.get_message("/device/page/selected/name")
    if selected is None:
        return None
    return next(
        (
            (slot, page)
            for slot, page in _visible_pages(controller)
            if _plain_name(page) == _plain_name(selected)
        ),
        None,
    )


async def _confirm_page(controller: BitwigOSCController, slot: int, page: str) -> bool:
    """Select a parameter page by slot, and wait for its parameters to arrive."""
    confirmed = await _write(
        controller,
        "/device/page/selected/name",
        lambda v: v is not None and _plain_name(v) == _plain_name(page),
        lambda: controller.client.select_device_page(slot),
    )
    if confirmed:
        await _await_quiet(controller)
    return confirmed


def _unconfirmed_parameter(name: Any, raw: int) -> str:
    timeout = get_settings().confirm_timeout
    return (
        f"{name} at raw {raw} not confirmed within {timeout:g}s. It was not sent again, "
        "so check get_selected_device before retrying."
    )


async def _locate_parameter(
    controller: BitwigOSCController, name: str
) -> tuple[Optional[int], Optional[str]]:
    """The index of the named parameter, with its page selected; or the reply to give.

    The selected page is looked at first. The device's other pages are visited, in
    bank order, only if the name is not there.
    """
    await _ensure_received(controller, "/device/page/selected/name")
    wanted = _plain_name(name).lower()
    home = _selected_page(controller)

    here = [
        (i, n)
        for i, n in _params_on_page(controller)
        if _plain_name(n).lower() == wanted
    ]
    if len(here) == 1:
        return here[0][0], None
    if len(here) > 1:
        listing = ", ".join(f"{i} {n}" for i, n in here)
        return None, (
            f'"{name}" matches {len(here)} parameters on this page ({listing}). '
            "Set one by its index with set_device_parameter."
        )

    timeout = get_settings().confirm_timeout
    listed: List[str] = []
    found: List[tuple[int, str, int, Any]] = []  # slot, page, index, parameter name
    banks: List[tuple[str, ...]] = []
    while True:
        names = tuple(page for _, page in _visible_pages(controller))
        if names in banks or len(banks) >= _PARAM_BANK_LIMIT:
            break
        banks.append(names)
        for slot, page in _visible_pages(controller):
            if not await _confirm_page(controller, slot, page):
                return None, (
                    f'Page "{page}" not confirmed within {timeout:g}s while looking for '
                    f'"{name}". It was not sent again; check get_selected_device.'
                )
            params = _params_on_page(controller)
            shown = ", ".join(f"{i} {n}" for i, n in params) or "no parameters"
            listed.append(f"{page}: {shown}")
            for i, n in params:
                if _plain_name(n).lower() == wanted:
                    found.append((slot, page, i, n))
        # A bank holds 8 pages; fewer means this is the last one.
        if len(names) < _BANK_SIZE or not await _next_bank(controller, names):
            break

    if len(found) == 1:
        slot, page, index, _ = found[0]
        if not await _confirm_page(controller, slot, page):
            return (
                None,
                f'Page "{page}" not confirmed within {timeout:g}s. It was not sent again.',
            )
        return index, None

    if home is not None:
        await _confirm_page(controller, home[0], home[1])
    if found:
        where = "; ".join(f'"{page}" {i} {n}' for _, page, i, n in found)
        return None, (
            f'"{name}" is on more than one page ({where}). Select the page with '
            "select_parameter_page, then set it with set_device_parameter by index."
        )
    return None, (
        f'No parameter "{name}" on this device. Parameters by page: {"; ".join(listed) or "none"}.'
    )


async def _next_bank(controller: BitwigOSCController, names: tuple[str, ...]) -> bool:
    """Page the device bank on, and wait for its page names to change."""
    controller.client.page_device_parameter_bank("next")
    return await _wait_until(
        controller,
        lambda: tuple(page for _, page in _visible_pages(controller)) != names,
        get_settings().confirm_timeout,
    )


async def _probe(
    controller: BitwigOSCController, index: int, raw: int
) -> Optional[str]:
    """Write a raw value to a parameter; return the display string Bitwig then shows.

    None if the value is not confirmed. A value the cache already shows is not sent.
    """
    prefix = f"/device/param/{index}"
    confirmed = await _write(
        controller,
        f"{prefix}/value",
        _near(raw),
        lambda: controller.client.set_device_parameter(index, raw),
    )
    if not confirmed:
        return None
    await _await_quiet(controller)
    return str(controller.server.get_message(f"{prefix}/valueStr") or "?")


async def _refuse_restoring(
    controller: BitwigOSCController, index: int, original: Any, message: str
) -> str:
    """A refusal after probing: put the parameter back to the raw value it had."""
    if not isinstance(original, (int, float)):
        return message
    raw = round(original)
    if await _probe(controller, index, raw) is None:
        return f"{message} Putting it back to raw {raw} was not confirmed; check get_selected_device."
    return f"{message} Put back to raw {raw}."


async def _search_numeric(
    controller: BitwigOSCController,
    index: int,
    name: Any,
    value: str,
    target: Reading,
    ends: tuple[Reading, str, Reading, str],
    original: Any,
) -> str:
    """Find the raw value whose display is nearest `target`, by binary search."""
    low, low_text, high, high_text = ends

    async def refuse(message: str) -> str:
        return await _refuse_restoring(controller, index, original, message)

    shown_ends = f'"{low_text.strip()}" at raw 0, "{high_text.strip()}" at raw 127'
    if target.unit and (low.unit != target.unit or high.unit != target.unit):
        return await refuse(
            f"{name} is shown as {shown_ends}, not in {target.unit}. Not set."
        )
    if low.value == high.value:
        return await refuse(
            f"{name} reads the same at both ends ({shown_ends}). Not set."
        )
    rising = high.value > low.value
    if not min(low.value, high.value) <= target.value <= max(low.value, high.value):
        return await refuse(
            f"{name} ranges from {shown_ends}; {value} is outside that. Not set."
        )

    readings: Dict[int, Reading] = {0: low, 127: high}
    texts: Dict[int, str] = {0: low_text, 127: high_text}
    lo, hi = 0, 127
    # Keep lo below the target and hi above it, or stop on an exact match.
    while hi - lo > 1:
        mid = (lo + hi) // 2
        text = await _probe(controller, index, mid)
        if text is None:
            return _unconfirmed_parameter(name, mid)
        reading = parse_reading(text)
        if reading is None or reading.unit != low.unit:
            return await refuse(
                f'{name} shows "{text.strip()}" at raw {mid}, not a value in the same '
                "units as raw 0 and 127. Not set."
            )
        readings[mid] = reading
        texts[mid] = text
        if reading.value == target.value:
            break
        if (reading.value < target.value) == rising:
            lo = mid
        else:
            hi = mid

    raws = sorted(readings)
    if not is_steady([readings[r].value for r in raws], rising):
        seen = ", ".join(f"raw {r} {texts[r].strip()}" for r in raws)
        return await refuse(
            f"{name} does not rise steadily with its raw value ({seen}), so the value "
            f"cannot be searched for. Not set."
        )

    best = min(raws, key=lambda r: (distance(readings[r].value, target.value), r))
    final = await _probe(controller, index, best)
    if final is None:
        return _unconfirmed_parameter(name, best)
    shown_text = final.strip()
    if distance(readings[best].value, target.value) == 0:
        return f"{name} = {shown_text} (raw {best})"
    return f"{name} = {shown_text} (asked {value}; nearest step, raw {best})"


async def _search_named(
    controller: BitwigOSCController,
    index: int,
    name: Any,
    value: str,
    ends: tuple[str, str],
    original: Any,
) -> str:
    """Find the raw value whose display text is `value`, stepping through all 128."""
    low_text, high_text = ends
    wanted = _plain_name(value).lower()
    texts: Dict[int, str] = {0: low_text, 127: high_text}
    for raw in range(128):
        if raw not in texts:
            text = await _probe(controller, index, raw)
            if text is None:
                return _unconfirmed_parameter(name, raw)
            texts[raw] = text
        if _plain_name(texts[raw]).lower() == wanted:
            final = await _probe(controller, index, raw)
            if final is None:
                return _unconfirmed_parameter(name, raw)
            return f"{name} = {final.strip()} (raw {raw})"

    labels = list(dict.fromkeys(_plain_name(texts[r]) for r in sorted(texts)))
    listed = ", ".join(labels[:_LABEL_LIST_LIMIT])
    if len(labels) > _LABEL_LIST_LIMIT:
        listed += f" (and {len(labels) - _LABEL_LIST_LIMIT} more)"
    return await _refuse_restoring(
        controller,
        index,
        original,
        f'{name} has no value "{value}". Values it shows: {listed}.',
    )


async def _set_device_parameter_by_name(
    controller: BitwigOSCController, name: str, value: str
) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    index, reply = await _locate_parameter(controller, name)
    if index is None:
        return reply or f'No parameter "{name}" on this device.'

    get = controller.server.get_message
    prefix = f"/device/param/{index}"
    param_name = get(f"{prefix}/name")
    original = get(f"{prefix}/value")

    low_text = await _probe(controller, index, 0)
    if low_text is None:
        return _unconfirmed_parameter(param_name, 0)
    high_text = await _probe(controller, index, 127)
    if high_text is None:
        return _unconfirmed_parameter(param_name, 127)
    low, high = parse_reading(low_text), parse_reading(high_text)
    shown_ends = f'"{low_text.strip()}" at raw 0, "{high_text.strip()}" at raw 127'

    target = parse_reading(value)
    if target is None:
        if low is not None and high is not None:
            return await _refuse_restoring(
                controller,
                index,
                original,
                f"{param_name} shows numbers ({shown_ends}). Give the value with its unit.",
            )
        return await _search_named(
            controller, index, param_name, value, (low_text, high_text), original
        )
    if low is None or high is None:
        return await _refuse_restoring(
            controller,
            index,
            original,
            f"{param_name} does not show a plain number at both ends ({shown_ends}). "
            "Give one of the names it shows.",
        )
    return await _search_numeric(
        controller,
        index,
        param_name,
        value,
        target,
        (low, low_text, high, high_text),
        original,
    )


async def _page_device_bank(controller: BitwigOSCController, direction: str) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    before = _chain_snapshot(controller)
    controller.client.page_device_bank(direction)
    timeout = get_settings().confirm_timeout
    if not await _wait_until(
        controller, lambda: _chain_snapshot(controller) != before, timeout
    ):
        edge = "last" if direction == "next" else "first"
        return (
            f"The device bank did not change within {timeout:g}s: this may be the {edge} "
            f"page of devices, or Bitwig did not send the new page. Chain: "
            f"{_chain_list(controller)}"
        )
    await _await_quiet(controller)
    return f"Devices: {_chain_list(controller)}"


# ---- insert_device and load_preset
#
# Both walk the browser one result at a time, reading the names Bitwig pushes for
# each page, and commit the one they find. A walk is bounded by a step count and a
# time budget, so it ends inside the tool call's timeout. A walk that fails, or is cut
# short by that timeout, always closes the browser, so no preview is left in the chain.

_MAX_BROWSER_STEPS = 300  # Far above a device list, so it bounds a runaway walk
_BROWSER_BUDGET = 40.0  # Seconds, well under the MCP request timeout
_FILTER_STEPS = 16  # Steps to move the File Type filter onto its devices item
_DEVICE_FILE_TYPE = "device"  # Part of the File Type item that lists devices
_SETTLE_QUIET = 0.5  # Seconds without a push before a preset's values are read
_EQ_ANCHOR = "EQ+"  # Added to give a track with no devices something to insert after


def _results(
    controller: BitwigOSCController,
) -> tuple[Optional[int], tuple[Optional[str], ...]]:
    """The selected result's slot on the current page, and the name in each slot."""
    get = controller.server.get_message
    names = tuple(
        get(f"/browser/result/{i}/name") if get(f"/browser/result/{i}/exists") else None
        for i in range(1, 17)
    )
    selected = next(
        (i for i in range(1, 17) if get(f"/browser/result/{i}/isSelected")), None
    )
    return selected, names


def _selected_name(controller: BitwigOSCController) -> Optional[str]:
    selected, names = _results(controller)
    return names[selected - 1] if selected else None


async def _step_result(controller: BitwigOSCController, direction: str) -> bool:
    """Move the browser selection one result and wait for the page to arrive.

    Returns False if nothing changed, which is the end of the list in that direction.
    """
    before = _results(controller)
    controller.client.navigate_browser_result(direction)
    changed = await _wait_until(
        controller, lambda: _results(controller) != before, _PUSH_TIMEOUT
    )
    if changed:
        await _await_quiet(controller)
    return changed


def _order_key(name: str) -> str:
    """A device name as Bitwig sorts it: case-blind, and without a variant's "+".

    Bitwig lists "Chorus+" before "Chorus", so the "+" must not count as order.
    """
    return name.strip().rstrip("+").strip().lower()


def _filter_items(
    controller: BitwigOSCController, column: int
) -> tuple[tuple[str, bool], ...]:
    """The (name, selected) of each item in a filter column, as Bitwig lists it."""
    get = controller.server.get_message
    items = []
    for j in range(1, 17):
        prefix = f"/browser/filter/{column}/item/{j}"
        name = get(f"{prefix}/name")
        if name is not None:
            items.append((str(name), bool(get(f"{prefix}/isSelected"))))
    return tuple(items)


async def _restrict_to_devices(
    controller: BitwigOSCController,
) -> Optional[tuple[int, str]]:
    """Set the File Type filter to its devices item, so the walk ends with the devices.

    Returns the column and the item name set, or None if there is no such item.
    """
    get = controller.server.get_message
    column = next(
        (
            i
            for i in range(1, _FILTER_COLUMNS + 1)
            if str(get(f"/browser/filter/{i}/name") or "").strip().lower()
            == "file type"
        ),
        None,
    )
    if column is None:
        return None
    wildcard = get(f"/browser/filter/{column}/wildcard")
    target = next(
        (
            name
            for name, _ in _filter_items(controller, column)
            if _DEVICE_FILE_TYPE in name.lower() and name != wildcard
        ),
        None,
    )
    if target is None:
        return None
    for _ in range(_FILTER_STEPS):
        items = _filter_items(controller, column)
        if any(selected and name == target for name, selected in items):
            return column, target
        controller.client.navigate_browser_filter(column, "+")
        moved = await _wait_until(
            controller,
            lambda: _filter_items(controller, column) != items,
            _PUSH_TIMEOUT,
        )
        if not moved:
            break
        await _await_quiet(controller)
    controller.client.reset_browser_filter(column)
    return None


async def _close_browser(
    controller: BitwigOSCController, column: Optional[int]
) -> None:
    """Close the browser after a walk, resetting the filter the walk set."""
    if column is not None:
        controller.client.reset_browser_filter(column)
    await _set_browser(controller, False, controller.client.cancel_browser)


def _abandon_browser(controller: BitwigOSCController, column: Optional[int]) -> None:
    """Close the browser without waiting, for a walk cut short by an exception."""
    if column is not None:
        controller.client.reset_browser_filter(column)
    controller.client.cancel_browser()


async def _open_for_walk(
    controller: BitwigOSCController, send: Callable[[], None]
) -> Optional[str]:
    """Open the browser to walk it, or say why it can't be opened."""
    await _ensure_received(controller, "/browser/isActive")
    if controller.server.get_message("/browser/isActive"):
        return "The browser is already open, so nothing was sent. Use cancel_browser first."
    if not await _set_browser(controller, True, send):
        return _unconfirmed_browser_text("open")
    await _seed_browser_once(controller)
    return None


async def _walk_back(
    controller: BitwigOSCController, steps: int, expected: str
) -> bool:
    for _ in range(steps):
        if not await _step_result(controller, "-"):
            return False
    return (_selected_name(controller) or "").strip() == expected


async def _find_browser_result(
    controller: BitwigOSCController,
    wanted: str,
    what: str,
    column: Optional[int],
    device_list: bool,
) -> Optional[str]:
    """Select the browser result named `wanted`, walking the list from the top.

    Returns None once it is selected. Otherwise the browser has been closed, and the
    string says why nothing was changed.

    Matching takes an exact name first, then one equal but for case, then a prefix
    only one result has. An exact match ends the walk. Otherwise the walk goes to its
    end, or to the budget, then back to the chosen result. With device_list, the walk
    also ends where the names stop being in order: that is where Bitwig's device list
    ends and its presets begin, and the first preset is not matched.
    """
    seen: list[str] = []
    case_match: Optional[int] = None
    prefixes: list[int] = []
    lowered = wanted.lower()
    deadline = time.monotonic() + _BROWSER_BUDGET
    stop = "end"
    boundary = False
    while True:
        if len(seen) >= _MAX_BROWSER_STEPS:
            stop = "steps"
            break
        if time.monotonic() > deadline:
            stop = "time"
            break
        if not await _step_result(controller, "+"):
            break
        raw = _selected_name(controller)
        if raw is None:
            break
        name = raw.strip()
        position = len(seen)
        seen.append(name)
        if (
            device_list
            and position
            and _order_key(name) < _order_key(seen[position - 1])
        ):
            boundary = True
            break
        if name == wanted:
            return None
        if name.lower() == lowered:
            if case_match is None:
                case_match = position
        elif name.lower().startswith(lowered):
            prefixes.append(position)

    if stop != "end":
        await _close_browser(controller, column)
        if stop == "time":
            limit = f"{_BROWSER_BUDGET:g} s"
        else:
            limit = f"{_MAX_BROWSER_STEPS} steps"
        return (
            f'Nothing was changed: no {what} named "{wanted}" within {limit}, after '
            f"{len(seen)} results. Use the full name, or narrow the browser first."
        )

    # The entry the walk stopped on is a preset, so it is not a candidate
    devices = seen[:-1] if boundary else seen
    if not devices:
        await _close_browser(controller, column)
        return f'Nothing was changed: Bitwig listed no {what}s, so "{wanted}" was not found.'
    if case_match is not None:
        target = case_match
    elif len(prefixes) == 1:
        target = prefixes[0]
    else:
        await _close_browser(controller, column)
        if prefixes:
            listed = ", ".join(devices[p] for p in prefixes)
            return (
                f'Nothing was changed: "{wanted}" matches more than one {what}: '
                f"{listed}. Use the full name."
            )
        closest = difflib.get_close_matches(wanted, devices, n=3, cutoff=0.0)
        return (
            f'Nothing was changed: no {what} named "{wanted}". '
            f"Closest: {', '.join(closest)}."
        )
    if not await _walk_back(controller, len(seen) - 1 - target, devices[target]):
        await _close_browser(controller, column)
        return (
            f'Nothing was changed: could not select "{devices[target]}" again. '
            "Check get_browser_state before retrying."
        )
    return None


def _pick_anchor(
    chain: List[tuple[int, Any, bool, bool]], after_device: Optional[str]
) -> tuple[int, str] | str:
    """The (slot, name) to insert relative to, or the reason there isn't one."""
    if not chain:
        return "The track has no devices to insert relative to."
    if after_device is None:
        slot, device, _, _ = chain[-1]
        return slot, str(device)
    wanted = after_device.lower()
    matches = [
        (slot, str(device))
        for slot, device, _, _ in chain
        if str(device).strip().lower() == wanted
    ]
    listed = ", ".join(f"{slot} {device}" for slot, device, _, _ in chain)
    if not matches:
        return f'No device named "{after_device}" on this track. Devices: {listed}.'
    if len(matches) > 1:
        return f'"{after_device}" matches {len(matches)} devices. Devices: {listed}.'
    return matches[0]


async def _add_anchor(controller: BitwigOSCController) -> Optional[str]:
    """Add the EQ that gives an empty track a device, or say why it wasn't added."""
    controller.client.add_eq()
    timeout = get_settings().confirm_timeout
    if not await _wait_until(controller, lambda: bool(_siblings(controller)), timeout):
        return (
            f"Nothing was inserted: the {_EQ_ANCHOR} that gives an empty track a device "
            f"was not confirmed within {timeout:g}s. It may still be added, so check "
            "list_device_chain before retrying."
        )
    await _await_quiet(controller)
    return None


async def _insert_after(
    controller: BitwigOSCController,
    name: str,
    position: str,
    slot: int,
    anchor_name: str,
) -> tuple[bool, str]:
    """Select the anchor, walk the device browser to `name`, and commit it.

    Returns whether the device was committed, and the reply.
    """
    if _device_key(controller) != (anchor_name, slot):
        await _select_device_sibling(controller, slot)
        if _device_key(controller) != (anchor_name, slot):
            return False, (
                f"Nothing was inserted: {anchor_name} could not be selected to insert "
                "relative to. Check get_selected_device before retrying."
            )
    before = _chain_snapshot(controller)
    failure = await _open_for_walk(
        controller, lambda: controller.client.browse_for_device(position)
    )
    if failure:
        return False, failure
    column: Optional[int] = None
    try:
        restricted = await _restrict_to_devices(controller)
        column = restricted[0] if restricted else None
        missing = await _find_browser_result(
            controller, name, "device", column, device_list=True
        )
        if missing:
            return False, missing
        # A prefix may have matched, so name what is actually selected
        found = (_selected_name(controller) or name).strip()
        controller.client.commit_browser_selection()
        if column is not None:
            controller.client.reset_browser_filter(column)
        timeout = get_settings().confirm_timeout
        if not await _wait_until(
            controller, lambda: _chain_snapshot(controller) != before, timeout
        ):
            return False, (
                f"Inserting {found} not confirmed within {timeout:g}s. It may still take "
                "effect, so check list_device_chain before retrying. It was not sent again."
            )
    except BaseException:
        _abandon_browser(controller, column)
        raise
    await _await_quiet(controller)
    walk = (
        f"Walked the devices item of File Type ({restricted[1]})"
        if restricted
        else "No devices item of File Type was found, so the walk was unfiltered"
    )
    return True, (
        f"Inserted {found} {position} {anchor_name}. Chain: {_chain_list(controller)}. "
        f"{walk}."
    )


async def _insert_device(
    controller: BitwigOSCController,
    name: str,
    position: str,
    after_device: Optional[str],
) -> str:
    await _ensure_received(controller, "/track/selected/name")
    if not controller.server.get_message("/track/selected/name"):
        return (
            "No track is selected, so there is nowhere to insert. "
            "Call select_track first."
        )
    await _ensure_received(controller, "/device/exists")
    chain = _siblings(controller)
    added = not chain
    if added:
        failure = await _add_anchor(controller)
        if failure:
            return failure
        chain = _siblings(controller)
    anchor = _pick_anchor(chain, None if added else after_device)
    if isinstance(anchor, str):
        return f"Nothing was inserted. {anchor}"
    slot, anchor_name = anchor

    committed, text = await _insert_after(controller, name, position, slot, anchor_name)
    if not added:
        return text
    # The EQ was only there for the browser to work from, so it goes. Inserting
    # before it moves it down one slot.
    anchor_slot = slot + 1 if committed and position == "before" else slot
    if _device_key(controller) != (anchor_name, anchor_slot):
        await _select_device_sibling(controller, anchor_slot)
    removed = await _remove_device(controller, anchor_name)
    return f"{text}\n{removed}"


def _parameter_text(controller: BitwigOSCController) -> str:
    """The parameters on the current page, as "slot name = value" pairs."""
    get = controller.server.get_message
    listed = [
        f"{i} {get(f'/device/param/{i}/name')} = {get(f'/device/param/{i}/valueStr')}"
        for i in range(1, 9)
        if get(f"/device/param/{i}/exists")
    ]
    return "; ".join(listed) or "none reported"


def _parameter_values(controller: BitwigOSCController) -> tuple[tuple[Any, Any], ...]:
    get = controller.server.get_message
    return tuple(
        (get(f"/device/param/{i}/name"), get(f"/device/param/{i}/valueStr"))
        for i in range(1, 9)
        if get(f"/device/param/{i}/exists")
    )


async def _load_preset(controller: BitwigOSCController, name: str) -> str:
    missing = await _no_device(controller)
    if missing:
        return missing
    device = controller.server.get_message("/device/name")
    failure = await _open_for_walk(controller, controller.client.browse_for_preset)
    if failure:
        return failure
    try:
        missing = await _find_browser_result(
            controller, name, "preset", None, device_list=False
        )
        if missing:
            return missing
        found = (_selected_name(controller) or name).strip()
        before = _parameter_values(controller)
        controller.client.commit_browser_selection()
        # The new values arrive as pushes: wait for them to change, then for quiet
        await _wait_until(
            controller, lambda: _parameter_values(controller) != before, _PUSH_TIMEOUT
        )
        await _await_quiet(controller, quiet=_SETTLE_QUIET)
    except BaseException:
        _abandon_browser(controller, None)
        raise
    return (
        f"Loaded {found} onto {device}. Bitwig does not report the preset's name, so "
        f"check the parameters: {_parameter_text(controller)}"
    )


async def execute_tool(
    controller: BitwigOSCController, name: str, arguments: Dict[str, Any]
) -> List[TextContent]:
    """Execute a Bitwig tool

    Args:
        controller: BitwigOSCController instance
        name: Tool name to execute
        arguments: Tool arguments

    Returns:
        List of TextContent with results

    Raises:
        ValueError: If tool name is unknown or arguments are invalid
    """
    if name in H9_TOOL_NAMES:
        # The H9 is a separate MIDI device: no Bitwig, and no need for the track bank lock
        text = await asyncio.to_thread(run_h9_tool, name, arguments)
        return [TextContent(type="text", text=text)]

    if name in _FX_TOOLS:
        try:
            # Shielded: a cancelled request must not leave the bank on the FX tracks
            text = await asyncio.shield(_execute_fx_tool(controller, name, arguments))
        except Exception as e:
            logger.exception(f"Error executing tool {name}: {e}")
            text = f"Error: {e}"
        return [TextContent(type="text", text=text)]

    async with bank_lock:
        return await _execute_tool(controller, name, arguments)


async def _execute_tool(
    controller: BitwigOSCController, name: str, arguments: Dict[str, Any]
) -> List[TextContent]:
    """Run a tool that works on the instrument track bank."""
    try:
        refusal = _refuse_inactive_track(controller, name, arguments)
        if refusal is not None:
            return [TextContent(type="text", text=refusal)]

        if name == "list_recipes":
            path = get_settings().recipes_path.expanduser()
            try:
                text = describe_recipes(load_recipes(path))
            except RecipeError as e:
                text = f"Error: {e}"
            return [TextContent(type="text", text=f"Recipes file: {path}\n{text}")]

        elif name == "apply_recipe":
            text = await _apply_recipe(controller, arguments)
            return [TextContent(type="text", text=text)]

        elif name == "apply_session":
            text = await _apply_session(controller, arguments)
            return [TextContent(type="text", text=text)]

        elif name == "transport_play":
            text = await _transport_play(controller)
            return [TextContent(type="text", text=text)]

        elif name == "transport_stop":
            text = await _transport_stop(controller)
            return [TextContent(type="text", text=text)]

        elif name == "transport_record":
            text = await _transport_record(controller)
            return [TextContent(type="text", text=text)]

        elif name == "transport_repeat":
            state = arguments.get("state")

            if state is not None and not isinstance(state, bool):
                raise ValueError("Invalid state: must be a boolean")

            controller.client.repeat(state)
            if state is None:
                text = "Repeat toggled"
            else:
                text = f"Repeat {'enabled' if state else 'disabled'}"
            return [TextContent(type="text", text=text)]

        elif name == "set_tempo":
            bpm = arguments.get("bpm")
            if bpm is None:
                raise ValueError("Missing required argument: bpm")

            if not isinstance(bpm, (int, float)) or bpm < 0 or bpm > 666:
                raise ValueError("Invalid tempo value: must be between 0 and 666")

            controller.client.set_tempo(bpm)
            return [TextContent(type="text", text=f"Tempo set to {bpm} BPM")]

        elif name == "set_track_volume":
            track_index = arguments.get("track_index")
            volume = arguments.get("volume")
            volume_db = arguments.get("volume_db")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if (volume is None) == (volume_db is None):
                raise ValueError("Give exactly one of: volume, volume_db")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            if volume_db is not None:
                text = await _set_track_volume_db(controller, track_index, volume_db)
                return [TextContent(type="text", text=text)]

            volume = _fader_value("volume", volume)

            controller.client.set_track_volume(track_index, volume)
            return [
                TextContent(
                    type="text", text=f"Track {track_index} volume set to {volume}"
                )
            ]

        elif name == "set_track_send_volume":
            track_index = arguments.get("track_index")
            send_index = arguments.get("send_index")
            volume = arguments.get("volume")

            if track_index is None or send_index is None or volume is None:
                raise ValueError(
                    "Missing required arguments: track_index, send_index, volume"
                )

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            if not isinstance(send_index, int) or send_index < 1:
                raise ValueError("Invalid send_index: must be a positive integer")

            volume = _fader_value("volume", volume)

            controller.client.set_track_send_volume(track_index, send_index, volume)
            return [
                TextContent(
                    type="text",
                    text=f"Track {track_index} send {send_index} volume set to {volume}",
                )
            ]

        elif name == "set_track_send_enabled":
            track_index = arguments.get("track_index")
            send_index = arguments.get("send_index")
            enabled = arguments.get("enabled")

            if track_index is None or send_index is None or enabled is None:
                raise ValueError(
                    "Missing required arguments: track_index, send_index, enabled"
                )

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            if not isinstance(send_index, int) or send_index < 1:
                raise ValueError("Invalid send_index: must be a positive integer")

            if not isinstance(enabled, bool):
                raise ValueError("Invalid enabled: must be a boolean")

            state = "enabled" if enabled else "disabled"
            if await _set_send_enabled(controller, track_index, send_index, enabled):
                text = f"Track {track_index} send {send_index} {state}"
            else:
                text = _unconfirmed_text(track_index, f"send {send_index} {state}")
            return [TextContent(type="text", text=text)]

        elif name == "set_track_pan":
            track_index = arguments.get("track_index")
            pan = arguments.get("pan")

            if track_index is None or pan is None:
                raise ValueError("Missing required arguments: track_index, pan")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            text = await _set_track_pan(controller, track_index, pan)
            return [TextContent(type="text", text=text)]

        elif name == "toggle_track_mute":
            track_index = arguments.get("track_index")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            controller.client.toggle_track_mute(track_index)
            return [TextContent(type="text", text=f"Track {track_index} mute toggled")]

        elif name == "set_track_record_arm":
            track_index = arguments.get("track_index")
            armed = arguments.get("armed")

            if track_index is None or armed is None:
                raise ValueError("Missing required arguments: track_index, armed")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            if not isinstance(armed, bool):
                raise ValueError("Invalid armed: must be a boolean")

            state = "armed" if armed else "disarmed"
            index: int = track_index  # narrowed above, for the lambda
            if await _write(
                controller,
                f"/track/{track_index}/recarm",
                _is_flag(armed),
                lambda: controller.client.set_track_record_arm(index, armed),
            ):
                text = f"Track {track_index} record {state}"
            else:
                text = _unconfirmed_text(track_index, f"record {state}")
            return [TextContent(type="text", text=text)]

        elif name == "set_track_solo":
            track_index = arguments.get("track_index")
            solo = arguments.get("solo")

            if track_index is None or solo is None:
                raise ValueError("Missing required arguments: track_index, solo")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            if not isinstance(solo, bool):
                raise ValueError("Invalid solo: must be a boolean")

            state = "enabled" if solo else "disabled"
            solo_index: int = track_index
            if await _write(
                controller,
                f"/track/{track_index}/solo",
                _is_flag(solo),
                lambda: controller.client.set_track_solo(solo_index, solo),
            ):
                text = f"Track {track_index} solo {state}"
            else:
                text = _unconfirmed_text(track_index, f"solo {state}")
            return [TextContent(type="text", text=text)]

        elif name == "list_tracks":
            settled = await _ensure_received(controller, "/track/1/exists")
            text = _read_tracks_resource(controller, bank_size=_last_track(controller))
            if not settled:
                text += _incomplete_note(controller)
            return [TextContent(type="text", text=text)]

        elif name == "get_track_info":
            track_index = arguments.get("track_index")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            settled = True
            if track_index <= track_bank_size(controller):
                settled = await _ensure_received(
                    controller, f"/track/{track_index}/name"
                )
            info = _read_track_resource(controller, track_index)
            sends = _read_track_sends_resource(controller, track_index)
            text = f"{info}\n\n{sends}"
            if not settled:
                text += _incomplete_note(controller)
            return [TextContent(type="text", text=text)]

        elif name == "get_browser_state":
            text = await _browser_state(controller)
            return [TextContent(type="text", text=text)]

        elif name in _STATE_READERS:
            text = await _read_pushed_state(controller, name)
            return [TextContent(type="text", text=text)]

        elif name == "check_levels":
            text = await _check_levels(controller, arguments)
            return [TextContent(type="text", text=text)]

        elif name == "select_track":
            track_index = arguments.get("track_index")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            text = await _select_track(controller, track_index)
            return [TextContent(type="text", text=text)]

        elif name == "delete_track":
            track_index = arguments.get("track_index")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            expected_name = arguments.get("expected_name")

            if expected_name is None:
                raise ValueError("Missing required argument: expected_name")

            if not isinstance(expected_name, str) or not expected_name.strip():
                raise ValueError("Invalid expected_name: must be a non-empty string")

            text = await _delete_track(controller, track_index, expected_name)
            return [TextContent(type="text", text=text)]

        elif name == "duplicate_track":
            track_index = arguments.get("track_index")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            text = await _duplicate_track(controller, track_index)
            return [TextContent(type="text", text=text)]

        elif name == "rename_track":
            track_index = arguments.get("track_index")
            new_name = arguments.get("name")

            if track_index is None or new_name is None:
                raise ValueError("Missing required arguments: track_index, name")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            if not isinstance(new_name, str) or not new_name.strip():
                raise ValueError("Invalid name: must be a non-empty string")

            controller.client.rename_track(track_index, new_name)
            return [
                TextContent(
                    type="text", text=f"Track {track_index} renamed to {new_name}"
                )
            ]

        elif name in ("activate_track", "deactivate_track"):
            text = await _set_track_active(
                controller, arguments, active=name == "activate_track", confirm=True
            )
            return [TextContent(type="text", text=text)]

        elif name == "new_project":
            async with _action_lock:
                text = await _new_project(controller)
            return [TextContent(type="text", text=text)]

        elif name == "run_action":
            slot = arguments.get("slot")

            if slot is None:
                raise ValueError("Missing required argument: slot")

            if type(slot) is not int or not 1 <= slot <= 20:
                raise ValueError("Invalid slot: must be an integer from 1 to 20")

            _require_mapped_slot(slot, get_settings())
            async with _action_lock:
                controller.client.run_action(slot)
            return [TextContent(type="text", text=f"Action {slot} sent")]

        elif name == "add_track":
            track_type = arguments.get("track_type")

            if track_type is None:
                raise ValueError("Missing required argument: track_type")

            if track_type not in ("instrument", "audio", "effect"):
                raise ValueError(
                    "Invalid track_type: must be 'instrument', 'audio', or 'effect'"
                )

            text = await _add_track(controller, track_type)
            return [TextContent(type="text", text=text)]

        elif name == "set_track_record_quantization":
            track_index = arguments.get("track_index")
            quantization = arguments.get("quantization")

            if track_index is None or quantization is None:
                raise ValueError(
                    "Missing required arguments: track_index, quantization"
                )

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            if quantization not in ("off", "1/32", "1/16", "1/8", "1/4"):
                raise ValueError(
                    "Invalid quantization: must be one of 'off', '1/32', '1/16', "
                    "'1/8', '1/4'"
                )

            controller.client.set_track_record_quantization(track_index, quantization)
            return [
                TextContent(
                    type="text",
                    text=f"Record quantization set to {quantization}",
                )
            ]

        elif name == "set_launcher_post_recording_action":
            action = arguments.get("action")

            if action is None:
                raise ValueError("Missing required argument: action")

            valid_actions = (
                "off",
                "play_recorded",
                "record_next_free_slot",
                "stop",
                "return_to_arrangement",
                "return_to_previous_clip",
                "play_random",
            )
            if action not in valid_actions:
                raise ValueError(f"Invalid action: must be one of {valid_actions}")

            controller.client.set_launcher_post_recording_action(action)
            return [
                TextContent(type="text", text=f"Post-recording action set to {action}")
            ]

        elif name == "set_launcher_default_quantization":
            quantization = arguments.get("quantization")

            if quantization is None:
                raise ValueError("Missing required argument: quantization")

            valid_quantizations = (
                "none",
                "1",
                "2",
                "4",
                "8",
                "1/2",
                "1/4",
                "1/8",
                "1/16",
            )
            if quantization not in valid_quantizations:
                raise ValueError(
                    f"Invalid quantization: must be one of {valid_quantizations}"
                )

            controller.client.set_launcher_default_quantization(quantization)
            return [
                TextContent(
                    type="text",
                    text=f"Launch quantization set to {quantization}",
                )
            ]

        elif name == "setup_live_loop_track":
            track_index = arguments.get("track_index")
            launch_quantization = arguments.get("launch_quantization", "none")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            valid_quantizations = (
                "none",
                "1",
                "2",
                "4",
                "8",
                "1/2",
                "1/4",
                "1/8",
                "1/16",
            )
            if launch_quantization not in valid_quantizations:
                raise ValueError(
                    f"Invalid launch_quantization: must be one of {valid_quantizations}"
                )

            controller.client.set_track_record_quantization(track_index, "off")
            controller.client.set_launcher_post_recording_action("play_recorded")
            controller.client.set_launcher_default_quantization(launch_quantization)
            controller.client.set_track_record_arm(track_index, True)

            return [
                TextContent(
                    type="text",
                    text=(
                        f"Track {track_index} configured for live looping and armed "
                        f"(record quantization off, launch quantization "
                        f"{launch_quantization}, plays immediately on record stop)"
                    ),
                )
            ]

        elif name == "next_live_loop_take":
            current_track_index = arguments.get("current_track_index")
            disarm_previous = arguments.get("disarm_previous", True)

            if current_track_index is None:
                raise ValueError("Missing required argument: current_track_index")

            if not isinstance(current_track_index, int) or current_track_index < 1:
                raise ValueError(
                    "Invalid current_track_index: must be a positive integer"
                )

            if not isinstance(disarm_previous, bool):
                raise ValueError("Invalid disarm_previous: must be a boolean")

            new_track_index = current_track_index + 1

            controller.client.duplicate_track(current_track_index)
            controller.client.select_track(new_track_index)
            controller.client.set_track_record_arm(new_track_index, True)
            if disarm_previous:
                controller.client.set_track_record_arm(current_track_index, False)

            return [
                TextContent(
                    type="text",
                    text=(
                        f"New loop take armed on track {new_track_index} "
                        f"(duplicated from track {current_track_index})"
                    ),
                )
            ]

        elif name == "set_device_parameter":
            param_index = arguments.get("param_index")
            value = arguments.get("value")

            if param_index is None or value is None:
                raise ValueError("Missing required arguments: param_index, value")

            if not isinstance(param_index, int) or param_index < 1:
                raise ValueError("Invalid param_index: must be a positive integer")

            value = _fader_value("value", value)

            text = await _set_device_parameter(controller, param_index, value)
            return [TextContent(type="text", text=text)]

        elif name == "toggle_device_bypass":
            text = await _toggle_device_bypass(controller)
            return [TextContent(type="text", text=text)]

        elif name == "select_device_sibling":
            sibling_index = arguments.get("sibling_index")

            if sibling_index is None:
                raise ValueError("Missing required argument: sibling_index")

            if (
                not isinstance(sibling_index, int)
                or sibling_index < 1
                or sibling_index > 8
            ):
                raise ValueError("Invalid sibling_index: must be between 1 and 8")

            text = await _select_device_sibling(controller, sibling_index)
            return [TextContent(type="text", text=text)]

        elif name == "navigate_device":
            direction = arguments.get("direction")

            if direction is None:
                raise ValueError("Missing required argument: direction")

            if direction not in ["next", "previous"]:
                raise ValueError("Invalid direction: must be 'next' or 'previous'")

            text = await _navigate_device(controller, direction)
            return [TextContent(type="text", text=text)]

        elif name == "enter_device_layer":
            layer_index = arguments.get("layer_index")

            if layer_index is None:
                raise ValueError("Missing required argument: layer_index")

            if not isinstance(layer_index, int) or layer_index < 1 or layer_index > 8:
                raise ValueError("Invalid layer_index: must be between 1 and 8")

            text = await _enter_device_layer(controller, layer_index)
            return [TextContent(type="text", text=text)]

        elif name == "exit_device_layer":
            text = await _exit_device_layer(controller)
            return [TextContent(type="text", text=text)]

        elif name == "toggle_device_window":
            text = await _toggle_device_window(controller)
            return [TextContent(type="text", text=text)]

        elif name == "remove_device":
            expected_name = arguments.get("expected_name")

            if expected_name is None:
                raise ValueError("Missing required argument: expected_name")

            if not isinstance(expected_name, str) or not expected_name.strip():
                raise ValueError("Invalid expected_name: must be a non-empty string")

            text = await _remove_device(controller, expected_name)
            return [TextContent(type="text", text=text)]

        elif name == "duplicate_device":
            text = await _duplicate_device(controller)
            return [TextContent(type="text", text=text)]

        elif name == "select_parameter_page":
            page = arguments.get("page")

            if page is None:
                raise ValueError("Missing required argument: page")

            if isinstance(page, str) and page.strip().isdigit():
                page = int(page.strip())
            if isinstance(page, str):
                page = page.strip()
                if not page:
                    raise ValueError(
                        "Invalid page: must be a name or a slot number 1-8"
                    )
            elif isinstance(page, bool) or not isinstance(page, int):
                raise ValueError("Invalid page: must be a name or a slot number 1-8")
            elif page < 1 or page > 8:
                raise ValueError("Invalid page: slot number must be between 1 and 8")

            text = await _select_parameter_page(controller, page)
            return [TextContent(type="text", text=text)]

        elif name == "set_device_parameter_by_name":
            param_name = arguments.get("name")
            value = arguments.get("value")

            if not isinstance(param_name, str) or not param_name.strip():
                raise ValueError("Missing required argument: name")
            if value is None or isinstance(value, (bool, dict, list)):
                raise ValueError("Missing required argument: value")
            if isinstance(value, str) and not value.strip():
                raise ValueError(
                    "Invalid value: give a number with its unit, or a name"
                )

            text = await _set_device_parameter_by_name(
                controller, param_name.strip(), str(value).strip()
            )
            return [TextContent(type="text", text=text)]

        elif name == "reset_device_parameter":
            param_index = arguments.get("param_index")

            if param_index is None:
                raise ValueError("Missing required argument: param_index")

            if not isinstance(param_index, int) or param_index < 1 or param_index > 8:
                raise ValueError("Invalid param_index: must be between 1 and 8")

            text = await _reset_device_parameter(controller, param_index)
            return [TextContent(type="text", text=text)]

        elif name == "next_device_page":
            text = await _page_device_bank(controller, "next")
            return [TextContent(type="text", text=text)]

        elif name == "previous_device_page":
            text = await _page_device_bank(controller, "previous")
            return [TextContent(type="text", text=text)]

        # Browser tools
        elif name == "browse_insert_device":
            position = arguments.get("position", "after")

            if position not in ["after", "before"]:
                raise ValueError("Invalid position: must be 'after' or 'before'")

            text = await _open_browser(
                controller,
                lambda: controller.client.browse_for_device(position),
                f"Browser opened to insert device {position} selected device",
            )
            return [TextContent(type="text", text=text)]

        elif name == "browse_device_presets":
            text = await _open_browser(
                controller,
                controller.client.browse_for_preset,
                "Browser opened to browse device presets",
            )
            return [TextContent(type="text", text=text)]

        elif name == "commit_browser_selection":
            controller.client.commit_browser_selection()
            return [TextContent(type="text", text="Browser selection committed")]

        elif name == "cancel_browser":
            if await _set_browser(controller, False, controller.client.cancel_browser):
                text = "Browser session canceled"
            else:
                text = _unconfirmed_browser_text("cancel")
            return [TextContent(type="text", text=text)]

        elif name == "navigate_browser_tab":
            direction = arguments.get("direction")

            if direction is None:
                raise ValueError("Missing required argument: direction")

            # Convert direction to "+" or "-"
            if direction == "next":
                dir_symbol = "+"
            elif direction == "previous":
                dir_symbol = "-"
            else:
                raise ValueError("Invalid direction: must be 'next' or 'previous'")

            controller.client.navigate_browser_tab(dir_symbol)
            return [
                TextContent(type="text", text=f"Navigated to {direction} browser tab")
            ]

        elif name == "navigate_browser_filter":
            filter_index = arguments.get("filter_index")
            direction = arguments.get("direction")

            if filter_index is None or direction is None:
                raise ValueError("Missing required arguments: filter_index, direction")

            if (
                not isinstance(filter_index, int)
                or filter_index < 1
                or filter_index > 6
            ):
                raise ValueError("Invalid filter_index: must be between 1 and 6")

            # Convert direction to "+" or "-"
            if direction == "next":
                dir_symbol = "+"
            elif direction == "previous":
                dir_symbol = "-"
            else:
                raise ValueError("Invalid direction: must be 'next' or 'previous'")

            controller.client.navigate_browser_filter(filter_index, dir_symbol)
            return [
                TextContent(
                    type="text",
                    text=f"Navigated to {direction} option in filter {filter_index}",
                )
            ]

        elif name == "reset_browser_filter":
            filter_index = arguments.get("filter_index")

            if filter_index is None:
                raise ValueError("Missing required argument: filter_index")

            if (
                not isinstance(filter_index, int)
                or filter_index < 1
                or filter_index > 6
            ):
                raise ValueError("Invalid filter_index: must be between 1 and 6")

            controller.client.reset_browser_filter(filter_index)
            return [TextContent(type="text", text=f"Reset filter {filter_index}")]

        elif name == "navigate_browser_result":
            direction = arguments.get("direction")

            if direction is None:
                raise ValueError("Missing required argument: direction")

            # Convert direction to "+" or "-"
            if direction == "next":
                dir_symbol = "+"
            elif direction == "previous":
                dir_symbol = "-"
            else:
                raise ValueError("Invalid direction: must be 'next' or 'previous'")

            controller.client.navigate_browser_result(dir_symbol)
            return [
                TextContent(
                    type="text", text=f"Navigated to {direction} browser result"
                )
            ]

        elif name == "preset_browser_workflow":
            filter_navigations = arguments.get("filter_navigations", [])
            result_navigations = arguments.get("result_navigations", 0)

            # Validate parameters
            if not isinstance(result_navigations, int):
                raise ValueError("Invalid result_navigations: must be an integer")

            # Convert filter_navigations to the format required by browse_and_load_preset
            filter_nav_list = []
            if filter_navigations:
                for filter_nav in filter_navigations:
                    filter_index = filter_nav.get("filter_index")
                    steps = filter_nav.get("steps")

                    if filter_index is None or steps is None:
                        raise ValueError(
                            "Filter navigation missing filter_index or steps"
                        )

                    if (
                        not isinstance(filter_index, int)
                        or filter_index < 1
                        or filter_index > 6
                    ):
                        raise ValueError(
                            f"Invalid filter_index: {filter_index} must be between 1 and 6"
                        )

                    if not isinstance(steps, int):
                        raise ValueError(f"Invalid steps: {steps} must be an integer")

                    filter_nav_list.append((filter_index, steps))

            # Execute the workflow
            # Open preset browser
            controller.client.browse_for_preset()

            # Apply filter selections
            if filter_nav_list:
                for filter_index, steps in filter_nav_list:
                    for _ in range(abs(steps)):
                        direction = "+" if steps >= 0 else "-"
                        controller.client.navigate_browser_filter(
                            filter_index, direction
                        )

            # Navigate through results
            for _ in range(abs(result_navigations)):
                direction = "+" if result_navigations >= 0 else "-"
                controller.client.navigate_browser_result(direction)

            # Commit selection
            controller.client.commit_browser_selection()

            return [
                TextContent(
                    type="text", text="Preset browser workflow completed successfully"
                )
            ]

        elif name == "insert_device":
            device = arguments.get("name")
            if device is None:
                raise ValueError("Missing required argument: name")
            if not isinstance(device, str) or not device.strip():
                raise ValueError("Invalid name: must be a non-empty string")

            position = arguments.get("position", "after")
            if position not in ["after", "before"]:
                raise ValueError("Invalid position: must be 'after' or 'before'")

            after_device = arguments.get("after_device")
            if after_device is not None and (
                not isinstance(after_device, str) or not after_device.strip()
            ):
                raise ValueError("Invalid after_device: must be a non-empty string")

            text = await _insert_device(
                controller,
                device.strip(),
                position,
                after_device.strip() if after_device is not None else None,
            )
            return [TextContent(type="text", text=text)]

        elif name == "load_preset":
            preset = arguments.get("name")
            if preset is None:
                raise ValueError("Missing required argument: name")
            if not isinstance(preset, str) or not preset.strip():
                raise ValueError("Invalid name: must be a non-empty string")

            text = await _load_preset(controller, preset.strip())
            return [TextContent(type="text", text=text)]

        # Device browser index tools
        elif name == "search_device_browser":
            query = arguments.get("query")
            if not query:
                raise ValueError("Missing required argument: query")

            num_results = arguments.get("num_results", 5)
            category = arguments.get("category")
            type_filter = arguments.get("type")
            creator = arguments.get("creator")

            # Initialize the recommender
            index_dir = os.path.join(Path.home(), "bitwig_browser_index")
            recommender = BitwigDeviceRecommender(persistent_dir=index_dir)

            # Build filter dictionary
            filters: Dict[str, Any] = {}
            if category:
                filters["category"] = category
            if type_filter:
                filters["type"] = type_filter
            if creator:
                filters["creator"] = creator

            # Use None if no filters
            filter_options = filters or None

            # Search for devices
            try:
                # Check if index exists
                if recommender.indexer.get_device_count() == 0:
                    return [
                        TextContent(
                            type="text",
                            text="The device index has not been built yet. Please run bitwig-browser-index to build it.",
                        )
                    ]

                results = recommender.indexer.search_devices(
                    query=query, n_results=num_results, filter_options=filter_options
                )

                # Format results
                response_lines = [f"Search results for: {query}"]
                response_lines.append("")

                for i, result in enumerate(results, 1):
                    response_lines.append(f"{i}. {result['name']}")
                    response_lines.append(f"   Category: {result['category']}")
                    response_lines.append(f"   Type: {result['type']}")
                    response_lines.append(f"   Creator: {result['creator']}")
                    if result.get("tags"):
                        response_lines.append(f"   Tags: {', '.join(result['tags'])}")
                    if result.get("description"):
                        # Truncate long descriptions
                        desc = result["description"]
                        if len(desc) > 200:
                            desc = desc[:200] + "..."
                        response_lines.append(f"   Description: {desc}")
                    response_lines.append("")

                return [TextContent(type="text", text="\n".join(response_lines))]

            except Exception as e:
                logger.exception(f"Error searching device browser: {e}")
                return [
                    TextContent(
                        type="text", text=f"Error searching device browser: {str(e)}"
                    )
                ]

        elif name == "recommend_devices":
            description = arguments.get("description")
            if not description:
                raise ValueError("Missing required argument: description")

            num_results = arguments.get("num_results", 5)
            category = arguments.get("category")

            # Initialize the recommender
            index_dir = os.path.join(Path.home(), "bitwig_browser_index")
            recommender = BitwigDeviceRecommender(persistent_dir=index_dir)

            try:
                # Check if index exists
                if recommender.indexer.get_device_count() == 0:
                    return [
                        TextContent(
                            type="text",
                            text="The device index has not been built yet. Please run bitwig-browser-index to build it.",
                        )
                    ]

                recommendations = recommender.recommend_devices(
                    task_description=description,
                    num_results=num_results,
                    filter_category=category,
                )

                # Format recommendations
                response_lines = [f"Recommended devices for: {description}"]
                response_lines.append("")

                for i, rec in enumerate(recommendations, 1):
                    response_lines.append(f"{i}. {rec['device']} ({rec['category']})")
                    response_lines.append(f"   Creator: {rec['creator']}")
                    response_lines.append(f"   Relevance: {rec['relevance_score']:.2f}")
                    response_lines.append(f"   Why: {rec['explanation']}")
                    if rec.get("description"):
                        # Truncate long descriptions
                        desc = rec["description"]
                        if len(desc) > 150:
                            desc = desc[:150] + "..."
                        response_lines.append(f"   Description: {desc}")
                    response_lines.append("")

                return [TextContent(type="text", text="\n".join(response_lines))]

            except Exception as e:
                logger.exception(f"Error recommending devices: {e}")
                return [
                    TextContent(
                        type="text", text=f"Error recommending devices: {str(e)}"
                    )
                ]

        elif name == "get_device_categories":
            # Initialize the recommender
            index_dir = os.path.join(Path.home(), "bitwig_browser_index")
            recommender = BitwigDeviceRecommender(persistent_dir=index_dir)

            try:
                # Check if index exists
                if recommender.indexer.get_device_count() == 0:
                    return [
                        TextContent(
                            type="text",
                            text="The device index has not been built yet. Please run bitwig-browser-index to build it.",
                        )
                    ]

                # Get stats including categories
                stats = recommender.indexer.get_collection_stats()

                # Format response
                response_lines = ["Available Device Categories:"]
                response_lines.append("")

                for category in stats.get("categories", []):
                    response_lines.append(f"- {category}")

                response_lines.append("")
                response_lines.append("Available Device Types:")
                response_lines.append("")

                for type_ in stats.get("types", []):
                    response_lines.append(f"- {type_}")

                response_lines.append("")
                response_lines.append("Available Creators:")
                response_lines.append("")

                for creator in stats.get("creators", []):
                    response_lines.append(f"- {creator}")

                return [TextContent(type="text", text="\n".join(response_lines))]

            except Exception as e:
                logger.exception(f"Error getting device categories: {e}")
                return [
                    TextContent(
                        type="text", text=f"Error getting device categories: {str(e)}"
                    )
                ]

        elif name == "search_device_index":
            device_name = arguments.get("device_name")
            if not device_name:
                raise ValueError("Missing required argument: device_name")

            # Initialize the recommender
            index_dir = os.path.join(Path.home(), "bitwig_browser_index")
            recommender = BitwigDeviceRecommender(persistent_dir=index_dir)

            try:
                # Check if index exists
                if recommender.indexer.get_device_count() == 0:
                    return [
                        TextContent(
                            type="text",
                            text="The device index has not been built yet. Please run bitwig-browser-index to build it.",
                        )
                    ]

                # Search for the exact device
                results = recommender.indexer.search_devices(
                    query=device_name, n_results=10
                )

                # Find an exact match if possible
                exact_match = None
                for result in results:
                    if result["name"].lower() == device_name.lower():
                        exact_match = result
                        break

                if not exact_match and results:
                    # Use the closest match
                    exact_match = results[0]

                if exact_match:
                    # Format the device information
                    response_lines = [f"Device Information: {exact_match['name']}"]
                    response_lines.append("")
                    response_lines.append(f"Category: {exact_match['category']}")
                    response_lines.append(f"Type: {exact_match['type']}")
                    response_lines.append(f"Creator: {exact_match['creator']}")

                    if exact_match.get("tags"):
                        response_lines.append(f"Tags: {', '.join(exact_match['tags'])}")

                    if exact_match.get("description"):
                        response_lines.append("")
                        response_lines.append("Description:")
                        response_lines.append(exact_match["description"])

                    return [TextContent(type="text", text="\n".join(response_lines))]
                else:
                    return [
                        TextContent(
                            type="text",
                            text=f"No device found with name '{device_name}'",
                        )
                    ]

            except Exception as e:
                logger.exception(f"Error getting device info: {e}")
                return [
                    TextContent(
                        type="text", text=f"Error getting device info: {str(e)}"
                    )
                ]

        else:
            raise ValueError(f"Unknown tool: {name}")

    except Exception as e:
        logger.exception(f"Error executing tool {name}: {e}")
        return [TextContent(type="text", text=f"Error: {str(e)}")]
