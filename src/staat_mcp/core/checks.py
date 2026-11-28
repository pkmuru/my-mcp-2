"""Checking one backend step by step: configuration, token, then an HTTP GET of its probe path.

Used by `staat-mcp check --probe` (no signed-in user) and the diagnostics_check_backend tool (with
the caller's token). Every step is reported; a failed step does not stop the ones after it.
"""

import time

import httpx2
from fastmcp.exceptions import ToolError
from pydantic import BaseModel

from . import tokens
from .backend import BackendClient, root_cause

# Backends whose token is made from the signed-in user's token.
_USER_AUTH = ("obo", "passthrough")


class CheckStep(BaseModel):
    step: str
    ok: bool
    detail: str


async def run_checks(
    client: BackendClient, http: httpx2.AsyncClient, *, signed_in: bool = True
) -> list[CheckStep]:
    """The steps for one backend.

    signed_in=False: there is no user (the CLI). obo and passthrough backends are called without a
    token, and any HTTP answer counts: it proves DNS, TLS and routing, which is all the CLI can test.
    """
    cfg = client.cfg
    config = f"{cfg.base_url} auth={cfg.auth} scopes={cfg.scopes or '-'}"
    steps = [CheckStep(step="config", ok=True, detail=config)]

    headers: dict[str, str] = {}
    user_needed = cfg.auth in _USER_AUTH and not signed_in
    if user_needed:
        detail = f"not tested: auth={cfg.auth} needs a signed-in user (try diagnostics_check_backend)"
        steps.append(CheckStep(step="token", ok=True, detail=detail))
    else:
        try:
            headers = await client.auth_headers()
            bearer = headers.get("Authorization", "").removeprefix("Bearer ")
            detail = tokens.describe(bearer) if bearer else f"no bearer token sent (auth={cfg.auth})"
            steps.append(CheckStep(step="token", ok=True, detail=detail))
        except ToolError as exc:  # TokenError: Entra ID refused, or could not be reached
            steps.append(CheckStep(step="token", ok=False, detail=str(exc)))

    url = client.url(cfg.probe_path)
    started = time.perf_counter()
    try:
        response = await http.get(url, headers=headers, timeout=cfg.timeout_seconds)
    except httpx2.HTTPError as exc:
        steps.append(CheckStep(step="http", ok=False, detail=f"GET {url} failed: {root_cause(exc)}"))
        return steps
    ms = round((time.perf_counter() - started) * 1000)
    status = response.status_code
    ok = status < 400 or not signed_in
    detail = f"GET {url} -> {status} {response.reason_phrase} in {ms}ms"
    steps.append(CheckStep(step="http", ok=ok, detail=detail))
    return steps
