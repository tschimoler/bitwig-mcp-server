"""Record the dB text Bitwig shows for every OSC fader value.

Needs Bitwig running with DrivenByMoss OSC, Takeover Mode = Immediate, and nothing
else listening on the OSC receive port. Run it on a throwaway project: it moves the
fader of the chosen track, then puts it back.

    uv run python scripts/calibrate_volume.py [--track 1]
"""

import argparse
import json
import plistlib
import time
from pathlib import Path

from bitwig_mcp_server.osc.controller import BitwigOSCController
from bitwig_mcp_server.utils.volume import DATA_DIR, parse_volume_str

RESOLUTION = 128
BITWIG_PLIST = Path("/Applications/Bitwig Studio.app/Contents/Info.plist")


def set_and_read(controller: BitwigOSCController, track: int, value: int) -> str:
    """Set the fader and return the text Bitwig shows once it reports the value."""
    server = controller.server
    address = f"/track/{track}/volume"

    def arrived() -> bool:
        return server.get_message(address) == value

    controller.client.set_track_volume(track, value)
    if not server.wait_until(arrived, 3.0):
        controller.client.refresh()
        if not server.wait_until(arrived, 10.0):
            raise SystemExit(
                f"Bitwig did not report {value} on track {track}. Is the track active, "
                "and Takeover Mode set to Immediate?"
            )
    time.sleep(0.2)  # volumeStr is sent just after the value
    return str(server.get_message(f"{address}Str"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", type=int, default=1)
    track = parser.parse_args().track

    controller = BitwigOSCController()
    controller.start()
    try:
        controller.client.refresh()
        address = f"/track/{track}/volume"
        server = controller.server
        if not server.wait_until(lambda: server.get_message(address) is not None, 15.0):
            raise SystemExit(f"No volume received for track {track}")
        time.sleep(2)  # Let the refresh finish
        original = server.get_message(address)
        try:
            strings = [
                set_and_read(controller, track, value)
                for value in range(RESOLUTION + 1)
            ]
        finally:
            controller.client.set_track_volume(track, original)
    finally:
        controller.stop()

    levels = [parse_volume_str(text) for text in strings]
    if levels != sorted(levels):
        raise SystemExit(f"Readings are not in order, not saving: {strings}")

    with BITWIG_PLIST.open("rb") as plist:
        version = plistlib.load(plist)["CFBundleShortVersionString"]
    path = DATA_DIR / f"volume_db_{RESOLUTION}.json"
    path.parent.mkdir(exist_ok=True)
    table = {
        "resolution": RESOLUTION,
        "bitwig_version": version,
        "volume_str": strings,
    }
    path.write_text(json.dumps(table, indent=2, ensure_ascii=False) + "\n")
    print(f"Saved {path}. 0={strings[0]!r} 64={strings[64]!r} 128={strings[-1]!r}")


if __name__ == "__main__":
    main()
