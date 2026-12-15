"""Assembling the server: auth, middleware, features, catalog, skills, health route, HTTP app."""

import warnings
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx2
import structlog
from fastmcp import FastMCP
from fastmcp.skills.provider import SkillsDirectoryProvider
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__
from .catalog.apps import CatalogAppsProvider
from .catalog.snapshot import Catalog
from .catalog.test_route import catalog_test
from .catalog.tool import CatalogProvider
from .core.auth import TokenBroker, build_auth_provider
from .core.middleware import RequestContextMiddleware
from .core.runtime import Runtime, set_runtime
from .features import describe, mount_features
from .logs import setup_logging
from .settings import Settings, load_settings

log = structlog.get_logger("staat_mcp")

# One folder per skill, each with a SKILL.md: served as skill://<folder>/SKILL.md.
SKILLS_DIR = Path(__file__).parent / "skills"


class ConfigError(RuntimeError):
    """The configuration cannot work (missing required values); the message says what to set."""


def build_server(
    settings: Settings,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    announce: bool = False,
) -> FastMCP:
    """The FastMCP server with every enabled feature mounted, and the catalog's tools when it is on.

    transport: stands in for all backends (tests pass an httpx2.MockTransport).
    announce:  log the configuration and the tool list when the server starts.
    """
    rt = Runtime(settings=settings, tokens=TokenBroker(settings), transport=transport)
    catalog = rt.catalog = Catalog(rt) if settings.catalog.enabled else None
    set_runtime(rt)
    if settings.tls.verify is False:
        # MSAL uses requests/urllib3, which would warn on every token request. Said once, at startup.
        warnings.filterwarnings("ignore", message="Unverified HTTPS request")

    @asynccontextmanager
    async def lifespan(server: FastMCP) -> AsyncGenerator[dict]:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(rt.aclose)
            if catalog is not None:
                await stack.enter_async_context(catalog.running())
            if announce:
                await _announce(server, settings)
            yield {}

    mcp = FastMCP(
        settings.server.name,
        version=__version__,
        auth=build_auth_provider(settings),
        lifespan=lifespan,
        on_duplicate="error",  # two tools with one name is a mistake, not an override
        # Unexpected exceptions reach the client as a generic message unless debugging.
        # ToolError messages (backend errors, token errors) always reach it.
        mask_error_details=not settings.logging.debug,
    )
    # request_id, tool and user on every log line of a tool call; logs each call and its outcome.
    mcp.add_middleware(RequestContextMiddleware(settings))
    features = mount_features(mcp, settings)
    mcp.instructions = describe(settings.server.instructions, features)
    # Workflows that span several tools, read by the agent when it needs them (src/staat_mcp/skills/).
    mcp.add_provider(SkillsDirectoryProvider(SKILLS_DIR))
    if catalog is not None:
        mcp.add_provider(CatalogProvider(catalog, mcp))  # after the features: their tools win a clash
        mcp.add_provider(CatalogAppsProvider(catalog))  # no namespace: the URIs stay ui://staat/<name>
        mcp.custom_route("/catalog/test", methods=["POST"])(catalog_test)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        status = {"status": "ok", "name": settings.server.name, "version": __version__}
        if catalog is not None:
            status["catalog"] = catalog.status()
        return JSONResponse(status)

    return mcp


async def _announce(server: FastMCP, settings: Settings) -> None:
    """What this server is and what it exposes, one line each, at startup."""
    auth = settings.auth
    log.info(
        f"staat-mcp {__version__} listening",
        url=f"http://{settings.server.host}:{settings.server.port}{settings.server.path}",
        config=[str(path) for path in settings.files],
        stateless=settings.server.stateless,
    )
    if auth.enabled:
        log.info(
            "auth: Entra ID bearer tokens required",
            tenant=auth.tenant_id,
            client_id=auth.client_id,
            scopes=auth.user_scopes,
        )
    else:
        log.warning("auth DISABLED: requests are not authenticated and obo/passthrough backends get no token")
    if settings.tls.verify is False:
        log.warning("TLS verification DISABLED for all outgoing calls (backends, Entra ID, JWKS)")
    if settings.logging.http_trace:
        log.warning(
            "http_trace on: backend traffic is logged in full", show_tokens=settings.logging.show_tokens
        )
    for name, backend in sorted(settings.backends.items()):
        log.info(f"backend {name}", url=backend.base_url, auth=backend.auth, scopes=backend.scopes or None)
    for tool in sorted(await server.list_tools(), key=lambda t: t.name):
        log.info(f"tool {tool.name}")
    for level, message in settings.problems():
        getattr(log, level)(message)


def create_app(settings: Settings | None = None) -> Starlette:
    """The ASGI app (uvicorn factory). Loads the configuration from STAAT_MCP_CONFIG / config.yaml."""
    settings = settings or load_settings()
    setup_logging(settings.logging)
    if errors := [message for level, message in settings.problems() if level == "error"]:
        raise ConfigError("\n".join(errors))

    mcp = build_server(settings, announce=True)
    middleware = []
    if settings.server.cors_origins:
        middleware.append(
            Middleware(
                CORSMiddleware,
                allow_origins=settings.server.cors_origins,
                allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                allow_headers=["*"],
                expose_headers=["mcp-session-id", "mcp-protocol-version", "www-authenticate"],
            )
        )
    return mcp.http_app(
        path=settings.server.path, stateless_http=settings.server.stateless, middleware=middleware
    )
