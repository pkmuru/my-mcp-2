# Release instructions: Azure App Service (Linux, Python)

- [How it works](#how-it-works)
- [1. One-time setup of the App Service](#1-one-time-setup-of-the-app-service)
- [2. Build a release](#2-build-a-release)
- [3. Deploy](#3-deploy)
- [4. Verify](#4-verify)
- [Roll back](#roll-back)
- [Troubleshooting](#troubleshooting)

## How it works

Every App Service on Linux has one folder for the app: `/home/site/wwwroot`. Azure fixes that name;
there is no setting for it. A deploy puts the contents of one zip there, and App Service runs the
startup command in that folder.

`uv` is not needed on Azure. You build the zip on your machine: your code and every library it
needs, already installed, plus the configuration. App Service's own Python runs it.

```
your repository                            staat-mcp.zip                    App Service
src/staat_mcp/*.py     ── installed ──▶    packages/staat_mcp/*.py    ──▶   /home/site/wwwroot/packages/staat_mcp/*.py
libraries (uv.lock)    ── installed ──▶    packages/fastmcp, ...       ──▶   /home/site/wwwroot/packages/...
config.azure.yaml      ── copied ─────▶    config.yaml                 ──▶   /home/site/wwwroot/config.yaml
```

After a deploy, the App Service holds:

```
/home/site/wwwroot/
  config.yaml              every setting except the client secret (from config.azure.yaml)
  packages/
    staat_mcp/             your code: asgi.py, app.py, features/, core/, ...
    fastmcp/ uvicorn/ pydantic/ msal/ ...   the libraries
```

`src/`, `tests/`, `dev/` and the README stay on your machine. `config.yaml` in the repository stays
as it is, for local runs against the mock backend.

## 1. One-time setup of the App Service

Azure portal, your App Service.

### Configuration → General settings

| Setting | Value |
|---|---|
| Stack | Python **3.13**. It must match `--python-version` in the build below; the project needs 3.13 or newer |
| Startup Command | `python -m uvicorn staat_mcp.asgi:app --host 0.0.0.0 --port 8000` |
| Always on | On |
| HTTPS only | On |
| Session affinity (ARR) | Off. The server keeps no session state, so any instance can serve any request |

The startup command, part by part:

| Part | What it is |
|---|---|
| `python` | App Service's Python 3.13 |
| `-m uvicorn` | The web server, in `packages/uvicorn` (found through `PYTHONPATH`, below) |
| `staat_mcp.asgi:app` | The `app` object in `packages/staat_mcp/asgi.py`. It reads `config.yaml` from the folder the command runs in, `/home/site/wwwroot` |
| `--host 0.0.0.0 --port 8000` | Listen where App Service sends the traffic: a Python app gets it on port 8000 |

### Configuration → Application settings

| Name | Value | Why |
|---|---|---|
| `PYTHONPATH` | `/home/site/wwwroot/packages` | Python looks for modules there, so it finds uvicorn, `staat_mcp` and every library |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `false` | The zip is already built. With `true`, Azure would try to install the app again on every deploy and fail, because the zip has no `requirements.txt` |
| `STAAT_MCP__AUTH__CLIENT_SECRET` | This server's client secret | The only secret; ideally a Key Vault reference: `@Microsoft.KeyVault(SecretUri=…)` |

The secret never goes into a config file. Any other setting can be overridden the same way,
`STAAT_MCP__<SECTION>__<KEY>`, without a rebuild (e.g. `STAAT_MCP__LOGGING__LEVEL=DEBUG` for a while).

### config.azure.yaml

Replace every `CHANGE-ME` and commit the file; none of these values is secret.

| Setting | Value |
|---|---|
| `server.public_url` | `https://<app-name>.azurewebsites.net` |
| `auth.tenant_id` | Entra ID tenant id |
| `auth.client_id` | This MCP server's app registration (application) id |
| `backends.contacts.base_url`, `backends.insights.base_url` | `https://<lookup-host>` (both the Lookup Service today) |
| `backends.contacts.scopes`, `backends.insights.scopes` | `api://<lookup-api-client-id>/.default` |
| `tls.verify` | `true`; `false` only if outbound traffic goes through a TLS-inspecting proxy |

Features (only contacts and insights are on), endpoint paths and timeouts are there too.

### Monitoring

- **Health check:** path `/health`.
- **App Service logs:** Application logging (Filesystem) on. The server's log then shows in
  **Log stream**.

### Entra ID

- The lookup API: this server's app registration needs the delegated permission `access_as_user`
  on it, with admin consent (see "Contacts and insight documents" in `README.md`).
- Clients request tokens for `api://<auth.client_id>/access_as_user`, as before.

## 2. Build a release

On WSL, from the repository root.

1. Check the code and the Azure settings, and bump the version (it shows in `/health` and in the
   startup log):

   ```bash
   uv run ruff check && uv run pyright && uv run pytest -q
   uv run staat-mcp check --config config.azure.yaml   # only warning: auth.client_secret is empty
   grep -n CHANGE-ME config.azure.yaml                  # must print nothing
   # pyproject.toml: version = "0.1.1"
   ```

   With the secret in `config.azure.local.yaml` (gitignored, never uploaded),
   `uv run staat-mcp check --config config.azure.yaml --probe` also tests Entra ID and the lookup
   API from your machine.

2. Build:

   ```bash
   rm -rf dist
   uv build --wheel --out-dir dist
   uv export --frozen --no-dev --no-hashes --no-emit-project -o dist/requirements.txt
   uv pip install --target dist/app/packages --python-version 3.13 \
       --python-platform x86_64-manylinux_2_28 -r dist/requirements.txt dist/staat_mcp-*.whl
   cp config.azure.yaml dist/app/config.yaml
   (cd dist/app && uv run --no-project python -m zipfile -c ../staat-mcp.zip packages config.yaml)
   ```

   - `dist/app` holds exactly what ends up in `/home/site/wwwroot`. The zip is made from inside it,
     so `config.yaml` and `packages/` are at the top of the zip, with no `app` folder around them.
   - The result to deploy is `dist/staat-mcp.zip`, about 18 MB. Never upload `dist/app` itself.
   - `--python-platform` makes uv download the Linux libraries App Service runs, whatever machine
     builds them. `dist/` is gitignored.

3. Keep a copy of the zip, named after the version (e.g. `staat-mcp-0.1.1.zip`), for a roll back.

## 3. Deploy

A zip deploy empties `/home/site/wwwroot`, extracts the zip into it and restarts the app. Do not
copy the files one by one: the zip holds about 4,500.

**Azure CLI** (one command):

```bash
az login
az webapp deploy --resource-group <resource-group> --name <app-name> \
    --src-path dist/staat-mcp.zip --type zip --clean true --restart true
```

**Without the Azure CLI:** drag `dist/staat-mcp.zip` onto
`https://<app-name>.scm.azurewebsites.net/ZipDeployUI`. It does the same.

**Fallback, Kudu file manager and SSH:** upload `staat-mcp.zip` into `/home/site/wwwroot`, then in
Kudu → SSH:

```bash
cd /home/site/wwwroot && rm -rf packages && python -m zipfile -e staat-mcp.zip . && rm staat-mcp.zip
```

and restart the App Service (portal → Overview → Restart).

## 4. Verify

1. Kudu → SSH shows the layout from [How it works](#how-it-works):

   ```bash
   ls /home/site/wwwroot                      # config.yaml  packages
   ls /home/site/wwwroot/packages/staat_mcp   # __init__.py  app.py  asgi.py  ...
   ```

2. `https://<app-name>.azurewebsites.net/health` answers
   `{"status":"ok","name":"staat-assist","version":"<the new version>"}`.
3. **Log stream** shows, in this order:
   - `staat-mcp <version> listening`, with `config=['/home/site/wwwroot/config.yaml']`
   - `auth: Entra ID bearer tokens required`
   - `backend contacts … auth=obo` and `backend insights … auth=obo`
   - `tool contacts_search` and `tool insights_get`
   - no `error` line, and no warning `auth.client_secret is empty`
4. End to end, from your machine:

   ```bash
   TOKEN=$(uv run staat-mcp token)
   uv run fastmcp call https://<app-name>.azurewebsites.net/mcp contacts_search last_name=<name> --auth "$TOKEN"
   uv run fastmcp call https://<app-name>.azurewebsites.net/mcp insights_get client_id=<client id> --auth "$TOKEN"
   ```

## Roll back

Deploy the previous version's zip the same way (section 3).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Startup fails with `No module named uvicorn` or `No module named staat_mcp` | `PYTHONPATH` is not `/home/site/wwwroot/packages`, or `/home/site/wwwroot` does not have the layout from [How it works](#how-it-works) (e.g. a nested `app/` folder: zip from inside `dist/app`, as in the build) |
| Startup fails with an import error in `pydantic_core`, `cryptography` or similar | The App Service Python version differs from `--python-version` in the build. Rebuild for the App Service's version (3.13 or newer) |
| `Config file not found: <path>` | `config.yaml` is missing in `/home/site/wwwroot`, or the server started in another folder (the path shows which). For the latter, add the application setting `STAAT_MCP_CONFIG=/home/site/wwwroot/config.yaml` |
| The deploy log shows an Oryx build, or the deploy fails looking for `requirements.txt` | `SCM_DO_BUILD_DURING_DEPLOYMENT` is not `false` |
| Warning `auth.client_secret is empty`, tools cannot get access | The application setting `STAAT_MCP__AUTH__CLIENT_SECRET` is missing, or its Key Vault reference does not resolve |
| Entra ID errors naming `CHANGE-ME`, or AADSTS90002 (tenant not found) | `config.azure.yaml` still has `CHANGE-ME` values; fill them in and rebuild |
| `/health` works, tool calls answer 401 | The client's token is not for `api://<client id>/access_as_user`, or has expired. Log stream shows `bearer token rejected (401)` with the expected audience |
| Tools say the contacts or insights service refused access, or could not get access | The On-Behalf-Of exchange or the lookup API refused. Log stream shows the AADSTS code and a hint; see "Contacts and insight documents" in `README.md` |
| Tools say the service is not reachable | The App Service cannot reach the lookup API (an internal host needs VNet integration), or TLS fails (`tls.verify`) |
| A long streaming answer is cut off after about 4 minutes | Azure ends every request after 230 seconds. Only the streaming assistant tools (off on Azure) can take that long; if you turn them on, give their backend `stream_total_timeout_seconds: 220` so the server ends the stream with a clear message first |

For more detail in Log stream, add the application setting `STAAT_MCP__LOGGING__LEVEL=DEBUG`
(tracebacks, MSAL and HTTP internals) and restart; add `STAAT_MCP__LOGGING__HTTP_TRACE=true` to see
every backend request and response, tokens masked. Remove them afterwards: both are verbose.
