"""How a backend's server-sent events become something a tool can return.

A decoder turns one event into zero or more items:

    text      a piece of the answer; streamed to the agent as an MCP progress message
    status    progress chatter ("thinking"); streamed as a progress message "[status] thinking"
    followup  a suggested next question, collected into StreamResult.followups
    event     a whole event as {"event", "data"}, collected into StreamResult.events (array())

Pick a decoder in the tool (`decoder=sse.typed()`); write a new one as a plain function when a
backend speaks another dialect. With stream(..., passthrough=True) the client gets each event as
wire() writes it instead, while the decoder still builds the tool's result.
"""

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from httpx2 import ServerSentEvent

ItemKind = Literal["text", "status", "followup", "event"]

# Progress messages that report a status rather than a piece of the answer start with this, so a
# client can tell them apart from the answer text.
STATUS_PREFIX = "[status] "


@dataclass(frozen=True, slots=True)
class SseItem:
    kind: ItemKind
    value: Any


Decoder = Callable[[ServerSentEvent], Iterable[SseItem]]


@dataclass(slots=True)
class StreamResult:
    """What a stream added up to."""

    text: str = ""
    followups: list[Any] = field(default_factory=list)
    events: list[Any] = field(default_factory=list)
    event_count: int = 0
    updates: int = 0  # progress notifications sent to the client


_TEXT_KEYS = ("content", "text", "delta", "answer", "message", "value")


def _json(data: str) -> Any:
    try:
        return json.loads(data)
    except ValueError:
        return None


def wire(event: ServerSentEvent) -> str:
    """The event in text/event-stream format, as the backend sent it, blank line included:

        event: message
        data: {"type": "streaming", "value": "Hel"}

    A client can write it unchanged into its own SSE response.
    """
    lines = [f"event: {event.event}"]
    lines += [f"data: {line}" for line in event.data.split("\n")]  # multi-line data: one data: per line
    if event.id:
        lines.append(f"id: {event.id}")
    if event.retry is not None:
        lines.append(f"retry: {event.retry}")
    return "\n".join(lines) + "\n\n"


def text(field_name: str | None = None) -> Decoder:
    """Token streams: each event carries a piece of one answer.

    With `field_name`, only that JSON property is taken ("value" in {"value": "Hel", "seq": 1}).
    Without it, the first of content/text/delta/answer/message/value that holds a string is used,
    and an event that is not JSON is taken whole. "[DONE]" and events without text add nothing.
    """
    keys = (field_name,) if field_name else _TEXT_KEYS

    def decode(event: ServerSentEvent) -> Iterable[SseItem]:
        data = event.data
        if not data or data.strip() == "[DONE]":
            return []
        payload = _json(data)
        if payload is None:
            return [SseItem("text", data)]
        if isinstance(payload, str):
            return [SseItem("text", payload)] if payload and not field_name else []
        if isinstance(payload, dict):
            for key in keys:
                if isinstance(payload.get(key), str) and payload[key]:
                    return [SseItem("text", payload[key])]
            return []
        return [] if field_name else [SseItem("text", data)]

    return decode


def typed() -> Decoder:
    """Events that name their own kind: {"key": "answer", "type": "streaming", "value": "Hello"}.

    streaming -> text, status -> status, followup -> followup (a list, or a list JSON-encoded in a
    string, or a single value); start, end and anything else are dropped.
    """

    def decode(event: ServerSentEvent) -> Iterable[SseItem]:
        payload = _json(event.data)
        if not isinstance(payload, dict):
            return []
        kind, value = payload.get("type"), payload.get("value")
        if kind == "streaming" and value not in (None, ""):
            return [SseItem("text", value if isinstance(value, str) else json.dumps(value))]
        if kind == "status" and value not in (None, ""):
            return [SseItem("status", value if isinstance(value, str) else json.dumps(value))]
        if kind == "followup" and value is not None:
            if isinstance(value, str) and isinstance(decoded := _json(value), list):
                value = decoded  # some backends JSON-encode the list a second time
            return [SseItem("followup", item) for item in (value if isinstance(value, list) else [value])]
        return []

    return decode


def array() -> Decoder:
    """Streams that are neither text nor typed: every event is kept, as {"event": ..., "data": ...}.

    `data` is parsed when it is JSON and kept as text otherwise; the tool returns the list.
    """

    def decode(event: ServerSentEvent) -> Iterable[SseItem]:
        try:
            data: Any = json.loads(event.data)
        except ValueError:
            data = event.data
        return [SseItem("event", {"event": event.event, "data": data})]

    return decode
