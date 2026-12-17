"""The catalog's records, as this server reads them from GET /api/catalog/published.

agent-workspace-api owns the contract (and validates on publish); these are read-side copies, so a
record this server cannot use is skipped instead of breaking the rest. tests/data/catalog.example.json
is the shared example both projects test against.

    BackendSpec  a backend: BackendFields of config.yaml plus a name, an on/off flag and the API
                 key by reference (`api_key_ref`, a name under `secrets:` in this server's settings)
    ToolSpec     one tool = one backend call, exposed to the agent as <group>_<name>
                 (ServedTool in the API). Its `description` is the finished text the agent
                 reads: the API joins "when to use", "not for" and the other sections an author
                 writes into it, and this server adds nothing. `app` names the AppSpec a host
                 shows the tool's result in. A tool without a backend calls nothing: it opens its
                 app, which gets the tool's arguments (tool.py)
    AppSpec      an MCP app: a page staat-mcp-apps builds, served as the resource ui://staat/<name>.
                 `tools` are the tools its page may call through the host (apps.py)
    ContextSpec  a context variable: a value this server fills in from the caller's validated token
                 (the first of `claims` the token carries), e.g. user_gpn. The API's
                 catalog.context lists them; the agent never sees or sets them

Templates (query, body, headers, error messages) use "${args.<name>}" and "${context.<name>}":
    "${args.limit}"              the whole value: replaced by the argument, keeping its type
    "Bearer ${args.ticket}"      inside a longer string: interpolated as text
    "${context.user_gpn}"        a context variable, by the same two rules
    a value that ends up null or empty ("", [], {}) is dropped, so optional arguments can be left
    out, and a claim the caller's token lacks leaves its context variable out
Path placeholders "{name}" are filled from the arguments of the same name, percent-encoded.
"""

import json
import re
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

import jmespath
from jmespath.exceptions import JMESPathError
from mcp_types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from ..settings import BackendFields, BackendSettings

ToolPart = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
BackendName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*$")]

PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
# "${args.x}" and "${context.x}": group 1 is the namespace, group 2 the name.
_WHOLE = re.compile(r"^\$\{(args|context)\.([A-Za-z_][A-Za-z0-9_]*)\}$")
_REFERENCE = re.compile(r"\$\{(args|context)\.([A-Za-z_][A-Za-z0-9_]*)\}")
_EMPTY: tuple[Any, ...] = (None, "", [], {})


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BackendSpec(BackendFields):
    name: BackendName
    enabled: bool = True
    api_key_ref: str = ""

    def resolve(self, secrets: dict[str, SecretStr]) -> BackendSettings:
        """The BackendSettings BackendClient runs with: the referenced API key filled in."""
        api_key = secrets.get(self.api_key_ref.lower(), SecretStr("")) if self.api_key_ref else SecretStr("")
        fields = self.model_dump(exclude={"name", "enabled", "api_key_ref"})
        return BackendSettings(**fields, api_key=api_key)


class Annotations(ToolAnnotations):
    """MCP tool annotations (readOnlyHint, ...); a misspelt hint is an error, not silently dropped."""

    model_config = ConfigDict(extra="forbid")


class SseSpec(_Spec):
    # text: token stream; typed: {"type": "streaming"|"status"|"followup", "value"}; array: every event
    decoder: Literal["text", "typed", "array"] = "typed"
    # text decoder only: the JSON property that holds the text ("delta" in {"delta": "Hel"})
    text_field: str | None = None
    # What the client receives live: nothing, the decoded pieces, or the backend's events unchanged.
    progress: Literal["none", "text", "raw"] = "text"


class ErrorRule(_Spec):
    """A backend error turned into a message the agent can act on, e.g. 404 -> "There is no order ..."."""

    status: int = Field(ge=300, le=599)
    contains: str | None = None  # matches only if the backend's error body contains this text
    message: str  # a template: "${args.order_id}" is interpolated


