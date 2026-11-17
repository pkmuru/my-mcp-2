"""The outgoing HTTP client: one pooled httpx2.AsyncClient per process.

TLS verification follows `tls.verify` (false / true / CA bundle path). With `logging.http_trace` on,
event hooks log every request and response in full on the "staat_mcp.http" logger:

    --> POST https://backend/chat  headers={...}  body=...
    <-- 200 POST https://backend/chat  12ms  headers={...}  body=...

SSE bodies are not read by the hook (that would hold the stream back until it ends); the backend
client logs each event as it arrives instead.
"""

import ssl
import time
from typing import Any

import httpx2
import structlog

from .. import __version__
from ..logs import truncate
from ..settings import Settings
from .tokens import mask_header

trace_log = structlog.get_logger("staat_mcp.http")

_STARTED = "staat_mcp.started"


def ssl_verify(verify: bool | str) -> bool | ssl.SSLContext:
    """httpx2's `verify` for a tls.verify setting; a CA bundle path becomes an SSLContext."""
    if isinstance(verify, str):
        return ssl.create_default_context(cafile=verify)
    return verify


def _headers(headers: httpx2.Headers, settings: Settings) -> dict[str, str]:
    return {
        name: mask_header(name, value, show_tokens=settings.logging.show_tokens)
        for name, value in headers.multi_items()
    }


def _body(content: bytes, settings: Settings) -> str:
    return truncate(content.decode(errors="replace"), settings.logging.max_body_chars) if content else ""


def _trace_hooks(settings: Settings) -> dict[str, list[Any]]:
    async def on_request(request: httpx2.Request) -> None:
        request.extensions[_STARTED] = time.perf_counter()
        try:
            body = _body(request.content, settings)
        except httpx2.RequestNotRead:
            body = "(streamed)"
        trace_log.info(
            f"--> {request.method} {request.url}", headers=_headers(request.headers, settings), body=body
        )

    async def on_response(response: httpx2.Response) -> None:
        request = response.request
        started = request.extensions.get(_STARTED)
        elapsed = round((time.perf_counter() - started) * 1000) if started else None
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            body = "(event stream: events follow)"
        else:
            body = _body(await response.aread(), settings)
        trace_log.info(
            f"<-- {response.status_code} {request.method} {request.url}",
            ms=elapsed,
            headers=_headers(response.headers, settings),
            body=body,
        )

    return {"request": [on_request], "response": [on_response]}


def create_http_client(
    settings: Settings, transport: httpx2.AsyncBaseTransport | None = None
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        verify=ssl_verify(settings.tls.verify),
        transport=transport,
        follow_redirects=False,  # a redirect from an API is usually a sign-in page; say so instead
        timeout=httpx2.Timeout(30.0),
        limits=httpx2.Limits(max_connections=100, max_keepalive_connections=20),
        headers={"User-Agent": f"staat-mcp/{__version__}"},
        event_hooks=_trace_hooks(settings) if settings.logging.http_trace else None,
    )
