"""The catalog at work: refresh, tools next to the code tools, end to end calls, POST /catalog/test.

CatalogAPI stands in for agent-workspace-api (GET /api/catalog/published, with ETags) in front of
dev/mock_backend.py, which serves the backends the example catalog's tools call.
"""

import json
from typing import Any

import httpx2
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from structlog.testing import capture_logs

from staat_mcp.app import build_server, create_app
from staat_mcp.catalog.snapshot import PUBLISHED_PATH, Catalog
from staat_mcp.core.auth import EntraJWTVerifier
from staat_mcp.core.backend import backend
from staat_mcp.core.runtime import Runtime, runtime
from tests.conftest import FakeTokens, mock_backend, settings_for
from tests.test_catalog_specs import example

CODE_TOOLS = {
    "orders_get",
    "orders_search",
    "assistant_ask",
    "assistant_chat",
    "diagnostics_whoami",
    "diagnostics_check_backend",
}


PAGE = '<!doctype html><title>Product card</title><script type="module" src="http://localhost:5174/assets/p.js"></script>'


class CatalogAPI(httpx2.AsyncBaseTransport):
    """GET /api/catalog/published answers `payload` (ETag = its version), the example app's page is
    PAGE, everything else goes to dev/mock_backend.py. `down` makes the catalog unreachable,
    `pages_down` the page."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        self.down = False
        self.pages_down = False
        self.requests: list[httpx2.Request] = []
        self._backends = httpx2.ASGITransport(app=mock_backend.app)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/product_card/index.html":
            self.requests.append(request)
            return httpx2.Response(503 if self.pages_down else 200, text=PAGE)
        if request.url.path != PUBLISHED_PATH:
            return await self._backends.handle_async_request(request)
        self.requests.append(request)
        if self.down:
            raise httpx2.ConnectError("[Errno 111] Connection refused", request=request)
        etag = f'"{self.payload["version"]}"'
        if request.headers.get("if-none-match") == etag:
            return httpx2.Response(304, headers={"etag": etag})
        return httpx2.Response(200, json=self.payload, headers={"etag": etag})


def catalog_settings(**overrides: Any) -> Any:
    return settings_for(
        catalog={"enabled": True, "base_url": "http://api", "scopes": ["api://catalog/.default"]},
        secrets={"briefings_api_key": "k3y"},
        **overrides,
    )


def catalog_runtime(api: httpx2.AsyncBaseTransport, **overrides: Any) -> tuple[Runtime, FakeTokens]:
    settings = catalog_settings(**overrides)
    tokens = FakeTokens(settings)
    return Runtime(settings=settings, tokens=tokens, transport=api), tokens


def tool_record(**fields: Any) -> dict[str, Any]:
    return {
        "name": "get",
        "group": "things",
        "description": "Get a thing.",
        "backend": "products",
        "path": "/api/products/{sku}",
    } | fields


@pytest.fixture
def api() -> CatalogAPI:
    return CatalogAPI(example())


@pytest.fixture
def catalog_server(api: CatalogAPI) -> FastMCP:
    return build_server(catalog_settings(), transport=api)


async def tool_names(server: FastMCP) -> list[str]:
    async with Client(server) as client:
        return [tool.name for tool in await client.list_tools()]


# --- refresh -----------------------------------------------------------------------------------


async def test_refresh_200_then_304_then_changed_then_down(api: CatalogAPI) -> None:
    catalog = Catalog(catalog_runtime(api)[0])
    assert catalog.status()["state"] == "starting"

    assert await catalog.refresh() is True  # 200
    first = catalog.snapshot
    assert first.version == "r42-2026-11-27T09:14:05Z"
    assert catalog.status() | {"checked_at": None} == {
        "state": "ok",
        "version": first.version,
        "tools": 3,
        "checked_at": None,
    }

    assert await catalog.refresh() is False  # 304: same object, nothing rebuilt
    assert catalog.snapshot is first
    assert api.requests[-1].headers["if-none-match"] == '"r42-2026-11-27T09:14:05Z"'

    changed = example() | {"version": "r43"}
    changed["tools"] = changed["tools"][:1]
    api.payload = changed
    assert await catalog.refresh() is True
    assert catalog.snapshot.version == "r43"
    assert set(catalog.snapshot.tools) == {"products_get"}

    api.down = True
    with capture_logs() as logs:
        assert await catalog.refresh() is False
    assert catalog.snapshot.version == "r43"  # the last good catalog stays
    assert catalog.status()["state"] == "unavailable"
    failure = next(entry for entry in logs if entry["event"].startswith("catalog not refreshed"))
    assert "Connection refused" in failure["cause"]

    api.down = False
    assert await catalog.refresh() is False  # back, and unchanged
    assert catalog.status()["state"] == "ok"


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(500, text="boom"),
        httpx2.Response(200, text="<html>sign in</html>"),
        httpx2.Response(200, json={"tools": []}),  # no version: not a catalog
    ],
)
async def test_a_bad_answer_keeps_the_last_good_catalog(api: CatalogAPI, answer: httpx2.Response) -> None:
    rt, _ = catalog_runtime(api)
    catalog = Catalog(rt)
    await catalog.refresh()
    good = catalog.snapshot

    rt.transport = httpx2.MockTransport(lambda _: answer)
    await rt.aclose()  # the next request opens a client on the new transport
    assert await catalog.refresh() is False
    assert catalog.snapshot is good
    assert catalog.state == "unavailable"


async def test_a_bad_record_is_skipped_and_the_others_load(api: CatalogAPI) -> None:
    payload = example()
    payload["backends"].append({"name": "Bad Name", "base_url": "http://x"})
    payload["tools"] += [
        tool_record(name="broken", path="no-slash"),
        tool_record(name="orphan", backend="nowhere"),
        tool_record(name="get", group="products"),  # a second products_get
    ]
    api.payload = payload
    catalog = Catalog(catalog_runtime(api)[0])
    with capture_logs() as logs:
        await catalog.refresh()

    assert set(catalog.snapshot.backends) == {"products", "briefings"}
    assert set(catalog.snapshot.tools) == {"products_get", "market_briefing", "show_product"}
    skipped = {(entry["event"], entry.get("tool") or entry.get("backend")) for entry in logs}
    assert ("catalog backend skipped: invalid", "Bad Name") in skipped
    assert ("catalog tool skipped: invalid", "broken") in skipped
    assert ("catalog tool skipped: its backend is not published or configured", "things_orphan") in skipped
    assert ("catalog tool skipped: the catalog has another tool of this name", "products_get") in skipped
    broken = next(entry for entry in logs if entry.get("tool") == "broken")
    assert broken["problems"] == ["path: Value error, must start with /"]


async def test_catalog_is_fetched_with_the_app_token_when_auth_is_on(api: CatalogAPI) -> None:
    auth = {"enabled": True, "tenant_id": "tid", "client_id": "cid", "client_secret": "s"}
    rt, tokens = catalog_runtime(api, auth=auth)
    await Catalog(rt).refresh()
    assert api.requests[-1].headers["authorization"] == "Bearer app-token-for-api://catalog/.default"
    assert tokens.calls == [("app", ["api://catalog/.default"], None)]

    await Catalog(catalog_runtime(api)[0]).refresh()  # auth disabled: no token
    assert "authorization" not in api.requests[-1].headers


# --- tools next to the code tools ----------------------------------------------------------------


async def test_catalog_tools_are_listed_next_to_the_code_tools(catalog_server: FastMCP) -> None:
    async with Client(catalog_server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert set(tools) == CODE_TOOLS | {"products_get", "market_briefing", "show_product"}
    product = tools["products_get"]
    assert product.description is not None
    assert product.description.startswith("Get one product")
    assert product.input_schema["required"] == ["sku"]
    assert product.annotations is not None
    assert product.annotations.read_only_hint is True


async def test_a_description_is_listed_exactly_as_the_api_wrote_it(api: CatalogAPI) -> None:
    """The API joins an author's sections ("use when", "not for", ...) into the description; this
    server adds nothing and takes nothing away."""
    payload = example()
    product = next(tool for tool in payload["tools"] if tool["group"] == "products")
    product["description"] += "\n\nDo not use this tool for:\nMarket news: use market_briefing instead."
    api.payload = payload
    async with Client(build_server(catalog_settings(), transport=api)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert tools["products_get"].description == product["description"]
    briefing = next(tool for tool in payload["tools"] if tool["name"] == "briefing")
    assert tools["market_briefing"].description == briefing["description"]


async def test_rest_tool_end_to_end(catalog_server: FastMCP) -> None:
    async with Client(catalog_server) as client:
        result = await client.call_tool("products_get", {"sku": "A-100", "currency": "EUR"})
        assert result.structured_content == {
            "sku": "A-100",
            "name": "Desk lamp",
            "price": 42.06,
            "currency": "EUR",
            "in_stock": 120,
        }
        with pytest.raises(
            ToolError, match=r"^There is no product Z-9\. Check the article number with the user\.$"
        ):
            await client.call_tool("products_get", {"sku": "Z-9"})


async def test_sse_tool_streams_progress_and_returns_the_answer(catalog_server: FastMCP) -> None:
    updates: list[tuple[float, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        updates.append((progress, message))

    async with Client(catalog_server, progress_handler=on_progress) as client:
        result = await client.call_tool("market_briefing", {"topic": "Swiss equities"})

    assert result.structured_content == {
        "answer": "Briefing on Swiss equities. Markets were calm this week.",
        "followups": [],
    }
    # Only the "delta" pieces are streamed: the status and done events carry none.
    assert "".join(message or "" for _, message in updates) == result.structured_content["answer"]
    assert [progress for progress, _ in updates] == list(range(1, len(updates) + 1))


async def test_raw_progress_passes_the_backends_events_through(api: CatalogAPI) -> None:
    api.payload["tools"][1]["sse"]["progress"] = "raw"
    updates: list[str | None] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        updates.append(message)

    async with Client(
        build_server(catalog_settings(), transport=api), progress_handler=on_progress
    ) as client:
        await client.call_tool("market_briefing", {"topic": "Swiss equities"})
    assert updates[0] == 'event: status\ndata: {"stage": "collecting sources"}\n\n'
    assert updates[-1] == 'event: done\ndata: {"words": 9}\n\n'


async def test_code_tool_wins_a_name_clash(api: CatalogAPI) -> None:
    api.payload["tools"].append(tool_record(group="orders", name="get", description="Catalog impostor."))
    server = build_server(catalog_settings(), transport=api)
    with capture_logs() as logs:
        async with Client(server) as client:
            tools = [tool for tool in await client.list_tools() if tool.name == "orders_get"]
            result = await client.call_tool("orders_get", {"order_id": "ORD-1001"})
    assert len(tools) == 1
    assert tools[0].description is not None
    assert "Catalog impostor" not in tools[0].description
    assert result.structured_content is not None
    assert result.structured_content["order_id"] == "ORD-1001"  # the code tool ran
    assert any(
        entry["event"] == "catalog tool skipped: a code tool has this name" and entry["tool"] == "orders_get"
        for entry in logs
    )


async def test_disabled_tools_are_not_listed(api: CatalogAPI) -> None:
    api.payload["tools"][0]["enabled"] = False
    api.payload["backends"][1]["enabled"] = False  # and market_briefing loses its backend
    api.payload["tools"][2]["enabled"] = False  # show_product
    assert set(await tool_names(build_server(catalog_settings(), transport=api))) == CODE_TOOLS


async def test_catalog_down_at_startup_then_published_without_restart(api: CatalogAPI) -> None:
    api.down = True
    server = build_server(catalog_settings(), transport=api)
    async with Client(server) as client:
        assert {tool.name for tool in await client.list_tools()} == CODE_TOOLS  # the server still runs
        api.down = False
        catalog = runtime().catalog
        assert catalog is not None
        await catalog.refresh()  # what the background task does every refresh_seconds
        assert {"products_get", "market_briefing"} <= {tool.name for tool in await client.list_tools()}


async def test_backend_looks_in_the_catalog_first(api: CatalogAPI) -> None:
    api.payload["backends"].append(
        {"name": "orders", "base_url": "http://orders-from-catalog", "auth": "none"}
    )
    build_server(catalog_settings(), transport=api)
    catalog = runtime().catalog
    assert catalog is not None
    assert backend("orders").cfg.base_url == "http://mock"  # nothing loaded yet: config.yaml's
    await catalog.refresh()
    assert backend("orders").cfg.base_url == "http://orders-from-catalog"
    assert backend("assistant").cfg.base_url == "http://mock"  # not in the catalog: config.yaml's
    assert backend("products").cfg.base_url == "http://localhost:9000"  # only in the catalog


async def test_diagnostics_checks_a_catalog_backend(catalog_server: FastMCP) -> None:
    async with Client(catalog_server) as client:
        result = await client.call_tool("diagnostics_check_backend", {"name": "products"})
    assert result.structured_content is not None
    assert result.structured_content["ok"] is True
    assert result.structured_content["steps"][0]["detail"].startswith("http://localhost:9000 auth=none")


async def test_catalog_off_is_todays_server() -> None:
    server = build_server(settings_for(), transport=httpx2.ASGITransport(app=mock_backend.app))
    assert runtime().catalog is None
    assert set(await tool_names(server)) == CODE_TOOLS
    async with http_client(server) as http:
        assert (await http.post("/catalog/test", json={})).status_code == 404
        assert "catalog" not in (await http.get("/health")).json()


# --- apps (MCP Apps) ---------------------------------------------------------------------------

APP_URI = "ui://staat/product_card"


async def test_a_tool_names_its_app_and_the_app_is_a_ui_resource(catalog_server: FastMCP) -> None:
    async with Client(catalog_server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        resources = {str(resource.uri): resource for resource in await client.list_resources()}
        contents = await client.read_resource(APP_URI)

    assert (tools["products_get"].meta or {})["ui"] == {"resourceUri": APP_URI}
    assert "ui" not in (tools["market_briefing"].meta or {})

    app = resources[APP_URI]
    assert (app.name, app.title) == ("product_card", "Product card")
    assert app.description == "One product: name, price and stock."
    assert app.mime_type == "text/html;profile=mcp-app"
    csp = {"csp": {"resourceDomains": ["http://localhost:5174"]}}
    assert (app.meta or {})["ui"] == csp

    # The host reads the HTML and its CSP from the content (resources/read).
    [page] = contents
    assert page.text == PAGE  # type: ignore[union-attr]
    assert page.mime_type == "text/html;profile=mcp-app"
    assert (page.meta or {})["ui"] == csp


async def test_an_app_page_is_kept_and_served_from_the_last_good_copy(
    api: CatalogAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr("staat_mcp.catalog.apps.time.monotonic", lambda: now[0])
    async with Client(build_server(catalog_settings(), transport=api)) as client:
        await client.read_resource(APP_URI)
        await client.read_resource(APP_URI)
        fetched = [request for request in api.requests if request.url.path == "/product_card/index.html"]
        assert len(fetched) == 1  # kept for catalog.refresh_seconds (10)
        assert "authorization" not in fetched[0].headers

        api.pages_down = True
        now[0] += 11
        with capture_logs() as logs:
            [page] = await client.read_resource(APP_URI)
        assert page.text == PAGE  # type: ignore[union-attr]
        assert any(entry["event"] == "app page not refreshed; serving the last good copy" for entry in logs)


async def test_an_app_page_that_never_loaded_is_an_error(api: CatalogAPI) -> None:
    api.pages_down = True
    async with Client(build_server(catalog_settings(), transport=api)) as client:
        with pytest.raises(Exception, match=r"cannot be loaded from http://localhost:5174/product_card/"):
            await client.read_resource(APP_URI)


async def test_an_app_shown_in_the_drawer_says_so_on_its_resource(api: CatalogAPI) -> None:
    api.payload["apps"][0]["display"] = "drawer"
    async with Client(build_server(catalog_settings(), transport=api)) as client:
        [app] = [r for r in await client.list_resources() if str(r.uri) == APP_URI]
        [page] = await client.read_resource(APP_URI)
    assert (app.meta or {})["staat/display"] == "drawer"
    assert (page.meta or {})["staat/display"] == "drawer"
    assert "staat/display" not in (page.meta or {})["ui"]


async def test_a_tool_whose_app_is_not_served_has_no_ui(api: CatalogAPI) -> None:
    api.payload["apps"][0]["enabled"] = False
    async with Client(build_server(catalog_settings(), transport=api)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        resources = [str(resource.uri) for resource in await client.list_resources()]
    assert "ui" not in (tools["products_get"].meta or {})
    assert APP_URI not in resources
    assert "show_product" not in tools  # it only opens the app, so without the app it is not served


async def test_an_app_lists_the_tools_its_page_may_call(api: CatalogAPI) -> None:
    async with Client(build_server(catalog_settings(), transport=api)) as client:
        [app] = [r for r in await client.list_resources() if str(r.uri) == APP_URI]
        [page] = await client.read_resource(APP_URI)
    assert (app.meta or {})["staat/tools"] == ["products_get"]
    assert (page.meta or {})["staat/tools"] == ["products_get"]

    api.payload["apps"][0]["tools"] = []
    async with Client(build_server(catalog_settings(), transport=api)) as client:
        [page] = await client.read_resource(APP_URI)
    assert "staat/tools" not in (page.meta or {})


async def test_a_tool_without_a_backend_opens_its_app_with_its_arguments(
    catalog_server: FastMCP, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_backend(name: str) -> None:
        raise AssertionError(f"called the backend {name}")

    monkeypatch.setattr("staat_mcp.catalog.tool.backend", no_backend)
    async with Client(catalog_server) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        result = await client.call_tool("show_product", {"sku": "A-100"})

    assert (tools["show_product"].meta or {})["ui"] == {"resourceUri": APP_URI}
    assert result.structured_content == {"sku": "A-100"}  # what the app gets as the result
    [text] = result.content
    assert text.text == (  # type: ignore[union-attr]
        'Shown to the user in the app "Product card". What the app shows is not returned here.'
    )


# --- POST /catalog/test and /health ------------------------------------------------------------


def http_client(server: FastMCP) -> httpx2.AsyncClient:
    app = server.http_app(path="/mcp", stateless_http=True)
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://staat-mcp")


async def loaded_http_client(server: FastMCP) -> httpx2.AsyncClient:
    catalog = runtime().catalog
    assert catalog is not None
    await catalog.refresh()  # ASGITransport does not run the lifespan that would
    return http_client(server)


async def test_try_a_draft_rest_tool(catalog_server: FastMCP) -> None:
    draft = example()["tools"][0] | {"enabled": False, "select": "{name: title, stock: stock.available}"}
    async with await loaded_http_client(catalog_server) as http:
        response = await http.post("/catalog/test", json={"tool": draft, "arguments": {"sku": "B-200"}})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["error"] is None
    assert body["result"] == {"name": "Office chair", "stock": 0}
    trace = body["trace"]
    assert trace["method"] == "GET"
    assert trace["url"] == "http://localhost:9000/api/products/B-200?include=price%2Cstock"
    assert trace["status"] == 200
    assert json.loads(trace["response_body"])["supplier"] == "Sitz GmbH"  # the whole answer, before select
    assert trace["request_body"] is None
    assert isinstance(trace["duration_ms"], int)
    assert "sse_events" not in trace
    assert len(body["request_id"]) == 12


async def test_try_a_failing_draft(catalog_server: FastMCP) -> None:
    draft = example()["tools"][0]
    async with await loaded_http_client(catalog_server) as http:
        body = (await http.post("/catalog/test", json={"tool": draft, "arguments": {"sku": "Z-9"}})).json()
    assert body["ok"] is False
    assert body["error"] == "There is no product Z-9. Check the article number with the user."
    assert body["trace"]["status"] == 404
    assert "does not exist" in body["trace"]["response_body"]


async def test_try_a_draft_sse_tool_redacts_the_api_key(catalog_server: FastMCP) -> None:
    draft = example()["tools"][1]
    async with await loaded_http_client(catalog_server) as http:
        body = (
            await http.post("/catalog/test", json={"tool": draft, "arguments": {"topic": "EUR/CHF"}})
        ).json()
    assert body["ok"] is True
    assert body["result"]["answer"].startswith("Briefing on EUR/CHF.")
    trace = body["trace"]
    assert json.loads(trace["request_body"]) == {"topic": "EUR/CHF", "language": "en"}
    assert trace["sse_events"][0] == {
        "event": "status",
        "data": '{"stage": "collecting sources"}',
        "id": None,
    }
    assert trace["sse_events"][-1]["event"] == "done"
    assert "response_body" not in trace
    headers = {name.lower(): value for name, value in trace["request_headers"].items()}
    assert headers["x-api-key"] == "[redacted]"  # backends.briefings: auth api_key
    assert "k3y" not in json.dumps(body)


async def test_try_a_tool_without_a_backend(catalog_server: FastMCP) -> None:
    """It calls nothing: the answer is its arguments, as the app gets them, with an empty trace."""
    draft = example()["tools"][2] | {"enabled": False}
    async with await loaded_http_client(catalog_server) as http:
        response = await http.post("/catalog/test", json={"tool": draft, "arguments": {"sku": "A-100"}})
    assert response.status_code == 200
    body = response.json()
    assert (body["ok"], body["result"], body["error"]) == (True, {"sku": "A-100"}, None)
    assert body["trace"] == {
        "method": None,
        "url": None,
        "request_headers": None,
        "request_body": None,
        "status": None,
        "duration_ms": 0,
        "response_body": None,
    }
    assert len(body["request_id"]) == 12


async def test_invalid_test_request(catalog_server: FastMCP) -> None:
    async with await loaded_http_client(catalog_server) as http:
        response = await http.post("/catalog/test", json={"tool": {"name": "x"}, "argumnts": {}})
    assert response.status_code == 422
    problems = response.json()["problems"]
    assert "argumnts: Extra inputs are not permitted" in problems
    assert "tool.group: Field required" in problems


AUTH_ON = {"enabled": True, "tenant_id": "tid", "client_id": "cid", "client_secret": "secret"}


ADMIN_USERS = ["12345678", "012323"]

# What EntraJWTVerifier accepts (no JWKS download): token -> its user_gpn claim (None: no claim).
GPN_OF = {"user-token": None, "other-token": "12323", "admin-token": "012323"}


@pytest.fixture
def entra(monkeypatch: pytest.MonkeyPatch) -> None:
    async def verify(self: EntraJWTVerifier, token: str) -> AccessToken | None:
        if token not in GPN_OF:
            return None
        claims: dict[str, Any] = {
            "preferred_username": "jane@example.com",
            "oid": "oid-1",
            "scp": "access_as_user",
        }
        if (gpn := GPN_OF[token]) is not None:
            claims["user_gpn"] = gpn
        return AccessToken(token=token, client_id="agent", scopes=["access_as_user"], claims=claims)

    monkeypatch.setattr(EntraJWTVerifier, "verify_token", verify)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


USER = bearer("user-token")
ADMIN = bearer("admin-token")


def admin_settings(**overrides: Any) -> Any:
    settings = catalog_settings(auth=AUTH_ON, **overrides)
    settings.catalog.admin_users = ADMIN_USERS
    return settings


@pytest.mark.usefixtures("entra")
async def test_test_route_is_for_admin_users_only(api: CatalogAPI) -> None:
    server = build_server(admin_settings(), transport=api)
    runtime().tokens = FakeTokens(runtime().settings)
    draft = {"tool": example()["tools"][0], "arguments": {"sku": "A-100"}}
    async with await loaded_http_client(server) as http:
        anonymous = await http.post("/catalog/test", json=draft)
        wrong = await http.post("/catalog/test", json=draft, headers=bearer("forged"))
        no_gpn = await http.post("/catalog/test", json=draft, headers=USER)
        not_listed = await http.post("/catalog/test", json=draft, headers=bearer("other-token"))
        admin = await http.post("/catalog/test", json=draft, headers=ADMIN)
    assert anonymous.status_code == 401
    assert wrong.status_code == 401
    assert anonymous.headers["www-authenticate"].startswith("Bearer")
    assert no_gpn.status_code == 403
    assert no_gpn.json() == {
        "ok": False,
        "reason": "no_gpn_claim",
        "error": "Your token has no 'user_gpn' claim with your GPN, so this server cannot check whether "
        "you may test catalog tools.",
    }
    # "12323" is not "012323": GPNs are compared as exact strings.
    assert not_listed.status_code == 403
    assert not_listed.json() == {
        "ok": False,
        "reason": "not_admin_user",
        "error": "Your GPN 12323 is not in catalog.admin_users, so you may not test catalog tools.",
    }
    assert admin.status_code == 200
    assert admin.json()["ok"] is True


@pytest.mark.usefixtures("entra")
async def test_gpn_claim_name_is_configurable(api: CatalogAPI) -> None:
    settings = admin_settings()
    settings.auth.gpn_claim = "gpn"
    server = build_server(settings, transport=api)
    runtime().tokens = FakeTokens(runtime().settings)
    draft = {"tool": example()["tools"][0], "arguments": {"sku": "A-100"}}
    async with await loaded_http_client(server) as http:
        response = await http.post("/catalog/test", json=draft, headers=ADMIN)  # its GPN is in user_gpn
    assert response.status_code == 403
    assert response.json()["reason"] == "no_gpn_claim"
    assert "'gpn' claim" in response.json()["error"]


@pytest.mark.usefixtures("entra")
async def test_app_backend_is_not_reached_by_other_users(api: CatalogAPI) -> None:
    """An `auth: app` backend is called with this server's own token: only admin users may do that."""
    svc_scope = ["api://svc/.default"]
    app_backend = {"svc": {"base_url": "http://mock", "auth": "app", "scopes": svc_scope}}
    server = build_server(admin_settings(backends=app_backend), transport=api)
    tokens = FakeTokens(runtime().settings)
    runtime().tokens = tokens
    draft = {"tool": tool_record(backend="svc", path="/echo/{thing}"), "arguments": {"thing": "t1"}}
    async with await loaded_http_client(server) as http:
        refused = await http.post("/catalog/test", json=draft, headers=bearer("other-token"))
        assert refused.status_code == 403
        # No app token for svc asked for, so no call was made with it (the other one fetched the catalog).
        assert [call for call in tokens.calls if call[1] == svc_scope] == []
        allowed = await http.post("/catalog/test", json=draft, headers=ADMIN)
    assert allowed.status_code == 200
    assert allowed.json()["result"]["headers"]["authorization"] == "Bearer app-token-for-api://svc/.default"
    assert [call for call in tokens.calls if call[1] == svc_scope] == [("app", svc_scope, None)]


