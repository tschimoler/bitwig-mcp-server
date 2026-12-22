"""
Bitwig MCP Tools

This module provides MCP tools for controlling Bitwig Studio.
"""

import asyncio
import logging
import math
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from mcp.types import TextContent, Tool

from bitwig_mcp_server.macos import bring_bitwig_to_front
from bitwig_mcp_server.mcp.resources import (
    _read_track_resource,
    _read_track_sends_resource,
    _read_tracks_resource,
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
_BANK_QUIET = 1.0
_BANK_QUIET_TIMEOUT = 15.0
_ECHO_TIMEOUT = 2.0  # An idle Bitwig reports a change well within this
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
    return [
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
                "activate its template track, then set its label, volume, sends and "
                "arm. Brings Bitwig to the front (macOS only). Reports anything "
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
            name="get_device_info",
            description="Get detailed information about a specific device",
            inputSchema={
                "type": "object",
                "properties": {
                    "device_name": {
                        "type": "string",
                        "description": "Name of the device to get information about",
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
            description="Enable or disable a track's send to a send channel",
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
            description="Set the pan of a track. Requires Bitwig Settings → Controllers → Takeover Mode = Immediate; in pickup modes Bitwig ignores the value.",
            inputSchema={
                "type": "object",
                "properties": {
                    "track_index": {
                        "type": "integer",
                        "description": "Track index (1-based)",
                    },
                    "pan": {
                        "type": "number",
                        "description": "Pan value (0-127, where 64 is center)",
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
            description="Select a track by index (needed before reading device resources for that track)",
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
            description="Delete a track from the project. This is destructive — it can only be undone via Bitwig's own undo (Ctrl+Z), not through this tool.",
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
            name="duplicate_track",
            description="Duplicate a track",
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
                "The result can't be confirmed yet."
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
                "The result can't be confirmed yet."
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
            name="device_browser_workflow",
            description="Complete workflow for browsing and inserting a device",
            inputSchema={
                "type": "object",
                "properties": {
                    "position": {
                        "type": "string",
                        "enum": ["after", "before"],
                        "description": "Position to insert device (before or after selected device)",
                        "default": "after",
                    },
                    "num_tab_navigations": {
                        "type": "integer",
                        "description": "Number of tab navigations (+ for next, - for previous)",
                        "default": 0,
                    },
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
    ]


# The last of a track's values in a /refresh: DrivenByMoss sends one track at a
# time (fields, sends, clips, then the rest of the fields) in bank order
_LAST_TRACK_FIELD = "recordQuantization"
_STRAGGLER_DELAY = 0.05  # For messages still being handled on other threads

# The least time between the first and second /refresh of a confirmation
_FLAG_RETRY_DELAY = 1.0
_VOLUME_PUSH_WAIT = 1.0  # A pushed volume change arrives well within this
_ENGINE_RETRY_DELAY = 2.0  # The audio engine takes longer to start


def _incomplete_note(controller: BitwigOSCController) -> str:
    """The note for a read that timed out, naming what Bitwig was still sending."""
    timeout = get_settings().refresh_timeout
    note = (
        f"\n\nNote: Bitwig was still sending updates after {timeout:g}s; "
        "this may be incomplete. Call again to re-check."
    )
    busy = controller.server.recent_addresses()
    if busy:
        listed = ", ".join(f"{address} ({count})" for address, count in busy)
        note += f" Still sending: {listed}"
    return note


async def _refresh_state(controller: BitwigOSCController) -> bool:
    """Ask Bitwig to resend its full state and wait for it to finish arriving.

    Returns False if Bitwig had not gone quiet before the wait timed out.
    """
    since = time.monotonic()
    controller.client.refresh()
    return await _wait_for_quiet(controller, since)


async def _wait_for_quiet(controller: BitwigOSCController, since: float) -> bool:
    return await asyncio.to_thread(
        controller.server.wait_for_quiet,
        since,
        timeout=get_settings().refresh_timeout,
    )


def _last_refreshed_track(
    controller: BitwigOSCController, since: float
) -> Optional[int]:
    """The last track to read, once a refresh has delivered all the tracks.

    That is the track before the first one reported as non-existent, or else the
    last one in the bank. None while tracks are still arriving.
    """
    server = controller.server
    bank_size = get_settings().track_bank_size
    for i in range(1, bank_size + 1):
        address = f"/track/{i}/exists"
        if server.received_since(address, since) and server.get_message(address) in (
            0,
            False,
        ):
            return i - 1
    if server.received_since(f"/track/{bank_size}/{_LAST_TRACK_FIELD}", since):
        return bank_size
    return None


async def _refresh_tracks(controller: BitwigOSCController) -> tuple[bool, int]:
    """Refresh and wait only until every existing track has arrived.

    Returns:
        Whether the data arrived in time, and the last track index to read. Slots
        past it may still hold values from before the refresh.
    """
    since = time.monotonic()
    controller.client.refresh()
    settled = await asyncio.to_thread(
        controller.server.wait_until,
        lambda: _last_refreshed_track(controller, since) is not None,
        get_settings().refresh_timeout,
    )
    if settled:
        await asyncio.to_thread(time.sleep, _STRAGGLER_DELAY)
    else:
        settled = await _wait_for_quiet(controller, since)
    last = _last_refreshed_track(controller, since)
    return settled, get_settings().track_bank_size if last is None else last


async def _refresh_track(controller: BitwigOSCController, track_index: int) -> bool:
    """Refresh and wait only until one track has arrived.

    Returns False if it did not arrive and Bitwig did not go quiet either.
    """
    if track_index > get_settings().track_bank_size:
        return await _refresh_state(controller)

    since = time.monotonic()
    controller.client.refresh()
    arrived = await asyncio.to_thread(
        controller.server.wait_for_address,
        f"/track/{track_index}/{_LAST_TRACK_FIELD}",
        since,
        get_settings().refresh_timeout,
    )
    if arrived:
        await asyncio.to_thread(time.sleep, _STRAGGLER_DELAY)
        return True
    return await _wait_for_quiet(controller, since)


async def _confirm_value(
    controller: BitwigOSCController,
    address: str,
    predicate: Callable[[Any], bool],
    refreshed_address: str,
    retry_delay: float,
    timeout: Optional[float] = None,
) -> bool:
    """Wait up to `timeout` (default confirm_timeout) for an address to satisfy a predicate.

    Bitwig does not always push a change by itself, so ask with /refresh. Each
    refresh floods for seconds and delays the updates queued behind it, so send
    one, and a second only if the first was answered without the new value.

    Args:
        refreshed_address: Arrives once a refresh has delivered `address`
        retry_delay: The least time between the two refreshes

    A cached value that already matches confirms at once, without hearing from
    Bitwig (e.g. disarming a track last seen as not armed).
    """
    server = controller.server

    def matches() -> bool:
        return predicate(server.get_message(address))

    deadline = time.monotonic() + (timeout or get_settings().confirm_timeout)

    async def wait(condition: Callable[[], bool], until: float) -> None:
        timeout = max(0.0, min(until, deadline) - time.monotonic())
        await asyncio.to_thread(server.wait_until, condition, timeout)

    if matches():
        return True

    since = time.monotonic()
    controller.client.refresh()
    await wait(
        lambda: matches() or server.received_since(refreshed_address, since), deadline
    )
    if not matches():
        # The refresh may have been answered before Bitwig applied the change
        await wait(matches, since + retry_delay)
        if not matches() and time.monotonic() < deadline:
            controller.client.refresh()
            await wait(matches, deadline)
    return matches()


async def _confirm_track_flag(
    controller: BitwigOSCController,
    track_index: int,
    flag: str,
    expected: bool,
    timeout: Optional[float] = None,
) -> bool:
    """Wait for Bitwig to report a track's on/off flag as the expected value."""
    return await _confirm_value(
        controller,
        f"/track/{track_index}/{flag}",
        lambda v: v is not None and bool(v) == expected,
        f"/track/{track_index}/{_LAST_TRACK_FIELD}",
        _FLAG_RETRY_DELAY,
        timeout,
    )


def _unconfirmed_text(track_index: int, command: str) -> str:
    timeout = get_settings().confirm_timeout
    return (
        f"Track {track_index} {command} sent, but Bitwig did not confirm within "
        f"{timeout:g}s. The track may be inactive (e.g. in a deactivated group) "
        "or Bitwig is lagging."
    )


def _on_fx_bank(controller: BitwigOSCController) -> bool:
    """Whether the track bank is on the effect tracks, as far as we can tell.

    A /refresh sends the track data before the flag, so effect tracks under
    /track/ count too.
    """
    server = controller.server
    return (
        server.fx_bank_active is True or server.get_message("/track/1/type") == "effect"
    )


async def _settle(controller: BitwigOSCController) -> None:
    """Wait until Bitwig has stopped sending."""
    server = controller.server
    await asyncio.to_thread(
        server.wait_until,
        lambda: time.monotonic() - server.last_state_change >= _BANK_QUIET,
        _BANK_QUIET_TIMEOUT,
    )


async def _refresh_fully(controller: BitwigOSCController) -> bool:
    """Ask for the full state and wait until Bitwig has finished sending it.

    Returns False if Bitwig was still sending when the wait timed out.
    """
    since = time.monotonic()
    controller.client.refresh()
    return await asyncio.to_thread(
        controller.server.wait_for_quiet,
        since,
        quiet=_BANK_QUIET,
        timeout=_BANK_QUIET_TIMEOUT,
    )


async def _read_transport(
    controller: BitwigOSCController,
) -> Optional[tuple[bool, bool]]:
    """Ask Bitwig whether it is playing and whether record is on.

    Returns (playing, recording), or None if Bitwig did not report both. A cached
    value is not enough: it decides what to send, and /record is a toggle.
    """
    server = controller.server
    since = time.monotonic()
    controller.client.refresh()
    answered = await asyncio.to_thread(
        server.wait_until,
        lambda: server.received_since("/play", since)
        and server.received_since("/record", since),
        get_settings().refresh_timeout,
    )
    if not answered:
        return None
    return bool(server.get_message("/play")), bool(server.get_message("/record"))


async def _confirm_transport(
    controller: BitwigOSCController, address: str, expected: bool
) -> bool:
    """Wait for Bitwig to report /play or /record as the expected value."""
    return await _confirm_value(
        controller,
        address,
        lambda v: v is not None and bool(v) == expected,
        address,
        _FLAG_RETRY_DELAY,
    )


_NO_TRANSPORT_STATE = (
    "Bitwig did not report the transport state, so nothing was sent. "
    "Check that Bitwig is running with the DrivenByMoss OSC extension."
)


async def _transport_play(controller: BitwigOSCController) -> str:
    state = await _read_transport(controller)
    if state is None:
        return _NO_TRANSPORT_STATE
    playing, _ = state
    if playing:
        return "Transport is already playing"
    controller.client.play(True)
    if not await _confirm_transport(controller, "/play", True):
        return "Play sent, but Bitwig did not confirm that the transport is playing"
    return "Transport playing"


async def _transport_stop(controller: BitwigOSCController) -> str:
    state = await _read_transport(controller)
    if state is None:
        return _NO_TRANSPORT_STATE
    playing, recording = state
    if playing:
        # Not /stop, which rewinds to the start if the transport is not playing
        controller.client.play(False)
        if not await _confirm_transport(controller, "/play", False):
            return "Stop sent, but Bitwig did not confirm that the transport stopped"
    text = "Transport stopped" if playing else "Transport was not playing"
    if recording:
        text += ". Record is still on, so playing again will record"
    return text


async def _transport_record(controller: BitwigOSCController) -> str:
    state = await _read_transport(controller)
    if state is None:
        return _NO_TRANSPORT_STATE
    playing, recording = state
    # Record first, so that nothing plays before it is on
    if not recording:
        controller.client.record()
    if not playing:
        controller.client.play(True)

    record_on = await _confirm_transport(controller, "/record", True)
    is_playing = await _confirm_transport(controller, "/play", True)
    if record_on and is_playing:
        return "Recording: record on, transport playing"
    record_text = "record on" if record_on else "Bitwig did not confirm record on"
    play_text = (
        "transport playing"
        if is_playing
        else "Bitwig did not confirm the transport playing"
    )
    return f"Recording not confirmed: {record_text}, {play_text}"


async def _switch_bank(controller: BitwigOSCController, to_fx: bool) -> bool:
    """Toggle the track bank and wait for Bitwig to report the new state.

    The flag arrives after the track data, so what was filed during the switch
    can't be trusted: callers must clear it and refresh.
    """
    server = controller.server

    async def reported() -> bool:
        return await asyncio.to_thread(
            server.wait_for_value,
            TRACK_BANK_ADDRESS,
            lambda v: v is not None and bool(v) == to_fx,
            _BANK_SWITCH_TIMEOUT,
        )

    await _settle(controller)
    # Forget the old flag so that only a new report confirms the switch
    server.received_messages.pop(TRACK_BANK_ADDRESS, None)
    controller.client.toggle_track_bank()
    confirmed = await reported()
    if not confirmed:
        # The report may have been lost; /refresh sends the flag again
        await _refresh_fully(controller)
        confirmed = await reported()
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
    return await _refresh_state(controller)


async def _leave_fx_bank(controller: BitwigOSCController) -> None:
    """Switch back to the instrument tracks and reload them.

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
    controller.server.clear_prefix("/track/")
    await _refresh_fully(controller)


@asynccontextmanager
async def fx_bank(controller: BitwigOSCController) -> AsyncIterator[bool]:
    """Point the track bank at the effect tracks, and switch back afterwards.

    Inside, the effect tracks are cached under /fxtrack/{n}/... while commands are
    still sent to /track/{n}/...

    Yields:
        False if Bitwig was still sending when the refresh wait timed out

    Raises:
        RuntimeError: If Bitwig doesn't confirm a switch
    """
    async with bank_lock:
        if _on_fx_bank(controller):
            controller.server.fx_bank_active = True
        elif not await _switch_bank(controller, to_fx=True):
            await _resync_tracks(controller)
            # The toggle may have worked and only the report got lost
            if _on_fx_bank(controller):
                controller.server.fx_bank_active = True
                await _leave_fx_bank(controller)
            raise RuntimeError("Bitwig did not confirm the switch to the FX tracks")

        try:
            controller.server.clear_prefix("/fxtrack/")
            yield await _refresh_fully(controller)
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
    for i in range(1, get_settings().track_bank_size + 1):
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
            if value is not None:
                lines.append(f"  {label}: {bool(value) if key == 'mute' else value}")
        tracks.append("\n".join(lines))
    if not tracks:
        return "No FX tracks found"
    return "FX Tracks:\n\n" + "\n\n".join(tracks)


async def _confirm_fx_value(
    controller: BitwigOSCController,
    fx_index: int,
    field: str,
    predicate: Callable[[Any], bool],
) -> bool:
    server = controller.server
    address = f"/fxtrack/{fx_index}/{field}"
    if await asyncio.to_thread(
        server.wait_for_value, address, predicate, _ECHO_TIMEOUT
    ):
        return True
    await _refresh_fully(controller)
    return predicate(server.get_message(address))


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
            controller.client.set_track_volume(fx_index, volume)
            # Bitwig reports whole numbers, and 127 at most
            confirmed = await _confirm_fx_value(
                controller,
                fx_index,
                "volume",
                lambda v: v is not None and abs(v - volume) < 1,
            )
        done = f"FX track {fx_index} volume set to {volume}"
    else:
        async with fx_bank(controller):
            _require_fx_track(controller, fx_index)
            muted = bool(controller.server.get_message(f"/fxtrack/{fx_index}/mute"))
            controller.client.toggle_track_mute(fx_index)
            confirmed = await _confirm_fx_value(
                controller,
                fx_index,
                "mute",
                lambda v: v is not None and bool(v) != muted,
            )
        done = f"FX track {fx_index} {'unmuted' if muted else 'muted'}"

    if confirmed:
        return done
    command = "volume" if name == "set_fx_track_volume" else "mute toggle"
    return (
        f"FX track {fx_index} {command} sent, but Bitwig did not confirm it. "
        "Check with list_fx_tracks."
    )


def _fader_value(name: str, value: Any) -> float:
    """Check a 0-127 OSC value and return the value to send.

    DrivenByMoss reads 128 as 127, so 128 is clamped to 127 rather than refused,
    to keep existing callers working. Anything above 128 or below 0 is refused.
    """
    if not isinstance(value, (int, float)) or value < 0 or value > 128:
        raise ValueError(f"Invalid {name}: must be between 0 and 127")
    return min(value, 127)


async def _write_level(
    controller: BitwigOSCController,
    address: str,
    write: Callable[[], None],
    expected: float,
    track_index: int,
) -> bool:
    """Send a level and wait for Bitwig to show the expected dB at `address`."""

    def shows_expected(text: Any) -> bool:
        try:
            return text is not None and parse_volume_str(text) == expected
        except ValueError:
            return False

    write()
    # Bitwig pushes level changes by itself. Refreshing straight away would queue
    # that update behind the refresh flood, so only refresh if it doesn't come.
    await asyncio.to_thread(
        controller.server.wait_until,
        lambda: shows_expected(controller.server.get_message(address)),
        _VOLUME_PUSH_WAIT,
    )
    return await _confirm_value(
        controller,
        address,
        shows_expected,
        f"/track/{track_index}/{_LAST_TRACK_FIELD}",
        _FLAG_RETRY_DELAY,
    )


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
        track_index,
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
        # Only finding the armed tracks needs fresh state
        settled, last = await _refresh_tracks(controller)
        indices = [
            i for i in range(1, last + 1) if exists(i) and get(f"/track/{i}/recarm")
        ]
        if not indices:
            text = "No armed tracks to check"
            return text if settled else text + _incomplete_note(controller)
    else:
        indices = list(dict.fromkeys(indices))
        # Just after connecting, the cache may not hold every track yet
        last = None
        if not all(exists(i) for i in indices):
            settled, last = await _refresh_tracks(controller)
        # A short read means the slots after it don't exist
        short = last is not None and last < get_settings().track_bank_size
        for i in indices:
            if (short and i > last) or not exists(i):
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
) -> str:
    """Activate or deactivate a track through Bitwig's own actions.

    Bitwig ignores these actions unless it is the frontmost app, and hidden
    (deactivated) tracks can't be selected, so they are shown for the duration.
    Pass show_hidden=False to leave the show/hide toggle alone.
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
    async with _action_lock:
        # Nothing is sent unless Bitwig is in front, so the toggle stays in step
        await bring_bitwig_to_front(verb)

        # A toggle: the finally block sends it again to hide the tracks
        if show_hidden:
            controller.client.run_action(_TOGGLE_DEACTIVATED_TRACKS_SLOT)
        try:
            await asyncio.sleep(settings.show_tracks_delay)
            controller.client.select_track(track_index)
            await asyncio.sleep(settings.select_track_delay)

            # Selecting a missing track does nothing, so the action would hit
            # whichever track was selected before
            if not exists():
                await _refresh_track(controller, track_index)
                if not exists():
                    raise ValueError(f"Track {track_index} not found")
            # Read now: the index only means this track while all are showing
            track_name = get(f"/track/{track_index}/name")

            if not active:
                # Selecting can arm a track, and arm can't be cleared once it's
                # deactivated
                controller.client.set_track_record_arm(track_index, False)
                if not await _confirm_track_flag(
                    controller, track_index, "recarm", False
                ):
                    raise ValueError(
                        f"Bitwig didn't confirm that track {track_index} is disarmed, "
                        "so it wasn't deactivated"
                    )

            controller.client.run_action(_FOCUS_TRACK_HEADERS_SLOT)
            await asyncio.sleep(settings.focus_track_header_delay)
            controller.client.run_action(action_slot)
        finally:
            # Bitwig can drop an action sent right after the previous one
            try:
                await asyncio.sleep(settings.hide_tracks_delay)
            finally:
                if show_hidden:
                    controller.client.run_action(_TOGGLE_DEACTIVATED_TRACKS_SLOT)

    return (
        f'{verb} sent to track {track_index} ("{track_name}"). '
        "The server can't confirm whether a track is active yet (PRU-12); check Bitwig."
    )


async def _wait_for_first_track(controller: BitwigOSCController) -> bool:
    """Refresh and wait until track 1 has arrived and exists.

    Bitwig can still be loading tracks after it reports a new project, and only
    sends values that changed, so ask and then wait.
    """
    server = controller.server
    since = time.monotonic()
    controller.client.refresh()
    arrived = await asyncio.to_thread(
        server.wait_until,
        lambda: server.received_since(f"/track/1/{_LAST_TRACK_FIELD}", since)
        and bool(server.get_message("/track/1/exists")),
        get_settings().refresh_timeout,
    )
    if arrived:
        await asyncio.to_thread(time.sleep, _STRAGGLER_DELAY)
    return arrived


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
        await _refresh_state(controller)
        old = server.get_message("/project/name")
    # A late reply to an earlier /refresh would look like the new project's name
    await _settle(controller)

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
    named_at = server.received_at.get("/project/name", since)

    # The name can arrive first, with the old project's engine state still cached
    await asyncio.to_thread(server.wait_for_quiet, since)
    name = server.get_message("/project/name")
    if not server.received_since("/project/engine", named_at):
        # Bitwig only sends changes, so an unchanged engine state has to be asked for
        refreshed = time.monotonic()
        controller.client.refresh()
        await asyncio.to_thread(
            server.wait_for_address,
            "/project/engine",
            refreshed,
            settings.refresh_timeout,
        )
        await _wait_for_quiet(controller, refreshed)

    engine_on = bool(server.get_message("/project/engine"))
    if not engine_on:
        sent = time.monotonic()
        if engine_slot:
            controller.client.run_action(engine_slot)
        else:
            controller.client.set_audio_engine(True)
        # Only a value newer than the action says whether it worked
        engine_on = await asyncio.to_thread(
            server.wait_until,
            lambda: server.received_since("/project/engine", sent)
            and bool(server.get_message("/project/engine")),
            timeout,
        )
        if not engine_on:
            # Bitwig does not always push a change by itself
            refreshed = time.monotonic()
            controller.client.refresh()
            await asyncio.to_thread(
                server.wait_for_address,
                "/project/engine",
                refreshed,
                settings.refresh_timeout,
            )
            engine_on = bool(server.get_message("/project/engine"))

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
    settled, last = await _refresh_tracks(controller)
    names = _track_names(controller, last)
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
        # A track's sends can arrive after the rest of it
        await _refresh_fully(controller)
    found = names()
    if fx_name not in found:
        seen = ", ".join(f'"{name}"' for name in found if name) or "none"
        raise ValueError(f'no send to "{fx_name}" (sends seen: {seen})')
    return found.index(fx_name) + 1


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

    if not await _write_level(
        controller,
        f"{prefix}/volumeStr",
        lambda: controller.client.set_track_send_volume(track_index, send, value),
        expected,
        track_index,
    ):
        reported = controller.server.get_message(f"{prefix}/volumeStr")
        problem = (
            f"{fx_name} send level not confirmed: asked for {format_db(db)} dB, "
            f"Bitwig last reported {reported}"
        )
        return f"{fx_name} level unconfirmed", [problem]

    # Enabling is a toggle in DrivenByMoss, and changing the level of a disabled
    # send already enables it, so only toggle if a fresh read shows it still off
    await _refresh_fully(controller)
    if not controller.server.get_message(f"{prefix}/activated"):
        controller.client.set_track_send_enabled(track_index, send, True)
        if not await _confirm_value(
            controller,
            f"{prefix}/activated",
            bool,
            f"/track/{track_index}/{_LAST_TRACK_FIELD}",
            _FLAG_RETRY_DELAY,
        ):
            problem = f"Bitwig didn't confirm the {fx_name} send is enabled"
            return f"{fx_name} {format_db(expected)} dB", [problem]
    return f"{fx_name} {format_db(expected)} dB", []


async def _confirm_active(controller: BitwigOSCController, track_index: int) -> bool:
    # A retry delay as long as the timeout means only one /refresh
    return await _confirm_value(
        controller,
        f"/track/{track_index}/activated",
        bool,
        f"/track/{track_index}/{_LAST_TRACK_FIELD}",
        _ACTIVATE_CONFIRM_TIMEOUT,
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
    # An active track must not reach the retry: it would look like proof of showing
    if get(address):
        return True

    await _set_track_active(controller, arguments, active=True)
    if await _confirm_active(controller, track_index):
        return True

    await asyncio.sleep(_ACTIVATE_RETRY_DELAY)
    await _settle(controller)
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
        await _settle(controller)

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


async def _rename_applied(
    controller: BitwigOSCController, applied: "_AppliedTrack", label: str
) -> None:
    """Rename a recipe's track and note the name Bitwig shows for it."""
    address = f"/track/{applied.index}/name"
    controller.client.rename_track(applied.index, label)
    if not await _confirm_value(
        controller,
        address,
        lambda v: v is not None and _plain_name(v) == _plain_name(label),
        f"/track/{applied.index}/{_LAST_TRACK_FIELD}",
        _FLAG_RETRY_DELAY,
    ):
        applied.problems.append(f'Bitwig didn\'t confirm the rename to "{label}"')
        return

    applied.name = str(controller.server.get_message(address))
    shown = "" if applied.name == label else f' to "{applied.name}"'
    applied.done.append(f'renamed from "{applied.recipe.track}"{shown}')


async def _apply_track(
    controller: BitwigOSCController, recipe: ResolvedRecipe
) -> _AppliedTrack:
    """Activate a recipe's track and set its volume, sends and label, but not arm.

    A step that fails is noted on the result and the later steps still run.

    Raises:
        ValueError, RuntimeError: If the track can't be found or activated
    """
    index = await _find_track(controller, recipe.track)
    # Bitwig can drop the toggle that shows hidden tracks while it is still sending
    await _settle(controller)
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
    await _settle(controller)

    if recipe.volume_db is not None:
        try:
            value = db_to_value(recipe.volume_db)
            expected = load_volume_table()[value]
            if await _write_level(
                controller,
                f"/track/{index}/volumeStr",
                lambda: controller.client.set_track_volume(index, value),
                expected,
                index,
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

    for fx_name, db in recipe.sends.items():
        try:
            done, problems = await _apply_send(controller, index, fx_name, db)
            applied.done.append(f"send {done}")
            applied.problems.extend(problems)
        except Exception as e:
            applied.problems.append(f"send to {fx_name}: {e}")

    # Last, because a rename makes Bitwig resend the track's data, and that holds up
    # the reports the steps above wait for
    if recipe.label is not None:
        try:
            await _rename_applied(controller, applied, recipe.label)
        except Exception as e:
            applied.problems.append(f"rename: {e}")

    return applied


async def _arm_track(controller: BitwigOSCController, applied: _AppliedTrack) -> None:
    try:
        controller.client.set_track_record_arm(applied.index, True)
        armed = await _confirm_track_flag(
            controller,
            applied.index,
            "recarm",
            True,
            get_settings().arm_confirm_timeout,
        )
        if not armed:
            # Bitwig can report arm late, so look once more before calling it failed
            await _refresh_fully(controller)
            armed = bool(
                controller.server.get_message(f"/track/{applied.index}/recarm")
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
    await _settle(controller)
    controller.client.run_action(_GLOBAL_ARM_OFF_SLOT)
    await _settle(controller)
    # Read the arm states afresh, so a stale "armed" can't confirm the arming below
    await _refresh_fully(controller)
    get = controller.server.get_message
    armed = [
        f'{i} "{get(f"/track/{i}/name")}"'
        for i in range(1, get_settings().track_bank_size + 1)
        if get(f"/track/{i}/exists") not in (0, False) and get(f"/track/{i}/recarm")
    ]
    if armed:
        return [f"still armed after Global Arm Off: {', '.join(armed)}"]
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
        await _refresh_fully(controller)
        engine_on = bool(controller.server.get_message("/project/engine"))
        if not engine_on:
            # A value, not an action, so it works with Bitwig in the background
            controller.client.set_audio_engine(True)
            engine_on = await _confirm_value(
                controller,
                "/project/engine",
                bool,
                "/project/engine",
                _ENGINE_RETRY_DELAY,
            )

        missing = wanted
        if engine_on:
            _, last = await _refresh_tracks(controller)
            missing = wanted - set(_track_names(controller, last).values())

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

            controller.client.set_track_send_enabled(track_index, send_index, enabled)
            state = "enabled" if enabled else "disabled"
            return [
                TextContent(
                    type="text", text=f"Track {track_index} send {send_index} {state}"
                )
            ]

        elif name == "set_track_pan":
            track_index = arguments.get("track_index")
            pan = arguments.get("pan")

            if track_index is None or pan is None:
                raise ValueError("Missing required arguments: track_index, pan")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            pan = _fader_value("pan", pan)

            controller.client.set_track_pan(track_index, pan)
            return [
                TextContent(type="text", text=f"Track {track_index} pan set to {pan}")
            ]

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

            controller.client.set_track_record_arm(track_index, armed)
            state = "armed" if armed else "disarmed"
            if await _confirm_track_flag(controller, track_index, "recarm", armed):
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

            controller.client.set_track_solo(track_index, solo)
            state = "enabled" if solo else "disabled"
            if await _confirm_track_flag(controller, track_index, "solo", solo):
                text = f"Track {track_index} solo {state}"
            else:
                text = _unconfirmed_text(track_index, f"solo {state}")
            return [TextContent(type="text", text=text)]

        elif name == "list_tracks":
            settled, last = await _refresh_tracks(controller)
            text = _read_tracks_resource(controller, bank_size=last)
            if not settled:
                text += _incomplete_note(controller)
            return [TextContent(type="text", text=text)]

        elif name == "get_track_info":
            track_index = arguments.get("track_index")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            settled = await _refresh_track(controller, track_index)
            info = _read_track_resource(controller, track_index)
            sends = _read_track_sends_resource(controller, track_index)
            text = f"{info}\n\n{sends}"
            if not settled:
                text += _incomplete_note(controller)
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

            controller.client.select_track(track_index)
            return [TextContent(type="text", text=f"Track {track_index} selected")]

        elif name == "delete_track":
            track_index = arguments.get("track_index")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            controller.client.delete_track(track_index)
            return [TextContent(type="text", text=f"Track {track_index} deleted")]

        elif name == "duplicate_track":
            track_index = arguments.get("track_index")

            if track_index is None:
                raise ValueError("Missing required argument: track_index")

            if not isinstance(track_index, int) or track_index < 1:
                raise ValueError("Invalid track_index: must be a positive integer")

            controller.client.duplicate_track(track_index)
            return [TextContent(type="text", text=f"Track {track_index} duplicated")]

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
                controller, arguments, active=name == "activate_track"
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

            controller.client.add_track(track_type)
            return [TextContent(type="text", text=f"Added {track_type} track")]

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

            controller.client.set_device_parameter(param_index, value)
            return [
                TextContent(
                    type="text", text=f"Device parameter {param_index} set to {value}"
                )
            ]

        elif name == "toggle_device_bypass":
            controller.client.toggle_device_bypass()
            return [TextContent(type="text", text="Device bypass toggled")]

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

            controller.client.select_device_sibling(sibling_index)
            return [
                TextContent(
                    type="text", text=f"Selected sibling device {sibling_index}"
                )
            ]

        elif name == "navigate_device":
            direction = arguments.get("direction")

            if direction is None:
                raise ValueError("Missing required argument: direction")

            if direction not in ["next", "previous"]:
                raise ValueError("Invalid direction: must be 'next' or 'previous'")

            controller.client.navigate_device(direction)
            return [TextContent(type="text", text=f"Navigated to {direction} device")]

        elif name == "enter_device_layer":
            layer_index = arguments.get("layer_index")

            if layer_index is None:
                raise ValueError("Missing required argument: layer_index")

            if not isinstance(layer_index, int) or layer_index < 1 or layer_index > 8:
                raise ValueError("Invalid layer_index: must be between 1 and 8")

            controller.client.enter_device_layer(layer_index)
            return [
                TextContent(type="text", text=f"Entered device layer {layer_index}")
            ]

        elif name == "exit_device_layer":
            controller.client.exit_device_layer()
            return [TextContent(type="text", text="Exited device layer")]

        elif name == "toggle_device_window":
            controller.client.toggle_device_window()
            return [TextContent(type="text", text="Device window toggled")]

        # Browser tools
        elif name == "browse_insert_device":
            position = arguments.get("position", "after")

            if position not in ["after", "before"]:
                raise ValueError("Invalid position: must be 'after' or 'before'")

            controller.client.browse_for_device(position)
            return [
                TextContent(
                    type="text",
                    text=f"Browser opened to insert device {position} selected device",
                )
            ]

        elif name == "browse_device_presets":
            controller.client.browse_for_preset()
            return [
                TextContent(type="text", text="Browser opened to browse device presets")
            ]

        elif name == "commit_browser_selection":
            controller.client.commit_browser_selection()
            return [TextContent(type="text", text="Browser selection committed")]

        elif name == "cancel_browser":
            controller.client.cancel_browser()
            return [TextContent(type="text", text="Browser session canceled")]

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

        elif name == "device_browser_workflow":
            position = arguments.get("position", "after")
            num_tab_navigations = arguments.get("num_tab_navigations", 0)
            filter_navigations = arguments.get("filter_navigations", [])
            result_navigations = arguments.get("result_navigations", 0)

            # Validate parameters
            if position not in ["after", "before"]:
                raise ValueError("Invalid position: must be 'after' or 'before'")

            if not isinstance(num_tab_navigations, int):
                raise ValueError("Invalid num_tab_navigations: must be an integer")

            if not isinstance(result_navigations, int):
                raise ValueError("Invalid result_navigations: must be an integer")

            # Convert filter_navigations to the format required by browse_and_insert_device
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
            # Open device browser
            controller.client.browse_for_device(position)

            # Navigate through tabs
            for _ in range(abs(num_tab_navigations)):
                direction = "+" if num_tab_navigations >= 0 else "-"
                controller.client.navigate_browser_tab(direction)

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
                    type="text", text="Device browser workflow completed successfully"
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
            filter_options = {}
            if category:
                filter_options["category"] = category
            if type_filter:
                filter_options["type"] = type_filter
            if creator:
                filter_options["creator"] = creator

            # Use None if no filters
            if not filter_options:
                filter_options = None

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

        elif name == "get_device_info":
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
