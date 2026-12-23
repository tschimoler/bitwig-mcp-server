"""Tests for URIs that match a resource prefix but no resource."""

from unittest.mock import MagicMock

import pytest

from bitwig_mcp_server.mcp.resources import read_resource


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri",
    [
        "bitwig://device/nope",
        "bitwig://browser/filter/1/nope",
        "bitwig://browser/result/1/nope",
    ],
)
async def test_read_resource_rejects_unknown_sub_uri(uri: str) -> None:
    with pytest.raises(ValueError, match="Unknown resource URI"):
        await read_resource(MagicMock(), uri)
