"""insights_get end to end: in-memory MCP client -> server -> mock lookup service (dev/mock_backend.py)."""

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from tests.conftest import mock_backend


async def test_schema(server: FastMCP) -> None:
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    tool = tools["insights_get"]
    assert tool.output_schema is not None
    assert set(tool.output_schema["properties"]) == {"client_id", "format", "content"}
    # HTML is not offered: the agent chooses between markdown and text.
    assert tool.input_schema["properties"]["format"]["enum"] == ["markdown", "text"]
    assert tool.annotations is not None and tool.annotations.read_only_hint is True


async def test_get_markdown_by_default(server: FastMCP) -> None:
    async with Client(server) as client:
        result = await client.call_tool("insights_get", {"client_id": " 512937600 "})
    document = result.structured_content
    assert document is not None
    assert (document["client_id"], document["format"]) == ("512937600", "markdown")
    assert document["content"].startswith("# Retention pack: James R. Gavinski")
    assert "| Equities | 1,250,000 | 55% |" in document["content"]


async def test_get_text(server: FastMCP) -> None:
    async with Client(server) as client:
        result = await client.call_tool("insights_get", {"client_id": "512937600", "format": "text"})
    document = result.structured_content
    assert document is not None
    assert document["format"] == "text"
    assert "#" not in document["content"]
    assert "Equities\t1,250,000\t55%" in document["content"]


async def test_no_document_tells_the_agent_what_to_do(server: FastMCP) -> None:
    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"No insight document is available for client 600112233. Check"):
            await client.call_tool("insights_get", {"client_id": "600112233"})


async def test_html_is_not_offered(server: FastMCP) -> None:
    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"markdown"):
            await client.call_tool("insights_get", {"client_id": "512937600", "format": "html"})


async def test_user_without_gpn_is_told_why(server: FastMCP, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mock_backend, "GPN", None)
    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"no GPN \(financial advisor number\)"):
            await client.call_tool("insights_get", {"client_id": "512937600"})
