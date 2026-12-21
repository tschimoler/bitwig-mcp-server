"""
macOS helpers for things Bitwig only does while it is the frontmost app.
"""

import asyncio

from bitwig_mcp_server.settings import get_settings

# Seconds between checks while waiting for Bitwig to become frontmost
_FRONTMOST_RETRY_INTERVAL = 0.1


async def bring_bitwig_to_front(action: str) -> None:
    """Make Bitwig Studio the frontmost app, and check that it is.

    Waits bring_to_front_delay, then keeps checking for up to that long again.

    Args:
        action: Name of the Bitwig action about to run, for the error message

    Raises:
        RuntimeError: If Bitwig isn't running or in front, or osascript fails
    """
    settings = get_settings()
    name = settings.bitwig_app_name
    app = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    # "activate" on its own would launch Bitwig if it wasn't running
    await _osascript(
        f"if application {app} is not running then error "
        f'"the application is not running"\n'
        f"tell application {app} to activate",
        name,
    )
    await asyncio.sleep(settings.bring_to_front_delay)

    # Compare bundle ids: Bitwig's process is "BitwigStudio", not the app name
    check = (
        'tell application "System Events" to set frontId to bundle identifier of '
        "first application process whose frontmost is true\n"
        f"return frontId is (id of application {app})"
    )
    retries = round(settings.bring_to_front_delay / _FRONTMOST_RETRY_INTERVAL)
    for attempt in range(retries + 1):
        if attempt:
            await asyncio.sleep(_FRONTMOST_RETRY_INTERVAL)
        if await _osascript(check, name) == "true":
            return

    raise RuntimeError(
        f"Bitwig didn't come to the front, so {action} would be ignored. Put Bitwig "
        "in a window on the same desktop as Claude (not full screen) and try again."
    )


async def _osascript(script: str, app_name: str) -> str:
    """Run an AppleScript about Bitwig and return what it prints."""
    try:
        process = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as e:
        raise RuntimeError(
            f"Couldn't bring {app_name} to the front: can't run osascript "
            f"(this needs macOS): {e}"
        ) from e

    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()
        raise RuntimeError(
            f"Couldn't bring {app_name} to the front: {detail}. Check that Bitwig is "
            "running, and that System Settings > Privacy & Security > Automation "
            "allows this server to control it and System Events."
        )
    return stdout.decode(errors="replace").strip()
