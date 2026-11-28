"""The "diagnostics" feature: troubleshooting tools, callable from the MCP Inspector or the agent.

    diagnostics_whoami          who the server thinks the caller is (key token claims, never the token)
    diagnostics_check_backend   config -> token -> HTTP for one backend, each step reported

These describe the server's plumbing (backends, tokens), which a production agent should not see:
off by default, switched on for development in config.local.yaml (`features: {diagnostics: true}`).
"""

from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from ..core import tokens
from ..core.auth import current_user, user_assertion
from ..core.backend import backend
from ..core.checks import CheckStep, run_checks
from ..core.runtime import runtime

mcp = FastMCP("diagnostics", instructions="Troubleshoot sign-in and backend connectivity.")


class WhoAmI(BaseModel):
    auth_enabled: bool = Field(description="Whether this server validates bearer tokens")
    user: str
    oid: str | None = None
    token: dict[str, Any] = Field(default_factory=dict, description="Key claims of the caller's token")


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
    name: Annotated[str, Field(description="Backend name, configured or from the catalog, e.g. 'orders'")],
) -> BackendCheck:
    """Check one backend step by step: configuration, token, then an HTTP GET.

    Gets a token the way the backend's auth mode says (On-Behalf-Of or app token) and GETs its probe
    path. Reports every step instead of stopping at the first failure.
    """
    rt = runtime()
    try:
        client = backend(name)  # a published catalog backend first, then backends: in the configuration
    except ToolError:
        known = sorted({*rt.settings.backends, *(rt.catalog.snapshot.backends if rt.catalog else {})})
        detail = f"not in the configuration or the catalog (configured: {', '.join(known)})"
        return BackendCheck(backend=name, ok=False, steps=[CheckStep(step="config", ok=False, detail=detail)])

    steps = await run_checks(client, rt.http)
    return BackendCheck(backend=client.name, ok=all(step.ok for step in steps), steps=steps)
