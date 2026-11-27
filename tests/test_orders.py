"""orders_* tools end to end: in-memory MCP client -> server -> mock backend (dev/mock_backend.py).

Copy this file for a new feature: test the schema the agent sees, a normal call, and each error
the tool turns into advice for the agent.
"""

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError


async def test_schema(server: FastMCP) -> None:
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    order = tools["orders_get"]
    # The agent sees our field names, not the backend's (id/state/customerName).
    assert order.output_schema is not None
    assert set(order.output_schema["properties"]) == {"order_id", "status", "customer", "total_chf", "lines"}
    assert order.annotations is not None
    assert order.annotations.read_only_hint is True


async def test_get(server: FastMCP) -> None:
    async with Client(server) as client:
        result = await client.call_tool("orders_get", {"order_id": "ORD-1001"})
    assert result.structured_content is not None
    assert result.structured_content["customer"] == "Muster AG"
    assert result.structured_content["lines"][0]["unit_price_chf"] == 45.0


async def test_get_not_found_tells_the_agent_what_to_do(server: FastMCP) -> None:
    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"There is no order ORD-9999. Use orders_search"):
            await client.call_tool("orders_get", {"order_id": "ORD-9999"})


async def test_get_input_is_validated(server: FastMCP) -> None:
    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"pattern"):
            await client.call_tool("orders_get", {"order_id": "1001"})


async def test_search_bounds_the_result(server: FastMCP) -> None:
    async with Client(server) as client:
        result = await client.call_tool("orders_search", {"customer": "muster", "limit": 1})
    assert result.structured_content == {
        "orders": [
            {"order_id": "ORD-1001", "status": "shipped", "customer": "Muster AG", "total_chf": 1250.0}
        ],
        "truncated": True,
    }
