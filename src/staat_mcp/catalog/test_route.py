"""POST /catalog/test: run a draft ToolSpec once, as the caller, and answer with a trace of the call.

A tool without a backend calls nothing: the answer is its arguments, as the MCP server's tool gives
them to its app, with an empty trace.

The draft can name any method and path, and a backend with auth `app` or `api_key` is called with
THIS server's credentials, so with auth on only the GPNs in catalog.admin_users may run it.
"""

import time
import uuid
from typing import Any

import httpx2
import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..core.auth import current_user
from ..core.backend import BackendClient, backend
from ..core.runtime import Runtime, runtime
from ..core.tokens import SECRET_HEADERS
from .specs import ToolSpec
from .tool import context_values, execute

log = structlog.get_logger(__name__)

REDACTED = "[redacted]"


class TestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    __test__ = False  # not a pytest class

    tool: ToolSpec
    arguments: dict[str, Any] = {}


def _forbidden(reason: str, error: str) -> JSONResponse:
    log.warning("catalog test refused", reason=reason, user=current_user().id)
    return JSONResponse({"ok": False, "reason": reason, "error": error}, status_code=403)


def _refused(rt: Runtime) -> JSONResponse | None:
    """401 without a valid token, 403 unless its GPN is in catalog.admin_users; None when the caller
    may test.

    FastMCP checks bearer tokens on every request with this server's EntraJWTVerifier, but only
    /mcp refuses requests without a valid one; this route refuses them itself.
    """
    if not rt.settings.auth.enabled:
        return None
    access = get_access_token()
    if access is None:
        return JSONResponse(
            {"ok": False, "error": "A valid bearer token for this server is required."},
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )
    claim = rt.settings.auth.gpn_claim
    gpn = (access.claims or {}).get(claim)
    if not isinstance(gpn, str) or not gpn:
        return _forbidden(
            "no_gpn_claim",
            f"Your token has no {claim!r} claim with your GPN, so this server cannot check whether you "
            "may test catalog tools.",
        )
    if gpn not in rt.settings.catalog.admin_users:
        return _forbidden(
            "not_admin_user",
            f"Your GPN {gpn} is not in catalog.admin_users, so you may not test catalog tools.",
        )
    return None


def _traced_runtime(rt: Runtime, trace: dict[str, Any], secret_headers: set[str]) -> Runtime:
    """A Runtime like `rt` whose HTTP client also writes the request and response into `trace`."""
    # Event hooks belong to an HTTP client, not to a request. The shared client (rt.http) serves
    # every concurrent tool call, so hooks on it would trace those too; a client of its own, used
    # for this one call and closed after it, sees only this call, for REST and SSE alike.
    traced = Runtime(settings=rt.settings, tokens=rt.tokens, transport=rt.transport, catalog=rt.catalog)

    async def on_request(request: httpx2.Request) -> None:
        trace["method"] = request.method
        trace["url"] = str(request.url)
        trace["request_headers"] = {
            name: REDACTED if name.lower() in secret_headers else value
            for name, value in request.headers.multi_items()
        }
        trace["request_body"] = request.content.decode(errors="replace") or None

    async def on_response(response: httpx2.Response) -> None:
        trace["status"] = response.status_code
        if not response.headers.get("content-type", "").startswith("text/event-stream"):
            trace["response_body"] = (await response.aread()).decode(errors="replace")

    traced.http.event_hooks["request"].append(on_request)
    traced.http.event_hooks["response"].append(on_response)
    return traced


async def catalog_test(request: Request) -> JSONResponse:
    """Run a draft tool once, as the caller, against a published (or configured) backend."""
    rt = runtime()
    if (refusal := _refused(rt)) is not None:
        return refusal
    try:
        body = TestRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(p) for p in error['loc']) or '(body)'}: {error['msg']}" for error in exc.errors()
        ]
        return JSONResponse({"ok": False, "error": "Invalid test request.", "problems": problems}, 422)

    spec = body.tool
    trace: dict[str, Any] = {
        "method": None,
        "url": None,
        "request_headers": None,
        "request_body": None,
        "status": None,
    }
    sse_events: list[dict[str, Any]] = []
    request_id = uuid.uuid4().hex[:12]
    if spec.backend is None:
        # Nothing to call: the tool answers with its arguments (tool.py), so the trace stays empty.
        trace |= {"duration_ms": 0, "response_body": None}
        return JSONResponse(
            {"ok": True, "result": body.arguments, "error": None, "trace": trace, "request_id": request_id}
        )
    outcome: dict[str, Any] = {"ok": False, "result": None, "error": None}
    with structlog.contextvars.bound_contextvars(
        request_id=request_id, tool=spec.tool_name, user=current_user().id, test=True
    ):
        log.info("catalog test")
        started = time.perf_counter()
        traced: Runtime | None = None
        try:
            client = backend(spec.backend)
            secret_headers = SECRET_HEADERS | {client.cfg.api_key_header.lower()}
            traced = _traced_runtime(rt, trace, secret_headers)
            client = BackendClient(client.name, client.cfg, traced)
            # As the caller: ${context.user_gpn} and the others are the tester's own.
            variables = rt.catalog.snapshot.context if rt.catalog else {}
            context = context_values(variables, current_user().claims)
            data = await execute(spec, body.arguments, client, context=context, sse_events=sse_events)
            outcome |= {"ok": True, "result": data}
        except ToolError as exc:
            outcome["error"] = str(exc)
        except Exception as exc:
            log.exception("catalog test failed unexpectedly")
            outcome["error"] = f"Unexpected error: {type(exc).__name__}: {exc}"
        finally:
            if traced is not None:
                await traced.aclose()
        trace["duration_ms"] = round((time.perf_counter() - started) * 1000)
    if spec.mode == "sse":
        trace["sse_events"] = sse_events
    else:
        trace.setdefault("response_body", None)
    return JSONResponse({**outcome, "trace": trace, "request_id": request_id})
