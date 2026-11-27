"""Process-wide objects the tools need: settings, the HTTP client, the token broker and the catalog.

build_server() creates the Runtime; tools reach it through backend("name") without plumbing.
The HTTP client is opened lazily and closed by the server lifespan.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx2

from ..settings import Settings
from .auth import TokenBroker
from .http import create_http_client

if TYPE_CHECKING:
    from ..catalog.snapshot import Catalog


@dataclass
class Runtime:
    settings: Settings
    tokens: TokenBroker
    # Tests pass an httpx2.MockTransport here to stand in for every backend.
    transport: httpx2.AsyncBaseTransport | None = None
    # The published tool catalog; None when catalog.enabled is false.
    catalog: "Catalog | None" = None
    _http: httpx2.AsyncClient | None = field(default=None, repr=False)

    @property
    def http(self) -> httpx2.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = create_http_client(self.settings, self.transport)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None


_current: Runtime | None = None


def set_runtime(runtime: Runtime) -> None:
    global _current
    _current = runtime


def runtime() -> Runtime:
    if _current is None:
        raise RuntimeError("The server is not built yet: call staat_mcp.app.build_server() first.")
    return _current