@pytest.mark.usefixtures("entra")
async def test_test_route_calls_obo_backends_as_the_caller(api: CatalogAPI) -> None:
    obo = {"svc": {"base_url": "http://mock", "auth": "obo", "scopes": ["api://svc/.default"]}}
    server = build_server(admin_settings(backends=obo), transport=api)
    tokens = FakeTokens(runtime().settings)
    runtime().tokens = tokens
    draft = tool_record(backend="svc", path="/echo/{thing}", headers={"Api-Key": "${args.key}"})
    arguments = {"thing": "t1", "key": "tool-secret"}
    async with await loaded_http_client(server) as http:
        response = await http.post(
            "/catalog/test",
            json={"tool": draft, "arguments": arguments},
            headers=ADMIN,
        )
    body = response.json()
    assert body["ok"] is True
    assert ("obo", ["api://svc/.default"], "admin-token") in tokens.calls  # the caller's token, exchanged
    assert body["result"]["headers"]["authorization"] == "Bearer obo-token-for-api://svc/.default"
    headers = {name.lower(): value for name, value in body["trace"]["request_headers"].items()}
    assert headers["authorization"] == "[redacted]"
    assert headers["api-key"] == "[redacted]"
    assert headers["x-request-id"] == body["request_id"]


@pytest.mark.usefixtures("entra")
async def test_a_draft_runs_with_the_testers_own_context(api: CatalogAPI) -> None:
    server = build_server(admin_settings(), transport=api)
    runtime().tokens = FakeTokens(runtime().settings)
    body = {"advisorGpn": "${context.user_gpn}", "email": "${context.user_email}"}
    draft = tool_record(method="POST", path="/echo/{thing}", body=body)
    async with await loaded_http_client(server) as http:
        response = await http.post(
            "/catalog/test", json={"tool": draft, "arguments": {"thing": "t1"}}, headers=ADMIN
        )
    # The admin's GPN; their token has no email claim, so that value is left out.
    assert json.loads(response.json()["result"]["body"]) == {"advisorGpn": "012323"}