class ToolSpec(_Spec):
    name: ToolPart
    group: ToolPart
    description: str = Field(min_length=1)  # as the agent reads it: listed unchanged
    annotations: Annotations | None = None
    enabled: bool = True
    input_schema: dict[str, Any] = {"type": "object", "properties": {}}
    backend: BackendName | None = None  # None: the tool calls nothing and opens its app
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"  # ignored without a backend
    path: str | None = None  # needed with a backend
    mode: Literal["rest", "sse"] = "rest"
    sse: SseSpec | None = None
    query: dict[str, Any] = {}
    body: Any = None
    headers: dict[str, Any] = {}
    select: str | None = None  # JMESPath applied to the backend's answer; None returns it as is
    errors: list[ErrorRule] = []
    app: ToolPart | None = None  # the AppSpec that shows the result; None: the result is text only

    @property
    def tool_name(self) -> str:
        return f"{self.group}_{self.name}"

    @property
    def path_params(self) -> list[str]:
        return PLACEHOLDER.findall(self.path or "")

    @property
    def context_names(self) -> set[str]:
        """The context variables its templates name ("${context.<name>}")."""
        templates = [self.query, self.body, self.headers, *(rule.message for rule in self.errors)]
        return {name for kind, name in _references(templates) if kind == "context"}

    @field_validator("query", "headers", mode="before")
    @classmethod
    def _null_is_empty(cls, value: object) -> object:
        return {} if value is None else value  # the API publishes null for "none"

    @field_validator("input_schema")
    @classmethod
    def _object_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        if value.get("type") != "object":
            raise ValueError('must be a JSON Schema with "type": "object"')
        return value

    @field_validator("path")
    @classmethod
    def _path(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if not value.startswith("/"):
            raise ValueError("must start with /")
        if "{" in PLACEHOLDER.sub("", value) or "}" in PLACEHOLDER.sub("", value):
            raise ValueError("placeholders are {name}, a plain argument name")
        return value

    @field_validator("select")
    @classmethod
    def _jmespath(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                jmespath.compile(value)
            except JMESPathError as exc:
                raise ValueError(f"not a valid JMESPath expression: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _sse_with_sse_mode(self) -> Self:
        if self.mode == "rest" and self.sse is not None:
            raise ValueError("sse is only allowed with mode: sse")
        if self.mode == "sse" and self.sse is None:
            self.sse = SseSpec()
        return self

    @model_validator(mode="after")
    def _a_call_or_an_app(self) -> Self:
        """A tool with a backend calls it, so it needs a path. A tool without one calls nothing and
        only opens its app, so it needs the app. (The API checks the rest when it is published.)"""
        if self.backend is not None and self.path is None:
            raise ValueError("path is required with a backend")
        if self.backend is None and self.app is None:
            raise ValueError("a tool without a backend opens an app: app is required")
        return self


class AppSpec(_Spec):
    """An MCP app: the page a host shows a tool's result in (catalog/apps.py serves it)."""

    name: ToolPart
    title: str = Field(min_length=1)
    description: str = ""
    html_url: str  # the built page, e.g. https://<apps host>/hello/index.html; fetched without a token
    enabled: bool = True
    display: Literal["inline", "drawer"] = "inline"  # where a chat shows it at first (apps.py)
    # The tools (<group>_<name>) its page may call through the host, besides the tools that open it.
    tools: list[ToolPart] = []

    @field_validator("html_url")
    @classmethod
    def _absolute_http_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("must be an absolute http(s) URL")
        return value

    @property
    def origin(self) -> str:
        """Where the page's scripts, styles and fonts come from: its CSP allows it."""
        parts = urlsplit(self.html_url)
        return f"{parts.scheme}://{parts.netloc}"


class ContextSpec(_Spec):
    """A context variable: "${context.<name>}" in a template is the first of `claims` that the
    caller's validated token carries (tool.context_values). Never a tool argument."""

    name: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
    description: str = ""
    claims: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)


# --- templates ---------------------------------------------------------------------------------


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _references(template: Any) -> list[tuple[str, str]]:
    """Every (namespace, name) a template refers to: ("args", "limit"), ("context", "user_gpn")."""
    if isinstance(template, str):
        return _REFERENCE.findall(template)
    if isinstance(template, dict):
        return [found for value in template.values() for found in _references(value)]
    if isinstance(template, list):
        return [found for value in template for found in _references(value)]
    return []


def render(template: Any, args: dict[str, Any], context: dict[str, Any] | None = None) -> Any:
    """The template with "${args.x}" replaced from `args`, "${context.x}" from `context` (the
    caller's context variables) and empty values dropped (module docstring)."""
    values = {"args": args, "context": context or {}}

    def lookup(match: re.Match[str]) -> Any:
        return values[match.group(1)].get(match.group(2))

    if isinstance(template, str):
        if whole := _WHOLE.match(template):
            return lookup(whole)
        return _REFERENCE.sub(lambda m: "" if (value := lookup(m)) is None else _text(value), template)
    if isinstance(template, dict):
        rendered = {key: render(value, args, context) for key, value in template.items()}
        return {key: value for key, value in rendered.items() if value not in _EMPTY}
    if isinstance(template, list):
        return [item for item in (render(value, args, context) for value in template) if item not in _EMPTY]
    return template


def render_headers(
    template: dict[str, Any], args: dict[str, Any], context: dict[str, Any] | None = None
) -> dict[str, str]:
    return {name: _text(value) for name, value in render(template, args, context).items()}
