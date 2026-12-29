"""
Bitwig OSC Client

Handles communication with Bitwig Studio via OSC
"""

import logging
import socket
from typing import Any, Dict, List, Optional, Tuple

from pythonosc import udp_client

from .exceptions import (
    ConnectionError,
    InvalidParameterError,
)

logger = logging.getLogger(__name__)


def _bank_symbol(direction: str) -> str:
    """The OSC suffix for stepping a bank forward ("+") or back ("-")"""
    if direction not in ["next", "previous"]:
        raise InvalidParameterError(
            "direction", direction, "must be either 'next' or 'previous'"
        )
    return "+" if direction == "next" else "-"


# Default OSC settings (matching Bitwig/git-moss defaults)
DEFAULT_BITWIG_IP = "127.0.0.1"
DEFAULT_SEND_PORT = 8000  # Port Bitwig listens on


class BitwigOSCClient:
    """Client for sending OSC messages to Bitwig Studio"""

    def __init__(self, ip: str = DEFAULT_BITWIG_IP, port: int = DEFAULT_SEND_PORT):
        """Initialize the OSC client

        Args:
            ip: The IP address of the Bitwig instance
            port: The port Bitwig is listening on for OSC messages

        Raises:
            ConnectionError: If unable to create the UDP client
        """
        try:
            self.ip = ip
            self.port = port
            self.client = udp_client.SimpleUDPClient(ip, port)
            self.addr_log: List[str] = []  # Log of sent addresses for verification
        except socket.error as e:
            raise ConnectionError(details=f"Failed to create UDP client: {e}")
        except Exception as e:
            raise ConnectionError(details=str(e))

    def send(self, address: str, value: Any) -> None:
        """Send an OSC message to Bitwig

        Args:
            address: The OSC address to send to
            value: The value to send

        Raises:
            ConnectionError: If unable to send the message
        """
        try:
            logger.debug(f"Sending: {address} = {value}")
            self.client.send_message(address, value)
            self.addr_log.append(address)
        except socket.error as e:
            raise ConnectionError(details=f"Failed to send message to {address}: {e}")
        except Exception as e:
            raise ConnectionError(details=f"Error sending message to {address}: {e}")

    def get_sent_addresses(self) -> List[str]:
        """Get list of addresses that were sent

        Returns:
            List of OSC addresses that have been sent
        """
        return self.addr_log

    def refresh(self) -> None:
        """Request a refresh of all values from Bitwig

        Raises:
            ConnectionError: If unable to send the refresh command
        """
        self.send("/refresh", 1)

    def toggle_track_bank(self) -> None:
        """Switch the track bank between the effect tracks and the others

        The switch is global: every /track/ address follows it.
        """
        self.send("/track/toggleBank", None)

    # Actions and project
    def run_action(self, slot: int) -> None:
        """Fire one of the action slots configured in DrivenByMoss

        DrivenByMoss runs Undo for a slot with no action mapped to it.

        Args:
            slot: Action slot number (1-20)

        Raises:
            InvalidParameterError: If slot is not an integer from 1 to 20
            ConnectionError: If unable to send the command
        """
        if not isinstance(slot, int) or not 1 <= slot <= 20:
            raise InvalidParameterError("slot", slot, "must be an integer from 1 to 20")
        self.send(f"/action/{slot}", 1)

    def set_audio_engine(self, active: bool) -> None:
        """Turn the current project's audio engine on or off

        Args:
            active: True to activate the engine

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/project/engine", 1 if active else 0)

    # Transport controls
    def play(self, state: Optional[bool] = None) -> None:
        """Control playback

        Args:
            state: True to play, False to stop, None to toggle

        Raises:
            ConnectionError: If unable to send the command
        """
        if state is None:
            self.send("/play", None)  # Toggle
        else:
            self.send("/play", 1 if state else 0)

    def stop(self) -> None:
        """Stop playback

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/stop", 1)

    def record(self) -> None:
        """Toggle arranger record

        DrivenByMoss ignores the value, so sending this while record is on turns
        it off. It does not start the transport.

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/record", 1)

    def repeat(self, state: Optional[bool] = None) -> None:
        """Control repeat/loop state

        Args:
            state: True to enable, False to disable, None to toggle

        Raises:
            ConnectionError: If unable to send the command
        """
        if state is None:
            self.send("/repeat", None)  # Toggle
        else:
            self.send("/repeat", 1 if state else 0)

    def set_tempo(self, bpm: float) -> None:
        """Set the tempo

        Args:
            bpm: Tempo in beats per minute (20-999)

        Raises:
            InvalidParameterError: If bpm is not a number
            ConnectionError: If unable to send the command
        """
        # Tempo range is effectively 20-999 in Bitwig
        if not isinstance(bpm, (int, float)):
            raise InvalidParameterError("bpm", bpm, "must be a number")

        # Give a wider range than Bitwig accepts to allow for clamping
        MAX_TEMPO = 999
        MIN_TEMPO = 20

        if bpm < MIN_TEMPO:
            logger.warning(f"Tempo {bpm} below minimum ({MIN_TEMPO}), clamping")
            bpm = MIN_TEMPO
        elif bpm > MAX_TEMPO:
            logger.warning(f"Tempo {bpm} above maximum ({MAX_TEMPO}), clamping")
            bpm = MAX_TEMPO

        self.send("/tempo/raw", float(bpm))

    # Track controls
    def set_track_volume(self, track_index: int, volume: float) -> None:
        """Set track volume

        Args:
            track_index: Track index (1-based)
            volume: Volume value (0-127; about 101 = 0 dB, 127 = +6 dB)

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        MAX_VALUE = 127
        MIN_VALUE = 0

        if not isinstance(volume, (int, float)):
            raise InvalidParameterError("volume", volume, "must be a number")

        if volume < MIN_VALUE:
            logger.warning(f"Volume {volume} below minimum ({MIN_VALUE}), clamping")
            volume = MIN_VALUE
        elif volume > MAX_VALUE:
            logger.warning(f"Volume {volume} above maximum ({MAX_VALUE}), clamping")
            volume = MAX_VALUE

        self.send(f"/track/{track_index}/volume", float(volume))

    def set_track_send_volume(
        self, track_index: int, send_index: int, volume: float
    ) -> None:
        """Set track send volume

        Args:
            track_index: Track index (1-based)
            send_index: Send index (1-based)
            volume: Send volume value (0-127; 127 = 0 dB (maximum), about 101 = -6 dB)

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        if not isinstance(send_index, int):
            raise InvalidParameterError("send_index", send_index, "must be an integer")

        if send_index < 1:
            raise InvalidParameterError(
                "send_index", send_index, "must be at least 1 (1-based indexing)"
            )

        MAX_VALUE = 127
        MIN_VALUE = 0

        if not isinstance(volume, (int, float)):
            raise InvalidParameterError("volume", volume, "must be a number")

        if volume < MIN_VALUE:
            logger.warning(f"Volume {volume} below minimum ({MIN_VALUE}), clamping")
            volume = MIN_VALUE
        elif volume > MAX_VALUE:
            logger.warning(f"Volume {volume} above maximum ({MAX_VALUE}), clamping")
            volume = MAX_VALUE

        self.send(f"/track/{track_index}/send/{send_index}/volume", float(volume))

    def toggle_track_send_enabled(self, track_index: int, send_index: int) -> None:
        """Flip a track send between enabled and disabled

        DrivenByMoss has no way to set the state: it toggles on 1 and ignores 0.

        Args:
            track_index: Track index (1-based)
            send_index: Send index (1-based)

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        if not isinstance(send_index, int):
            raise InvalidParameterError("send_index", send_index, "must be an integer")

        if send_index < 1:
            raise InvalidParameterError(
                "send_index", send_index, "must be at least 1 (1-based indexing)"
            )

        self.send(f"/track/{track_index}/send/{send_index}/activated", 1)

    def set_track_pan(self, track_index: int, pan: float) -> None:
        """Set track pan

        Args:
            track_index: Track index (1-based)
            pan: Pan value (0-127, where 64 is center)

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        MAX_VALUE = 127
        MIN_VALUE = 0

        if not isinstance(pan, (int, float)):
            raise InvalidParameterError("pan", pan, "must be a number")

        if pan < MIN_VALUE:
            logger.warning(
                f"Pan {pan} below minimum ({MIN_VALUE}), clamping to left extreme"
            )
            pan = MIN_VALUE
        elif pan > MAX_VALUE:
            logger.warning(
                f"Pan {pan} above maximum ({MAX_VALUE}), clamping to right extreme"
            )
            pan = MAX_VALUE

        self.send(f"/track/{track_index}/pan", float(pan))

    def toggle_track_mute(self, track_index: int) -> None:
        """Toggle track mute state

        Args:
            track_index: Track index (1-based)

        Raises:
            InvalidParameterError: If track_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        self.send(f"/track/{track_index}/mute", None)

    def set_track_mute(self, track_index: int, mute: bool) -> None:
        """Set track mute state

        Args:
            track_index: Track index (1-based)
            mute: True to mute, False to unmute

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        if not isinstance(mute, bool):
            raise InvalidParameterError("mute", mute, "must be a boolean")

        self.send(f"/track/{track_index}/mute", 1 if mute else 0)

    def set_track_record_arm(self, track_index: int, armed: bool) -> None:
        """Set track record arm state

        Args:
            track_index: Track index (1-based)
            armed: True to arm for recording, False to disarm

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        if not isinstance(armed, bool):
            raise InvalidParameterError("armed", armed, "must be a boolean")

        self.send(f"/track/{track_index}/recarm", 1 if armed else 0)

    def set_track_solo(self, track_index: int, solo: bool) -> None:
        """Set track solo state

        Args:
            track_index: Track index (1-based)
            solo: True to solo, False to disable solo

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        if not isinstance(solo, bool):
            raise InvalidParameterError("solo", solo, "must be a boolean")

        self.send(f"/track/{track_index}/solo", 1 if solo else 0)

    def add_track(self, track_type: str) -> None:
        """Add a new track to the project

        Note: Bitwig appends the new track to the end of the track list;
        there is no OSC-level control over insertion position.

        Args:
            track_type: Type of track to create ("instrument", "audio", or "effect")

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        valid_types = ("instrument", "audio", "effect")
        if not isinstance(track_type, str) or track_type.lower() not in valid_types:
            raise InvalidParameterError(
                "track_type", track_type, f"must be one of {valid_types}"
            )

        self.send(f"/track/add/{track_type.lower()}", 1)

    def select_master_track(self) -> None:
        """Select the master track

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/master/select", 1)

    def select_track(self, track_index: int) -> None:
        """Select a track by its index

        Args:
            track_index: Index of the track to select (1-based)

        Raises:
            InvalidParameterError: If track_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        self.send(f"/track/{track_index}/select", 1)

    def delete_track(self, track_index: int) -> None:
        """Delete a track by its index

        Args:
            track_index: Index of the track to delete (1-based)

        Raises:
            InvalidParameterError: If track_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        self.send(f"/track/{track_index}/remove", 1)

    def duplicate_track(self, track_index: int) -> None:
        """Duplicate a track by its index

        Args:
            track_index: Index of the track to duplicate (1-based)

        Raises:
            InvalidParameterError: If track_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        self.send(f"/track/{track_index}/duplicate", 1)

    def rename_track(self, track_index: int, name: str) -> None:
        """Rename a track

        Args:
            track_index: Index of the track to rename (1-based)
            name: New name for the track

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        if not isinstance(name, str) or not name.strip():
            raise InvalidParameterError("name", name, "must be a non-empty string")

        self.send(f"/track/{track_index}/name", name)

    # Clip launcher controls
    RECORD_QUANTIZATION_VALUES = ("off", "1/32", "1/16", "1/8", "1/4")
    POST_RECORDING_ACTIONS = (
        "off",
        "play_recorded",
        "record_next_free_slot",
        "stop",
        "return_to_arrangement",
        "return_to_previous_clip",
        "play_random",
    )
    LAUNCH_QUANTIZATION_VALUES = (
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

    def set_track_record_quantization(
        self, track_index: int, quantization: str
    ) -> None:
        """Set the record quantization for a track's MIDI input.

        Note: per the DrivenByMoss OSC reference, this is actually a single
        global Bitwig preference despite being addressed per-track; setting
        it via any track index changes it project-wide.

        Args:
            track_index: Track index (1-based)
            quantization: One of "off", "1/32", "1/16", "1/8", "1/4"

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(track_index, int):
            raise InvalidParameterError(
                "track_index", track_index, "must be an integer"
            )

        if track_index < 1:
            raise InvalidParameterError(
                "track_index", track_index, "must be at least 1 (1-based indexing)"
            )

        if (
            not isinstance(quantization, str)
            or quantization.lower() not in self.RECORD_QUANTIZATION_VALUES
        ):
            raise InvalidParameterError(
                "quantization",
                quantization,
                f"must be one of {self.RECORD_QUANTIZATION_VALUES}",
            )

        # Bitwig expects "OFF" uppercase but the fraction values as-is
        value = "OFF" if quantization.lower() == "off" else quantization
        self.send(f"/track/{track_index}/recordQuantization", value)

    def set_launcher_post_recording_action(self, action: str) -> None:
        """Set the action the clip launcher takes after recording a clip.

        Args:
            action: One of "off", "play_recorded", "record_next_free_slot",
                "stop", "return_to_arrangement", "return_to_previous_clip",
                "play_random"

        Raises:
            InvalidParameterError: If action is invalid
            ConnectionError: If unable to send the command
        """
        if action not in self.POST_RECORDING_ACTIONS:
            raise InvalidParameterError(
                "action", action, f"must be one of {self.POST_RECORDING_ACTIONS}"
            )

        self.send("/launcher/postRecordingAction", action)

    def set_launcher_default_quantization(self, quantization: str) -> None:
        """Set the default clip launcher (launch) quantization.

        Args:
            quantization: One of "none", "1", "2", "4", "8", "1/2", "1/4",
                "1/8", "1/16"

        Raises:
            InvalidParameterError: If quantization is invalid
            ConnectionError: If unable to send the command
        """
        if quantization not in self.LAUNCH_QUANTIZATION_VALUES:
            raise InvalidParameterError(
                "quantization",
                quantization,
                f"must be one of {self.LAUNCH_QUANTIZATION_VALUES}",
            )

        self.send("/launcher/defaultQuantization", quantization)

    # Device controls
    def set_device_parameter(self, param_index: int, value: float) -> None:
        """Set device parameter value

        Args:
            param_index: Parameter index (1-based)
            value: Parameter value (0-127)

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(param_index, int):
            raise InvalidParameterError(
                "param_index", param_index, "must be an integer"
            )

        if param_index < 1:
            raise InvalidParameterError(
                "param_index", param_index, "must be at least 1 (1-based indexing)"
            )

        if param_index > 8:
            raise InvalidParameterError("param_index", param_index, "must be at most 8")

        MAX_VALUE = 127
        MIN_VALUE = 0

        if not isinstance(value, (int, float)):
            raise InvalidParameterError("value", value, "must be a number")

        if value < MIN_VALUE:
            logger.warning(
                f"Parameter value {value} below minimum ({MIN_VALUE}), clamping"
            )
            value = MIN_VALUE
        elif value > MAX_VALUE:
            logger.warning(
                f"Parameter value {value} above maximum ({MAX_VALUE}), clamping"
            )
            value = MAX_VALUE

        self.send(f"/device/param/{param_index}/value", float(value))

    def toggle_device_bypass(self) -> None:
        """Toggle bypass state of the currently selected device

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/device/bypass", None)

    def select_device_sibling(self, sibling_index: int) -> None:
        """Select a sibling device (in the same chain as current device)

        Args:
            sibling_index: Index of the sibling device (1-8)

        Raises:
            InvalidParameterError: If sibling_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(sibling_index, int):
            raise InvalidParameterError(
                "sibling_index", sibling_index, "must be an integer"
            )

        if sibling_index < 1 or sibling_index > 8:
            raise InvalidParameterError(
                "sibling_index", sibling_index, "must be between 1 and 8"
            )

        self.send(f"/device/sibling/{sibling_index}/select", 1)

    def navigate_device(self, direction: str) -> None:
        """Navigate to next/previous device

        Args:
            direction: Navigation direction, either "next" or "previous"

        Raises:
            InvalidParameterError: If direction is invalid
            ConnectionError: If unable to send the command
        """
        if direction not in ["next", "previous"]:
            raise InvalidParameterError(
                "direction", direction, "must be either 'next' or 'previous'"
            )

        # Map to OSC command
        nav_symbol = "+" if direction == "next" else "-"
        self.send(f"/device/{nav_symbol}", None)

    def enter_device_layer(self, layer_index: int) -> None:
        """Enter a device layer/chain

        Args:
            layer_index: Index of the layer to enter (1-8)

        Raises:
            InvalidParameterError: If layer_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(layer_index, int):
            raise InvalidParameterError(
                "layer_index", layer_index, "must be an integer"
            )

        if layer_index < 1 or layer_index > 8:
            raise InvalidParameterError(
                "layer_index", layer_index, "must be between 1 and 8"
            )

        self.send(f"/device/layer/{layer_index}/enter", None)

    def exit_device_layer(self) -> None:
        """Exit current device layer (go to parent)

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/device/layer/parent", None)

    def toggle_device_window(self) -> None:
        """Toggle device window visibility

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/device/window", None)

    def select_device_by_index(self, device_index: int) -> None:
        """Select a device by its index

        Args:
            device_index: Index of the device to select (1-based)

        Raises:
            InvalidParameterError: If device_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(device_index, int):
            raise InvalidParameterError(
                "device_index", device_index, "must be an integer"
            )

        if device_index < 1:
            raise InvalidParameterError(
                "device_index", device_index, "must be at least 1 (1-based indexing)"
            )

        self.send(f"/device/select/{device_index}", 1)

    def remove_device(self) -> None:
        """Remove the selected device from its chain

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/device/remove", None)

    def add_eq(self) -> None:
        """Add an EQ as the last device on the selected track, even an empty one

        Used to give a track with no devices something for the browser to insert
        after. Bitwig sends no browser data until a device is selected.

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/eq/add", None)

    def duplicate_device(self) -> None:
        """Duplicate the selected device, placing the copy after it

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/device/duplicate", None)

    def select_device_page(self, page_index: int) -> None:
        """Select one of the parameter pages shown in the device bank

        Args:
            page_index: Page slot in the bank (1-8)

        Raises:
            InvalidParameterError: If page_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(page_index, int):
            raise InvalidParameterError("page_index", page_index, "must be an integer")

        if page_index < 1 or page_index > 8:
            raise InvalidParameterError(
                "page_index", page_index, "must be between 1 and 8"
            )

        self.send(f"/device/page/{page_index}/selected", 1)

    def page_device_parameter_bank(self, direction: str) -> None:
        """Move the parameter page bank to the next or previous set of 8 pages

        Args:
            direction: "next" or "previous"

        Raises:
            InvalidParameterError: If direction is invalid
            ConnectionError: If unable to send the command
        """
        self.send(f"/device/param/bank/page/{_bank_symbol(direction)}", None)

    def page_device_bank(self, direction: str) -> None:
        """Move the device bank to the next or previous page of devices

        Args:
            direction: "next" or "previous"

        Raises:
            InvalidParameterError: If direction is invalid
            ConnectionError: If unable to send the command
        """
        self.send(f"/device/bank/page/{_bank_symbol(direction)}", None)

    def reset_device_parameter(self, param_index: int) -> None:
        """Reset a device parameter to its default value

        Args:
            param_index: Parameter index (1-8)

        Raises:
            InvalidParameterError: If param_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(param_index, int):
            raise InvalidParameterError(
                "param_index", param_index, "must be an integer"
            )

        if param_index < 1 or param_index > 8:
            raise InvalidParameterError(
                "param_index", param_index, "must be between 1 and 8"
            )

        self.send(f"/device/param/{param_index}/reset", None)

    # Browser controls based on OSC documentation
    def browse_for_device(self, position: str = "after") -> None:
        """Activate browser to insert a device

        Args:
            position: Where to insert the device ("after" or "before" the selected device)

        Raises:
            InvalidParameterError: If position is invalid
            ConnectionError: If unable to send the command
        """
        if position not in ["after", "before"]:
            raise InvalidParameterError(
                "position", position, "must be either 'after' or 'before'"
            )

        if position == "after":
            self.send("/browser/device", None)
        else:
            self.send("/browser/device/before", None)

    def browse_for_preset(self) -> None:
        """Activate browser to browse for presets of currently selected device

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/browser/preset", None)

    def commit_browser_selection(self) -> None:
        """Commit the current selection in the browser

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/browser/commit", None)

    def cancel_browser(self) -> None:
        """Cancel the current browser session

        Raises:
            ConnectionError: If unable to send the command
        """
        self.send("/browser/cancel", None)

    def navigate_browser_tab(self, direction: str) -> None:
        """Navigate between browser tabs

        Args:
            direction: Direction to navigate ("+", "-")

        Raises:
            InvalidParameterError: If direction is invalid
            ConnectionError: If unable to send the command
        """
        if direction not in ["+", "-"]:
            raise InvalidParameterError(
                "direction", direction, "must be either '+' or '-'"
            )

        self.send(f"/browser/tab/{direction}", None)

    def navigate_browser_filter(self, filter_index: int, direction: str) -> None:
        """Navigate through filter options

        Args:
            filter_index: Index of the filter column (1-6)
            direction: Direction to navigate ("+", "-")

        Raises:
            InvalidParameterError: If parameters are invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(filter_index, int) or filter_index < 1 or filter_index > 6:
            raise InvalidParameterError(
                "filter_index", filter_index, "must be between 1 and 6"
            )

        if direction not in ["+", "-"]:
            raise InvalidParameterError(
                "direction", direction, "must be either '+' or '-'"
            )

        self.send(f"/browser/filter/{filter_index}/{direction}", None)

    def reset_browser_filter(self, filter_index: int) -> None:
        """Reset a browser filter

        Args:
            filter_index: Index of the filter column to reset (1-6)

        Raises:
            InvalidParameterError: If filter_index is invalid
            ConnectionError: If unable to send the command
        """
        if not isinstance(filter_index, int) or filter_index < 1 or filter_index > 6:
            raise InvalidParameterError(
                "filter_index", filter_index, "must be between 1 and 6"
            )

        self.send(f"/browser/filter/{filter_index}/reset", None)

    def navigate_browser_result(self, direction: str) -> None:
        """Navigate through browser results

        Args:
            direction: Direction to navigate ("+", "-")

        Raises:
            InvalidParameterError: If direction is invalid
            ConnectionError: If unable to send the command
        """
        if direction not in ["+", "-"]:
            raise InvalidParameterError(
                "direction", direction, "must be either '+' or '-'"
            )

        self.send(f"/browser/result/{direction}", None)

    def navigate_browser_result_page(self, direction: str) -> None:
        """Navigate through browser result pages (each page contains up to 16 results)

        Args:
            direction: Direction to navigate ("+", "-")

        Raises:
            InvalidParameterError: If direction is invalid
            ConnectionError: If unable to send the command
        """
        if direction not in ["+", "-"]:
            raise InvalidParameterError(
                "direction", direction, "must be either '+' or '-'"
            )

        # Page navigation addresses based on DrivenByMoss implementation
        self.send(f"/browser/result/page/{direction}", None)

    # Higher-level convenience methods for common tasks
    def insert_device_after_selected(self) -> None:
        """Open browser to insert a device after the currently selected one

        Raises:
            ConnectionError: If unable to send the command
        """
        self.browse_for_device("after")

    def insert_device_before_selected(self) -> None:
        """Open browser to insert a device before the currently selected one

        Raises:
            ConnectionError: If unable to send the command
        """
        self.browse_for_device("before")

    def browse_device_presets(self) -> None:
        """Open browser to browse presets for the currently selected device

        Raises:
            ConnectionError: If unable to send the command
        """
        self.browse_for_preset()

    def select_next_browser_tab(self) -> None:
        """Select the next browser tab

        Raises:
            ConnectionError: If unable to send the command
        """
        self.navigate_browser_tab("+")

    def select_previous_browser_tab(self) -> None:
        """Select the previous browser tab

        Raises:
            ConnectionError: If unable to send the command
        """
        self.navigate_browser_tab("-")

    def select_next_filter_option(self, filter_index: int) -> None:
        """Select the next option in a filter column

        Args:
            filter_index: Index of the filter column (1-6)

        Raises:
            InvalidParameterError: If filter_index is invalid
            ConnectionError: If unable to send the command
        """
        self.navigate_browser_filter(filter_index, "+")

    def select_previous_filter_option(self, filter_index: int) -> None:
        """Select the previous option in a filter column

        Args:
            filter_index: Index of the filter column (1-6)

        Raises:
            InvalidParameterError: If filter_index is invalid
            ConnectionError: If unable to send the command
        """
        self.navigate_browser_filter(filter_index, "-")

    def select_next_browser_result(self) -> None:
        """Select the next result in the browser

        Raises:
            ConnectionError: If unable to send the command
        """
        self.navigate_browser_result("+")

    def select_previous_browser_result(self) -> None:
        """Select the previous result in the browser

        Raises:
            ConnectionError: If unable to send the command
        """
        self.navigate_browser_result("-")

    def select_next_browser_result_page(self) -> None:
        """Navigate to the next page of browser results (up to 16 results per page)

        Raises:
            ConnectionError: If unable to send the command
        """
        self.navigate_browser_result_page("+")

    def select_previous_browser_result_page(self) -> None:
        """Navigate to the previous page of browser results (up to 16 results per page)

        Raises:
            ConnectionError: If unable to send the command
        """
        self.navigate_browser_result_page("-")

    # Workflow helper methods
    def browse_and_insert_device(
        self,
        num_tabs: int = 0,
        num_filters: Optional[List[Tuple[int, int]]] = None,
        num_results: int = 0,
    ) -> None:
        """Browse and insert a device using navigation commands

        Args:
            num_tabs: Number of tab navigations (positive = forward, negative = backward)
            num_filters: List of filter navigations by column index (e.g., [(1, 2), (4, -1)])
                        Format: List of tuples (filter_index, num_navigations)
            num_results: Number of result navigations (positive = forward, negative = backward)

        Raises:
            ConnectionError: If unable to send commands
        """
        # Open device browser
        self.browse_for_device("after")

        # Navigate to desired tab
        for _ in range(abs(num_tabs)):
            direction = "+" if num_tabs >= 0 else "-"
            self.navigate_browser_tab(direction)

        # Apply filter selections
        if num_filters:
            for filter_index, num_navigations in num_filters:
                for _ in range(abs(num_navigations)):
                    direction = "+" if num_navigations >= 0 else "-"
                    self.navigate_browser_filter(filter_index, direction)

        # Navigate to desired result
        for _ in range(abs(num_results)):
            direction = "+" if num_results >= 0 else "-"
            self.navigate_browser_result(direction)

        # Commit selection
        self.commit_browser_selection()

    def browse_and_load_preset(
        self, num_filters: Optional[List[Tuple[int, int]]] = None, num_results: int = 0
    ) -> None:
        """Browse and load a preset using navigation commands

        Args:
            num_filters: List of filter navigations by column index (e.g., [(1, 2), (4, -1)])
                        Format: List of tuples (filter_index, num_navigations)
            num_results: Number of result navigations (positive = forward, negative = backward)

        Raises:
            ConnectionError: If unable to send commands
        """
        # Open preset browser
        self.browse_for_preset()

        # Apply filter selections
        if num_filters:
            for filter_index, num_navigations in num_filters:
                for _ in range(abs(num_navigations)):
                    direction = "+" if num_navigations >= 0 else "-"
                    self.navigate_browser_filter(filter_index, direction)

        # Navigate to desired result
        for _ in range(abs(num_results)):
            direction = "+" if num_results >= 0 else "-"
            self.navigate_browser_result(direction)

        # Commit selection
        self.commit_browser_selection()

    def get_status(self) -> Dict[str, Any]:
        """Get client status information

        Returns:
            Dict with status information
        """
        return {
            "ip": self.ip,
            "port": self.port,
            "messages_sent": len(self.addr_log),
            "last_addresses": self.addr_log[-5:] if self.addr_log else [],
        }
