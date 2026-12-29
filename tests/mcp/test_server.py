"""
Tests for the Bitwig MCP Server implementation.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import TextContent

from bitwig_mcp_server.mcp.server import BitwigMCPServer, run_server
from bitwig_mcp_server.osc.exceptions import ReceivePortInUseError
from bitwig_mcp_server.settings import Settings


class _FakeStdioContext:
    """Minimal async context manager standing in for stdio_server()."""

    async def __aenter__(self):
        return ("read-stream", "write-stream")

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.fixture
def mock_osc_controller():
    """Mock BitwigOSCController."""
    controller = MagicMock()
    controller.ready = True
    controller.start = MagicMock()
    controller.stop = MagicMock()
    return controller


@pytest.fixture
def mock_mcp_server():
    """Mock MCP Server."""
    server = MagicMock()

    # Create mocks that properly handle the handler registration pattern
    # Each method should return a decorator that captures the handler function
    def mock_decorator_factory(name):
        def mock_decorator(handler_func=None):
            setattr(server, f"{name}_handler", handler_func)
            return handler_func

        return mock_decorator

    # Set up the mock decorators for each method
    server.list_tools = MagicMock(side_effect=mock_decorator_factory("list_tools"))
    server.call_tool = MagicMock(side_effect=mock_decorator_factory("call_tool"))
    server.list_resources = MagicMock(
        side_effect=mock_decorator_factory("list_resources")
    )
    server.read_resource = MagicMock(
        side_effect=mock_decorator_factory("read_resource")
    )

    return server


@pytest.fixture
def bitwig_mcp_server(mock_osc_controller, mock_mcp_server):
    """BitwigMCPServer with mocked dependencies."""
    # Patch the _setup_handlers method to prevent errors with decorators
    with patch.object(BitwigMCPServer, "_setup_handlers", return_value=None):
        with (
            patch(
                "bitwig_mcp_server.mcp.server.BitwigOSCController",
                return_value=mock_osc_controller,
            ),
            patch(
                "bitwig_mcp_server.mcp.server.MCPServer", return_value=mock_mcp_server
            ),
        ):
            server = BitwigMCPServer(Settings())

            # Manually set any needed attributes that would normally be set by _setup_handlers
            server.mcp_server = mock_mcp_server
            server.controller = mock_osc_controller

            return server


@pytest.mark.asyncio
async def test_start_server(bitwig_mcp_server, mock_osc_controller):
    """Test starting the server."""
    await bitwig_mcp_server.start()
    mock_osc_controller.start.assert_called_once()


@pytest.mark.asyncio
async def test_stop_server(bitwig_mcp_server, mock_osc_controller):
    """Test stopping the server."""
    await bitwig_mcp_server.stop()
    mock_osc_controller.stop.assert_called_once()


@pytest.mark.asyncio
async def test_list_tools(bitwig_mcp_server):
    """Test list_tools method."""
    with patch(
        "bitwig_mcp_server.mcp.tools.get_bitwig_tools", return_value=["tool1", "tool2"]
    ):
        tools = await bitwig_mcp_server.list_tools()
        assert tools == ["tool1", "tool2"]


@pytest.mark.asyncio
async def test_call_tool(bitwig_mcp_server, mock_osc_controller):
    """Test call_tool method."""
    mock_execute_tool = AsyncMock(
        return_value=[TextContent(type="text", text="Tool executed")]
    )

    with patch("bitwig_mcp_server.mcp.tools.execute_tool", mock_execute_tool):
        result = await bitwig_mcp_server.call_tool("test_tool", {"arg": "value"})

        mock_execute_tool.assert_called_once_with(
            bitwig_mcp_server.controller, "test_tool", {"arg": "value"}
        )
        assert len(result) == 1
        assert result[0].type == "text"
        assert result[0].text == "Tool executed"


@pytest.mark.asyncio
async def test_call_tool_error(bitwig_mcp_server, mock_osc_controller):
    """Test call_tool method with error."""
    mock_execute_tool = AsyncMock(side_effect=ValueError("Tool error"))

    with patch("bitwig_mcp_server.mcp.tools.execute_tool", mock_execute_tool):
        result = await bitwig_mcp_server.call_tool("test_tool", {"arg": "value"})

        assert len(result) == 1
        assert result[0].type == "text"
        assert "Error: Tool error" in result[0].text


@pytest.mark.asyncio
async def test_list_resources(bitwig_mcp_server):
    """Test list_resources method."""
    with patch(
        "bitwig_mcp_server.mcp.resources.get_bitwig_resources",
        return_value=["resource1", "resource2"],
    ):
        resources = await bitwig_mcp_server.list_resources()
        assert resources == ["resource1", "resource2"]


@pytest.mark.asyncio
async def test_read_resource(bitwig_mcp_server, mock_osc_controller):
    """Test read_resource method."""
    mock_read_resource = AsyncMock(return_value="Resource content")

    with patch("bitwig_mcp_server.mcp.resources.read_resource", mock_read_resource):
        result = await bitwig_mcp_server.read_resource("test://uri")

        mock_read_resource.assert_called_once_with(
            bitwig_mcp_server.controller, "test://uri"
        )
        assert result == "Resource content"


@pytest.mark.asyncio
async def test_read_resource_error(bitwig_mcp_server, mock_osc_controller):
    """Test read_resource method with error."""
    mock_read_resource = AsyncMock(side_effect=ValueError("Resource error"))

    with patch("bitwig_mcp_server.mcp.resources.read_resource", mock_read_resource):
        with pytest.raises(ValueError) as excinfo:
            await bitwig_mcp_server.read_resource("test://uri")

        assert "Failed to read resource test://uri: Resource error" in str(
            excinfo.value
        )


@pytest.mark.asyncio
async def test_run_server_serves_protocol_over_stdio():
    """Regression test: run_server must actually drive the MCP protocol.

    Previously run_server() just slept in a loop forever and never called
    mcp_server.run(), so the server never served any requests over stdio.
    """
    mock_server = MagicMock()
    mock_server.start = AsyncMock()
    mock_server.stop = AsyncMock()
    mock_server.mcp_server = MagicMock()
    mock_server.mcp_server.run = AsyncMock()
    mock_server.mcp_server.create_initialization_options.return_value = "init-options"

    with (
        patch("bitwig_mcp_server.mcp.server.BitwigMCPServer", return_value=mock_server),
        patch(
            "bitwig_mcp_server.mcp.server.stdio_server",
            return_value=_FakeStdioContext(),
        ),
    ):
        await run_server()

    # OSC connects lazily on first use, not at startup
    mock_server.start.assert_not_awaited()
    mock_server.mcp_server.run.assert_awaited_once_with(
        "read-stream", "write-stream", "init-options"
    )
    mock_server.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_server_stops_server_on_protocol_error():
    """Test that run_server still stops the controller if serving fails."""
    mock_server = MagicMock()
    mock_server.start = AsyncMock()
    mock_server.stop = AsyncMock()
    mock_server.mcp_server = MagicMock()
    mock_server.mcp_server.run = AsyncMock(side_effect=RuntimeError("boom"))
    mock_server.mcp_server.create_initialization_options.return_value = "init-options"

    with (
        patch("bitwig_mcp_server.mcp.server.BitwigMCPServer", return_value=mock_server),
        patch(
            "bitwig_mcp_server.mcp.server.stdio_server",
            return_value=_FakeStdioContext(),
        ),
    ):
        await run_server()

    mock_server.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_call_tool_connects_lazily(bitwig_mcp_server, mock_osc_controller):
    """The OSC controller is started on the first tool call, not before."""
    mock_osc_controller.ready = False

    def _start():
        mock_osc_controller.ready = True

    mock_osc_controller.start.side_effect = _start
    mock_execute_tool = AsyncMock(return_value=[TextContent(type="text", text="ok")])

    with patch("bitwig_mcp_server.mcp.tools.execute_tool", mock_execute_tool):
        await bitwig_mcp_server.call_tool("test_tool", {})
        await bitwig_mcp_server.call_tool("test_tool", {})

    mock_osc_controller.start.assert_called_once()
    assert bitwig_mcp_server.receive_port_busy is False


@pytest.mark.asyncio
async def test_h9_tool_does_not_wait_for_bitwig(bitwig_mcp_server, mock_osc_controller):
    """An H9 tool runs over MIDI, so calling it doesn't start the OSC controller (PRU-37)."""
    mock_execute_tool = AsyncMock(return_value=[TextContent(type="text", text="ok")])

    with patch("bitwig_mcp_server.mcp.tools.execute_tool", mock_execute_tool):
        await bitwig_mcp_server.call_tool("h9_status", {})

    mock_osc_controller.start.assert_not_called()
    mock_execute_tool.assert_awaited_once()