@pytest.mark.usefixtures("entra")
async def test_a_catalog_tool_fills_context_variables_from_the_callers_token(api: CatalogAPI) -> None:
    """Over Streamable HTTP, as an agent calls it: the value is the caller's, whatever the agent sends."""
    gpn_argument = {"type": "object", "properties": {"gpn": {"type": "string"}}}
    api.payload["tools"].append(
        tool_record(
            group="advisor",
            name="echo",
            method="POST",
            path="/echo/advisor",
            input_schema=gpn_argument,
            body={"advisorGpn": "${context.user_gpn}", "claimedGpn": "${args.gpn}"},
        )
    )
    server = build_server(admin_settings(), transport=api)
    runtime().tokens = FakeTokens(runtime().settings)
    app = server.http_app(path="/mcp", stateless_http=True)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "advisor_echo", "arguments": {"gpn": "99999999"}},
    }
    headers = bearer("other-token") | {"Accept": "application/json, text/event-stream"}
    # /mcp needs the app's lifespan (which also loads the catalog); ASGITransport does not start it.
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://staat-mcp") as http,
    ):
        response = await http.post("/mcp", json=call, headers=headers)
    data = next(
        line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: ")
    )
    result = json.loads(json.loads(data)["result"]["content"][0]["text"])
    assert json.loads(result["body"]) == {"advisorGpn": "12323", "claimedGpn": "99999999"}


