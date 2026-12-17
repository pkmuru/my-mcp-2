"""Catalog tools: a ToolSpec run as an MCP tool.

CatalogProvider   lists the current snapshot's enabled tools next to the code tools
                  (features/*.py); a code tool keeps its name, the catalog tool is skipped.
                  A tool whose app is served carries `_meta.ui.resourceUri` (apps.py)
DeclarativeTool   one ToolSpec: render the templates (the arguments, and the context variables
                  filled from the caller's token), call the backend through BackendClient
                  (auth, OBO, x-request-id, logging, error text as for code tools), apply the
                  spec's `errors` rules, then `select`. A tool without a backend calls nothing:
                  it answers with its arguments, which the host hands to its app
execute           one call of a spec; also used by POST /catalog/test (test_route.py)
context_values    the caller's context variables: each from the first of its claims the
                  validated token carries
"""

from collections.abc import Mapping, Sequence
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
from ..core.auth import current_user
from ..core.backend import BackendClient, backend
from ..core.errors import BackendError, with_reference
from .apps import app_uri
from .snapshot import Catalog, Snapshot
from .specs import AppSpec, ContextSpec, SseSpec, ToolSpec, render, render_headers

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


def context_values(variables: Mapping[str, ContextSpec], claims: Mapping[str, Any]) -> dict[str, str | None]:
    """Each context variable from the first of its claims that the token carries with a value, as
    text (a GPN stays a string); None when it carries none of them. `claims` are the caller's
    validated token's, never anything the agent sent."""
    values: dict[str, str | None] = {}
    for name, variable in variables.items():
        values[name] = None
        for claim in variable.claims:
            value = claims.get(claim)
            if isinstance(value, list):  # a multi-valued claim: its first value
                value = value[0] if value else None
            if value is not None and (text := str(value).strip()):
                values[name] = text
                break
    return values


async def execute(
    spec: ToolSpec,
    arguments: dict[str, Any],
    client: BackendClient,
    ctx: Context | None = None,
    *,
    context: dict[str, Any] | None = None,
    sse_events: list[dict[str, Any]] | None = None,
) -> Any:
    """Run one tool call; returns what the tool answers (before conversion to MCP content).

    context: the caller's context variables (context_values), for "${context.<name>}".
    sse_events: when given, every backend event is appended to it as received (for the trace).
    """
    # Only a tool with a backend gets here (DeclarativeTool.run and test_route.py answer the others
    # themselves), and ToolSpec makes sure such a tool has a path.
    path = spec.path
    if path is None:
        raise ValueError(f"{spec.tool_name} has no backend to call")
    missing = [name for name in spec.path_params if arguments.get(name) in (None, "")]
    if missing:
        raise ToolError(f"Missing required argument(s): {', '.join(missing)}.")
    call: dict[str, Any] = {
        "path_params": {name: arguments[name] for name in spec.path_params},
        "params": render(spec.query, arguments, context) or None,
        "json": render(spec.body, arguments, context),
        "headers": render_headers(spec.headers, arguments, context),
    }
    # A header carries ASCII only; a name such as "Jürg" belongs in the query or body.
    if not_ascii := sorted(name for name, value in call["headers"].items() if not value.isascii()):
        log.error(
            "header value is not ASCII: send such a value in the query or body instead",
            tool=spec.tool_name,
            headers=not_ascii,
        )
        raise ToolError(
            with_reference(
                "This tool cannot send these values to its service: they hold characters it cannot "
                "carry. The tool's definition needs a change."
            )
        )

    try:
        if spec.mode == "rest":
            data = await client.request(spec.method, path, **call)
        else:
            options = spec.sse or SseSpec()
            decoder = _decoder(options)
            if sse_events is not None:
                decoder = _recording(decoder, sse_events)
            result = await client.stream(
                spec.method,
                path,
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
                raise ToolError(render(rule.message, arguments, context)) from exc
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
    # The context variables of the snapshot this tool was built from (tools are rebuilt per snapshot).
    context_vars: Annotated[SkipJsonSchema[dict[str, ContextSpec]], Field(default_factory=dict, exclude=True)]
    # The title of the app that shows the result, when it is served: a tool without a backend names it.
    app_title: Annotated[SkipJsonSchema[str | None], Field(default=None, exclude=True)]

    @classmethod
    def from_spec(
        cls, spec: ToolSpec, app: AppSpec | None = None, context: Mapping[str, ContextSpec] | None = None
    ) -> Self:
        """app: the app that shows the result (apps.py), when it is served.
        context: the catalog's context variables, filled from the caller's token on each call."""
        return cls(
            name=spec.tool_name,
            description=spec.description,  # the API wrote it for the agent: nothing is added here
            parameters=spec.input_schema,
            annotations=spec.annotations,
            tags={"catalog", spec.group},
            meta={"ui": {"resourceUri": app_uri(app.name)}} if app else None,
            spec=spec,
            context_vars=dict(context or {}),
            app_title=app.title if app else None,
        )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if self.spec.backend is None:
            # Nothing to call: the host shows the app, which gets these arguments as the result. The
            # model reads only the text, so it knows the user sees something it does not.
            text = (
                f'Shown to the user in the app "{self.app_title}". What the app shows is not returned here.'
            )
            return ToolResult(content=text, structured_content=arguments)
        # The caller's context variables, from their validated token: never from the arguments.
        context = context_values(self.context_vars, current_user().claims)
        data = await execute(self.spec, arguments, backend(self.spec.backend), _context(), context=context)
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
                app = snapshot.apps.get(spec.app) if spec.app is not None else None
                tools[name] = DeclarativeTool.from_spec(spec, app, snapshot.context)
            self._built = (snapshot, tools)
        return self._built[1]

    async def _list_tools(self) -> Sequence[Tool]:
        return list((await self._tools()).values())

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        return (await self._tools()).get(name)
