import json

from httpx2 import ServerSentEvent

from staat_mcp.core import sse


def ev(data: object, event: str = "message") -> ServerSentEvent:
    return ServerSentEvent(event=event, data=data if isinstance(data, str) else json.dumps(data))


def items(decoder: sse.Decoder, *events: ServerSentEvent) -> list[tuple[str, object]]:
    return [(item.kind, item.value) for event in events for item in decoder(event)]


def test_wire_writes_the_event_back_in_sse_format() -> None:
    assert sse.wire(ev({"value": "Hel"})) == 'event: message\ndata: {"value": "Hel"}\n\n'
    multi_line = ServerSentEvent(event="note", data="line 1\nline 2", id="7", retry=3000)
    assert sse.wire(multi_line) == "event: note\ndata: line 1\ndata: line 2\nid: 7\nretry: 3000\n\n"


def test_text_auto_detects_common_fields_and_plain_text() -> None:
    decoded = items(
        sse.text(),
        ev({"delta": "Hel"}),
        ev({"content": "lo"}),
        ev("plain"),
        ev('"json string"'),
        ev("[DONE]"),
        ev({"finished": True}),
        ev(""),
    )
    assert decoded == [("text", "Hel"), ("text", "lo"), ("text", "plain"), ("text", "json string")]


def test_text_with_field_takes_only_that_field() -> None:
    decoded = items(sse.text("value"), ev({"value": "a", "text": "ignored"}), ev({"text": "b"}), ev([1, 2]))
    assert decoded == [("text", "a")]


def test_typed() -> None:
    decoded = items(
        sse.typed(),
        ev({"type": "start", "value": None}),
        ev({"type": "status", "value": "thinking"}),
        ev({"type": "streaming", "value": "Hello"}),
        ev({"type": "streaming", "value": {"n": 1}}),
        ev({"type": "followup", "value": ["a", "b"]}),
        ev({"type": "followup", "value": json.dumps(["c"])}),  # JSON-encoded twice
        ev({"type": "followup", "value": "single"}),
        ev({"type": "followup", "value": '["looks like json'}),  # stays a plain suggestion
        ev({"type": "end", "value": None}),
        ev("not json"),
    )
    assert decoded == [
        ("status", "thinking"),
        ("text", "Hello"),
        ("text", '{"n": 1}'),
        ("followup", "a"),
        ("followup", "b"),
        ("followup", "c"),
        ("followup", "single"),
        ("followup", '["looks like json'),
    ]
