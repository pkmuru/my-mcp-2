"""Assistant: free-text questions answered by the STAAT assistant. THE SAMPLE FOR SSE TOOLS.

SAMPLE, OFF: switched off in config.yaml (features.assistant: false), because the same two tools
are served as catalog records (sql/seed_catalog_staat.sql of agent-workspace-api). Copy this module
when a streaming tool needs Python logic a catalog record cannot express. Switching it on hides the
catalog records of the same name. tests/test_assistant.py keeps it working.

Tools (agent-facing names): assistant_ask, assistant_chat.

The backend streams its answer as typed events (start, status, streaming..., followup, end).
backend(...).stream() reads them as they arrive and, because the tool takes `ctx`, passes them on
to the MCP client as progress notifications while the backend is still talking. The two tools
differ only in what those notifications carry:

    assistant_ask    the decoded pieces: answer text, and status as "[status] thinking"
    assistant_chat   the backend's events unchanged, in SSE format (passthrough=True), for a client
                     that already renders this backend's event stream and wants to relay it as is

An MCP tool cannot answer with an event stream itself: its result is one message. Over Streamable
HTTP, though, a call that sends notifications is answered as text/event-stream, so the client does
receive SSE: one event per notification, then the result. Both tools return the complete answer,
which is what the LLM reasons over.
"""

from typing import Annotated

from fastmcp import Context, FastMCP
from pydantic import BaseModel, Field

from ..core import sse
from ..core.backend import backend

mcp = FastMCP(
    "assistant",
    instructions="Ask the STAAT assistant free-text questions about markets, products and house views.",
)

Question = Annotated[str, Field(min_length=3, description="The user's question, in their own words")]


class AssistantAnswer(BaseModel):
    """The assistant's complete answer."""

    answer: str = Field(description="The full answer text")
    followups: list[str] = Field(
        default_factory=list, description="Follow-up questions the assistant suggests the user could ask next"
    )


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def ask(question: Question, ctx: Context) -> AssistantAnswer:
    """Ask the STAAT assistant a free-text question about markets, products or house views.

    The answer streams while it is generated and can take a while; the full text is returned at the end.
    """
    result = await backend("assistant").stream(
        "POST", "chat", json={"question": question}, decoder=sse.typed(), ctx=ctx
    )
    return AssistantAnswer(answer=result.text, followups=[str(item) for item in result.followups])


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def chat(question: Question, ctx: Context) -> AssistantAnswer:
    """Ask the STAAT assistant a free-text question and let the user follow its work live.

    Same answer as assistant_ask; while it works, the user's app receives the assistant's own
    status, text and follow-up events. The full answer is returned at the end.
    """
    result = await backend("assistant").stream(
        "POST", "chat", json={"question": question}, decoder=sse.typed(), ctx=ctx, passthrough=True
    )
    return AssistantAnswer(answer=result.text, followups=[str(item) for item in result.followups])
