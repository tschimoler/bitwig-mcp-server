"""
macOS helpers for things Bitwig only does while it is the frontmost app.
"""

import asyncio

from bitwig_mcp_server.settings import get_settings


async def bring_bitwig_to_front() -> None:
    """Make Bitwig Studio the frontmost app.

    Raises:
        RuntimeError: If Bitwig isn't running or osascript fails
    """
    name = get_settings().bitwig_app_name
    app = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    # "activate" on its own would launch Bitwig if it wasn't running
    script = (
        f"if application {app} is not running then error "
        f'"the application is not running"\n'
        f"tell application {app} to activate"
    )

    try:
        process = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            script,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as e:
        raise RuntimeError(
            f"Couldn't bring {name} to the front: can't run osascript "
            f"(this needs macOS): {e}"
        ) from e

    _, stderr = await process.communicate()
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()
        raise RuntimeError(
            f"Couldn't bring {name} to the front: {detail}. Check that Bitwig is "
            "running, and that System Settings > Privacy & Security > Automation "
            "allows this server to control it."
        )
