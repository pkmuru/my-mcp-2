"""Settings, loaded from YAML and validated by pydantic-settings.

Sources, highest priority first:
  1. keyword arguments (tests)
  2. environment variables  STAAT_MCP__<SECTION>__<KEY>  (e.g. STAAT_MCP__AUTH__CLIENT_SECRET)
  3. <name>.local.yaml      gitignored overlay next to the main file (secrets, personal overrides)
  4. <name>.yaml            the committed file, config.yaml unless --config / STAAT_MCP_CONFIG says otherwise

Sources are deep-merged, so an overlay only needs the keys it changes. Every model forbids unknown
keys: a misspelled setting stops startup with the offending path in the error.
"""

import os
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PrivateAttr, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

CONFIG_ENV = "STAAT_MCP_CONFIG"
DEFAULT_CONFIG = "config.yaml"
ENV_PREFIX = "STAAT_MCP__"


def _split_commas(value: object) -> object:
    """A list arrives as a YAML list, or as "a,b" from an environment variable."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


# NoDecode: pydantic-settings would otherwise expect JSON in the environment variable.
StrList = Annotated[list[str], NoDecode, BeforeValidator(_split_commas)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerSettings(_Model):
    name: str = "staat-assist"
    instructions: str | None = None
    host: str = "0.0.0.0"  # noqa: S104  # a server in a container listens on every interface
    port: int = 8000
    path: str = "/mcp"
    public_url: str = "http://localhost:8000"
    stateless: bool = True
    cors_origins: StrList = []


class AuthSettings(_Model):
    enabled: bool = True
    tenant_id: str = ""
    client_id: str = ""
    client_secret: SecretStr = SecretStr("")
    authority_host: str = "login.microsoftonline.com"
    required_scopes: StrList = ["access_as_user"]
    accept_v1_tokens: bool = True
    # The claim of the user's token that holds their GPN (an optional claim on this server's app
    # registration). POST /catalog/test checks it against catalog.admin_users.
    gpn_claim: str = Field(default="user_gpn", min_length=1)
    # Application ID URI of this server; api://<client_id> when empty.
    identifier_uri: str = ""
    # Public client used by `staat-mcp token` (device code flow); client_id when empty.
    # Its app registration needs "Allow public client flows" = Yes.
    public_client_id: str = ""

    @property
    def authority(self) -> str:
        return f"https://{self.authority_host}/{self.tenant_id}"

    @property
    def app_id_uri(self) -> str:
        return self.identifier_uri or f"api://{self.client_id}"

    @property
    def user_scopes(self) -> list[str]:
        """The full scopes a client requests to call this server, e.g. api://<id>/access_as_user."""
        return [f"{self.app_id_uri}/{scope}" for scope in self.required_scopes]


def _verify_value(value: object) -> object:
    """tls.verify from an environment variable arrives as a string; "false" must not become a CA path."""
    if isinstance(value, str) and value.strip().lower() in {"true", "false", "1", "0", "yes", "no"}:
        return value.strip().lower() in {"true", "1", "yes"}
    return value


class TlsSettings(_Model):
    # False: accept any certificate. True: default trust store. A path: that CA bundle.
    verify: Annotated[bool | str, BeforeValidator(_verify_value)] = False

    @field_validator("verify")
    @classmethod
    def _bundle_exists(cls, value: bool | str) -> bool | str:
        if isinstance(value, str) and not Path(value).is_file():
            raise ValueError(f"CA bundle not found: {value}")
        return value


LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class LoggingSettings(_Model):
    level: Annotated[LogLevel, BeforeValidator(lambda v: v.upper() if isinstance(v, str) else v)] = "INFO"
    format: Literal["console", "json"] = "console"
    payloads: bool = False
    http_trace: bool = False
    show_tokens: bool = False
    max_body_chars: int = Field(default=4000, gt=0)
    levels: dict[str, str] = {}

    @property
    def debug(self) -> bool:
        return self.level == "DEBUG"


BackendAuth = Literal["obo", "app", "passthrough", "api_key", "none"]


def _absolute_http_url(value: str) -> str:
    parsed = urlparse(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"must be an absolute http(s) URL, got {value!r}")
    return value.strip().rstrip("/")


class BackendFields(_Model):
    """What a backend is, wherever it is defined: config.yaml (BackendSettings) or the catalog
    (catalog.specs.BackendSpec). Only the API key differs: a value here, a secret's name there."""

    base_url: str
    auth: BackendAuth = "obo"
    scopes: StrList = []
    api_key_header: str = "X-Api-Key"
    headers: dict[str, str] = {}
    timeout_seconds: float = Field(default=30.0, gt=0)
    stream_idle_timeout_seconds: float = Field(default=120.0, gt=0)
    stream_total_timeout_seconds: float = Field(default=300.0, gt=0)
    # The paths tools call, by name, relative to base_url. A tool names the endpoint, never the path,
    # so a backend that moves an endpoint is a config change. {name} is filled in by the tool, e.g.
    # order: /orders/{order_id}.
    endpoints: dict[str, str] = {}
    # Path GET by `staat-mcp check --probe` and diagnostics_check_backend; the base URL when empty.
    probe_path: str = ""

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, value: str) -> str:
        return _absolute_http_url(value)


class BackendSettings(BackendFields):
    api_key: SecretStr = SecretStr("")


