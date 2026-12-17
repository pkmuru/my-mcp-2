"""The published catalog, kept fresh in the background.

Every catalog.refresh_seconds the server GETs {catalog.base_url}/api/catalog/published with
If-None-Match. 304: nothing changed. 200: a new Snapshot is built and replaces the old one in a
single assignment, so a tool call sees either the old catalog or the new one, never a mix.

Nothing here stops the server. If the API cannot be reached or answers nonsense, at startup or
later, the failure is logged, the last good snapshot (or the empty one) stays, and the next round
tries again. A record that does not validate is logged and skipped; the others still load.
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Literal

import anyio
import httpx2
import structlog
from pydantic import ValidationError

from ..core.backend import root_cause
from ..core.runtime import Runtime
from ..settings import BackendSettings, Settings
from .specs import AppSpec, BackendSpec, ContextSpec, ToolSpec

log = structlog.get_logger(__name__)

PUBLISHED_PATH = "/api/catalog/published"
FETCH_TIMEOUT_SECONDS = 10.0

State = Literal["starting", "ok", "unavailable"]


@dataclass(frozen=True)
class Snapshot:
    """One published version of the catalog. Backends are enabled only and have their keys resolved;
    tools are by agent-facing name (<group>_<name>), enabled or not; apps are enabled only; context
    variables are by name."""

    version: str | None = None
    etag: str | None = None
    backends: Mapping[str, BackendSettings] = field(default_factory=lambda: MappingProxyType({}))
    tools: Mapping[str, ToolSpec] = field(default_factory=lambda: MappingProxyType({}))
    apps: Mapping[str, AppSpec] = field(default_factory=lambda: MappingProxyType({}))
    context: Mapping[str, ContextSpec] = field(default_factory=lambda: MappingProxyType({}))


def _problems(exc: ValidationError) -> list[str]:
    return [
        f"{'.'.join(str(part) for part in error['loc']) or '(record)'}: {error['msg']}"
        for error in exc.errors()
    ]


def _name(raw: Any) -> Any:
    return raw.get("name") if isinstance(raw, dict) else None


def build_snapshot(payload: Any, settings: Settings, etag: str | None = None) -> Snapshot:
    """A Snapshot from the API's JSON. Raises ValueError only if the payload as a whole is unusable."""
    if not isinstance(payload, dict) or not isinstance(payload.get("version"), str):
        raise ValueError('expected {"version": "...", "backends": [...], "tools": [...]}')

    backends: dict[str, BackendSettings] = {}
    for raw in payload.get("backends") or []:
        try:
            spec = BackendSpec.model_validate(raw)
        except ValidationError as exc:
            log.error("catalog backend skipped: invalid", backend=_name(raw), problems=_problems(exc))
            continue
        if not spec.enabled:
            continue
        if spec.auth == "api_key" and spec.api_key_ref.lower() not in settings.secrets:
            log.warning(
                f"catalog backend {spec.name}: secret {spec.api_key_ref!r} is not set; "
                "add it under secrets: (config.local.yaml or STAAT_MCP__SECRETS__<NAME>)",
                backend=spec.name,
            )
        backends[spec.name] = spec.resolve(settings.secrets)

    # A catalog published before the API had apps has no "apps".
    apps: dict[str, AppSpec] = {}
    for raw in payload.get("apps") or []:
        try:
            app = AppSpec.model_validate(raw)
        except ValidationError as exc:
            log.error("catalog app skipped: invalid", app=_name(raw), problems=_problems(exc))
            continue
        if app.enabled:
            apps[app.name] = app

    # A catalog published before the API had context variables has no "context".
    context: dict[str, ContextSpec] = {}
    for raw in payload.get("context") or []:
        try:
            variable = ContextSpec.model_validate(raw)
        except ValidationError as exc:
            log.error(
                "catalog context variable skipped: invalid", context=_name(raw), problems=_problems(exc)
            )
            continue
        context[variable.name] = variable

    tools: dict[str, ToolSpec] = {}
    for raw in payload.get("tools") or []:
        try:
            tool = ToolSpec.model_validate(raw)
        except ValidationError as exc:
            log.error("catalog tool skipped: invalid", tool=_name(raw), problems=_problems(exc))
            continue
        if tool.tool_name in tools:
            log.error("catalog tool skipped: the catalog has another tool of this name", tool=tool.tool_name)
            continue
        if tool.backend is None:
            # It calls nothing and only opens its app: without the app it would do nothing at all.
            if tool.app not in apps:
                log.error(
                    "catalog tool skipped: it has no backend and its app is not published or enabled",
                    tool=tool.tool_name,
                    app=tool.app,
                )
                continue
        elif tool.backend not in backends and tool.backend not in settings.backends:
            log.error(
                "catalog tool skipped: its backend is not published or configured",
                tool=tool.tool_name,
                backend=tool.backend,
            )
            continue
        if unknown := sorted(tool.context_names - set(context)):
            # Served anyway, it would call its backend without the user's GPN or email.
            log.error(
                "catalog tool skipped: it names context variables the catalog does not publish",
                tool=tool.tool_name,
                context=unknown,
            )
            continue
        if tool.app is not None and tool.app not in apps:
            log.warning(
                "catalog tool served without its app: the app is not published or enabled",
                tool=tool.tool_name,
                app=tool.app,
            )
        tools[tool.tool_name] = tool

    return Snapshot(
        version=payload["version"],
        etag=etag,
        backends=MappingProxyType(backends),
        tools=MappingProxyType(tools),
        apps=MappingProxyType(apps),
        context=MappingProxyType(context),
    )


