"""Insights: a client's insight document (retention pack).

REFERENCE ONLY: switched off in config.yaml (features.insights: false). These tools are served as
catalog records now, inserted by sql/seed_catalog_staat.sql of agent-workspace-api.

Tools (agent-facing names): insights_get.

The document is looked up by client id, which contacts_search finds. Backend: `insights` (today the
STAAT Assist Lookup Service, configured separately from `contacts` so the two can move apart). The
financial advisor's GPN is not an argument: the service takes it from the signed-in user's token, so
the agent can only read documents as the user it acts for.

The service also renders HTML, but that is the source page, many times the size of the
markdown and no easier to reason over, so it is not offered.
"""

from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from ..core.backend import backend
from ..core.errors import BackendError

mcp = FastMCP(
    "insights",
    instructions=(
        "Get a client's insight document (retention pack) by client id; "
        "find the client id with contacts_search first."
    ),
)

DocumentFormat = Literal["markdown", "text"]


class InsightDocument(BaseModel):
    """One client's insight document."""

    client_id: str
    format: DocumentFormat = Field(
        description="markdown (headings, lists, tables) or text (one line per row)"
    )
    content: str = Field(description="The complete document")


@mcp.tool(annotations={"readOnlyHint": True})
async def get(
    client_id: Annotated[
        str, Field(min_length=1, description="Client id from contacts_search, e.g. 512937600")
    ],
    format: Annotated[
        DocumentFormat, Field(description="markdown keeps headings and tables; text is shorter")
    ] = "markdown",
) -> InsightDocument:
    """Get a client's insight document (retention pack): holdings, highlights and talking points.

    Use after the user has picked a client from contacts_search, or when they give a client id.
    Show the document to the user as returned.
    """
    client_id = client_id.strip()
    try:
        data = await backend("insights").post("document", json={"clientId": client_id, "format": format})
    except BackendError as exc:
        if exc.status == 404:  # no relationship for the client, or no document for the relationship
            raise ToolError(
                f"No insight document is available for client {client_id}. "
                "Check the client id with contacts_search."
            ) from exc
        if exc.status == 400 and "gpn" in exc.body.lower():
            raise ToolError(
                "The signed-in user has no GPN (financial advisor number) on record, "
                "so insight documents cannot be looked up for them."
            ) from exc
        raise
    return InsightDocument(client_id=client_id, format=data["format"], content=data["content"])
