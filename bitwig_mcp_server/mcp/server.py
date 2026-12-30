"""
Bitwig MCP Server

Implementation of the Model Context Protocol server for Bitwig Studio integration.
"""

import asyncio
import logging
from typing import Any, List, Optional

from mcp.server import Server as MCPServer
from mcp.server.stdio import stdio_server
from mcp.types import TextContent

from bitwig_mcp_server.osc.controller import BitwigOSCController
from bitwig_mcp_server.osc.exceptions import ReceivePortInUseError
from bitwig_mcp_server.settings import Settings

# Set up logging
logger = logging.getLogger(__name__)


class BitwigMCPServer:
    """MCP server for Bitwig Studio integration"""

    def __init__(self, settings: Optional[Settings] = None):
        """Initialize the Bitwig MCP server

        Args:
            settings: Application settings (uses default Settings if not provided)
        """
        # Use provided settings or create default
        self.settings = settings or Settings()

        # Create the MCP server
        self.mcp_server: MCPServer = MCPServer(
            f"bitwig-mcp-server-{self.settings.app_name}"
        )

        # Create the Bitwig OSC controller with settings
        self.controller = BitwigOSCController(
            self.settings.bitwig_host,
            self.settings.bitwig_send_port,
            self.settings.bitwig_receive_port,
        )

        # True while another process holds the OSC receive port: commands can
        # still be sent, but replies from Bitwig can't be received.
        self.receive_port_busy = False
        self._connect_lock = asyncio.Lock()

        # Set up handlers
        self._setup_handlers()

    def _setup_handlers(self) -> None:
        """Set up MCP server handlers"""
        self.mcp_server.list_tools()(self.list_tools)
        self.mcp_server.call_tool()(self.call_tool)
        self.mcp_server.list_resources()(self.list_resources)
        self.mcp_server.read_resource()(self.read_resource)

    async def start(self) -> None:
        """Start the Bitwig MCP server"""
        try:
            # Start the OSC controller (blocking: binds the port and waits for Bitwig)
            await asyncio.to_thread(self.controller.start)

            # Wait for controller to be ready
            wait_count = 0
            max_wait_count = 50  # 5 seconds
            while not self.controller.ready and wait_count < max_wait_count:
                await asyncio.sleep(0.1)
                wait_count += 1

            if not self.controller.ready:
                logger.error("Bitwig OSC controller failed to become ready in time")
                raise RuntimeError("Bitwig OSC controller failed to initialize")

            await self._restore_instrument_bank()

            logger.info(f"Bitwig MCP Server started - hosting {self.settings.app_name}")
        except Exception as e:
            logger.exception(f"Failed to start Bitwig MCP Server: {e}")
            await self.stop()
            raise

    async def _restore_instrument_bank(self) -> None:
        """Best effort: a failure here shouldn't stop the server from connecting"""
        from bitwig_mcp_server.mcp.tools import restore_instrument_bank

        try:
            await restore_instrument_bank(self.controller)
        except Exception as e:
            logger.warning(f"Could not switch back from the FX tracks: {e}")

    async def ensure_connected(self) -> None:
        """Connect to Bitwig on first use, retrying on later calls if it failed.

        The OSC receive port is bound lazily so that an idle instance (one the
        client started but never uses) doesn't hold it. If another process
        already holds the port, the server keeps running in send-only mode.
        """
        if self.controller.ready:
            return
        async with self._connect_lock:
            if self.controller.ready:
                return
            try:
                await self.start()
                self.receive_port_busy = False
            except ReceivePortInUseError as e:
                self.receive_port_busy = True
                logger.warning(f"Running in send-only mode: {e}")
            except Exception as e:
                # Bitwig not responding etc.: let the call go ahead, sends may still work
                self.receive_port_busy = False
                logger.warning(
                    f"Could not connect to Bitwig, will retry on next call: {e}"
                )

    def _send_only_notice(self) -> str:
        port = self.settings.bitwig_receive_port
        return (
            f"Note: the command was sent to Bitwig, but OSC receive port {port} is held "
            "by another process (probably another bitwig-mcp instance), so replies "
            "from Bitwig can't be received. Any values read back may be missing or "
            "stale. Close the other instance to restore two-way communication."
        )

    async def stop(self) -> None:
        """Stop the Bitwig MCP server"""
        try:
            if hasattr(self, "controller"):
                self.controller.stop()
            logger.info("Bitwig MCP Server stopped")
        except Exception as e:
            logger.exception(f"Error while stopping Bitwig MCP Server: {e}")

    async def list_tools(self) -> List[Any]:
        """List available Bitwig tools"""
        from bitwig_mcp_server.mcp.tools import get_bitwig_tools

        return get_bitwig_tools()

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> List[TextContent]:
        """Call a Bitwig tool

        Args:
            name: Tool name to call
            arguments: Arguments for the tool

        Returns:
            Result from the tool execution

        Raises:
            ValueError: If tool name is unknown or arguments are invalid
        """
        try:
            from bitwig_mcp_server.h9.service import H9_TOOL_NAMES
            from bitwig_mcp_server.mcp.tools import execute_tool

            # The H9 tools talk to the pedal over MIDI, so they must not wait for Bitwig
            if name not in H9_TOOL_NAMES:
                await self.ensure_connected()
            result = await execute_tool(self.controller, name, arguments)
            if self.receive_port_busy and name not in H9_TOOL_NAMES:
                result = [
                    *result,
                    TextContent(type="text", text=self._send_only_notice()),
                ]
            return result
        except Exception as e:
            logger.exception(f"Error calling tool {name}: {e}")
            return [TextContent(type="text", text=f"Error: {e!s}")]

    async def list_resources(self) -> List[Any]:
        """List available Bitwig resources"""
        from bitwig_mcp_server.mcp.resources import get_bitwig_resources

        return get_bitwig_resources()

    async def read_resource(self, uri: str) -> str:
        """Read a Bitwig resource

        Args:
            uri: Resource URI to read

        Returns:
            Content of the resource

        Raises:
            ValueError: If resource URI is unknown
        """
        await self.ensure_connected()
        if self.receive_port_busy:
            raise ValueError(
                f"Failed to read resource {uri}: OSC receive port "
                f"{self.settings.bitwig_receive_port} is held by another process "
                "(probably another bitwig-mcp instance), so Bitwig state can't be read"
            )
        try:
            from bitwig_mcp_server.mcp.resources import read_resource
            from bitwig_mcp_server.mcp.tools import bank_lock

            async with bank_lock:
                return await read_resource(self.controller, str(uri))
        except Exception as e:
            logger.exception(f"Error reading resource {uri}: {e}")
            raise ValueError(f"Failed to read resource {uri}: {e}")


async def run_server(settings: Optional[Settings] = None) -> None:
    """Run the Bitwig MCP server

    Args:
        settings: Optional custom settings
    """
    server = BitwigMCPServer(settings)

    try:
        # Don't connect to Bitwig here: the OSC receive port is bound on the first
        # tool call or resource read (see BitwigMCPServer.ensure_connected), so an
        # idle instance doesn't block another one from receiving Bitwig's replies.
        logger.info("Bitwig MCP Server ready; OSC connects on first use")

        # Serve the MCP protocol over stdio until the client disconnects
        async with stdio_server() as (read_stream, write_stream):
            await server.mcp_server.run(
                read_stream,
                write_stream,
                server.mcp_server.create_initialization_options(),
            )
    except asyncio.CancelledError:
        pass
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
    except Exception as e:
        logger.exception(f"Unexpected error: {e}")
    finally:
        await server.stop()