class Catalog:
    """The current Snapshot (`.snapshot`, swapped whole) and the loop that refreshes it."""

    def __init__(self, rt: Runtime):
        self._rt = rt
        self._cfg = rt.settings.catalog
        self.snapshot = Snapshot()
        self.state: State = "starting"
        self.checked_at: datetime | None = None  # last answer from the API, 200 or 304

    @property
    def url(self) -> str:
        return f"{self._cfg.base_url}{PUBLISHED_PATH}"

    def status(self) -> dict[str, Any]:
        """For /health. No error details: the route is anonymous; the log has them."""
        return {
            "state": self.state,
            "version": self.snapshot.version,
            "tools": len(self.snapshot.tools),
            "checked_at": self.checked_at.isoformat() if self.checked_at else None,
        }

    async def refresh(self) -> bool:
        """Fetch once; True when the snapshot changed. Never raises (but lets cancellation through)."""
        try:
            changed = await self._fetch()
        except Exception as exc:
            self.state = "unavailable"
            log.error(
                "catalog not refreshed; keeping the last good one",
                url=self.url,
                version=self.snapshot.version,
                cause=root_cause(exc),
                exc_info=exc if self._rt.settings.logging.debug else None,
            )
            return False
        self.state = "ok"
        self.checked_at = datetime.now(UTC)
        return changed

    async def _fetch(self) -> bool:
        headers = {"Accept": "application/json"}
        if self.snapshot.etag:
            headers["If-None-Match"] = self.snapshot.etag
        if self._rt.settings.auth.enabled:
            headers["Authorization"] = f"Bearer {await self._rt.tokens.for_app(self._cfg.scopes)}"

        started = time.perf_counter()
        response = await self._rt.http.get(self.url, headers=headers, timeout=FETCH_TIMEOUT_SECONDS)
        ms = round((time.perf_counter() - started) * 1000)
        if response.status_code == 304:
            log.debug("catalog unchanged", version=self.snapshot.version, ms=ms)
            return False
        if response.status_code != 200:
            raise httpx2.HTTPStatusError(
                f"{response.status_code} {response.reason_phrase}: {response.text[:300]}",
                request=response.request,
                response=response,
            )
        snapshot = build_snapshot(response.json(), self._rt.settings, response.headers.get("etag"))
        self.snapshot = snapshot
        log.info(
            "catalog loaded",
            version=snapshot.version,
            backends=sorted(snapshot.backends),
            tools=sorted(name for name, tool in snapshot.tools.items() if tool.enabled),
            apps=sorted(snapshot.apps),
            context=sorted(snapshot.context),
            ms=ms,
        )
        return True

    async def run(self) -> None:
        """Refresh every catalog.refresh_seconds until cancelled."""
        while True:
            await anyio.sleep(self._cfg.refresh_seconds)
            await self.refresh()

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        """Load once (so the first tools/list already has the catalog), then refresh in the background.

        A plain task rather than an anyio task group: FastMCP may leave its lifespan in another task
        than the one that entered it, and a task group must be left where it was entered.
        """
        await self.refresh()
        task = asyncio.create_task(self.run(), name="catalog refresh")
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
