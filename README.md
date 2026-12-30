# Bitwig MCP Server

[![Release](https://img.shields.io/github/v/release/jxstanford/bitwig-mcp-server)](https://img.shields.io/github/v/release/jxstanford/bitwig-mcp-server)
[![Build status](https://img.shields.io/github/actions/workflow/status/jxstanford/bitwig-mcp-server/main.yml?branch=main)](https://github.com/jxstanford/bitwig-mcp-server/actions/workflows/main.yml?query=branch%3Amain)
[![codecov](https://codecov.io/gh/jxstanford/bitwig-mcp-server/branch/main/graph/badge.svg)](https://codecov.io/gh/jxstanford/bitwig-mcp-server)
[![License](https://img.shields.io/github/license/jxstanford/bitwig-mcp-server)](https://img.shields.io/github/license/jxstanford/bitwig-mcp-server)

A Model Context Protocol (MCP) server for Bitwig Studio that allows Claude to control your DAW.

**Warning! This is a work in progress. Documentation and implementation may be out of sync, and
not all functionality may work as expected.**

## Features

- **AI-Powered Music Production**: Control Bitwig Studio with Claude via MCP
- **Transport Controls**: Play, stop, and set tempo
- **Mixer Controls**: Adjust volume, pan, and mute/unmute tracks
- **Device Controls**: Manipulate device parameters
- **Project Information**: Access track and device information
- **Templates and Prompts**: Pre-configured workflows for common tasks

## Installation

### Prerequisites

- [uv](https://docs.astral.sh/uv/) (it installs the project's Python 3.12 for you; no other Python toolchain is used)
- [Bitwig Studio](https://www.bitwig.com/) 5.2+
- [Driven by Moss](https://www.mossgrabers.de/Software/Bitwig/Bitwig.html#5.2) 5.2+
- [Claude Desktop](https://claude.ai/download) app with MCP support

### Install from GitHub

```bash
# Clone the repository
git clone https://github.com/jxstanford/bitwig-mcp-server.git
cd bitwig-mcp-server

# Install dependencies (creates .venv from uv.lock)
uv sync
```

## Usage

### 1. Configure Bitwig Studio

1. If necessary, add a virtual MIDI device for OSC
2. Follow Driven by Moss installation instructions for Bitwig 5.2+
3. Open or restart Bitwig Studio
4. Go to Settings > Controllers
5. Click "Add Controller" and select "Open Sound Control" and "OSC"
6. Configure the receive port (default: 8000) and send port (default: 9000)
7. Enable the controller
8. Set Settings > Controllers > Takeover Mode to **Immediate**. In pickup modes, Bitwig ignores the absolute values the server sends, so volume, pan, send and device-parameter commands have no effect. Arm, mute and other switch commands are not affected.

### 2. Run the Bitwig MCP Server

```bash
# Run the server with default settings
uv run python -m bitwig_mcp_server

# Or run with custom settings
uv run python -m bitwig_mcp_server --host 127.0.0.1 --send-port 8000 --receive-port 9000 --transport stdio --debug
```

### 3. Add to Claude Desktop

Add this entry under `mcpServers` in Claude Desktop's config file
(`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS):

```json
"bitwig-mcp": {
  "command": "/ABSOLUTE/PATH/TO/uv",
  "args": ["run", "--project", "/ABSOLUTE/PATH/TO/bitwig-mcp-server", "python", "-m", "bitwig_mcp_server"]
}
```

- `command`: the absolute path to `uv` (`which uv`). Claude Desktop does not load your shell's
  `PATH`, so a bare `uv` will not start.
- `--project`: the absolute path to this repository.
- `uv run` syncs the environment from `uv.lock` each time the server starts, so after a
  dependency change, fully quit and reopen Claude Desktop.

Then open Claude Desktop and select the Bitwig MCP Server from the MCP Servers dropdown.

## Available Tools

The Bitwig MCP Server provides the following tools:

### Transport Controls

- **transport_play**: Start playback
- **transport_stop**: Stop playback
- **transport_record**: Enable record and start the transport

All three report success only once Bitwig confirms it.

The server keeps a cache of what Bitwig pushes. It asks for a full `/refresh` when
it connects, and afterwards only for values it has never received. A write is
skipped if the cache already shows its result, and otherwise confirmed by the
pushed value within `BITWIG_MCP_CONFIRM_TIMEOUT` seconds (default 10).

- **set_tempo**: Set the tempo in beats per minute

### Track Controls

- **set_track_volume**: Set track volume in dB (`volume_db`, or `"-inf"` for silent) or as a raw fader value (`volume`, 0-127, about 101 = 0 dB, 127 = +6 dB); prefer `volume_db`
- **set_track_pan**: Set track pan (`pan`, -100 = full left, 0 = centre, +100 = full right)
- **set_track_mute**: Mute, unmute, or toggle mute state for a track
- **check_levels**: Report peak and average input levels (0-127 meter scale) on armed or
  chosen tracks
- **list_fx_tracks**: List the FX tracks with volume, pan, mute and VU
- **set_fx_track_volume**: Set an FX track's volume (0-127, about 101 = 0 dB, 127 = +6 dB)
- **toggle_fx_track_mute**: Mute or unmute an FX track

The FX tools temporarily switch DrivenByMoss's track bank and wait for Bitwig to
resend its state each way, so a call can take 15 seconds or more.

### Device Controls

- **set_device_parameter**: Set a device parameter value (0-127)
- **remove_device**: Remove the selected device, if its name matches `expected_name` (not undoable here)
- **duplicate_device**: Duplicate the selected device; the copy is marked in the reply
- **select_parameter_page**: Select a parameter page by name (paging the bank to find it) or by slot 1-8
- **reset_device_parameter**: Reset a parameter (1-8) of the selected device to Bitwig's default for it (not the device's values when inserted)
- **next_device_page** / **previous_device_page**: Page through devices in the chain, 8 at a time

### Project and Actions

- **new_project**: Open a new project from Bitwig's default template and turn its audio engine on
- **run_action**: Run a DrivenByMoss action slot (1-20)
- **activate_track** / **deactivate_track**: Activate or deactivate a track, including one
  hidden because it is deactivated (macOS only, result not confirmed). Bitwig must be a
  window on the same desktop as Claude, not in a full-screen space. `deactivate_track`
  disarms the track first

In DrivenByMoss's OSC settings, set Action 1 to Bitwig's "New project" action and
Action 2 to "Activate Engine for Project". In Bitwig, turn on "Use a template for new
projects". **A slot with no action mapped runs Undo**, so only slots listed in
`BITWIG_MCP_MAPPED_ACTION_SLOTS` (a JSON list, default 1-17) are run. Change the slot
numbers with `BITWIG_MCP_NEW_PROJECT_ACTION_SLOT` and
`BITWIG_MCP_ACTIVATE_ENGINE_ACTION_SLOT` (0 sends `/project/engine` instead).

`activate_track` and `deactivate_track` also need these actions: 5 Activate, 6
Deactivate, 16 Focus Track Header Area, and 17 the toggle that shows or hides
deactivated tracks. Start with deactivated tracks hidden, because slot 17 is a toggle.
Bitwig ignores these actions unless it is in front, so the tools bring it forward with
`osascript`; macOS may ask you to allow it to control Bitwig and System Events. **Keep
Bitwig as a window on the same desktop as Claude, not in a full-screen space.** If Bitwig
doesn't come to the front, nothing is sent. The app name (`BITWIG_MCP_BITWIG_APP_NAME`)
and the waits between steps (`BITWIG_MCP_BRING_TO_FRONT_DELAY`,
`BITWIG_MCP_SHOW_TRACKS_DELAY`, `BITWIG_MCP_SELECT_TRACK_DELAY`,
`BITWIG_MCP_FOCUS_TRACK_HEADER_DELAY`, `BITWIG_MCP_HIDE_TRACKS_DELAY`) can be changed.

### Recipes

- **list_recipes**: List the instrument and session recipes on this machine, or show why
  the file can't be loaded

A recipe says which template track an instrument lives on and what volume, pan, sends and
arm state to give it. A session is a named list of recipes. Each machine has one recipes
file, outside the repo. Copy the example and edit it to match your template:

```bash
mkdir -p ~/.config/bitwig-mcp
cp -n docs/recipes.example.yaml ~/.config/bitwig-mcp/recipes.yaml
```

Set `BITWIG_MCP_RECIPES_PATH` to use a different file. Volumes and sends are in dB
(volumes up to +6, sends up to 0, or `-inf`). Pan runs from -100 (hard left) to +100
(hard right), with 0 as centre.

- **apply_recipe** (`name`, `slot?`, `label?`): Activate the instrument's template track
  (found by name), then set its label, volume, pan, sends and arm
- **apply_session** (`name`, `new_project?`): Apply every recipe in a session, optionally
  in a new project, then disarm all tracks and arm those whose recipe says so

Both need the actions `activate_track` uses; `apply_session` also needs action 9 (Global
Arm Off). A recipe's pan is set only when it gives one (a centre pan is still sent); a track
whose recipe has no pan keeps its own. Running a recipe with a `label` renames the track, so
applying it again won't find the template name.

Activation is checked against Bitwig and retried once. A track that still isn't active
isn't armed.

With `new_project`, nothing is activated until the audio engine is on and the session's
tracks are listed (`BITWIG_MCP_PROJECT_READY_TIMEOUT`, 30 s), followed by a short wait
(`BITWIG_MCP_NEW_PROJECT_SETTLE_DELAY`, 3 s). Arm changes get longer to
confirm (`BITWIG_MCP_ARM_CONFIRM_TIMEOUT`, 10 s).

### Information

- **get_project_info**: Get information about the current Bitwig project
- **get_tracks_info**: Get information about all tracks in the project
- **get_track_info**: Get information about a specific track
- **get_device_parameters**: Get information about the selected device parameters

### Eventide H9

These tools talk to the H9 over MIDI and work without Bitwig. The pedal is on port 5 of the MOTU micro lite (DIN).
`BITWIG_MCP_H9_MIDI_PORT` is the part of the port name to match (default `Port 5`), and
`BITWIG_MCP_H9_POLL_INTERVAL` is how often the current preset is read, in seconds (default 2; 0 turns polling off).

- **h9_status**: The current preset, its algorithm, and the ten knobs by name
- **h9_list_presets**: The 99 stored presets with their algorithms. The list is saved in `~/.config/bitwig-mcp/h9-presets.json`, so only the first call (or `refresh=true`) reads it from the pedal. That read takes about 40 s over DIN, and the pedal answers nothing else meanwhile, so don't run it during a performance
- **h9_select_preset**: Load a preset by number, or by name once the list is loaded, then confirm it from the pedal. Selecting by number works without the list, but then the unsaved-edit check is skipped
- **h9_set_parameter**: Set a knob by name. Knobs with no known scale take `unit="percent"` or `unit="raw"`. The reply confirms the stored value reads back; it doesn't check the audio

Writes to the sound are at least `BITWIG_MCP_H9_WRITE_GAP` seconds apart (default 1 s). A write asked for sooner waits.
`BITWIG_MCP_H9_PRESETS_TIMEOUT` (default 75 s) is how long the preset list may take.

If `h9_list_presets` comes back empty, quit H9 Control and power-cycle the pedal, then try again. H9 Control leaves the
pedal sending its own messages, which the server ignores.

Bitwig must not also send SysEx to the H9's port (for example an H9 controller script), or the pedal's replies can
interleave. H9 Control can stay open, but its knob display won't refresh after the server changes a knob.

## Available Resources

- **bitwig://project/info**: Project information
- **bitwig://transport**: Transport state
- **bitwig://tracks**: All tracks in the project
- **bitwig://track/{index}**: Specific track information
- **bitwig://devices**: Active devices
- **bitwig://device/parameters**: Parameters for the selected device

## Example Prompts

- **setup_mixing_session**: Set up a new mixing session with default settings
- **create_track_template**: Create a track template with specific devices and settings
- **optimize_track_settings**: Get recommendations for optimizing track settings

## Configuration

The server can be configured through:

1. Environment variables or `.env` file
2. Command line arguments
3. Settings in `bitwig_mcp_server/settings.py`

### Command Line Arguments

```bash
uv run python -m bitwig_mcp_server --help
```

## Development

### Environment Setup

```bash
# Install dev dependencies
uv sync

# Install pre-commit hooks
uv run pre-commit install
```

uv is the only Python toolchain for this project. `.python-version` pins Python 3.12, so
`uv sync` builds `.venv` on uv's own Python. Run every tool through `uv run`
(`uv run pytest`, `uv run mypy`, `uv run python -m bitwig_mcp_server`), not through a
conda env or `pip`. To rebuild a `.venv` made by another interpreter:

```bash
rm -rf .venv && uv sync
```

### Running Tests

```bash
# Run unit tests (no Bitwig required)
make test

# Run all tests including Bitwig integration tests
# (requires Bitwig Studio running with OSC enabled)
make test-all
```

### Code Quality

```bash
# Run code quality checks
make check
```

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

## License

This project is licensed under the MIT License - see the LICENSE file for details.

## Acknowledgements

Thanks to Jürgen Moßgraber for publishing the [Driven by Moss](https://www.mossgrabers.de/Software/Bitwig/Bitwig.html#5.2) package. This package leverages that package to interact
with Bitwig.
