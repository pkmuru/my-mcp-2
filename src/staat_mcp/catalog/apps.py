"""Catalog apps: an AppSpec served as an MCP app (the io.modelcontextprotocol/ui extension).

A tool that names an app carries `_meta.ui.resourceUri` = ui://staat/<app> (tool.py). When the tool
is called, the host reads that resource and shows its HTML in a sandboxed iframe, then hands the page
the tool's input and result. A tool without a backend only opens its app: its result is its arguments.

The page gets its own data by calling tools through the host. The app's `tools` list the ones it may
call (`_meta["staat/tools"]`): Agent Workspace's chat allows those and the tools that open the app,
and refuses any other.

The HTML is the page staat-mcp-apps builds and deploys (`html_url`, about 1 KB). It is fetched
without a token, kept for catalog.refresh_seconds, and the last good copy is served while the page
cannot be fetched. Its scripts, styles and fonts load from the page's own origin, which the
resource's CSP allows (`_meta.ui.csp.resourceDomains`); they never pass through this server.
"""

import time
from collections.abc import Sequence
from typing import Any

import structlog
from fastmcp.apps import UI_MIME_TYPE
from fastmcp.exceptions import ResourceError
from fastmcp.resources import Resource
from fastmcp.server.providers import Provider
from fastmcp.utilities.versions import VersionSpec
from pydantic import ConfigDict, Field

from ..core.backend import root_cause
from ..core.runtime import runtime
from .snapshot import FETCH_TIMEOUT_SECONDS, Catalog, Snapshot
from .specs import AppSpec

log = structlog.get_logger(__name__)

PAGE_MAX_BYTES = 1_000_000  # a built page is about 1 KB; anything near this is not one
# Where a chat shows the app at first, when it is not inline: our own key, beside the spec's `ui`.
# Agent Workspace's chat reads it; other hosts ignore it and place the app themselves.
DISPLAY_META_KEY = "staat/display"
# The tools the page may call through the host, besides the tools that open it: our own key too.
TOOLS_META_KEY = "staat/tools"


def app_uri(name: str) -> str:
    return f"ui://staat/{name}"


class Pages:
    """The apps' HTML by URL: fetched when first read, again after catalog.refresh_seconds."""

    def __init__(self) -> None:
        self._kept: dict[str, tuple[float, str]] = {}  # url -> (fetched at, html)

    def keep_only(self, urls: set[str]) -> None:
        self._kept = {url: kept for url, kept in self._kept.items() if url in urls}

    async def html(self, url: str) -> str:
        rt = runtime()
        kept = self._kept.get(url)
        if kept and time.monotonic() - kept[0] < rt.settings.catalog.refresh_seconds:
            return kept[1]
        try:
            response = await rt.http.get(url, timeout=FETCH_TIMEOUT_SECONDS)
            response.raise_for_status()
            if len(response.content) > PAGE_MAX_BYTES:
                raise ValueError(f"the page is {len(response.content):,} bytes; at most {PAGE_MAX_BYTES:,}")
            html = response.text
        except Exception as exc:
            if kept:
                log.warning(
                    "app page not refreshed; serving the last good copy", url=url, cause=root_cause(exc)
                )
                return kept[1]
            log.error("app page cannot be fetched", url=url, cause=root_cause(exc))
            raise ResourceError(f"The app's page cannot be loaded from {url}.") from exc
        self._kept[url] = (time.monotonic(), html)
        return html


class AppResource(Resource):
    """One app: ui://staat/<name>, its HTML from `html_url`."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    pages: Pages = Field(exclude=True, repr=False)
    html_url: str

    @classmethod
    def from_spec(cls, spec: AppSpec, pages: Pages) -> "AppResource":
        # The page may load its scripts, styles and fonts from its own origin.
        meta: dict[str, Any] = {"ui": {"csp": {"resourceDomains": [spec.origin]}}}
        if spec.display != "inline":
            meta[DISPLAY_META_KEY] = spec.display
        if spec.tools:
            meta[TOOLS_META_KEY] = list(spec.tools)
        return cls(
            uri=app_uri(spec.name),
            name=spec.name,
            title=spec.title,
            description=spec.description or None,
            mime_type=UI_MIME_TYPE,
            meta=meta,
            tags={"catalog", "app"},
            pages=pages,
            html_url=spec.html_url,
        )

    async def read(self) -> str:
        return await self.pages.html(self.html_url)


class CatalogAppsProvider(Provider):
    """The snapshot's apps as resources, rebuilt when the Catalog swaps in a new snapshot."""

    def __init__(self, catalog: Catalog):
        super().__init__()
        self._catalog = catalog
        self._pages = Pages()
        self._built: tuple[Snapshot, dict[str, AppResource]] | None = None

    def __repr__(self) -> str:
        return "CatalogAppsProvider()"

    def _resources(self) -> dict[str, AppResource]:
        snapshot = self._catalog.snapshot
        if self._built is None or self._built[0] is not snapshot:
            self._pages.keep_only({app.html_url for app in snapshot.apps.values()})
            resources = {
                app_uri(name): AppResource.from_spec(app, self._pages) for name, app in snapshot.apps.items()
            }
            self._built = (snapshot, resources)
        return self._built[1]

    async def _list_resources(self) -> Sequence[Resource]:
        return list(self._resources().values())

    async def _get_resource(self, uri: str, version: VersionSpec | None = None) -> Resource | None:
        return self._resources().get(uri)
