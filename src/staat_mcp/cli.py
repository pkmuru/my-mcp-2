"""The `staat-mcp` command.

staat-mcp serve [--reload]      run the MCP server (http://<host>:<port>/mcp)
staat-mcp check [--probe]       validate the configuration, list backends and tools; --probe also
                                tests Entra ID and every backend over the network
staat-mcp token                 sign in (device code) and print a user token for this server,
                                for the MCP Inspector, `fastmcp call --auth` or the example agent
"""

import json
import os
import sys
from pathlib import Path
from typing import Annotated

import anyio
import httpx2
import msal
import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from . import __version__
from .settings import CONFIG_ENV, Settings, load_settings

app = typer.Typer(no_args_is_help=True, add_completion=False, help="STAAT Assist MCP server.")
out = Console()
err = Console(stderr=True)

ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", "-c", help=f"Main YAML file (default: ${CONFIG_ENV} or ./config.yaml)."),
]


def _load(config: Path | None) -> Settings:
    if config is not None:
        # Also read by the uvicorn worker process when --reload is on.
        os.environ[CONFIG_ENV] = str(config.resolve())
    try:
        return load_settings(config)
    except FileNotFoundError as exc:
        err.print(f"[red]{exc}[/red]")
    except ValidationError as exc:
        err.print(f"[red]Invalid configuration ({exc.error_count()} problem(s)):[/red]")
        for error in exc.errors():
            location = ".".join(str(part) for part in error["loc"])
            err.print(f"  [bold]{location}[/bold]: {error['msg']}")
    raise typer.Exit(2)


def _report_problems(settings: Settings) -> bool:
    """Print problems; True when one of them is an error."""
    problems = settings.problems()
    for level, message in problems:
        colour = "red" if level == "error" else "yellow"
        err.print(f"[{colour}]{level}:[/{colour}] {message}")
    return any(level == "error" for level, _ in problems)


@app.command()
def serve(
    config: ConfigOption = None,
    host: Annotated[str | None, typer.Option(help="Overrides server.host")] = None,
    port: Annotated[int | None, typer.Option(help="Overrides server.port")] = None,
    reload: Annotated[bool, typer.Option(help="Restart when code or YAML changes (development)")] = False,
) -> None:
    """Run the MCP server."""
    import uvicorn

    # Overrides travel as environment variables, so the server process (and --reload workers) see them.
    if host:
        os.environ["STAAT_MCP__SERVER__HOST"] = host
    if port:
        os.environ["STAAT_MCP__SERVER__PORT"] = str(port)
    settings = _load(config)
    if _report_problems(settings):
        raise typer.Exit(2)
    project_dir = Path(__file__).resolve().parent
    config_dir = settings.files[-1].parent
    uvicorn.run(
        "staat_mcp.app:create_app",
        factory=True,
        host=settings.server.host,
        port=settings.server.port,
        reload=reload,
        reload_dirs=[str(project_dir), str(config_dir)] if reload else None,
        reload_includes=["*.py", "*.yaml"] if reload else None,
        reload_excludes=[".venv", ".*"] if reload else None,
        log_config=None,  # logging is ours (structlog), set up by create_app
        timeout_graceful_shutdown=5,
    )


@app.command()
def check(
    config: ConfigOption = None,
    probe: Annotated[bool, typer.Option(help="Also test Entra ID and each backend over the network")] = False,
) -> None:
    """Validate the configuration and show what the server would expose."""
    settings = _load(config)
    out.print(f"[bold]staat-mcp {__version__}[/bold]  config: {', '.join(str(p) for p in settings.files)}")
    auth = settings.auth
    out.print(
        f"auth: {'Entra ID' if auth.enabled else '[yellow]DISABLED[/yellow]'}  tenant={auth.tenant_id or '-'}"
        f"  client_id={auth.client_id or '-'}  user scopes={auth.user_scopes}"
    )
    out.print(f"tls.verify: {settings.tls.verify}")

    backends = Table(
        "backend", "auth", "base_url", "scopes", "endpoints", title="Backends", title_justify="left"
    )
    for name, backend in sorted(settings.backends.items()):
        endpoints = "\n".join(f"{endpoint}: {path}" for endpoint, path in backend.endpoints.items())
        backends.add_row(
            name, backend.auth, backend.base_url, ", ".join(backend.scopes) or "-", endpoints or "-"
        )
    out.print(backends)

    from .app import build_server
    from .logs import setup_logging

    setup_logging(settings.logging.model_copy(update={"level": "WARNING"}))
    server = build_server(settings)
    tools = sorted(anyio.run(server.list_tools), key=lambda t: t.name)
    table = Table("tool", "description", title=f"Tools ({len(tools)})", title_justify="left")
    for tool in tools:
        table.add_row(tool.name, (tool.description or "").strip().split("\n")[0])
    out.print(table)

    failed = _report_problems(settings)
    if probe:
        failed |= anyio.run(_probe, settings)
    if failed:
        raise typer.Exit(1)
    out.print("[green]OK[/green]")


