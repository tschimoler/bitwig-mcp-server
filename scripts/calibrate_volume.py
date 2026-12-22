"""Record the dB text Bitwig shows for every OSC fader or send value.

Needs Bitwig running with DrivenByMoss OSC, Takeover Mode = Immediate, and nothing
else listening on the OSC receive port. Run it on a throwaway project: it moves the
fader (or send) of the chosen track, then puts it back.

    uv run python scripts/calibrate_volume.py [--track 1] [--send 2]
"""

import argparse
import json
import plistlib
import time
from pathlib import Path

from bitwig_mcp_server.osc.controller import BitwigOSCController
from bitwig_mcp_server.utils.volume import parse_volume_str, table_path

RESOLUTION = 128
BITWIG_PLIST = Path("/Applications/Bitwig Studio.app/Contents/Info.plist")


def level_address(track: int, send: int | None) -> str:
    part = "" if send is None else f"/send/{send}"
    return f"/track/{track}{part}/volume"


def write(
    controller: BitwigOSCController, track: int, send: int | None, value: int
) -> None:
    if send is None:
        controller.client.set_track_volume(track, value)
    else:
        controller.client.set_track_send_volume(track, send, value)


def set_and_read(
    controller: BitwigOSCController, track: int, send: int | None, value: int
) -> str:
    """Set the fader or send and return the text Bitwig shows once it reports the value."""
    server = controller.server
    address = level_address(track, send)

    def arrived() -> bool:
        return server.get_message(address) == value

    write(controller, track, send, value)
    if not server.wait_until(arrived, 3.0):
        controller.client.refresh()
        if not server.wait_until(arrived, 10.0):
            raise SystemExit(
                f"Bitwig did not report {value} at {address}. Is the track active, "
                "and Takeover Mode set to Immediate?"
            )
    time.sleep(0.2)  # volumeStr is sent just after the value
    return str(server.get_message(f"{address}Str"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", type=int, default=1)
    parser.add_argument("--send", type=int, help="calibrate this send instead")
    args = parser.parse_args()
    track, send = args.track, args.send

    controller = BitwigOSCController()
    controller.start()
    try:
        controller.client.refresh()
        address = level_address(track, send)
        enabled_address = address.replace("/volume", "/activated")
        server = controller.server
        if not server.wait_until(lambda: server.get_message(address) is not None, 15.0):
            raise SystemExit(f"Nothing received for {address}")
        time.sleep(2)  # Let the refresh finish
        original = server.get_message(address)
        was_enabled = send is None or bool(server.get_message(enabled_address))
        try:
            strings = [
                set_and_read(controller, track, send, value)
                for value in range(RESOLUTION)
            ]
        finally:
            write(controller, track, send, original)
            if not was_enabled:
                # Writing a level enabled the send; "enabled" toggles it back
                time.sleep(2)
                controller.client.set_track_send_enabled(track, send, True)
    finally:
        controller.stop()

    levels = [parse_volume_str(text) for text in strings]
    if levels != sorted(levels):
        raise SystemExit(f"Readings are not in order, not saving: {strings}")

    with BITWIG_PLIST.open("rb") as plist:
        version = plistlib.load(plist)["CFBundleShortVersionString"]
    path = table_path(RESOLUTION, send is not None)
    path.parent.mkdir(exist_ok=True)
    table = {
        "resolution": RESOLUTION,
        "bitwig_version": version,
        "volume_str": strings,
    }
    path.write_text(json.dumps(table, indent=2, ensure_ascii=False) + "\n")
    print(f"Saved {path}. 0={strings[0]!r} 64={strings[64]!r} 127={strings[-1]!r}")


if __name__ == "__main__":
    main()
