# Release instructions: Azure App Service (Linux, Python)

A release is one zip, built on your machine and deployed to the App Service. The zip holds the
code, every library and the configuration, so Azure builds nothing.

## 1. One-time setup of the App Service

Azure portal, your App Service, **Configuration**.

**General settings**

| Setting | Value |
|---|---|
| Stack | Python **3.13** |
| Startup Command | `python -m uvicorn staat_mcp.asgi:app --host 0.0.0.0 --port 8000` |

**Application settings**

| Name | Value | Why |
|---|---|---|
| `PYTHONPATH` | `/home/site/wwwroot/packages` | Where the zip puts uvicorn, `staat_mcp` and the libraries |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `false` | The zip is already built; Azure must not build it again |
| `STAAT_MCP__AUTH__CLIENT_SECRET` | This server's client secret | The only secret; never in a file |

Any other setting can be overridden the same way, `STAAT_MCP__<SECTION>__<KEY>`, without a rebuild.

## 2. Build

1. Replace every `CHANGE-ME` in `config.azure.yaml` (public URL, tenant id, client id, the catalog's
   URL and scope) and commit it. None of these values is secret.
2. Build the zip:

   ```bash
   uv run pytest -q
   uv run scripts/build_zip.py full   # dist/staat-mcp-full.zip: code and all packages
   uv run scripts/build_zip.py app    # dist/staat-mcp-app.zip: code and config only
   ```

   Use `full` for the first deploy and whenever `uv.lock` changed. Use `app` for a code or
   configuration change: it is small and goes over the last full deploy.

## 3. Deploy

```bash
az login
# full: replaces everything
az webapp deploy --resource-group <resource-group> --name <app-name> \
    --src-path dist/staat-mcp-full.zip --type zip --clean true --restart true
# app: keeps the packages of the last full deploy
az webapp deploy --resource-group <resource-group> --name <app-name> \
    --src-path dist/staat-mcp-app.zip --type zip --clean false --restart true
```

Without the Azure CLI: drag the zip onto `https://<app-name>.scm.azurewebsites.net/ZipDeployUI`.

## 4. Verify

1. `https://<app-name>.azurewebsites.net/health` answers with `"status":"ok"` and
   `"catalog":{"state":"ok",...}`.
2. **Log stream** shows `catalog loaded`, `staat-mcp <version> listening` and one `tool …` line per
   published tool, with no `error` line.

To roll back, deploy the previous full zip the same way.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `No module named uvicorn` or `staat_mcp` at startup | `PYTHONPATH` is not `/home/site/wwwroot/packages` |
| The deploy fails looking for `requirements.txt` | `SCM_DO_BUILD_DURING_DEPLOYMENT` is not `false` |
| Import error in `pydantic_core` or `cryptography` | The App Service Python version is not 3.13 |
| Warning `auth.client_secret is empty` | The application setting `STAAT_MCP__AUTH__CLIENT_SECRET` is missing |
| No tools; `/health` shows `"catalog":{"state":"unavailable"}` | Log stream line `catalog not refreshed` has the cause: wrong `catalog.base_url`, no network path to agent-workspace-api, or Entra ID refused the token for `catalog.scopes` |
| Tools say a service is not reachable | The catalog's backend record still names `localhost:9000`, or the App Service cannot reach that host |

More detail in the log: add `STAAT_MCP__LOGGING__LEVEL=DEBUG` for a while. Entra ID setup,
configuration and other symptoms: [README.md](README.md).
