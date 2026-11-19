# Release instructions: Azure App Service (Linux, Python)

`uv` is not needed on Azure. You build the server and all its dependencies into one `packages`
folder on your machine and upload it together with `config.yaml`. App Service's own Python runs it.
`python -m uvicorn staat_mcp.asgi:app` on Azure does what `uv run uvicorn staat_mcp.asgi:app` does
locally.

```
dist/staat-mcp.zip                  uploaded to /home/site/wwwroot, then extracted:
  packages/                         staat_mcp + every dependency, Linux wheels for Python 3.13
  config.yaml                       config.azure.yaml from the repository: every setting but the secret
```

Every setting lives in `config.azure.yaml` (committed) except the client secret, which is an App
Service application setting. `config.yaml` in the repository stays as it is, for local runs
against the mock backend.

- [1. One-time setup of the App Service](#1-one-time-setup-of-the-app-service)
- [2. Build a release](#2-build-a-release)
- [3. Deploy with Kudu](#3-deploy-with-kudu)
- [4. Verify](#4-verify)
- [Roll back](#roll-back)
- [Troubleshooting](#troubleshooting)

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

App Service sends a Python app's traffic to port 8000 and starts the command in `/home/site/wwwroot`,
so the server finds `config.yaml` there without further setup.

### Configuration → Application settings

| Name | Value |
|---|---|
| `PYTHONPATH` | `/home/site/wwwroot/packages` |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `false`. The upload is already built; Azure must not build it |
| `STAAT_MCP__AUTH__CLIENT_SECRET` | This server's client secret, ideally a Key Vault reference: `@Microsoft.KeyVault(SecretUri=…)` |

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
   uv pip install --target dist/site/packages --python-version 3.13 \
       --python-platform x86_64-manylinux_2_28 -r dist/requirements.txt dist/staat_mcp-*.whl
   cp config.azure.yaml dist/site/config.yaml
   (cd dist/site && uv run --no-project python -m zipfile -c ../staat-mcp.zip packages config.yaml)
   ```

   The result is `dist/staat-mcp.zip`, about 18 MB. `--python-platform` makes uv download the Linux
   wheels App Service runs, whatever machine builds them. `dist/` is gitignored.

3. Keep a copy of the zip, named after the version (e.g. `staat-mcp-0.1.1.zip`), for a roll back.

## 3. Deploy with Kudu

Kudu: `https://<app-name>.scm.azurewebsites.net`

1. Upload `staat-mcp.zip` into `/home/site/wwwroot` with Kudu's file manager.
2. Open **SSH** and extract it. Removing `packages` first makes sure no file of the old version is
   left behind:

   ```bash
   cd /home/site/wwwroot && rm -rf packages && python -m zipfile -e staat-mcp.zip . && rm staat-mcp.zip
   ```

3. Restart the App Service (portal → Overview → Restart).

Alternative in one step: drag the zip onto `https://<app-name>.scm.azurewebsites.net/ZipDeployUI`.
It replaces everything in `/home/site/wwwroot`.

## 4. Verify

1. `https://<app-name>.azurewebsites.net/health` answers
   `{"status":"ok","name":"staat-assist","version":"<the new version>"}`.
2. **Log stream** shows, in this order:
   - `staat-mcp <version> listening`
   - `auth: Entra ID bearer tokens required`
   - `backend contacts … auth=obo` and `backend insights … auth=obo`
   - `tool contacts_search` and `tool insights_get`
   - no `error` line, and no warning `auth.client_secret is empty`
3. End to end, from your machine:

   ```bash
   TOKEN=$(uv run staat-mcp token)
   uv run fastmcp call https://<app-name>.azurewebsites.net/mcp contacts_search last_name=<name> --auth "$TOKEN"
   uv run fastmcp call https://<app-name>.azurewebsites.net/mcp insights_get client_id=<client id> --auth "$TOKEN"
   ```

## Roll back

Deploy the previous version's zip the same way (section 3) and restart.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Startup fails with `ModuleNotFoundError: staat_mcp` or `uvicorn` | `PYTHONPATH` is not `/home/site/wwwroot/packages`, or the zip was not extracted into `/home/site/wwwroot` |
| Startup fails with an import error in `pydantic_core`, `cryptography` or similar | The App Service Python version differs from `--python-version` in the build. Rebuild for the App Service's version (3.13 or newer) |
| `Config file not found: <path>` | `config.yaml` is missing in `/home/site/wwwroot`, or the server started in another folder (the path shows which). For the latter, add the application setting `STAAT_MCP_CONFIG=/home/site/wwwroot/config.yaml` |
| Warning `auth.client_secret is empty`, tools cannot get access | The application setting `STAAT_MCP__AUTH__CLIENT_SECRET` is missing, or its Key Vault reference does not resolve |
| Entra ID errors naming `CHANGE-ME`, or AADSTS90002 (tenant not found) | `config.azure.yaml` still has `CHANGE-ME` values; fill them in and rebuild |
| A ZipDeployUI upload runs an Oryx build, or fails looking for `requirements.txt` | `SCM_DO_BUILD_DURING_DEPLOYMENT` is not `false` |
| `/health` works, tool calls answer 401 | The client's token is not for `api://<client id>/access_as_user`, or has expired. Log stream shows `bearer token rejected (401)` with the expected audience |
| Tools say the contacts or insights service refused access, or could not get access | The On-Behalf-Of exchange or the lookup API refused. Log stream shows the AADSTS code and a hint; see "Contacts and insight documents" in `README.md` |
| Tools say the service is not reachable | The App Service cannot reach the lookup API (an internal host needs VNet integration), or TLS fails (`tls.verify`) |
| A long streaming answer is cut off after about 4 minutes | Azure ends every request after 230 seconds. Only the streaming assistant tools (off on Azure) can take that long; if you turn them on, give their backend `stream_total_timeout_seconds: 220` so the server ends the stream with a clear message first |

For more detail in Log stream, add the application setting `STAAT_MCP__LOGGING__LEVEL=DEBUG`
(tracebacks, MSAL and HTTP internals) and restart; add `STAAT_MCP__LOGGING__HTTP_TRACE=true` to see
every backend request and response, tokens masked. Remove them afterwards: both are verbose.