@pytest.mark.asyncio
async def test_call_tool_send_only_when_port_busy(
    bitwig_mcp_server, mock_osc_controller
):
    """A busy receive port doesn't stop tools from running; a notice is appended."""
    mock_osc_controller.ready = False
    mock_osc_controller.start.side_effect = ReceivePortInUseError(9000)
    mock_execute_tool = AsyncMock(return_value=[TextContent(type="text", text="sent")])

    with patch("bitwig_mcp_server.mcp.tools.execute_tool", mock_execute_tool):
        result = await bitwig_mcp_server.call_tool("transport_play", {})

    mock_execute_tool.assert_awaited_once()
    assert bitwig_mcp_server.receive_port_busy is True
    assert result[0].text == "sent"
    assert len(result) == 2
    assert "port 9000" in result[1].text


@pytest.mark.asyncio
async def test_call_tool_recovers_when_port_frees(
    bitwig_mcp_server, mock_osc_controller
):
    """Once the other process releases the port, the next call binds it."""
    calls = iter([ReceivePortInUseError(9000), None])

    def _start():
        outcome = next(calls)
        if outcome is not None:
            raise outcome
        mock_osc_controller.ready = True

    mock_osc_controller.ready = False
    mock_osc_controller.start.side_effect = _start
    mock_execute_tool = AsyncMock(return_value=[TextContent(type="text", text="ok")])

    with patch("bitwig_mcp_server.mcp.tools.execute_tool", mock_execute_tool):
        first = await bitwig_mcp_server.call_tool("test_tool", {})
        second = await bitwig_mcp_server.call_tool("test_tool", {})

    assert len(first) == 2
    assert len(second) == 1
    assert bitwig_mcp_server.receive_port_busy is False
    assert mock_osc_controller.start.call_count == 2


