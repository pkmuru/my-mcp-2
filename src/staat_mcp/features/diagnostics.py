"""The "diagnostics" feature: troubleshooting tools, callable from the MCP Inspector or the agent.

    diagnostics_whoami          who the server thinks the caller is (key token claims, never the token)
    diagnostics_check_backend   config -> token -> HTTP for one backend, each step reported

These describe the server's plumbing (backends, tokens), which a production agent should not see:
off by default, switched on for development in config.local.yaml (features.diagnostics.enabled).
"""

import time
from typing import Annotated, Any

import httpx2
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from ..core import tokens
from ..core.auth import current_user, user_assertion
from ..core.backend import backend, root_cause
from ..core.runtime import runtime

mcp = FastMCP("diagnostics", instructions="Troubleshoot sign-in and backend connectivity.")


class WhoAmI(BaseModel):
    auth_enabled: bool = Field(description="Whether this server validates bearer tokens")
    user: str
    oid: str | None = None
    token: dict[str, Any] = Field(default_factory=dict, description="Key claims of the caller's token")


class CheckStep(BaseModel):
    step: str
    ok: bool
    detail: str


class BackendCheck(BaseModel):
    backend: str
    ok: bool
    steps: list[CheckStep]


@mcp.tool(annotations={"readOnlyHint": True})
async def whoami() -> WhoAmI:
    """Show who this server thinks the caller is.

    Returns the user, object id and key claims (aud, scp, exp, ...) of the bearer token the server
    received, never the token itself. Use to troubleshoot sign-in problems.
    """
    user = current_user()
    assertion = user_assertion()
    return WhoAmI(
        auth_enabled=runtime().settings.auth.enabled,
        user=user.id,
        oid=user.oid,
        token=tokens.summary(assertion) if assertion else {},
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def check_backend(
    name: Annotated[str, Field(description="Backend name from the server configuration, e.g. 'orders'")],
) -> BackendCheck:
    """Check one backend step by step: configuration, token, then an HTTP GET.

    Gets a token the way the backend's auth mode says (On-Behalf-Of or app token) and GETs its probe
    path. Reports every step instead of stopping at the first failure.
    """
    steps: list[CheckStep] = []

    configured = runtime().settings.backends
    if name.lower() not in configured:
        detail = f"not under backends: in the configuration (configured: {', '.join(sorted(configured))})"
        return BackendCheck(backend=name, ok=False, steps=[CheckStep(step="config", ok=False, detail=detail)])
    client = backend(name)
    cfg = client.cfg
    steps.append(
        CheckStep(step="config", ok=True, detail=f"{cfg.base_url} auth={cfg.auth} scopes={cfg.scopes or '-'}")
    )

    headers: dict[str, str] = {}
    try:
        headers = await client.auth_headers()
        bearer = headers.get("Authorization", "").removeprefix("Bearer ")
        detail = tokens.describe(bearer) if bearer else f"no bearer token sent (auth={cfg.auth})"
        steps.append(CheckStep(step="token", ok=True, detail=detail))
    except ToolError as exc:
        steps.append(CheckStep(step="token", ok=False, detail=str(exc)))

    url = client.url(cfg.probe_path)
    started = time.perf_counter()
    try:
        response = await runtime().http.get(url, headers=headers, timeout=cfg.timeout_seconds)
        ms = round((time.perf_counter() - started) * 1000)
        steps.append(
            CheckStep(
                step="http",
                ok=response.status_code < 400,
                detail=f"GET {url} -> {response.status_code} {response.reason_phrase} in {ms}ms",
            )
        )
    except httpx2.HTTPError as exc:
        steps.append(CheckStep(step="http", ok=False, detail=f"GET {url} failed: {root_cause(exc)}"))

    return BackendCheck(backend=client.name, ok=all(step.ok for step in steps), steps=steps)
