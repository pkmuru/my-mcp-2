"""Calling a backend from a tool.

    order  = await backend("orders").get("order", path_params={"order_id": order_id})
    answer = await backend("assistant").stream("POST", "chat", json={...}, decoder=sse.typed(), ctx=ctx)

A tool names an endpoint ("order"), not a path: the path is backends.<name>.endpoints.<endpoint> in
config.yaml (order: /orders/{order_id}), so a backend that moves or renames an endpoint is a config
change, not a code change. The HTTP method and the body stay in the tool, which builds the body.
Catalog tools (staat_mcp.catalog) carry their own path instead, so a literal path that starts with
"/" works too: backend("orders").get("/orders/{order_id}", path_params=...).

Each call:
  - is authorized the way backends.<name>.auth says (OBO, app token, passthrough, API key, none),
  - carries the tool call's request id as x-request-id, so backend logs can be matched to ours,
  - is logged with status and timing (bodies too with logging.payloads),
  - turns every failure into a BackendError (a ToolError).

Errors are written for two readers. The agent gets a short, service-level message it can act on or
relay ("The orders service rejected the request (400): quantity: must be positive"), never URLs,
configuration or token details, because it should reason about what the tools do, not how they
are served. The message ends with a reference (the tool call's request id); the log lines with that
id carry everything a developer needs: URL, status, body, root cause and a hint.
"""

import json
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import anyio
import httpx2
import structlog
from fastmcp import Context
from fastmcp.exceptions import ToolError

from ..logs import truncate
from ..settings import BackendSettings
from . import sse
from .auth import TokenError, user_assertion
from .errors import BackendError, problem_text, with_reference
from .http import trace_log
from .runtime import Runtime, runtime

log = structlog.get_logger(__name__)


def root_cause(exc: BaseException) -> str:
    """The innermost exception: the refused connection, DNS failure or certificate error itself."""
    seen = exc
    while (inner := seen.__cause__ or seen.__context__) is not None and inner is not seen:
        seen = inner
    return f"{type(seen).__name__}: {seen}" if str(seen) else type(seen).__name__


