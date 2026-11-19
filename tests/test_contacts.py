"""contacts_search end to end: in-memory MCP client -> server -> mock lookup service (dev/mock_backend.py)."""

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from tests.conftest import mock_backend


async def search(server: FastMCP, **arguments: object) -> dict:
    async with Client(server) as client:
        result = await client.call_tool("contacts_search", arguments)
    assert result.structured_content is not None
    return result.structured_content


async def test_schema(server: FastMCP) -> None:
    async with Client(server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    tool = tools["contacts_search"]
    assert tool.output_schema is not None
    assert set(tool.output_schema["properties"]) == {"clients", "total", "truncated"}
    # The agent sees a client reduced to what tells clients apart, in our names (not the backend's).
    assert set(tool.output_schema["properties"]["clients"]["items"]["properties"]) == {
        "client_id",
        "name",
        "status",
        "date_of_birth",
        "employer",
        "addresses",
        "phones",
        "accounts",
    }
    assert tool.annotations is not None and tool.annotations.read_only_hint is True


async def test_search_lists_the_clients_to_choose_from(server: FastMCP) -> None:
    found = await search(server, last_name="gavinski")
    # PETER GAVINSKI is only in a split the user does not have.
    assert [c["client_id"] for c in found["clients"]] == ["512937600", "512937611"]
    assert (found["total"], found["truncated"]) == (2, False)
    james, jamie = found["clients"]
    assert james == {
        "client_id": "512937600",
        "name": "MR JAMES R GAVINSKI",
        "status": "A",
        "date_of_birth": "04/17/1978",
        "employer": "Gavinski Logistics LLC",
        "addresses": ["1200 Park Road, Charlotte, NC 28209, US"],
        "phones": ["+1 (980) 639-7810 (MOBILE)"],
        "accounts": [{"split": "Q5AM", "account_number": "9361832300", "status": "A"}],
    }
    assert jamie["phones"] == ["+1 (312) 555-0142 x12 (WORK)"]
    # Accounts in other splits are not shown.
    assert [a["split"] for a in jamie["accounts"]] == ["Q5AN"]


@pytest.mark.parametrize(
    ("arguments", "client_ids"),
    [
        ({"first_name": "jam*"}, ["512937600", "512937611"]),
        ({"first_name": "james"}, ["512937600"]),
        ({"text": "jamie gavinski"}, ["512937611"]),
        ({"client_id": "5129376*"}, ["512937600", "512937611"]),
        ({"phone": "639 7810", "area_code": "980"}, ["512937600"]),
    ],
)
async def test_search_criteria(server: FastMCP, arguments: dict, client_ids: list[str]) -> None:
    found = await search(server, **arguments)
    assert [c["client_id"] for c in found["clients"]] == client_ids


async def test_search_bounds_and_pages_the_result(server: FastMCP) -> None:
    first = await search(server, last_name="gavinski", limit=1)
    assert [c["client_id"] for c in first["clients"]] == ["512937600"]
    assert (first["total"], first["truncated"]) == (2, True)
    second = await search(server, last_name="gavinski", limit=1, offset=1)
    assert [c["client_id"] for c in second["clients"]] == ["512937611"]
    assert second["truncated"] is False


async def test_search_needs_a_criterion(server: FastMCP) -> None:
    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"Give a name, client id, phone number or free text"):
            await client.call_tool("contacts_search", {"text": "  "})


async def test_user_without_splits_is_told_why(server: FastMCP, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mock_backend, "SPLITS", [])
    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"not set up for any client split"):
            await client.call_tool("contacts_search", {"last_name": "gavinski"})