async def test_health_reports_the_catalog(catalog_server: FastMCP) -> None:
    async with await loaded_http_client(catalog_server) as http:
        health = (await http.get("/health")).json()
    assert health["status"] == "ok"
    assert health["catalog"]["state"] == "ok"
    assert health["catalog"]["version"] == "r42-2026-11-27T09:14:05Z"
    assert health["catalog"]["tools"] == 3


@pytest.mark.usefixtures("entra")
async def test_a_browser_on_a_configured_origin_may_call_the_test_route() -> None:
    """The web app calls POST /catalog/test from its own origin, with Authorization and Content-Type."""
    origin = "http://localhost:5173"
    settings = admin_settings(server={"cors_origins": [origin]})
    app = create_app(settings)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://staat-mcp"
    ) as http:
        preflight = await http.options(
            "/catalog/test",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type",
            },
        )
        refused = await http.post(
            "/catalog/test", json={}, headers={"Origin": origin} | bearer("other-token")
        )
        anonymous = await http.post("/catalog/test", json={}, headers={"Origin": origin})
        elsewhere = await http.options(
            "/catalog/test",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
        )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin
    assert "POST" in preflight.headers["access-control-allow-methods"]
    allowed_headers = preflight.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed_headers
    assert "content-type" in allowed_headers
    # The browser can read the error bodies too.
    assert refused.status_code == 403
    assert refused.headers["access-control-allow-origin"] == origin
    assert anonymous.status_code == 401
    assert anonymous.headers["access-control-allow-origin"] == origin
    assert "www-authenticate" in anonymous.headers["access-control-expose-headers"].lower()
    assert elsewhere.status_code == 400
    assert "access-control-allow-origin" not in elsewhere.headers
