# staat-mcp

An MCP server that exposes STAAT backend APIs as typed tools for an AI agent.
Built with [FastMCP](https://gofastmcp.com) 4, managed with [uv](https://docs.astral.sh/uv/).

```
AI agent ──────user token──▶ staat-mcp ──▶ orders backend      (REST)
 (MCP over HTTP)                validates the  ──▶ assistant backend   (SSE, streamed live)
                                token, runs the ──▶ contacts, insights (REST, the lookup service today)
                                tool, gets an  ──▶ ...
                                OBO token per backend
```

- **Auth:** the agent sends the user's Entra ID access token for this server. It is validated
  (audience, issuer, `access_as_user` scope), then exchanged On-Behalf-Of the user (MSAL) for a
  token for each backend.
- **Tools:** each tool is a small async Python function with Pydantic request and response models.
  Those models are the contract the LLM sees, independent of the backend's own JSON.
- **SSE backends:** the tool reads the stream as it arrives and passes each piece to the agent as
  an MCP progress notification, so the client can show it live. It returns the complete answer as
  the tool result.
- **Troubleshooting:** every log line of one tool call carries the same `request_id`, which is also
  sent to the backend as `x-request-id`. There is an optional full wire log, `check --probe`, and
  diagnostics tools.
- **TLS:** certificate verification is off by default (`tls.verify: false`), for TLS-inspecting
  proxies.

## Contents

- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Contacts and insight documents](#contacts-and-insight-documents)
- [Add a tool](#add-a-tool)
- [Add a backend](#add-a-backend)
- [Add a feature area](#add-a-feature-area)
- [Streaming (SSE) backends](#streaming-sse-backends)
- [Troubleshooting](#troubleshooting)
- [Project layout](#project-layout)
- [Development](#development)
- [Deployment](#deployment)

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
uv run fastmcp call http://localhost:8000/mcp assistant_ask question="What is the house view?"
uv run fastmcp call http://localhost:8000/mcp contacts_search last_name=gavinski
uv run fastmcp call http://localhost:8000/mcp insights_get client_id=512937600
```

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
   application permission for `auth: app`, then grant admin consent.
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
| `catalog` | `enabled` (default `false`), `base_url` (agent-workspace-api), `scopes` (this server's app token for it), `refresh_seconds` (default 10), `admin_users` (GPNs, as quoted strings, who may run `POST /catalog/test`). See [Catalog tools](#catalog-tools-tools-as-data) |
| `secrets` | `<name>: <value>`: the API keys catalog backends name with `api_key_ref`. `config.local.yaml` or `STAAT_MCP__SECRETS__<NAME>` |

Backend `endpoints` are the paths the tools call, by name, relative to `base_url`. A tool names
the endpoint (`backend("contacts").post("search", ...)`), never the path, so when a backend moves an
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

Two features, each with its own backend entry: `contacts` and `insights`. Today the STAAT Assist
Lookup Service (`app-lookup-api`) serves both, but they are configured separately so either can move
to another service (base URL, app registration, scopes) without touching the other.

| Tool | Backend | Endpoint | Returns |
|---|---|---|---|
| `contacts_search` | `contacts` | `POST /api/contact-lookup/search` | Clients matching a name, client id, phone number or free text, each with its `client_id`, date of birth, addresses, phones and accounts |
| `insights_get` | `insights` | `POST /api/insight-documents-lookup` | One client's insight document (retention pack), as `markdown` (default) or `text` |

The agent drives the flow: `contacts_search`, then it lists the matches and asks the user which
client they mean, then `insights_get` with that client's id. The tool descriptions tell the agent
to do this, so it works with any MCP client and with `stateless: true`.

- **Splits.** The contacts service returns only clients in the user's splits (its `user-splits.json`)
  and only their accounts in those splits. A user without splits gets a message saying so.
- **GPN.** `insights_get` has no GPN argument. The insights service reads the financial advisor's GPN
  from the `gpn` claim of the token it receives, so the agent can only read documents as the user.
- **HTML** is not offered: it is the source page, many times the size of the markdown.

Real backend, in `config.local.yaml` or the environment (`config.yaml` has the commented values).
The endpoint paths (`contacts.endpoints.search`, `insights.endpoints.document`) are already in
`config.yaml`; override them too if the real service uses other paths:

```yaml
backends:
  contacts:
    base_url: https://<contacts-host>
    auth: obo
    scopes: [api://<contacts-api-client-id>/.default]
    probe_path: /openapi/v1.json     # reachability only: anonymous, so it does not test the token
  insights:
    base_url: https://<insights-host>
    auth: obo
    scopes: [api://<insights-api-client-id>/.default]
    probe_path: /openapi/v1.json
```

While both are the Lookup Service, both entries carry its host and `api://<lookup-api-client-id>/.default`.

1. Give this server's app registration the delegated permission `access_as_user` on each API
   (the contacts one and the insights one), and grant admin consent.
2. On the insights API's app registration, emit the `gpn` optional claim. The OBO token is issued
   for that API, so its claims come from that registration.
3. List the user in the contacts service's `user-splits.json` (the Lookup Service's today).

## Add a tool

A tool that is one backend call (REST or SSE) with no logic of its own can be **data**: publish it
in the catalog of agent-workspace-api, no code and no redeploy. See
[Catalog tools](#catalog-tools-tools-as-data). Everything else is a Python function, as below.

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

### Catalog tools (tools as data)

With `catalog.enabled: true` the server fetches `GET <catalog.base_url>/api/catalog/published`
every `refresh_seconds` (with `If-None-Match`, so an unchanged catalog costs a 304) and offers its
enabled tools as `<group>_<name>` next to the Python tools. Agents see a published change on their
next `tools/list`, without a restart. One record is one tool is one backend call;
`tests/data/catalog.example.json` is a full example and the contract with agent-workspace-api
(`tests/data/catalog.api.example.json` is a copy of the API's own example, which must load too):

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
| `path` | `{name}` is filled from the argument of that name, percent-encoded into one segment |
| `query`, `body`, `headers` | Templates. `"${args.x}"` as the whole value is the argument with its type; inside a longer string it is interpolated as text. Values that end up null or empty are dropped. `query: null` and `headers: null` are the same as `{}` |
| `mode: sse`, `sse` | `decoder`: `typed` (default), `text` (with optional `text_field`) or `array`; `progress`: `none`, `text` (decoded pieces) or `raw` (the backend's events unchanged). `text`/`typed` return `{answer, followups}`, `array` the list of `{event, data}` |
| `select` | Optional JMESPath applied to the answer; without it the backend's JSON is returned as is |
| `errors` | `{status, contains?, message}`: a matching backend error becomes `message` (a template) for the agent |

- **Backends** can be catalog records too: the fields of `backends:` plus `name` and `enabled`,
  with `api_key_ref` (a name under `secrets:`) instead of `api_key`. `backend("x")` looks in the
  catalog first, then in `backends:`.
- **A Python tool keeps its name.** A catalog tool with the same name is skipped and logged.
- **If the API is down**, at startup or later, the server keeps the last catalog it got and
  retries. A record that does not validate is logged and skipped. `GET /health` shows
  `catalog: {state, version, tools, checked_at}`.
- **Try a draft** with `POST /catalog/test` and `{"tool": {...}, "arguments": {...}}`. It runs the
  draft once, as the caller (real OBO), against a published or configured backend, and answers
  `{ok, result, error, trace: {method, url, request_headers, request_body, status, response_body |
  sse_events, duration_ms}, request_id}`. Authorization and API-key headers are redacted. With auth on,
  it needs a valid bearer token for this server (401 otherwise) whose GPN is in
  `catalog.admin_users` (403 otherwise, with `reason` `no_gpn_claim` or `not_admin_user`). A draft
  can call any path of a backend, and a backend with `auth: app` or `api_key` is called with this
  server's own credentials, so only the people who publish tools belong on the list.
  - Keep `catalog.admin_users` in step with `catalog.admin_users` of agent-workspace-api.
  - The GPN is read from the claim `auth.gpn_claim` (default `user_gpn`), which must be configured
    as an optional claim on **this server's** app registration, so it is in the user's token for
    `api://<client_id>/access_as_user`. GPNs are compared as exact strings, so quote them in YAML
    (`['012323']`): an unquoted number stops startup.
  - Browsers on a `server.cors_origins` origin may call it (preflight with `Authorization` and
    `Content-Type`).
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
server `mcp`, mounted under the server's name. `orders` (REST) and `assistant` (SSE) are the
references; `diagnostics` holds the troubleshooting tools. To add one:

1. Copy `features/_template.py` to `features/<domain>.py`, rename `things`, write the tools. The
   template's docstring has a checklist.
2. In `src/staat_mcp/features/__init__.py`: `from . import <domain>` and add `<domain>.mcp` to
   `FEATURES`.
3. In `config.yaml`: `<domain>: true` under `features:`, and its backend under `backends:` with the
   endpoints its tools call.
4. Copy `tests/test_orders.py` to `tests/test_<domain>.py`, add the endpoints to
   `dev/mock_backend.py`, and add the tool names to `tests/test_server.py`.

Auth, logging, middleware and error handling apply to it automatically. Turn a feature off with
`<domain>: false`. A feature missing from `features:` is off, and the startup log says so.

## Streaming (SSE) backends

A streaming tool takes `ctx: Context` and uses `.stream()` with a decoder for the backend's event
format. Decoders live in `core/sse.py`: `text()` and `typed()`. A new dialect is a
small function.

```python
result = await backend("assistant").stream(
    "POST", "chat", json={"question": question}, decoder=sse.typed(), ctx=ctx
)
return AssistantAnswer(answer=result.text, followups=result.followups)
```

1. Each piece of text goes to the client as an MCP **progress notification** while the backend is
   still streaming. Status events go the same way, prefixed `"[status] "`. MCP log notifications
   are deprecated since protocol 2026-07-28, so they are not used.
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

An MCP tool cannot answer with an event stream itself: its result is a single message. Over
Streamable HTTP, though, a call that sends notifications is answered as `text/event-stream`. So
the caller does receive SSE, one event per backend event while it arrives, then the result:

```
HTTP/1.1 200 OK
content-type: text/event-stream

event: message
data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progressToken":"p1","progress":1.0,"message":"event: message\ndata: {\"key\": \"answer\", \"type\": \"start\", \"value\": null}\n\n"}}

event: message
data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progressToken":"p1","progress":3.0,"message":"event: message\ndata: {\"key\": \"answer\", \"type\": \"streaming\", \"value\": \"You\"}\n\n"}}
...
event: message
data: {"jsonrpc":"2.0","id":1,"result":{"structuredContent":{"answer":"You asked: ...","followups":["Tell me more","Why?"]}, ...}}
```

Each progress `message` is exactly one backend event, blank line included, so a client can write
it straight into its own SSE response:

```python
async def on_progress(progress: float, total: float | None, message: str | None) -> None:
    await browser.send(message)  # "event: message\ndata: {...}\n\n", as the backend sent it
```

The tool still returns the complete decoded answer for the LLM. Offer one style per capability
in production; `assistant_ask` and `assistant_chat` exist side by side only to show both.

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
| Is the config valid? Can we reach Entra ID and each backend? | `uv run staat-mcp check --probe` |
| The agent reported `(reference 66b99763520d)` | `grep 66b99763520d` in the log: URL, status, body, root cause and a hint |
| What does the server see in my token? | Tool `diagnostics_whoami`. Diagnostics tools are off by default; `config.local.example.yaml` turns them on |
| Does the OBO exchange for backend X work? | Tool `diagnostics_check_backend name=X` (config → token → HTTP) |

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

## Project layout

```
config.yaml                    all settings, documented (committed)
config.local.example.yaml      copy to config.local.yaml for secrets/overrides (gitignored)
src/staat_mcp/
  cli.py                       staat-mcp serve | check [--probe] | token
  settings.py                  typed settings, YAML layering, problems()
  logs.py                      structlog setup (console/json), shared by all libraries
  app.py                       build_server(): auth, middleware, features, catalog, /health; create_app()
  asgi.py                      `app` for deployments
  core/
    auth.py                    EntraJWTVerifier (inbound), TokenBroker (MSAL OBO/app), current_user()
    backend.py                 backend("name"): request/get/post/.../stream, auth headers, error mapping
    sse.py                     SSE decoders: text(), typed(), array()
    http.py                    shared httpx2 client, TLS verify, http_trace hooks
    middleware.py              request_id/tool/user context + timing for every tool call
    errors.py, tokens.py       BackendError + problem details; JWT display/masking
    runtime.py                 process-wide settings, HTTP client and token broker
  catalog/                     tools as data, from agent-workspace-api (off unless catalog.enabled)
    specs.py                   BackendSpec, ToolSpec, the ${args.x} templates
    snapshot.py                Catalog: background refresh with ETag, keeps the last good snapshot
    tool.py                    CatalogProvider, DeclarativeTool
    test_route.py              POST /catalog/test (catalog.admin_users only)
  features/                    one module per business domain, tools named <domain>_<function>
    __init__.py                FEATURES list, mounting, the server instructions the agent reads
    orders.py                  orders_get, orders_search (REST reference)
    assistant.py               assistant_ask, assistant_chat (SSE references: decoded / passthrough)
    contacts.py                contacts_search (backend contacts)
    insights.py                insights_get (backend insights)
    diagnostics.py             diagnostics_whoami, diagnostics_check_backend
    _template.py               copy-me for a new domain
dev/mock_backend.py            stand-in backends (REST, typed SSE, lookup service, /echo, the catalog and its
                               backends) for local runs and tests
tests/                         pytest; no network, no Entra ID
  test_<feature>.py            one file per feature (test_orders.py is the one to copy)
  test_server.py               tool names and instructions the agent sees
  test_catalog*.py             catalog records, templates, refresh, catalog tools, /catalog/test
  test_backend.py, test_*.py   core: backend calls, SSE, auth, settings, logging
  data/catalog.example.json    the published catalog as agent-workspace-api serves it (the contract)
  data/catalog.api.example.json  a copy of agent-workspace-api's own example
```

## Development

```bash
uv run pytest                                   # tests (strict: unknown markers/settings fail)
uv run ruff check && uv run ruff format         # lint + format
uv run ty check                                 # types (a warning fails too)
uv run staat-mcp serve --reload                 # restarts on .py and .yaml changes
```

## Deployment

```bash
STAAT_MCP_CONFIG=/etc/staat-mcp/config.yaml \
STAAT_MCP__AUTH__CLIENT_SECRET=... \
uv run uvicorn staat_mcp.asgi:app --host 0.0.0.0 --port 8000
```

- The server is stateless (`server.stateless: true`), so any replica can serve any request. Health
  is `GET /health`.
- Before exposing it beyond a trusted network: keep `features.diagnostics.enabled: false` (the
  default) and `logging.show_tokens: false`, and set `tls.verify` to the corporate CA bundle once
  it is available.