async def _probe(settings: Settings) -> bool:
    """Network checks; True when something failed."""
    from .core.auth import TokenBroker
    from .core.backend import BackendClient, root_cause
    from .core.errors import problem_text
    from .core.http import create_http_client
    from .core.runtime import Runtime, set_runtime

    failed = False

    def result(ok: bool, what: str, detail: str) -> None:
        nonlocal failed
        failed |= not ok
        out.print(f"  {'[green]ok  [/green]' if ok else '[red]FAIL[/red]'} {what}: {detail}")

    out.print("[bold]Probe[/bold]")
    rt = Runtime(settings=settings, tokens=TokenBroker(settings))
    set_runtime(rt)
    async with create_http_client(settings) as http:
        if settings.auth.enabled:
            url = f"{settings.auth.authority}/v2.0/.well-known/openid-configuration"
            try:
                response = await http.get(url, timeout=10)
                detail = f"GET {url} -> {response.status_code}"
                if not response.is_success:
                    detail += f": {problem_text(response.text) or response.text[:300]}"
                result(response.is_success, "Entra ID metadata", detail)
            except httpx2.HTTPError as exc:
                result(False, "Entra ID metadata", root_cause(exc))
            try:
                # Any client may get a Graph token for itself; success proves client_id + secret.
                await rt.tokens.for_app(["https://graph.microsoft.com/.default"])
                result(True, "client credentials", "auth.client_id and auth.client_secret are accepted")
            except Exception as exc:
                result(False, "client credentials", str(exc))

        for name, cfg in sorted(settings.backends.items()):
            client = BackendClient(name, cfg, rt)
            headers: dict[str, str] = {}
            if cfg.auth in ("app", "api_key"):
                try:
                    headers = await client.auth_headers()
                except Exception as exc:
                    result(False, f"backend {name} token", str(exc))
            url = client.url(cfg.probe_path)
            try:
                response = await http.get(url, headers=headers, timeout=cfg.timeout_seconds)
                # Any HTTP answer proves DNS, TLS and routing; 401 is expected for obo without a user.
                result(
                    True, f"backend {name}", f"GET {url} -> {response.status_code} {response.reason_phrase}"
                )
            except httpx2.HTTPError as exc:
                result(False, f"backend {name}", f"GET {url}: {root_cause(exc)}")
    await rt.aclose()
    return failed


@app.command()
def token(
    config: ConfigOption = None,
    claims: Annotated[bool, typer.Option(help="Also print the token's key claims (to stderr)")] = True,
) -> None:
    """Sign in with a device code and print a user access token for this server (stdout only).

    TOKEN=$(staat-mcp token)  then  fastmcp call http://localhost:8000/mcp diagnostics_whoami --auth "$TOKEN"
    Uses auth.public_client_id (or auth.client_id); that app registration needs "Allow public client flows".
    Tokens are cached in ~/.cache/staat-mcp/msal_cache.json, so the sign-in is only asked for again on expiry.
    """
    from .core.tokens import summary

    settings = _load(config)
    auth = settings.auth
    if not (auth.tenant_id and auth.client_id):
        err.print("[red]auth.tenant_id and auth.client_id must be set.[/red]")
        raise typer.Exit(2)

    cache_file = Path.home() / ".cache" / "staat-mcp" / "msal_cache.json"
    cache = msal.SerializableTokenCache()
    if cache_file.is_file():
        cache.deserialize(cache_file.read_text())
    public = msal.PublicClientApplication(
        auth.public_client_id or auth.client_id,
        authority=auth.authority,
        token_cache=cache,
        verify=settings.tls.verify,
    )
    scopes = auth.user_scopes
    accounts = public.get_accounts()
    result = public.acquire_token_silent(scopes, account=accounts[0]) if accounts else None
    if not result:
        flow = public.initiate_device_flow(scopes=scopes)
        if "user_code" not in flow:
            err.print(f"[red]Device flow failed:[/red] {json.dumps(flow, indent=2)}")
            raise typer.Exit(1)
        err.print(flow["message"])
        result = public.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        err.print(f"[red]Sign-in failed:[/red] {result.get('error')}: {result.get('error_description')}")
        raise typer.Exit(1)

    if cache.has_state_changed:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(cache.serialize())
        cache_file.chmod(0o600)
    if claims:
        err.print_json(json.dumps(summary(result["access_token"]), default=str))
    sys.stdout.write(result["access_token"] + "\n")