class CatalogSettings(_Model):
    """The published tool catalog (agent-workspace-api): GET {base_url}/api/catalog/published."""

    enabled: bool = False
    base_url: str = ""
    # This server's own (app) token for the API; not sent when auth.enabled is false.
    scopes: StrList = []
    refresh_seconds: float = Field(default=10.0, gt=0)
    # GPNs of the people who may run POST /catalog/test (with auth on): that route can call any path
    # of a backend, with this server's own credentials for app/api_key. Exact strings.
    admin_users: StrList = []

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, value: str) -> str:
        return _absolute_http_url(value) if value.strip() else ""

    @field_validator("admin_users", mode="before")
    @classmethod
    def _gpns_are_text(cls, value: object) -> object:
        # An unquoted GPN is a YAML number: 012323 even becomes 5331 (octal). Refuse it, never guess.
        if isinstance(value, list) and (numbers := [item for item in value if not isinstance(item, str)]):
            raise ValueError(
                f"GPNs must be quoted strings, e.g. ['012323']; not text: {', '.join(map(repr, numbers))}"
            )
        return value


# The YAML files of the current load; set by load_settings, read by settings_customise_sources.
_yaml_files: ContextVar[tuple[Path, ...]] = ContextVar("yaml_files", default=())


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_nested_delimiter="__",
        extra="forbid",
        nested_model_default_partial_update=True,
    )

    server: ServerSettings = ServerSettings()
    auth: AuthSettings = AuthSettings()
    tls: TlsSettings = TlsSettings()
    logging: LoggingSettings = LoggingSettings()
    # Feature name -> on/off. A feature that is not listed is off.
    features: dict[str, bool] = {}
    backends: dict[str, BackendSettings] = {}
    catalog: CatalogSettings = CatalogSettings()
    # Secret name -> value. Catalog backends name their API key here (api_key_ref), so the catalog
    # never holds a secret. config.local.yaml or STAAT_MCP__SECRETS__<NAME>.
    secrets: dict[str, SecretStr] = {}

    _files: list[Path] = PrivateAttr(default_factory=list)

    @field_validator("backends", "features", "secrets", mode="before")
    @classmethod
    def _lowercase_names(cls, value: Any) -> Any:
        # Environment variable names are case-insensitive, so names are compared in lower case.
        return {str(k).lower(): v for k, v in value.items()} if isinstance(value, dict) else value

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # No .env: configuration lives in YAML. Earlier sources win; nested values are deep-merged.
        yaml_sources = [YamlConfigSettingsSource(settings_cls, yaml_file=path) for path in _yaml_files.get()]
        return init_settings, env_settings, *yaml_sources

    @property
    def files(self) -> list[Path]:
        """The YAML files this configuration was loaded from, highest priority first."""
        return list(self._files)

    def problems(self) -> list[tuple[str, str]]:
        """("error" | "warning", message) for settings that are missing or inconsistent.

        Errors stop `serve`; warnings are logged and the server starts (calls that need them fail).
        """
        found: list[tuple[str, str]] = []
        auth = self.auth
        if auth.enabled:
            empty = [f"auth.{name}" for name in ("tenant_id", "client_id") if not getattr(auth, name)]
            if empty:
                verb = "is" if len(empty) == 1 else "are"
                found.append(
                    (
                        "error",
                        f"auth.enabled is true but {' and '.join(empty)} {verb} empty. "
                        "Set it in config.local.yaml, "
                        "or set auth.enabled: false for local development without Entra ID.",
                    )
                )
        needs_secret = [f"backends.{n}" for n, b in self.backends.items() if b.auth in ("obo", "app")]
        if self.catalog.enabled and auth.enabled:  # its app token, and OBO for the catalog's backends
            needs_secret.append("catalog")
        if needs_secret and not auth.client_secret.get_secret_value():
            found.append(
                (
                    "warning",
                    f"auth.client_secret is empty; {', '.join(needs_secret)} cannot get tokens "
                    "(config.local.yaml or STAAT_MCP__AUTH__CLIENT_SECRET).",
                )
            )
        for name, backend in self.backends.items():
            if backend.auth in ("obo", "app") and not backend.scopes:
                found.append(("warning", f"backends.{name}: auth {backend.auth} needs scopes."))
            if backend.auth == "api_key" and not backend.api_key.get_secret_value():
                found.append(("warning", f"backends.{name}: auth api_key needs api_key."))
            if backend.auth in ("obo", "passthrough") and not auth.enabled:
                found.append(
                    (
                        "warning",
                        f"backends.{name}: auth {backend.auth} needs the user's token, but auth.enabled is "
                        "false; it is called without Authorization.",
                    )
                )
        catalog = self.catalog
        if catalog.enabled and not catalog.base_url:
            found.append(("error", "catalog.enabled is true but catalog.base_url is empty."))
        if catalog.enabled and auth.enabled and not catalog.scopes:
            found.append(
                ("warning", "catalog.scopes is empty; the catalog API cannot be called with a token.")
            )
        if catalog.enabled and auth.enabled and not catalog.admin_users:
            found.append(("warning", "catalog.admin_users is empty; nobody can run POST /catalog/test."))
        return found


def config_files(config: str | Path | None = None) -> tuple[Path, Path]:
    """(main file, local overlay) for --config, STAAT_MCP_CONFIG or the default config.yaml."""
    main = Path(config or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG).resolve()
    return main, main.with_name(f"{main.stem}.local{main.suffix}")


def load_settings(config: str | Path | None = None, **overrides: Any) -> Settings:
    """Load and validate the configuration. Raises FileNotFoundError or pydantic.ValidationError."""
    main, local = config_files(config)
    if not main.is_file():
        raise FileNotFoundError(f"Config file not found: {main} (set --config or {CONFIG_ENV})")
    files = (local, main) if local.is_file() else (main,)
    token = _yaml_files.set(files)
    try:
        settings = Settings(**overrides)
    finally:
        _yaml_files.reset(token)
    settings._files = list(files)
    return settings
