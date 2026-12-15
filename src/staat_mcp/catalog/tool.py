"""Catalog tools: a ToolSpec run as an MCP tool.

CatalogProvider   lists the current snapshot's enabled tools next to the code tools
                  (features/*.py); a code tool keeps its name, the catalog tool is skipped.
                  A tool whose app is served carries `_meta.ui.resourceUri` (apps.py)
DeclarativeTool   one ToolSpec: render the templates, call the backend through BackendClient
                  (auth, OBO, x-request-id, logging, error text as for code tools), apply the
                  spec's `errors` rules, then `select`
execute           one call of a spec; also used by POST /catalog/test (test_route.py)
"""

from collections.abc import Sequence
from typing import Annotated, Any, Self

import httpx2
import jmespath
import structlog
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from fastmcp.server.providers import Provider
from fastmcp.tools import Tool, ToolResult
from fastmcp.utilities.versions import VersionSpec
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

from ..core import sse
from ..core.backend import BackendClient, backend
from ..core.errors import BackendError
from .apps import app_uri
from .snapshot import Catalog, Snapshot
from .specs import SseSpec, ToolSpec, render, render_headers

log = structlog.get_logger(__name__)


def _decoder(options: SseSpec) -> sse.Decoder:
    match options.decoder:
        case "typed":
            return sse.typed()
        case "array":
            return sse.array()
        case "text":
            return sse.text(options.text_field)


def _recording(decoder: sse.Decoder, events: list[dict[str, Any]]) -> sse.Decoder:
    def decode(event: httpx2.ServerSentEvent) -> Any:
        events.append({"event": event.event, "data": event.data, "id": event.id or None})
        return decoder(event)

    return decode


async def execute(
    spec: ToolSpec,
    arguments: dict[str, Any],
    client: BackendClient,
    ctx: Context | None = None,
    *,
    sse_events: list[dict[str, Any]] | None = None,
) -> Any:
    """Run one tool call; returns what the tool answers (before conversion to MCP content).

    sse_events: when given, every backend event is appended to it as received (for the trace).
    """
    missing = [name for name in spec.path_params if arguments.get(name) in (None, "")]
    if missing:
        raise ToolError(f"Missing required argument(s): {', '.join(missing)}.")
    call: dict[str, Any] = {
        "path_params": {name: arguments[name] for name in spec.path_params},
        "params": render(spec.query, arguments) or None,
        "json": render(spec.body, arguments),
        "headers": render_headers(spec.headers, arguments),
    }

    try:
        if spec.mode == "rest":
            data = await client.request(spec.method, spec.path, **call)
        else:
            options = spec.sse or SseSpec()
            decoder = _decoder(options)
            if sse_events is not None:
                decoder = _recording(decoder, sse_events)
            result = await client.stream(
                spec.method,
                spec.path,
                decoder=decoder,
                ctx=ctx if options.progress != "none" else None,
                passthrough=options.progress == "raw",
                **call,
            )
            if options.decoder == "array":
                data = result.events
            else:
                data = {"answer": result.text, "followups": result.followups}
    except BackendError as exc:
        for rule in spec.errors:
            if rule.status == exc.status and (rule.contains is None or rule.contains in exc.body):
                raise ToolError(render(rule.message, arguments)) from exc
        raise

    return data if spec.select is None else jmespath.search(spec.select, data)


def _context() -> Context | None:
    # The MCP request's Context (for progress notifications); None outside a request, e.g. in tests.
    try:
        return get_context()
    except RuntimeError:
        return None


class DeclarativeTool(Tool):
    # The record this tool runs. Tool is a pydantic model that forbids undeclared attributes, so it is
    # a field; SkipJsonSchema and exclude=True keep it out of the model's JSON schema and model_dump().
    spec: Annotated[SkipJsonSchema[ToolSpec], Field(exclude=True)]

    @classmethod
    def from_spec(cls, spec: ToolSpec, app_uri: str | None = None) -> Self:
        """app_uri: the resource of the app that shows the result (apps.py), when it is served."""
        return cls(
            name=spec.tool_name,
            description=spec.description,  # the API wrote it for the agent: nothing is added here
            parameters=spec.input_schema,
            annotations=spec.annotations,
            tags={"catalog", spec.group},
            meta={"ui": {"resourceUri": app_uri}} if app_uri else None,
            spec=spec,
        )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        data = await execute(self.spec, arguments, backend(self.spec.backend), _context())
        return self.convert_result(data)


class CatalogProvider(Provider):
    """The snapshot's enabled tools. Code tools come first: a catalog tool with a code tool's name
    is skipped (and logged once per snapshot)."""

    def __init__(self, catalog: Catalog, server: FastMCP):
        super().__init__()
        self._catalog = catalog
        self._server = server
        # Names of the code tools (features/*.py): asked from the other providers once, on first use.
        self._code_tools: set[str] | None = None
        # The tools built from one snapshot, rebuilt only when the Catalog swaps in a new snapshot.
        self._built: tuple[Snapshot, dict[str, DeclarativeTool]] | None = None

    def __repr__(self) -> str:
        return "CatalogProvider()"

    async def _code_tool_names(self) -> set[str]:
        # Code tools are mounted before the server starts and never change, so this is asked once.
        if self._code_tools is None:
            others = [provider for provider in self._server.providers if provider is not self]
            self._code_tools = {tool.name for provider in others for tool in await provider.list_tools()}
        return self._code_tools

    async def _tools(self) -> dict[str, DeclarativeTool]:
        snapshot = self._catalog.snapshot
        if self._built is None or self._built[0] is not snapshot:
            code_tools = await self._code_tool_names()
            tools: dict[str, DeclarativeTool] = {}
            for name, spec in snapshot.tools.items():
                if not spec.enabled:
                    continue
                if name in code_tools:
                    log.warning("catalog tool skipped: a code tool has this name", tool=name)
                    continue
                served_app = spec.app is not None and spec.app in snapshot.apps
                tools[name] = DeclarativeTool.from_spec(spec, app_uri(spec.app) if served_app else None)
            self._built = (snapshot, tools)
        return self._built[1]

    async def _list_tools(self) -> Sequence[Tool]:
        return list((await self._tools()).values())

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        return (await self._tools()).get(name)
