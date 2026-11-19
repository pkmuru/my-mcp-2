"""What the agent sees of the whole server: tool names, descriptions and server instructions."""

from fastmcp import Client, FastMCP

from staat_mcp.app import build_server
from tests.conftest import settings_for


async def test_tool_names(server: FastMCP) -> None:
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert set(tools) == {
        "orders_get",
        "orders_search",
        "assistant_ask",
        "assistant_chat",
        "contacts_search",
        "insights_get",
        "diagnostics_whoami",
        "diagnostics_check_backend",
    }
    # The agent learns what tools do, not how they are served.
    for tool in tools.values():
        assert "proxy" not in f"{tool.name} {tool.description}".lower()


async def test_instructions_list_the_enabled_features() -> None:
    settings = settings_for(
        server={"instructions": "Tools for STAAT Assist users."},
        features={"diagnostics": False},
    )
    async with Client(build_server(settings)) as client:
        instructions = client.instructions
        names = {tool.name for tool in await client.list_tools()}
    assert names == {
        "orders_get",
        "orders_search",
        "assistant_ask",
        "assistant_chat",
        "contacts_search",
        "insights_get",
    }
    assert instructions is not None
    lines = instructions.splitlines()
    assert lines[0] == "Tools for STAAT Assist users."
    assert [line.split(":")[0] for line in lines[1:]] == [
        "orders_* tools",
        "assistant_* tools",
        "contacts_* tools",
        "insights_* tools",
    ]


async def test_unlisted_feature_is_off() -> None:
    settings = settings_for()
    settings.features = {"orders": True}
    async with Client(build_server(settings)) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert names == {"orders_get", "orders_search"}
