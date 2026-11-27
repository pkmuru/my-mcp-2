from collections.abc import Callable
from typing import Any

import httpx2
import pytest
import structlog
from fastmcp.exceptions import ToolError
from structlog.testing import capture_logs

from staat_mcp.core import backend as backend_module
from staat_mcp.core import sse
from staat_mcp.core.auth import TokenError
from staat_mcp.core.backend import BackendClient, backend
from staat_mcp.core.errors import BackendError
from staat_mcp.core.runtime import Runtime, set_runtime
from tests.conftest import FakeTokens, settings_for

Handler = Callable[[httpx2.Request], httpx2.Response]


ENDPOINTS = {"items": "/items", "item": "/items/{item_id}", "chat": "/chat"}


def client_for(handler: Handler, auth_enabled: bool = False, **cfg: Any) -> tuple[BackendClient, FakeTokens]:
    settings = settings_for(
        auth={"enabled": auth_enabled},
        backends={
            "svc": {"base_url": "https://svc.example/api", "auth": "none", "endpoints": ENDPOINTS, **cfg}
        },
    )
    tokens = FakeTokens(settings)
    set_runtime(Runtime(settings=settings, tokens=tokens, transport=httpx2.MockTransport(handler)))
    return backend("svc"), tokens


async def test_get_parses_json_and_fills_in_the_configured_path() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"ok": True})

    client, _ = client_for(handler)
    assert await client.get("item", path_params={"item_id": "a/b 1"}, params={"q": "x"}) == {"ok": True}
    # The value is encoded into one path segment.
    assert seen[0].url.raw_path == b"/api/items/a%2Fb%201?q=x"


async def test_unknown_endpoint_is_logged_with_the_configured_ones() -> None:
    client, _ = client_for(lambda _: pytest.fail("no request expected"))
    with capture_logs() as logs, pytest.raises(ToolError) as caught:
        await client.get("itme")
    assert str(caught.value) == "The svc service is not configured on this server."
    assert "add it under backends.svc.endpoints" in logs[-1]["event"]
    assert logs[-1]["configured"] == ["chat", "item", "items"]


async def test_empty_and_text_bodies() -> None:
    bodies = iter([b"", b"plain text"])
    client, _ = client_for(lambda _: httpx2.Response(200, content=next(bodies)))
    assert await client.get("items") is None
    assert await client.get("items") == "plain text"


def assert_no_plumbing(message: str) -> None:
    """What the agent reads names the service, never URLs or configuration."""
    for leak in ("svc.example", "http", "backends.", "base_url", "scopes", "Error:"):
        assert leak not in message, f"{leak!r} leaked into the agent's message: {message}"


async def test_problem_details_reach_the_agent_with_a_reference() -> None:
    problem = {"title": "Validation failed", "errors": {"quantity": ["must be positive"]}}
    client, _ = client_for(lambda _: httpx2.Response(400, json=problem))
    with (
        structlog.contextvars.bound_contextvars(request_id="ref-1"),
        pytest.raises(BackendError) as caught,
    ):
        await client.post("items", json={"quantity": -1})
    assert caught.value.status == 400
    assert str(caught.value) == (
        "The svc service rejected the request (400): Validation failed | quantity: must be positive. "
        "(reference ref-1)"
    )


async def test_401_tells_the_agent_little_and_the_log_where_to_look() -> None:
    client, _ = client_for(
        lambda _: httpx2.Response(401, text="nope"), auth="app", scopes=["api://svc/.default"]
    )
    with capture_logs() as logs, pytest.raises(BackendError) as caught:
        await client.get("items")
    assert str(caught.value) == "The svc service refused access for this user (401)."
    error = next(entry for entry in logs if entry["event"] == "backend answered with an error")
    assert error["url"] == "https://svc.example/api/items"
    assert error["body"] == "nope"
    assert "check backends.svc.auth (app) and scopes ['api://svc/.default']" in error["hint"]


async def test_redirect_is_logged_not_followed() -> None:
    client, _ = client_for(lambda _: httpx2.Response(302, headers={"location": "https://login.example/"}))
    with capture_logs() as logs, pytest.raises(BackendError) as caught:
        await client.get("items")
    assert str(caught.value) == "The svc service is not available right now."
    assert "redirected to 'https://login.example/'" in logs[-1]["hint"]


async def test_connection_failure_root_cause_goes_to_the_log() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("[Errno 111] Connection refused", request=request)

    client, _ = client_for(handler)
    with capture_logs() as logs, pytest.raises(BackendError) as caught:
        await client.get("items")
    assert str(caught.value) == "The svc service is not reachable right now; try again later."
    assert caught.value.status is None
    assert "ConnectError: [Errno 111] Connection refused" in logs[-1]["cause"]
    assert_no_plumbing(str(caught.value))


