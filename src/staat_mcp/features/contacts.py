"""Contacts: find the clients the signed-in user may see.

REFERENCE ONLY: switched off in config.yaml (features.contacts: false). These tools are served as
catalog records now, inserted by sql/seed_catalog_staat.sql of agent-workspace-api.

Tools (agent-facing names): contacts_search.

Each match carries the client id that insights_get takes, so the usual flow is: contacts_search,
the user picks one of the clients, then insights_get. Backend: `contacts` (today the STAAT Assist
Lookup Service). It only returns clients in the user's splits, and limits each client's accounts to
those splits.

The backend's contact (camelCase, every field of the index) is reduced to what helps a person tell
clients apart: name, date of birth, addresses, phones and accounts, as short readable strings.
"""

from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from ..core.backend import backend
from ..core.errors import BackendError

mcp = FastMCP(
    "contacts",
    instructions=(
        "Find clients by name, client id or phone number; "
        "each match carries the client id the insights tools need."
    ),
)


class Account(BaseModel):
    split: str = Field(description="Split (book of business) the account is held in, e.g. Q5AM")
    account_number: str | None = Field(default=None, validation_alias="accountNumber")
    status: str | None = Field(default=None, description="Account status code, e.g. A")


class ClientMatch(BaseModel):
    """One client that matched the search."""

    client_id: str = Field(description="Client id; pass it to insights_get")
    name: str = Field(description="Full name: prefix, first, middle and last name, suffix")
    status: str | None = Field(default=None, description="Client status code, e.g. A")
    date_of_birth: str | None = Field(default=None, description="As recorded, e.g. 04/17/1978")
    employer: str | None = None
    addresses: list[str] = Field(
        default_factory=list, description="One per line: street, city, state zip, country"
    )
    phones: list[str] = Field(default_factory=list, description="+country (area) number xextension (label)")
    accounts: list[Account] = Field(
        default_factory=list, description="The client's accounts in the user's splits"
    )


class ContactSearch(BaseModel):
    """Clients matching a search, best match first."""

    clients: list[ClientMatch]
    total: int = Field(description="How many clients matched in all, across pages")
    truncated: bool = Field(
        description="True when more clients matched than were returned; narrow the search or page with offset"
    )


def _join(*parts: str | None, sep: str = " ") -> str:
    return sep.join(part.strip() for part in parts if part and part.strip())


def _address(address: dict[str, Any]) -> str:
    state_zip = _join(address.get("state"), address.get("zip"))
    return _join(address.get("line"), address.get("city"), state_zip, address.get("countryCode"), sep=", ")


def _phone(phone: dict[str, Any]) -> str:
    country, area = phone.get("countryCode"), phone.get("areaCode")
    extension, label = phone.get("extension"), phone.get("label")
    return _join(
        f"+{country.lstrip('+')}" if country else None,
        f"({area})" if area else None,
        phone.get("number"),
        f"x{extension}" if extension else None,
        f"({label})" if label else None,
    )


def _client(row: dict[str, Any]) -> ClientMatch:
    """The backend's contact, reduced to what the agent shows the user."""
    return ClientMatch(
        client_id=row["clientId"],
        name=_join(
            row.get("prefix"),
            row.get("firstName"),
            row.get("middleName"),
            row.get("lastName"),
            row.get("suffix"),
        ),
        status=row.get("status"),
        date_of_birth=row.get("dateOfBirth"),
        employer=row.get("employer"),
        addresses=[text for address in row.get("addresses") or [] if (text := _address(address))],
        phones=[text for phone in row.get("phones") or [] if (text := _phone(phone))],
        accounts=[Account.model_validate(account) for account in row.get("accounts") or []],
    )


Prefix = "a trailing * matches by prefix"


@mcp.tool(annotations={"readOnlyHint": True})
async def search(
    text: Annotated[
        str | None, Field(description=f"Free text across all client fields, e.g. 'james gavinski'; {Prefix}")
    ] = None,
    first_name: Annotated[str | None, Field(description=f"First name, any case; {Prefix}, e.g. JAM*")] = None,
    last_name: Annotated[str | None, Field(description=f"Last name, any case; {Prefix}")] = None,
    client_id: Annotated[str | None, Field(description=f"Client id, e.g. 512937600; {Prefix}")] = None,
    phone: Annotated[
        str | None,
        Field(description="Phone number without the area code; spaces and dashes are ignored, e.g. 639-7810"),
    ] = None,
    area_code: Annotated[str | None, Field(description="Phone area code, e.g. 980; use with phone")] = None,
    limit: Annotated[int, Field(ge=1, le=50, description="Maximum number of clients to return")] = 10,
    offset: Annotated[
        int, Field(ge=0, description="Clients to skip, for the next page of a truncated result")
    ] = 0,
) -> ContactSearch:
    """Search the clients the user may see, by name, client id, phone number or free text.

    Every criterion given must match. Returns each client's id, name, date of birth, addresses,
    phones and accounts, best match first. When more than one client matches, list them for the
    user (name, date of birth, city, accounts) and ask which one they mean; then use that client's
    client_id with insights_get.
    """
    attributes = {
        "clientId": client_id,
        "firstName": first_name,
        "lastName": last_name,
        "phone": phone,
        "areaCode": area_code,
    }
    body: dict[str, Any] = {
        "attributes": {name: value.strip() for name, value in attributes.items() if value and value.strip()},
        "top": limit,
        "skip": offset,
    }
    if text and text.strip():
        body["text"] = text.strip()
    elif not body["attributes"]:
        raise ToolError("Give a name, client id, phone number or free text to search for.")

    try:
        data = await backend("contacts").post("search", json=body)
    except BackendError as exc:
        if exc.status == 403 and "split" in exc.body.lower():
            raise ToolError(
                "This user is not set up for any client split, so there are no clients they may see. "
                "An administrator has to grant split access."
            ) from exc
        raise

    rows = data["items"]
    total = int(data["total"])
    return ContactSearch(
        clients=[_client(row) for row in rows if row.get("clientId")],
        total=total,
        truncated=total > offset + len(rows),
    )