class BackendClient:
    def __init__(self, name: str, cfg: BackendSettings, rt: Runtime):
        self.name = name
        self.cfg = cfg
        self._rt = rt

    def url(self, path: str = "") -> str:
        return f"{self.cfg.base_url}/{path.lstrip('/')}" if path else self.cfg.base_url

    def endpoint_url(self, endpoint: str, path_params: Mapping[str, Any] | None = None) -> str:
        """The URL of backends.<name>.endpoints.<endpoint>, or of a literal path ("/orders/{id}"),
        with its {parameters} filled in.

        Values are percent-encoded, so each stays one path segment ("a/b" cannot reach another path).
        """
        path = endpoint if endpoint.startswith("/") else self.cfg.endpoints.get(endpoint)
        if path is None:
            log.error(
                f"endpoint is not configured: add it under backends.{self.name}.endpoints in config.yaml",
                backend=self.name,
                endpoint=endpoint,
                configured=sorted(self.cfg.endpoints),
            )
            raise ToolError(with_reference(f"The {self.name} service is not configured on this server."))
        encoded = {name: quote(str(value), safe="") for name, value in (path_params or {}).items()}
        return self.url(path.format_map(encoded))

    # --- authorization -------------------------------------------------------------------------

    async def auth_headers(self) -> dict[str, str]:
        cfg = self.cfg
        match cfg.auth:
            case "none":
                return {}
            case "api_key":
                return {cfg.api_key_header: cfg.api_key.get_secret_value()}
            case "app":
                return {"Authorization": f"Bearer {await self._rt.tokens.for_app(cfg.scopes)}"}
            case "obo" | "passthrough":
                assertion = user_assertion()
                if assertion is None:
                    if not self._rt.settings.auth.enabled:
                        log.debug("auth disabled: calling without Authorization", backend=self.name)
                        return {}
                    raise ToolError(
                        with_reference("This tool needs a signed-in user, but the request has no user token.")
                    )
                if cfg.auth == "passthrough":
                    return {"Authorization": f"Bearer {assertion}"}
                return {
                    "Authorization": f"Bearer {await self._rt.tokens.on_behalf_of(cfg.scopes, assertion)}"
                }

    async def _headers(self, extra: dict[str, str] | None) -> dict[str, str]:
        request_id = structlog.contextvars.get_contextvars().get("request_id")
        headers = {"x-request-id": request_id} if request_id else {}
        try:
            authorization = await self.auth_headers()
        except TokenError as exc:  # TokenBroker has logged Entra ID's answer and a hint
            raise BackendError(
                self.name, with_reference(f"Could not get access to the {self.name} service for this user.")
            ) from exc
        # Later wins: the backend's fixed headers, then the tool's, then authorization.
        return headers | self.cfg.headers | (extra or {}) | authorization

    # --- errors --------------------------------------------------------------------------------

    def _status_error(self, method: str, url: str, response: httpx2.Response, body: str) -> BackendError:
        status = response.status_code
        problem = problem_text(body)
        hint = None
        if 300 <= status < 400:
            hint = (
                f"redirected to {response.headers.get('location')!r}: APIs rarely redirect, usually "
                f"backends.{self.name}.base_url is wrong or a sign-in page answered instead of the API"
            )
        elif status in (401, 403):
            hint = (
                f"credentials refused: check backends.{self.name}.auth ({self.cfg.auth}) "
                f"and scopes {self.cfg.scopes}"
            )
        log.error(
            "backend answered with an error",
            backend=self.name,
            method=method,
            url=url,
            status=status,
            body=truncate(body, self._rt.settings.logging.max_body_chars),
            hint=hint,
        )
        return BackendError(
            self.name, with_reference(self._describe(status, problem)), status=status, body=body
        )

    def _describe(self, status: int, problem: str | None) -> str:
        """What the agent is told about an error status: the service's own words, no plumbing."""
        service = f"The {self.name} service"
        detail = f": {problem}" if problem else ""
        if status < 400:
            return f"{service} is not available right now."
        if status in (401, 403):
            return f"{service} refused access for this user ({status}){detail}."
        if status == 404:
            return f"{service} found nothing for this request (404){detail}."
        if status == 429:
            return f"{service} is busy; try again shortly (429)."
        if status < 500:
            return f"{service} rejected the request ({status}){detail}."
        return f"{service} failed ({status}); try again later."

    def _unreachable(
        self, method: str, url: str, cause: str, exc: BaseException, message: str
    ) -> BackendError:
        """`cause` (technical) goes to the log; `message` (service-level) to the agent."""
        debug = self._rt.settings.logging.debug
        log.error(
            "backend call failed",
            backend=self.name,
            method=method,
            url=url,
            cause=cause,
            exc_info=exc if debug else None,
        )
        return BackendError(self.name, with_reference(message))

    # --- request / response --------------------------------------------------------------------

    async def request(
        self,
        method: str,
        endpoint: str,
        *,
        path_params: Mapping[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Call one of the backend's endpoints, or a literal path (see endpoint_url).

        Returns the parsed JSON body (None when empty), or the text if it is not JSON.
        """
        url = self.endpoint_url(endpoint, path_params)
        settings = self._rt.settings
        request_headers = await self._headers(headers)
        if settings.logging.payloads and json is not None:
            log.debug(
                "backend request body",
                backend=self.name,
                body=truncate(str(json), settings.logging.max_body_chars),
            )

        started = time.perf_counter()
        try:
            response = await self._rt.http.request(
                method,
                url,
                params=params,
                json=json,
                headers=request_headers,
                timeout=self.cfg.timeout_seconds,
            )
        except httpx2.TimeoutException as exc:
            timeout = self.cfg.timeout_seconds
            raise self._unreachable(
                method,
                url,
                f"no response within {timeout:g}s (timeout_seconds)",
                exc,
                f"The {self.name} service did not answer within {timeout:g}s; try again later.",
            ) from exc
        except httpx2.HTTPError as exc:
            raise self._unreachable(
                method,
                url,
                root_cause(exc),
                exc,
                f"The {self.name} service is not reachable right now; try again later.",
            ) from exc

        log.info(
            "backend call",
            backend=self.name,
            method=method,
            url=str(response.request.url),
            status=response.status_code,
            ms=round((time.perf_counter() - started) * 1000),
            bytes=len(response.content),
        )
        if response.status_code >= 300:
            raise self._status_error(method, url, response, response.text)
        if settings.logging.payloads:
            log.debug(
                "backend response body",
                backend=self.name,
                body=truncate(response.text, settings.logging.max_body_chars),
            )

        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.text

    async def get(self, endpoint: str, **kwargs: Any) -> Any:
        return await self.request("GET", endpoint, **kwargs)

    async def post(self, endpoint: str, **kwargs: Any) -> Any:
        return await self.request("POST", endpoint, **kwargs)

    async def put(self, endpoint: str, **kwargs: Any) -> Any:
        return await self.request("PUT", endpoint, **kwargs)

    async def patch(self, endpoint: str, **kwargs: Any) -> Any:
        return await self.request("PATCH", endpoint, **kwargs)

    async def delete(self, endpoint: str, **kwargs: Any) -> Any:
        return await self.request("DELETE", endpoint, **kwargs)

    # --- server-sent events --------------------------------------------------------------------

    async def stream(
        self,
        method: str,
        endpoint: str,
        *,
        path_params: Mapping[str, Any] | None = None,
        decoder: sse.Decoder | None = None,
        ctx: Context | None = None,
        passthrough: bool = False,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
    ) -> sse.StreamResult:
        """Read an SSE endpoint to the end, passing it on to the client while it arrives.

        What the client gets live, one MCP progress notification each (needs `ctx`):
          passthrough=False  the decoded pieces: answer text as is, status as "[status] thinking"
          passthrough=True   every backend event unchanged, in SSE format ("event: ...\\ndata: ...\\n\\n"),
                             for clients that already understand the backend's events
        Either way the returned StreamResult holds the whole decoded answer, which is what the tool
        returns. `decoder` says how events are read (default sse.text()).
        """
        decoder = decoder or sse.text()
        url = self.endpoint_url(endpoint, path_params)
        cfg = self.cfg
        request_headers = await self._headers(headers)
        timeout = httpx2.Timeout(cfg.timeout_seconds, read=cfg.stream_idle_timeout_seconds)

        result = sse.StreamResult()
        started = time.perf_counter()
        try:
            with anyio.fail_after(cfg.stream_total_timeout_seconds):
                async with self._rt.http.sse(
                    url, method=method, params=params, json=json, headers=request_headers, timeout=timeout
                ) as source:
                    response = source.response
                    if response.status_code >= 300:
                        body = (await response.aread()).decode(errors="replace")
                        raise self._status_error(method, url, response, body)
                    log.debug(
                        "backend stream connected", backend=self.name, url=url, status=response.status_code
                    )

                    async for event in source:
                        await self._on_event(event, decoder, result, ctx, passthrough)
        except BackendError:
            raise
        except TimeoutError as exc:
            total = cfg.stream_total_timeout_seconds
            raise self._unreachable(
                method,
                url,
                f"the stream did not finish within {total:g}s (stream_total_timeout_seconds) "
                f"after {result.event_count} events",
                exc,
                f"The {self.name} service did not finish its answer within {total:g}s; try again later.",
            ) from exc
        except httpx2.ReadTimeout as exc:
            idle = cfg.stream_idle_timeout_seconds
            raise self._unreachable(
                method,
                url,
                f"no event for {idle:g}s (stream_idle_timeout_seconds) after {result.event_count} events",
                exc,
                f"The {self.name} service stopped responding; try again later.",
            ) from exc
        except httpx2.SSEError as exc:
            raise self._unreachable(
                method,
                url,
                f"the backend did not answer with an event stream: {exc}",
                exc,
                f"The {self.name} service returned an unexpected response.",
            ) from exc
        except httpx2.HTTPError as exc:
            raise self._unreachable(
                method,
                url,
                f"{root_cause(exc)} (after {result.event_count} events)",
                exc,
                f"The {self.name} service is not reachable right now; try again later.",
            ) from exc

        log.info(
            "backend stream done",
            backend=self.name,
            method=method,
            url=url,
            events=result.event_count,
            chars=len(result.text),
            followups=len(result.followups),
            ms=round((time.perf_counter() - started) * 1000),
        )
        return result

    async def _on_event(
        self,
        event: httpx2.ServerSentEvent,
        decoder: sse.Decoder,
        result: sse.StreamResult,
        ctx: Context | None,
        passthrough: bool,
    ) -> None:
        """One backend event: log it, add what the decoder finds to the result, tell the client."""
        result.event_count += 1
        log_settings = self._rt.settings.logging
        if log_settings.http_trace:
            trace_log.info(f"<-- SSE #{result.event_count} {event.event}", data=event.data)
        elif log_settings.payloads:
            log.debug(
                "sse event", n=result.event_count, sse_event=event.event, data=truncate(event.data, 300)
            )

        live: list[str] = []
        for item in decoder(event):
            match item.kind:
                case "text":
                    result.text += item.value
                    live.append(item.value)
                case "status":
                    log.debug("backend status", backend=self.name, status=item.value)
                    live.append(f"{sse.STATUS_PREFIX}{item.value}")
                case "followup":
                    result.followups.append(item.value)
                case "event":
                    result.events.append(item.value)
                    live.append(json.dumps(item.value, ensure_ascii=False))
        if passthrough:
            live = [sse.wire(event)]  # the event itself instead of what was decoded from it

        if ctx is None:
            return
        for message in live:
            # Progress notifications are the protocol's live channel (MCP log notifications are
            # deprecated since 2026-07-28). The counter must grow with every notification.
            result.updates += 1
            await ctx.report_progress(progress=result.updates, message=message)


def backend(name: str) -> BackendClient:
    """The backend named `name`: from the published catalog if it has one, else backends: in the
    configuration, so a catalog backend replaces a configured one of the same name."""
    rt = runtime()
    published = rt.catalog.snapshot.backends if rt.catalog else {}
    cfg = published.get(name.lower()) or rt.settings.backends.get(name.lower())
    if cfg is None:
        log.error(
            "backend is not configured: add it under backends: in config.yaml or publish it in the catalog",
            backend=name,
            configured=sorted({*published, *rt.settings.backends}),
        )
        raise ToolError(with_reference(f"The {name} service is not configured on this server."))
    return BackendClient(name.lower(), cfg, rt)