async def test_timeout_names_the_budget() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    client, _ = client_for(handler, timeout_seconds=7)
    with pytest.raises(BackendError, match=r"The svc service did not answer within 7s"):
        await client.get("items")


async def test_token_failure_is_service_level_for_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    client, tokens = client_for(lambda _: httpx2.Response(200), auth="app", scopes=["api://svc/.default"])

    async def refuse(scopes: list[str]) -> str:
        raise TokenError("app token request for [...] was rejected: invalid_client [7000215] ...")

    monkeypatch.setattr(tokens, "for_app", refuse)
    with pytest.raises(BackendError) as caught:
        await client.get("items")
    assert str(caught.value) == "Could not get access to the svc service for this user."


async def test_headers_request_id_fixed_and_api_key() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={})

    client, _ = client_for(
        handler, auth="api_key", api_key="k3y", api_key_header="api-key", headers={"X-Client": "mcp"}
    )
    with structlog.contextvars.bound_contextvars(request_id="req-123"):
        await client.get("items", headers={"X-Extra": "1"})
    headers = seen[0].headers
    assert headers["x-request-id"] == "req-123"
    assert headers["x-client"] == "mcp"
    assert headers["x-extra"] == "1"
    assert headers["api-key"] == "k3y"
    assert "authorization" not in headers


async def test_app_auth_uses_client_credentials() -> None:
    client, tokens = client_for(lambda _: httpx2.Response(200), auth="app", scopes=["api://svc/.default"])
    assert await client.auth_headers() == {"Authorization": "Bearer app-token-for-api://svc/.default"}
    assert tokens.calls == [("app", ["api://svc/.default"], None)]


async def test_obo_exchanges_the_callers_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend_module, "user_assertion", lambda: "user-token")
    client, tokens = client_for(
        lambda _: httpx2.Response(200), auth_enabled=True, auth="obo", scopes=["api://svc/.default"]
    )
    assert await client.auth_headers() == {"Authorization": "Bearer obo-token-for-api://svc/.default"}
    assert tokens.calls == [("obo", ["api://svc/.default"], "user-token")]


async def test_passthrough_forwards_the_callers_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend_module, "user_assertion", lambda: "user-token")
    client, tokens = client_for(lambda _: httpx2.Response(200), auth_enabled=True, auth="passthrough")
    assert await client.auth_headers() == {"Authorization": "Bearer user-token"}
    assert tokens.calls == []


async def test_obo_without_a_user_token() -> None:
    client, _ = client_for(lambda _: httpx2.Response(200), auth_enabled=True, auth="obo", scopes=["s"])
    with pytest.raises(ToolError, match=r"needs a signed-in user"):
        await client.auth_headers()
    # With auth disabled (local development) the call goes out without Authorization instead.
    client, _ = client_for(lambda _: httpx2.Response(200), auth_enabled=False, auth="obo", scopes=["s"])
    assert await client.auth_headers() == {}


def sse_body(*lines: str) -> bytes:
    return "".join(f"{line}\n\n" for line in lines).encode()


async def test_stream_collects_text_and_followups() -> None:
    body = sse_body(
        'data: {"type":"status","value":"thinking"}',
        'data: {"type":"streaming","value":"Hel"}',
        'data: {"type":"streaming","value":"lo"}',
        'data: {"type":"followup","value":["Why?"]}',
    )
    client, _ = client_for(
        lambda _: httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})
    )
    result = await client.stream("POST", "chat", json={"q": 1}, decoder=sse.typed())
    assert (result.text, result.followups, result.event_count) == ("Hello", ["Why?"], 4)


async def test_stream_error_status_is_a_backend_error() -> None:
    client, _ = client_for(lambda _: httpx2.Response(503, json={"title": "Busy"}))
    with pytest.raises(BackendError) as caught:
        await client.stream("GET", "chat")
    assert str(caught.value) == "The svc service failed (503); try again later."


async def test_stream_wrong_content_type() -> None:
    client, _ = client_for(lambda _: httpx2.Response(200, json={"not": "a stream"}))
    with capture_logs() as logs, pytest.raises(BackendError) as caught:
        await client.stream("GET", "chat")
    assert str(caught.value) == "The svc service returned an unexpected response."
    assert "did not answer with an event stream" in logs[-1]["cause"]


def test_unknown_backend_is_logged_with_the_configured_ones() -> None:
    client_for(lambda _: httpx2.Response(200))
    with capture_logs() as logs, pytest.raises(ToolError) as caught:
        backend("nope")
    assert str(caught.value) == "The nope service is not configured on this server."
    assert "svc" in logs[-1]["configured"]
