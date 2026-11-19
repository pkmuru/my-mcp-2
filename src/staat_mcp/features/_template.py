"""Template for a new feature area (a business domain). Copy to features/<domain>.py and fill in.

The agent sees each tool as <server name>_<function name>: below, things_get. Name tools after what
they do for the user; how they are served (which backend, gateway or proxy) is not the agent's
business and only misleads it.

Checklist:
  1. Rename "things" (server name, backend name, endpoint names, model) to your domain.
  2. A response model written for the agent: clear field names, descriptions, units, enums.
  3. A docstring that says what the tool returns and WHEN to use it (the LLM reads it to choose).
  4. Field(description=...) on every argument; constraints (pattern, ge/le, Literal) where they help.
  5. readOnlyHint for tools that only read; leave it out for tools that change data.
  6. Register it: `<domain>.mcp` in FEATURES (features/__init__.py), and in config.yaml
     `<domain>: true` under features: plus the backend under backends:, with the paths of the
     endpoints the tools name under its endpoints: (thing: /things/{thing_id}).
  7. tests/test_<domain>.py (copy tests/test_orders.py) and the endpoints in dev/mock_backend.py.
"""

from typing import Annotated

from fastmcp import FastMCP
from pydantic import BaseModel, Field

from ..core.backend import backend

# The agent reads `instructions` in the server's description: one sentence on what these tools are for.
mcp = FastMCP("things", instructions="Look up things by id.")


class Thing(BaseModel):
    """What the agent gets back."""

    thing_id: str = Field(validation_alias="id", description="...")
    name: str


@mcp.tool(annotations={"readOnlyHint": True})
async def get(thing_id: Annotated[str, Field(description="...")]) -> Thing:
    """Get one thing by id. Use when ..."""
    # backends.things.endpoints.thing in config.yaml, e.g. /things/{thing_id}
    return Thing.model_validate(await backend("things").get("thing", path_params={"thing_id": thing_id}))


# Streaming (SSE) backend: take `ctx: Context` and use .stream(); see assistant.py.
#
#   async def ask(question: str, ctx: Context) -> Answer:
#       result = await backend("things").stream("POST", "ask", json={...}, decoder=sse.text(), ctx=ctx)
#       return Answer(text=result.text)
