# staat-mcp

An MCP server that exposes STAAT backend APIs as typed tools for an AI agent.
Built with [FastMCP](https://gofastmcp.com) 4, managed with [uv](https://docs.astral.sh/uv/).

It demonstrates the two ways this server offers a tool:

| Way | What it is | Add or change one | Use it when |
|---|---|---|---|
| **Custom code** | A Python function in `src/staat_mcp/features/` | Code change, tests, release | The tool needs logic: several calls, reshaping, validation |
| **Catalog (dynamic)** | A record published in agent-workspace-api | Publish in the UI; live within seconds, no release | The tool is one backend call (REST or SSE) |

`orders` and `assistant` are **reference samples** of the custom-code way (REST and SSE). They call
the local mock backend, are not real STAAT services and are not meant for production; copy them
when you write a real code tool. The real STAAT tools (`contacts_search`, `insights_get`,
`assistant_ask`, `assistant_chat`) are catalog records.

What it gives the business:

- **New tools without a release.** A tool that is one backend call is published in the catalog and
  reaches agents within seconds.
- **The agent acts as the signed-in user.** Every backend call carries a token issued for that
  user (Entra ID, On-Behalf-Of), so users only see what they may see.
- **Guided workflows.** Skills tell the agent how to combine tools ("find the client, ask which
  one, then get the document").
- **Live answers.** Streaming backends are shown to the user while they answer.
- **Traceable.** Every tool call has a reference that finds it in the logs.

How it works and why (flows, catalog refresh, streaming, security, project layout, deployment):
**[ARCHITECTURE.md](ARCHITECTURE.md)**. Azure releases: [release-instructions.md](release-instructions.md).

## Contents

- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Contacts and insight documents](#contacts-and-insight-documents)
- [Add a tool in code](#add-a-tool-in-code)
- [Add a tool in the catalog](#add-a-tool-in-the-catalog)
- [Add a backend](#add-a-backend)
- [Add a feature area](#add-a-feature-area)
- [Add a skill](#add-a-skill)
- [Write a streaming (SSE) tool](#write-a-streaming-sse-tool)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/). It installs Python 3.13 and all dependencies.

```bash
uv sync                                    # install (dev tools included)
cp config.local.example.yaml config.local.yaml
```

**Without Entra ID.** Set `auth: {enabled: false}` in `config.local.yaml` and run against the
bundled mock backend:

```bash
uv run dev/mock_backend.py                 # terminal 1: stand-in backends on :9000
uv run staat-mcp serve --reload            # terminal 2: http://localhost:8000/mcp
uv run fastmcp list http://localhost:8000/mcp
uv run fastmcp call http://localhost:8000/mcp orders_get order_id=ORD-1001
```

That is the custom-code sample (`orders_*`, served by the mock). The STAAT tools (`contacts_search`, `insights_get`,
`assistant_ask`, `assistant_chat`) are catalog records: run agent-workspace-api with
`sql/seed_catalog_staat.sql` (its backends point at this mock on `:9000`) and set
`catalog: {enabled: true, base_url: <agent-workspace-api URL>}` in `config.local.yaml`. See
[Contacts and insight documents](#contacts-and-insight-documents).

**With Entra ID.** Fill in `auth.tenant_id`, `auth.client_id` and `auth.client_secret` in
`config.local.yaml`, then:

```bash
uv run staat-mcp check --probe             # config, tools, Entra ID + backend reachability
TOKEN=$(uv run staat-mcp token)            # device-code sign-in, prints a user token for this server
uv run fastmcp call http://localhost:8000/mcp diagnostics_whoami --auth "$TOKEN"
```

To browse and call tools in a UI, run `npx @modelcontextprotocol/inspector`. Choose transport
"Streamable HTTP", URL `http://localhost:8000/mcp`, and paste the token under Authentication.

### The Entra ID app registration of this server

1. **Expose an API.** Application ID URI `api://<client_id>`, scope `access_as_user`.
2. **Certificates & secrets.** Create a client secret and put it in `auth.client_secret`.
3. **API permissions.** Add a delegated permission on every backend API with `auth: obo`, an
   application permission for `auth: app` and for agent-workspace-api (`catalog.scopes`), then
   grant admin consent.
4. **Token source.** The agent's token must be requested for
   `api://<client_id>/access_as_user`. A token issued for another audience cannot be exchanged.
5. For `staat-mcp token` only: under Authentication, set **Allow public client flows** = Yes, or
   use another public client via `auth.public_client_id`.

## Configuration

Everything is YAML; there is no `.env`. Sources are deep-merged, highest priority first:

| Source | Use for |
|---|---|
| Environment `STAAT_MCP__<SECTION>__<KEY>` | Deployments, e.g. `STAAT_MCP__AUTH__CLIENT_SECRET` from a Kubernetes secret, or `STAAT_MCP__BACKENDS__ORDERS__BASE_URL` |
| `config.local.yaml` (gitignored) | Secrets and personal settings on your machine |
| `config.yaml` (committed) | All settings and their documentation |

- Pick another file with `--config config.test.yaml` or `STAAT_MCP_CONFIG`. Its overlay is then
  `config.test.local.yaml`.
- A misspelled key or an invalid value stops startup with the exact path, e.g.
  `backends.orders.timout_seconds: Extra inputs are not permitted`.
- Missing values are reported by `staat-mcp check`. Errors (such as no tenant id while auth is on)
  stop `serve`; warnings (such as an `obo` backend without scopes) don't.

| Section | Keys |
|---|---|
| `server` | `name`, `instructions` (optional intro for the agent; each feature adds its own line), `host`, `port`, `path`, `public_url`, `stateless`, `cors_origins` |
| `auth` | `enabled`, `tenant_id`, `client_id`, `client_secret`, `required_scopes`, `accept_v1_tokens`, `identifier_uri`, `public_client_id`, `authority_host`, `gpn_claim` (default `user_gpn`, the token claim with the user's GPN) |
| `tls` | `verify`: `false` (accept any certificate), `true`, or a CA bundle path |
| `logging` | `level`, `format` (`console`/`json`), `payloads`, `http_trace`, `show_tokens`, `max_body_chars`, `levels` |
| `features` | `<name>: true` or `false`; a feature that is not listed is off |
| `backends` | `<name>: {base_url, auth, scopes, endpoints, headers, timeout_seconds, stream_idle_timeout_seconds, stream_total_timeout_seconds, api_key, api_key_header, probe_path}` |
| `catalog` | `enabled` (default `false`), `base_url` (agent-workspace-api), `scopes` (this server's app token for it), `refresh_seconds` (default 10), `admin_users` (GPNs, as quoted strings, who may run `POST /catalog/test`). See [Add a tool in the catalog](#add-a-tool-in-the-catalog) |
| `secrets` | `<name>: <value>`: the API keys catalog backends name with `api_key_ref`. `config.local.yaml` or `STAAT_MCP__SECRETS__<NAME>` |

Backend `endpoints` are the paths the tools call, by name, relative to `base_url`. A tool names
the endpoint (`backend("orders").get("order", ...)`), never the path, so when a backend moves an
endpoint you change the configuration, not the code. `{name}` in a path is a path parameter that
the tool fills in, percent-encoded:

```yaml
backends:
  orders:
    endpoints:
      order: /orders/{order_id}      # orders_get
      search: /orders                # orders_search
```

Override a single path the usual way, in `config.local.yaml` or with
`STAAT_MCP__BACKENDS__ORDERS__ENDPOINTS__ORDER=/v2/orders/{order_id}`. The other endpoints keep
their values. `uv run staat-mcp check` lists the endpoints in effect.

The HTTP method and the request body stay in the tool, because the tool builds the body.

Backend `auth` modes:

| `auth` | The backend receives |
|---|---|
| `obo` (default) | A token for `scopes`, exchanged On-Behalf-Of the user. Needs a delegated permission and admin consent |
| `app` | This server's own token for `scopes` (client credentials). The backend does not learn who the user is |
| `passthrough` | The user's token unchanged. Only for backends that accept tokens issued for this server |
| `api_key` | `api_key` in the `api_key_header` header |
| `none` | No `Authorization` header |

## Contacts and insight documents

The STAAT tools are catalog records, not Python: `sql/seed_catalog_staat.sql` of
agent-workspace-api inserts and publishes three backends (`contacts`, `insights`, `assistant`) and
four tools. The seed points the backends at this repository's mock (`http://localhost:9000`);
change them to the real services in agent-workspace-api (base URL, `auth: obo`, scopes) before
using it anywhere else.

| Tool | Backend | Returns |
|---|---|---|
| `contacts_search` | `contacts`, `POST /api/contact-lookup/search` | Clients matching a name, client id, phone number or free text: `client_id`, date of birth, addresses, phones, accounts, and `total` |
| `insights_get` | `insights`, `POST /api/insight-documents-lookup` | One client's insight document (retention pack), as `markdown` or `text` |
| `assistant_ask`, `assistant_chat` | `assistant`, `POST /chat` (SSE) | The assistant's answer, streamed live (see [Write a streaming tool](#write-a-streaming-sse-tool)) |

The skill [`client-insights`](src/staat_mcp/skills/client-insights/SKILL.md) tells the agent how to
use the first two together: search, ask the user which client when several match, then get the
document.

Today the STAAT Assist Lookup Service (`app-lookup-api`) serves both `contacts` and `insights`.
They are separate backends so either can move to another service without touching the other. For
the real services:

1. Give this server's app registration the delegated permission `access_as_user` on each API
   (the contacts one and the insights one), and grant admin consent.
2. On the insights API's app registration, emit the `gpn` optional claim. The insights service
   reads the advisor's GPN from the token it receives, so the agent can only read documents as the
   signed-in user.
3. List the user in the contacts service's `user-splits.json`. It returns only clients, and
   accounts, in the user's splits.

## Add a tool in code

A tool that is one backend call (REST or SSE) with no logic of its own can be **data**: see
[Add a tool in the catalog](#add-a-tool-in-the-catalog). Everything else is a Python function, as
below.

Tools are grouped by business domain: one module per domain in `src/staat_mcp/features/`
(`orders.py`, `assistant.py`), each with its own FastMCP server called `mcp`. The agent sees a tool
as `<domain>_<function name>`. Name tools after what they do for the user, not how they are
served; nothing agent-facing mentions backends, gateways or proxies.

To add a tool to an existing domain, add a function to its module:

```python
# features/accounts.py
mcp = FastMCP("accounts", instructions="Look up accounts and their balances.")


class Account(BaseModel):
    """What the agent gets back: names, descriptions and units written for the LLM."""

    account_id: str = Field(validation_alias="id", description="Account number, e.g. CH-123")
    balance_chf: float = Field(validation_alias="bal", description="Current balance in CHF")


@mcp.tool(annotations={"readOnlyHint": True})
async def get(account_id: Annotated[str, Field(description="Account number")]) -> Account:
    """Get one account's balance. Use when the user asks how much is in a specific account."""
    data = await backend("accounts").get("account", path_params={"account_id": account_id})
    return Account.model_validate(data)
```

```yaml
# config.yaml
backends:
  accounts:
    base_url: https://accounts.internal
    auth: obo
    scopes: [api://accounts-api/.default]
    endpoints:
      account: /accounts/{account_id}
```

| Part | What it does |
|---|---|
| Server name + function name | The tool name the agent sees: `accounts_get` |
| Server `instructions` | One line in the server description the agent reads: `accounts_* tools: Look up accounts…` |
| Docstring | What the LLM reads to decide when to call it: say what it returns and when to use it |
| Annotated arguments | The input schema. FastMCP validates it, and the agent sees the descriptions and constraints |
| Return model | Output schema plus structured result. `validation_alias` maps the backend's field names to yours |
| `backend("accounts")` | The `backends.accounts` config: URL, auth, timeouts, logging and error mapping. Methods are `.get` / `.post` / `.put` / `.patch` / `.delete` / `.request` / `.stream` |
| `"account"`, `path_params` | The endpoint name: its path is `backends.accounts.endpoints.account`. `path_params` fills in `{account_id}` |
| `readOnlyHint` | Set it for tools that only read |

- **Backend errors** become a `BackendError` (a `ToolError`). The agent gets a service-level
  message it can act on, e.g. `The orders service rejected the request (400): quantity: must be
  positive. (reference 66b99763520d)`. It never sees URLs, configuration or token details; those
  are logged under the reference. `orders.py` shows how to turn a 404 into a helpful answer.
- **Tests** go in `tests/test_<domain>.py` (copy `tests/test_orders.py`). An in-memory MCP client
  calls the tool against `dev/mock_backend.py`, so the mock backend needs the endpoint too.

## Add a tool in the catalog

Publish a record in agent-workspace-api; with `catalog.enabled: true` this server offers it as
`<group>_<name>` within `catalog.refresh_seconds`, without a restart. An agent sees it the next
time it lists the tools. One record is one tool is one backend call, or none for a tool that only
opens an app (`tests/data/catalog.example.json` is a full example). How the refresh works:
[ARCHITECTURE.md](ARCHITECTURE.md#the-catalog).

```json
{
  "name": "get", "group": "products", "description": "Get one product ...",
  "annotations": {"readOnlyHint": true},
  "input_schema": {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]},
  "backend": "products", "method": "GET", "path": "/api/products/{sku}", "mode": "rest",
  "query": {"currency": "${args.currency}"},
  "select": "{sku: sku, name: title, price: price.amount}",
  "errors": [{"status": 404, "message": "There is no product ${args.sku}."}]
}
```

| Field | What it does |
|---|---|
| `description` | The text the agent reads, listed unchanged in `tools/list`. In agent-workspace-api an author writes "use when", "not for", "prerequisites" and "returns" as fields of their own; the API joins them into this text before it serves the tool, and keeps the data sensitivity and action type to itself |
| `path` | `{name}` is filled from the argument of that name, percent-encoded into one segment |
| `query`, `body`, `headers` | Templates. `"${args.x}"` as the whole value is the argument with its type; inside a longer string it is interpolated as text. `"${context.x}"` is a context variable, by the same rules (below). Values that end up null or empty are dropped. `query: null` and `headers: null` are the same as `{}` |
| `mode: sse`, `sse` | `decoder`: `typed` (default), `text` (with optional `text_field`) or `array`; `progress`: `none`, `text` (decoded pieces) or `raw` (the backend's events unchanged). `text`/`typed` return `{answer, followups}`, `array` the list of `{event, data}` |
| `select` | Optional JMESPath applied to the answer; without it the backend's JSON is returned as is |
| `errors` | `{status, contains?, message}`: a matching backend error becomes `message` (a template) for the agent |
| `app` | Optional: the name of a catalog app. A host that supports [MCP Apps](https://modelcontextprotocol.io/extensions/apps/overview) shows the tool's result in that app's page (`_meta.ui.resourceUri: ui://staat/<app>`) |
| no `backend` | The tool calls nothing: it opens its `app` (required), whose page gets the tool's arguments as the result (`structuredContent`), and the agent reads only that the user was shown the app. It has no `method`, `path` or other call field (the API refuses them on publish). Without its app it is not served. The page fetches what it shows by calling tools itself, such as `show_product` in the example, whose page calls `products_get` |

- **Apps** are catalog records too: `{name, title, description, html_url, enabled, display, tools}`, one page that
  agent-workspace-ui's `staat-mcp-apps` builds. Each is served as the resource `ui://staat/<name>`
  (mime type `text/html;profile=mcp-app`): the HTML is fetched from `html_url` without a token and
  kept for `catalog.refresh_seconds`; its CSP allows the page's own origin, where its scripts,
  styles and fonts come from. A tool whose app is not served is still served, without it.
  `display: drawer` (the default is `inline`) adds `_meta["staat/display"]: "drawer"` to the
  resource: Agent Workspace's chat then opens the app in its side panel; other hosts ignore it.
  `tools` names the tools the page may call through the host, as `_meta["staat/tools"]` on the
  resource: Agent Workspace's chat lets a page call those and the tools that open it, and refuses
  any other (a page's call runs as the user, without the agent's approval).
- **Context variables** are values this server fills in from the caller's validated token, such
  as `"body": {"advisorGpn": "${context.user_gpn}"}`. agent-workspace-api lists them in its
  `catalog.context` (name, description, the token claims to read) and publishes them with the
  catalog; each takes the first of its claims the user's token (for this server) carries. They are
  not arguments: the agent neither sees nor sets them. A claim the token lacks leaves the value
  out, like an empty argument; without auth there is no token, so every one is left out. A tool
  that names a variable the catalog does not publish is skipped and logged. A header carries ASCII
  only, so put a name or other free text in the query or body.
- **Backends** can be catalog records too: the fields of `backends:` plus `name` and `enabled`,
  with `api_key_ref` (a name under `secrets:`) instead of `api_key`.
- **A Python tool keeps its name.** A catalog tool with the same name is skipped and logged.
- **Try a draft** with `POST /catalog/test` and `{"tool": {...}, "arguments": {...}}`. It runs the
  draft once, as you, and answers `{ok, result, error, trace: {method, url, request_headers,
  request_body, status, response_body | sse_events, duration_ms}, request_id}`. A tool without a
  backend calls nothing: its result is its arguments and the trace is empty. With auth on, your
  GPN must be in `catalog.admin_users` (quoted strings: `['012323']`; keep the list in step with
  agent-workspace-api's) and your token must carry it in the claim `auth.gpn_claim`, an optional
  claim on this server's app registration. Browsers on a `server.cors_origins` origin may call it.
- **Locally**, `dev/mock_backend.py` serves the example catalog (and re-reads the file on every
  request, so edits show up). Set `catalog: {enabled: true, base_url: http://localhost:9000}` and
  `secrets: {briefings_api_key: dev-key}` in `config.local.yaml`, then
  `uv run fastmcp call http://localhost:8000/mcp products_get sku=A-100` or
  `market_briefing topic="Swiss equities"`.

## Add a backend

1. Add an entry under `backends:` in `config.yaml`. For `obo` or `app`, include `scopes`
   (usually `api://<backend app id>/.default`). Under `endpoints:`, give the path of each endpoint
   the tools name.
2. Put secrets in `config.local.yaml` or `STAAT_MCP__BACKENDS__<NAME>__API_KEY`.
3. For `obo`, give this server's app registration a delegated permission on the backend API and
   grant admin consent.
4. Run `uv run staat-mcp check --probe`, then call `diagnostics_check_backend` with a user token
   to test the token exchange too.

## Add a feature area

A feature area is a business domain: a module in `src/staat_mcp/features/` with its own FastMCP
server `mcp`, mounted under the server's name. Two reference samples to copy from, neither a real
service: `orders` (REST, on locally) and `assistant` (SSE, off, because the catalog serves its
tools). `diagnostics` holds the troubleshooting tools. To add one:

1. Copy `features/_template.py` to `features/<domain>.py`, rename `things`, write the tools. The
   template's docstring has a checklist.
2. In `src/staat_mcp/features/__init__.py`: `from . import <domain>` and add `<domain>.mcp` to
   `FEATURES`.
3. In `config.yaml`: `<domain>: true` under `features:`, and its backend under `backends:` with the
   endpoints its tools call.
4. Copy `tests/test_orders.py` to `tests/test_<domain>.py`, add the endpoints to
   `dev/mock_backend.py`, and add the tool names to `tests/test_server.py`.

Auth, logging, middleware and error handling apply to it automatically
([how](ARCHITECTURE.md#middleware-and-errors)). Turn a feature off with
`<domain>: false`. A feature missing from `features:` is off, and the startup log says so.

## Add a skill

A tool description says what one tool does. A **skill** says how to use several tools together:
the order, what to ask the user, what to show. The agent reads a skill only when the user's request
needs it. Every folder in `src/staat_mcp/skills/` is served
([FastMCP skills](https://gofastmcp.com/docs/servers/skills)):

```
src/staat_mcp/skills/
  client-insights/
    SKILL.md        frontmatter (name, description) + the instructions, in markdown
```

```markdown
---
name: client-insights
description: Find a client the user may see and show that client's insight document. Use when ...
---
# Client insights
Two tools, always in this order: `contacts_search`, then `insights_get`. ...
```

- **Add a skill:** a new folder with a `SKILL.md`. `name` must be the folder name (lowercase,
  digits, hyphens). The `description` is what the agent matches the user's request against, so
  say *when* to use it. More files in the folder (examples, templates) are served next to it.
- A broken `SKILL.md` stops the server at startup, with the fix in the error.
- **Clients** find skills with the MCP Skills extension (`skills/list`), or read them as resources
  (`skill://client-insights/SKILL.md`). With FastMCP:
  `Client(url, extensions=[SkillsClientExtension()])`, then `await client.list_skills()`.
- `tests/test_server.py` checks that the skills are served.

## Write a streaming (SSE) tool

A streaming tool takes `ctx: Context` and uses `.stream()` with a decoder for the backend's event
format. Decoders live in `core/sse.py`: `text()` and `typed()`. A new dialect is a
small function.

```python
result = await backend("assistant").stream(
    "POST", "chat", json={"question": question}, decoder=sse.typed(), ctx=ctx
)
return AssistantAnswer(answer=result.text, followups=result.followups)
```

1. Each piece of text goes to the client as an MCP progress notification while the backend is
   still streaming. Status events go the same way, prefixed `"[status] "`.
2. The tool returns the complete answer, which is what the LLM reasons over.
3. Timeouts: `stream_idle_timeout_seconds` is the longest silence allowed between events, and
   `stream_total_timeout_seconds` is the budget for the whole stream.

A client receives the pieces through its progress handler while the call is running, e.g. with
FastMCP:

```python
async def on_progress(progress: float, total: float | None, message: str | None) -> None:
    print(message, end="", flush=True)


async with Client(
    "http://localhost:8000/mcp", auth=user_token, verify=False, progress_handler=on_progress
) as client:
    result = await client.call_tool("assistant_ask", {"question": "What is the house view?"})
    print(result.structured_content)  # {"answer": "...", "followups": [...]}
```

### Passing the backend's events through unchanged

When the calling application already understands the backend's events (for example a UI written
against the backend's own SSE), use `passthrough=True`. The client then gets every backend
event unchanged, in SSE format, instead of the decoded text. `assistant_chat` is the example:

```python
result = await backend("assistant").stream(
    "POST", "chat", json={"question": question}, decoder=sse.typed(), ctx=ctx, passthrough=True
)
```

Each progress `message` is exactly one backend event, blank line included, so a client can write
it straight into its own SSE response:

```python
async def on_progress(progress: float, total: float | None, message: str | None) -> None:
    await browser.send(message)  # "event: message\ndata: {...}\n\n", as the backend sent it
```

The tool still returns the complete decoded answer for the LLM. Offer one style per capability
in production; `assistant_ask` and `assistant_chat` exist side by side only to show both. What
goes over the wire: [ARCHITECTURE.md](ARCHITECTURE.md#streaming).

## Troubleshooting

One tool call in the log (console format):

```
16:32:42.160 [info ] tool call     [staat_mcp.tools] args='{"order_id": "ORD-1002"}' user=jane@x request_id=66b99763520d tool=orders_get
16:32:42.190 [info ] backend call  [staat_mcp.core.backend] backend=orders method=GET url=http://.../orders/ORD-1002 status=200 ms=28 bytes=158 request_id=66b99763520d ...
16:32:42.193 [info ] tool ok       [staat_mcp.tools] ms=33 result='{...}' request_id=66b99763520d ...
```

| Need | Setting or command |
|---|---|
| Tracebacks, token cache hits, msal/httpx2 internals | `logging.level: DEBUG`. This also shows unexpected error details to the client |
| Tool arguments/results and backend bodies | `logging.payloads: true` (contains client data) |
| Every backend request and response in full, SSE events one by one | `logging.http_trace: true`. Tokens appear as `…a1b2c3 aud=… scp=… exp_in=54m` unless `show_tokens: true` |
| Logs for a collector | `logging.format: json` |
| Is the config valid? Can we reach Entra ID, the catalog and each configured backend? | `uv run staat-mcp check --probe` |
| The agent reported `(reference 66b99763520d)` | `grep 66b99763520d` in the log: URL, status, body, root cause and a hint |
| What does the server see in my token? | Tool `diagnostics_whoami`. Diagnostics tools are off by default; `config.local.example.yaml` turns them on |
| Does the OBO exchange for backend X work? | Tool `diagnostics_check_backend name=X` (config → token → HTTP), for configured and catalog backends |

| Symptom (log line `backend answered with an error` / `backend call failed`, or the startup output) | Usual cause |
|---|---|
| 401 on every call; log `bearer token rejected (401)` | The token's `aud` is not `<client_id>` / `api://<client_id>`, it lacks `access_as_user` in `scp`, or it has expired. The log line shows the token's aud/scp/exp next to what was expected |
| `AADSTS50013` / `500131` | The agent's token was not issued for this server, so it cannot be exchanged |
| `AADSTS65001` | Admin consent missing for this server on the backend API |
| `AADSTS7000215` / `7000222` | Wrong or expired `auth.client_secret` |
| `AADSTS500133` | The user's token expired; the agent must refresh it |
| `status=401/403`, hint `credentials refused` | Wrong `auth` mode or `scopes` for that backend; the hint names both |
| hint `redirected to '…login…'` | `base_url` points at something that redirects to a sign-in page |
| cause `did not answer with an event stream` | The SSE endpoint returned JSON or HTML. Check the path and method |
| cause `no event for 120s` | The backend stalled; raise `stream_idle_timeout_seconds` if that is normal for it |
| Startup: `Extra inputs are not permitted` | A misspelled key in YAML; the error names it |
| Client gets no live progress | The call must carry `_meta.progressToken`. FastMCP clients always send one and deliver the messages to `progress_handler` |

## Development

```bash
uv run pytest                                   # tests (strict: unknown markers/settings fail)
uv run ruff check && uv run ruff format         # lint + format
uv run ty check                                 # types (a warning fails too)
uv run staat-mcp serve --reload                 # restarts on .py and .yaml changes
```

Where each file is and what it does: [ARCHITECTURE.md](ARCHITECTURE.md#project-layout).
Running it in production: [ARCHITECTURE.md](ARCHITECTURE.md#deployment).