@pytest.mark.asyncio
async def test_call_tool_runs_when_bitwig_not_responding(
    bitwig_mcp_server, mock_osc_controller
):
    """A failed connection (e.g. Bitwig not running) doesn't block the tool call."""
    mock_osc_controller.ready = False
    mock_osc_controller.start.side_effect = RuntimeError("timed out")
    mock_execute_tool = AsyncMock(return_value=[TextContent(type="text", text="ok")])

    with patch("bitwig_mcp_server.mcp.tools.execute_tool", mock_execute_tool):
        result = await bitwig_mcp_server.call_tool("test_tool", {})

    mock_execute_tool.assert_awaited_once()
    assert [c.text for c in result] == ["ok"]
    assert bitwig_mcp_server.receive_port_busy is False


@pytest.mark.asyncio
async def test_read_resource_fails_clearly_when_port_busy(
    bitwig_mcp_server, mock_osc_controller
):
    """Resources need Bitwig's replies, so a busy port is a clear error."""
    mock_osc_controller.ready = False
    mock_osc_controller.start.side_effect = ReceivePortInUseError(9000)
    mock_read_resource = AsyncMock(return_value="content")

    with patch("bitwig_mcp_server.mcp.resources.read_resource", mock_read_resource):
        with pytest.raises(ValueError, match="port 9000 is held by another process"):
            await bitwig_mcp_server.read_resource("bitwig://transport")

    mock_read_resource.assert_not_awaited()
