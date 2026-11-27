"""diagnostics_* tools (development only)."""

from fastmcp import Client, FastMCP


async def test_whoami_without_auth(server: FastMCP) -> None:
    async with Client(server) as client:
        result = await client.call_tool("diagnostics_whoami", {})
    assert result.structured_content == {"auth_enabled": False, "user": "anonymous", "oid": None, "token": {}}


async def test_check_backend(server: FastMCP) -> None:
    async with Client(server) as client:
        ok = (await client.call_tool("diagnostics_check_backend", {"name": "orders"})).structured_content
        missing = (await client.call_tool("diagnostics_check_backend", {"name": "nope"})).structured_content
    assert ok is not None
    assert ok["ok"] is True
    assert [step["step"] for step in ok["steps"]] == ["config", "token", "http"]
    assert "GET http://mock -> 200" in ok["steps"][2]["detail"]
    assert missing is not None
    assert missing["ok"] is False
    assert "configured: " in missing["steps"][0]["detail"]
    assert "orders" in missing["steps"][0]["detail"]
