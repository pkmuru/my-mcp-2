"""assistant_* end to end: the stream arrives as progress, the whole answer as the result."""

import json
from typing import Any

from fastmcp import Client, FastMCP

from staat_mcp.core.sse import STATUS_PREFIX


async def call_with_progress(
    server: FastMCP, tool: str, arguments: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[float, str | None]]]:
    """The tool's structured result and every (progress, message) the client received during the call."""
    updates: list[tuple[float, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        updates.append((progress, message))

    async with Client(server, progress_handler=on_progress) as client:
        result = await client.call_tool(tool, arguments)
    assert result.structured_content is not None
    return result.structured_content, updates


async def test_ask_streams_progress_and_returns_the_answer(server: FastMCP) -> None:
    answer, updates = await call_with_progress(
        server, "assistant_ask", {"question": "What is the house view?"}
    )

    assert answer["answer"].startswith("You asked: 'What is the house view?'.")
    assert answer["followups"] == ["Tell me more", "Why?"]

    messages = [message for _, message in updates]
    assert messages[0] == f"{STATUS_PREFIX}thinking"
    assert "".join(m for m in messages[1:] if m) == answer["answer"]
    assert [progress for progress, _ in updates] == list(range(1, len(updates) + 1))  # strictly increasing


async def test_chat_passes_the_backend_events_through_unchanged(server: FastMCP) -> None:
    answer, updates = await call_with_progress(
        server, "assistant_chat", {"question": "What is the house view?"}
    )

    # Every progress message is one backend event in SSE format, exactly as dev/mock_backend.py sent it.
    events = []
    for _, message in updates:
        assert message is not None
        assert message.endswith("\n\n")
        event_line, data_line = message.strip("\n").split("\n")
        assert event_line == "event: message"
        events.append(json.loads(data_line.removeprefix("data: ")))
    assert [event["type"] for event in events[:2]] == ["start", "status"]
    assert [event["type"] for event in events[-2:]] == ["followup", "end"]
    assert "".join(event["value"] for event in events if event["type"] == "streaming") == answer["answer"]

    # The result is the same decoded answer assistant_ask returns.
    assert answer["answer"].startswith("You asked: 'What is the house view?'.")
    assert answer["followups"] == ["Tell me more", "Why?"]
