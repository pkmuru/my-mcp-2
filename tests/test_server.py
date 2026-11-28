"""What the agent sees of the whole server: tool names, descriptions, instructions, skills, errors."""

from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.skills import SkillsClientExtension

from staat_mcp.app import build_server
from staat_mcp.features import orders
from tests.conftest import settings_for


async def test_tool_names(server: FastMCP) -> None:
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert set(tools) == {
        "orders_get",
        "orders_search",
        "assistant_ask",
        "assistant_chat",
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
    assert instructions is not None
    lines = instructions.splitlines()
    assert lines[0] == "Tools for STAAT Assist users."
    assert [line.split(":")[0] for line in lines[1:]] == ["orders_* tools", "assistant_* tools"]


async def test_unlisted_feature_is_off() -> None:
    settings = settings_for()
    settings.features = {"orders": True}
    async with Client(build_server(settings)) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert names == {"orders_get", "orders_search"}


async def test_skills_are_discoverable(server: FastMCP) -> None:
    """An agent that supports the MCP Skills extension finds each skill and can read all of it."""
    async with Client(server, extensions=[SkillsClientExtension()]) as client:
        uris = [skill.uri for skill in await client.list_skills()]
        skill = await client.read_skill("skill://client-insights/SKILL.md")
    assert uris == ["skill://client-insights/SKILL.md"]
    assert "contacts_search" in skill.files["SKILL.md"].decode()


@pytest.mark.parametrize(("level", "leaks"), [("INFO", False), ("DEBUG", True)])
async def test_unexpected_errors_in_features_are_masked(
    monkeypatch: pytest.MonkeyPatch, level: str, leaks: bool
) -> None:
    """A feature server must hide a bug's details exactly as the main server does: the agent never
    sees them, except when debugging. features/__init__.py copies the main server's setting into
    each feature; this fails if a FastMCP upgrade makes that copy stop working."""

    def broken(name: str) -> Any:
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(orders, "backend", broken)
    async with Client(build_server(settings_for(logging={"level": level}))) as client:
        with pytest.raises(ToolError) as caught:
            await client.call_tool("orders_get", {"order_id": "ORD-1001"})
    assert ("hunter2" in str(caught.value)) is leaks
