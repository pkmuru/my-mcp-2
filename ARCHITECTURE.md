# staat-mcp: architecture

How the server works and why it is built this way. For what it offers and how to run, configure
and extend it, see [README.md](README.md). For Azure releases, see
[release-instructions.md](release-instructions.md).

- [Overview](#overview)
- [Request flow and authentication](#request-flow-and-authentication)
- [Where tools come from](#where-tools-come-from)
- [The catalog](#the-catalog)
- [Skills](#skills)
- [Streaming](#streaming)
- [Middleware and errors](#middleware-and-errors)
- [Observability](#observability)
- [Stateless operation and scaling](#stateless-operation-and-scaling)
- [Security notes](#security-notes)
- [Project layout](#project-layout)
- [Deployment](#deployment)

## Overview

```
AI agent ──user token──▶ staat-mcp ───────────────▶ backends, each with its own OBO token
 (MCP over HTTP)          validates the token,       contacts, insights, assistant   (catalog tools)
                          runs the tool              orders (mock)                   (code sample)
                              ▲
                              └── tools as data: the published catalog of agent-workspace-api
```

| Part | Technology | Role |
|---|---|---|
| MCP server | [FastMCP](https://gofastmcp.com) 4, Streamable HTTP, stateless | Tools, skills, auth, middleware |
| Inbound auth | Entra ID bearer tokens, FastMCP `RemoteAuthProvider` + `AzureJWTVerifier` | The server is an OAuth resource server; it runs no sign-in flow itself |
| Outbound auth | MSAL (On-Behalf-Of, client credentials) | One token per backend, for the user or for the server |
| Backend calls | One pooled `httpx2` client | REST and SSE, timeouts, error mapping, logging |
| Catalog | agent-workspace-api (`GET /api/catalog/published`) | Tools and backends as data |
| Configuration | pydantic-settings, YAML + environment | Typed, unknown keys are errors |

The design rule throughout: the agent sees **what a tool does for the user**, never how it is
served. Tool names, descriptions and error messages carry no URLs, backend names of the plumbing
kind, tokens or configuration.

## Request flow and authentication

1. The agent calls `POST /mcp` with the user's Entra ID access token, issued for
   `api://<client_id>/access_as_user`.
2. `EntraJWTVerifier` (`core/auth.py`) validates signature, audience, issuer and the required scope.
   Anything else is answered 401, and the reason is logged.
3. The middleware binds `request_id`, `tool` and `user` to the log context.
4. The tool calls `backend("<name>")`. `BackendClient` (`core/backend.py`) authorizes the call the
   way that backend's `auth` mode says (the modes are in the
   [README](README.md#configuration)): for `obo`, `TokenBroker` exchanges the user's token for a
   token for that backend's scopes. MSAL caches tokens per user and scope.
5. The backend's answer is mapped to the tool's result, or to an error written for the agent.

Why `TokenBroker` and not FastMCP's `EntraOBOToken`: that helper needs `AzureProvider`, the full
OAuth proxy. This server only validates tokens, takes each backend's scopes from configuration or
the catalog, needs `tls.verify` on the token calls, and turns Entra ID's error codes into hints.

## Where tools come from

| | Custom code | Catalog (dynamic) |
|---|---|---|
| Defined in | `src/staat_mcp/features/<domain>.py` | A record in agent-workspace-api's database |
| FastMCP mechanism | One FastMCP server per domain, mounted with `mount(namespace=<domain>)` | A custom `Provider` (`CatalogProvider`) that lists `DeclarativeTool`s |
| Tool name | `<domain>_<function>` | `<group>_<name>` |
| Backend config | `backends:` in `config.yaml` | Published with the catalog |
| Change reaches agents | With a release | Within `catalog.refresh_seconds`, no restart |

Both kinds go through the same `BackendClient`, so auth, timeouts, logging and error text are
identical. If both define a tool of one name, the code tool wins and the catalog record is
skipped and logged. `backend("x")` looks in the catalog first, then in `backends:`.

`orders` and `assistant` are reference samples of the custom-code way and call the mock backend
only. FastMCP does not pass a mounted server's `instructions` to the client, so
`features/__init__.py` builds the server instructions from the enabled features.

## The catalog

- **Polling, not push.** The server never reads the database and agent-workspace-api never calls
  this server. Every `catalog.refresh_seconds` (default 10) the server GETs
  `<catalog.base_url>/api/catalog/published` with `If-None-Match`; an unchanged catalog costs a 304.
- **Atomic swap.** A 200 builds a new immutable `Snapshot`, which replaces the old one in a single
  assignment. A tool call sees the old catalog or the new one, never a mix.
- **Failure keeps the last good one.** If the API is down or answers nonsense, at startup or
  later, the failure is logged, the current snapshot stays and the next round retries. A record
  that does not validate is skipped and logged; the others load.
- **Health.** `GET /health` shows `catalog: {state, version, tools, checked_at}`.
- **Secrets stay here.** A catalog backend names its API key (`api_key_ref`); the value is under
  `secrets:` in this server's configuration.
- **Contract.** `tests/data/catalog.example.json` is the shared example both projects test
  against; `tests/data/catalog.api.example.json` is a copy of the API's own example.
- **The description arrives finished.** A model chooses tools by name, description and input
  schema only; annotations are hints for the client. In agent-workspace-api an author writes
  "use when", "not for", "prerequisites" and "returns" as fields of their own, and the API joins
  them into the description before it serves the tool (`ToolSpec.served()` there). This server
  lists the description it gets and adds nothing, so there is one place where that rule lives.
  The API also keeps what only people need (data sensitivity, action type) and does not send it.
- **Order of releases.** This server refuses a record with a field it does not know and skips
  it. It no longer knows `not_for`, so release it after the API that stopped sending `not_for`.
  A field the API adds only for its authors never reaches this server and needs no release here.
- **Agents are not notified.** See [Stateless operation](#stateless-operation-and-scaling).
- **Apps (MCP Apps).** A catalog app is a page that agent-workspace-ui's `staat-mcp-apps` builds
  and hosts on its own origin. `CatalogAppsProvider` (`catalog/apps.py`) serves each one as the
  resource `ui://staat/<name>`, and a tool whose `app` names it carries
  `_meta.ui.resourceUri`. The host reads the resource, shows the HTML in a sandboxed iframe and
  hands it the tool's input and result; the page calls tools through the host and holds no token.
  Only the HTML (about 1 KB) passes through this server: it is fetched from `html_url` without a
  token, kept for `catalog.refresh_seconds`, and the last good copy is served while the page is
  down. The scripts, styles and fonts load from the page's origin, which the resource's CSP
  (`_meta.ui.csp.resourceDomains`) allows.
- **A tool without a backend only opens its app.** It makes no call: its result is its arguments
  (`structuredContent`, which the page gets) and a line telling the agent the user was shown the
  app. So data tools and UI stay apart: the agent calls a data tool for its own reasoning, and a
  tool like `show_product` when the user should see something. The page fetches its data by
  calling tools through the host; the app's `tools` list the ones it may call
  (`_meta["staat/tools"]` on the resource), and Agent Workspace's chat refuses any other. Without
  its app the tool is not served, as it would do nothing.

- **Context variables.** The catalog also publishes `context`: each variable a name and the token
  claims it is read from. A tool writes `${context.user_gpn}` in its query, body, headers or error
  messages, and on every call this server fills it from the caller's validated token. Who the
  user is never comes from the agent. A new variable is a change in agent-workspace-api's
  configuration, not here. A tool that names a variable the catalog does not publish is skipped,
  so it never calls its backend without the user's identity.

`POST /catalog/test` runs a draft record once, as the caller, and answers with a trace. A draft can
call any path of a backend, and a backend with `auth: app` or `api_key` is called with this
server's own credentials. So with auth on it needs a valid bearer token (401 otherwise) whose GPN,
read from the claim `auth.gpn_claim`, is in `catalog.admin_users` (403 otherwise). Authorization
and API-key headers are redacted in the trace. Production keeps `admin_users` empty.

## Skills

A skill is a folder with a `SKILL.md`, served by FastMCP's `SkillsDirectoryProvider`. Each file is
an MCP resource (`skill://<name>/SKILL.md`); clients that support the MCP Skills extension
discover skills with `skills/list`. Skills keep multi-tool workflows out of tool descriptions,
which are sent with every `tools/list`. They ship inside the package, so a skill change is a
release.

## Streaming

An MCP tool result is one message, so a tool cannot answer with an event stream. Instead:

1. The tool reads the backend's SSE stream as it arrives.
2. Each piece goes to the client as an MCP **progress notification**. (MCP log notifications are
   deprecated since protocol 2026-07-28, so they are not used.)
3. The tool returns the complete answer, which is what the LLM reasons over.

Over Streamable HTTP, a call that sends notifications is answered as `text/event-stream`, so the
caller does receive SSE: one event per notification, then the result.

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

Two styles of progress message: the decoded text (status prefixed `"[status] "`), or with
passthrough each backend event unchanged in SSE format, blank line included, for a UI that already
renders the backend's own events. Decoders (`core/sse.py`: `text`, `typed`, `array`) turn a
backend's dialect into text, status, follow-ups or raw events. Two timeouts bound a stream: the
longest silence between events, and the whole stream.

## Middleware and errors

One middleware wraps every tool call, `RequestContextMiddleware` (`core/middleware.py`). It binds
`request_id`, `tool` and `user` to every log line written during the call, then logs the call,
its duration and how it ended. Error handling is FastMCP's own:

- A `ToolError` (and `BackendError`, a subclass) is an expected failure. Its message always reaches
  the agent, so it is written for the LLM: what happened and what to do next, ending with a
  reference (the request id) under which the log holds URL, status, body and root cause.
- Any other exception is a bug. The agent gets a generic message (`mask_error_details`) unless
  `logging.level` is `DEBUG`. Feature servers take the main server's masking setting.

FastMCP's built-in middlewares are deliberately not used:

| Middleware | Why not |
|---|---|
| `ErrorHandlingMiddleware` | It turns every `ToolError` into a protocol error ("Internal error: …"), so the agent loses the message, and it shows what masking hides |
| `LoggingMiddleware`, `TimingMiddleware` | `RequestContextMiddleware` already logs each call with its duration, tool, user and `request_id` |
| `RetryMiddleware` | Retrying a POST can do it twice |
| `ResponseCachingMiddleware` | The answers are client data and must be current |
| `RateLimitingMiddleware` | Limit requests at the gateway or the backends instead |
| `PingMiddleware` | Needs a session; this server is stateless |

## Observability

- structlog in front of the standard library: our code, FastMCP, uvicorn, MSAL and httpx2 share
  one format (`console` or `json`).
- Every line of one tool call carries the same `request_id`, which is also sent to the backend as
  `x-request-id` and returned to the agent as the error reference.
- Optional detail, off by default: payloads (`logging.payloads`) and a full wire log
  (`logging.http_trace`), with tokens shown only as a tail and key claims.

## Stateless operation and scaling

`server.stateless: true`: no MCP session state, so any replica can serve any request and no
session affinity is needed. Consequences:

- The server cannot push `tools/list_changed`. An agent sees a catalog change the next time it
  lists the tools, usually in its next session.
- Each replica polls the catalog on its own, so for a few seconds replicas can serve different
  catalog versions.
- MSAL's token cache is per process.

## Security notes

- Tokens are validated on every request; backends get a token issued for them, never the user's
  own token (except `auth: passthrough`).
- The agent can only act as the signed-in user: for example the insights service reads the
  advisor's GPN from the OBO token, it is not a tool argument. A backend that needs the GPN or
  email in the request gets it from a context variable (`${context.user_gpn}`), which this server
  fills from the validated token; an argument of the same name cannot stand in for it.
- Path parameters are percent-encoded, so a value cannot reach another path. Redirects are not
  followed: a redirect from an API is usually a sign-in page.
- `tls.verify` is `false` by default for TLS-inspecting proxies and is logged loudly; set it to
  `true` or the corporate CA bundle where possible.
- Before exposing the server beyond a trusted network: keep `features: {diagnostics: false}` and
  `logging.show_tokens: false`, and keep `catalog.admin_users` empty or short.
- Secrets live in `config.local.yaml` or environment variables, never in committed files.

## Project layout

```
config.yaml                    all settings, documented (committed)
config.local.example.yaml      copy to config.local.yaml for secrets/overrides (gitignored)
config.azure.yaml              the configuration release builds ship to Azure
src/staat_mcp/
  cli.py                       staat-mcp serve | check [--probe] | token
  settings.py                  typed settings, YAML layering, problems()
  logs.py                      structlog setup (console/json), shared by all libraries
  app.py                       build_server(): auth, middleware, features, skills, catalog, /health
  asgi.py                      `app` for deployments
  core/
    auth.py                    EntraJWTVerifier (inbound), TokenBroker (MSAL OBO/app), current_user()
    backend.py                 backend("name"): request/get/post/.../stream, auth headers, error mapping
    checks.py                  config → token → HTTP check of one backend (check --probe, diagnostics)
    sse.py                     SSE decoders: text(), typed(), array()
    http.py                    shared httpx2 client, TLS verify, http_trace hooks
    middleware.py              request_id/tool/user context + timing for every tool call
    errors.py, tokens.py       BackendError + problem details; JWT display/masking
    runtime.py                 process-wide settings, HTTP client and token broker
  catalog/                     tools as data, from agent-workspace-api (off unless catalog.enabled)
    specs.py                   BackendSpec, ToolSpec, AppSpec, ContextSpec, the ${args.x} / ${context.x} templates
    snapshot.py                Catalog: background refresh with ETag, keeps the last good snapshot
    tool.py                    CatalogProvider, DeclarativeTool
    apps.py                    CatalogAppsProvider: the catalog's apps as ui:// resources (MCP Apps)
    test_route.py              POST /catalog/test (catalog.admin_users only)
  features/                    one module per business domain, tools named <domain>_<function>
    __init__.py                FEATURES list, mounting, the server instructions the agent reads
    orders.py                  reference sample, REST: orders_get, orders_search (mock backend only)
    assistant.py               reference sample, SSE: assistant_ask, assistant_chat (off; the catalog serves them)
    diagnostics.py             diagnostics_whoami, diagnostics_check_backend
    _template.py               copy-me for a new domain
  skills/                      one folder per skill, each with a SKILL.md (client-insights)
dev/mock_backend.py            stand-in backends (REST, typed SSE, lookup service, /echo, the catalog and its
                               backends) for local runs, tests and agent-workspace-api's seeded catalog
tests/                         pytest; no network, no Entra ID
  test_<feature>.py            one file per feature (test_orders.py is the one to copy)
  test_server.py               tool names, instructions, skills and error masking the agent sees
  test_catalog*.py             catalog records, templates, refresh, catalog tools, /catalog/test
  test_backend.py, test_*.py   core: backend calls, SSE, auth, settings, logging
  data/catalog.example.json    the published catalog as agent-workspace-api serves it (the contract)
  data/catalog.api.example.json  a copy of agent-workspace-api's own example
```

## Deployment

```bash
STAAT_MCP_CONFIG=/etc/staat-mcp/config.yaml \
STAAT_MCP__AUTH__CLIENT_SECRET=... \
uv run uvicorn staat_mcp.asgi:app --host 0.0.0.0 --port 8000
```

- Health is `GET /health`.
- Azure App Service: [release-instructions.md](release-instructions.md). There every tool comes
  from the catalog (`config.azure.yaml`) and the samples are off.
