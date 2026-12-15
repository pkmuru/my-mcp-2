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
                 shows the tool's result in.
    AppSpec      an MCP app: a page staat-mcp-apps builds, served as the resource ui://staat/<name>

Templates (query, body, headers, error messages) use "${args.<name>}":
    "${args.limit}"              the whole value: replaced by the argument, keeping its type
    "Bearer ${args.ticket}"      inside a longer string: interpolated as text
    a value that ends up null or empty ("", [], {}) is dropped, so optional arguments can be left out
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
_WHOLE = re.compile(r"^\$\{args\.([A-Za-z_][A-Za-z0-9_]*)\}$")
_ARG = re.compile(r"\$\{args\.([A-Za-z_][A-Za-z0-9_]*)\}")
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
    backend: BackendName
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    path: str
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
        return PLACEHOLDER.findall(self.path)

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
    def _path(cls, value: str) -> str:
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


class AppSpec(_Spec):
    """An MCP app: the page a host shows a tool's result in (catalog/apps.py serves it)."""

    name: ToolPart
    title: str = Field(min_length=1)
    description: str = ""
    html_url: str  # the built page, e.g. https://<apps host>/hello/index.html; fetched without a token
    enabled: bool = True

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


# --- templates ---------------------------------------------------------------------------------


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def render(template: Any, args: dict[str, Any]) -> Any:
    """The template with "${args.x}" replaced from `args` and empty values dropped (module docstring)."""
    if isinstance(template, str):
        if whole := _WHOLE.match(template):
            return args.get(whole.group(1))
        return _ARG.sub(lambda m: "" if args.get(m.group(1)) is None else _text(args[m.group(1)]), template)
    if isinstance(template, dict):
        rendered = {key: render(value, args) for key, value in template.items()}
        return {key: value for key, value in rendered.items() if value not in _EMPTY}
    if isinstance(template, list):
        return [item for item in (render(value, args) for value in template) if item not in _EMPTY]
    return template


def render_headers(template: dict[str, Any], args: dict[str, Any]) -> dict[str, str]:
    return {name: _text(value) for name, value in render(template, args).items()}
