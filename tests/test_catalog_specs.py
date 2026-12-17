"""Catalog records: the shared example (the contract), validation, templates, select and error rules."""

import json
from typing import Any

import httpx2
import pytest
from fastmcp.exceptions import ToolError
from pydantic import SecretStr, ValidationError
from structlog.testing import capture_logs

from staat_mcp.catalog.snapshot import build_snapshot
from staat_mcp.catalog.specs import BackendSpec, ContextSpec, ToolSpec, render, render_headers
from staat_mcp.catalog.tool import context_values, execute
from staat_mcp.core.backend import backend
from staat_mcp.core.errors import BackendError
from staat_mcp.core.runtime import Runtime, set_runtime
from tests.conftest import ROOT, FakeTokens, settings_for

EXAMPLE_FILE = ROOT / "tests" / "data" / "catalog.example.json"


def example() -> dict[str, Any]:
    return json.loads(EXAMPLE_FILE.read_text())


def tool_spec(**fields: Any) -> ToolSpec:
    return ToolSpec.model_validate(
        {"name": "get", "group": "things", "description": "Get a thing.", "backend": "svc", "path": "/x"}
        | fields
    )


@pytest.mark.parametrize("field", ["not_for", "use_when", "prerequisites", "output", "action_type"])
def test_a_field_only_an_author_writes_is_not_part_of_a_served_tool(field: str) -> None:
    """The API stores those and joins them into `description` before it serves the tool. A record
    that still carries one is not what this server runs, so it is refused (and skipped)."""
    with pytest.raises(ValidationError, match=field):
        tool_spec(**{field: "READ"})


# --- the contract ------------------------------------------------------------------------------


def test_example_catalog_loads_completely() -> None:
    """tests/data/catalog.example.json is what agent-workspace-api serves; every record must load."""
    settings = settings_for(secrets={"briefings_api_key": "k3y"})
    with capture_logs() as logs:
        snapshot = build_snapshot(example(), settings, etag='"e1"')

    assert [entry for entry in logs if entry["log_level"] in ("warning", "error")] == []
    assert snapshot.version == "r42-2026-11-27T09:14:05Z"
    assert snapshot.etag == '"e1"'
    assert set(snapshot.backends) == {"products", "briefings"}
    assert set(snapshot.tools) == {"products_get", "market_briefing", "show_product"}
    assert {tool.mode for tool in snapshot.tools.values()} == {"rest", "sse"}
    # The API key is resolved from this server's secrets, never carried by the catalog.
    assert snapshot.backends["briefings"].api_key.get_secret_value() == "k3y"
    assert set(snapshot.apps) == {"product_card"}
    assert snapshot.tools["products_get"].app == "product_card"
    assert snapshot.apps["product_card"].origin == "http://localhost:5174"
    assert snapshot.apps["product_card"].tools == ["products_get"]
    show = snapshot.tools["show_product"]
    assert (show.backend, show.path, show.app) == (None, None, "product_card")
    assert set(snapshot.context) == {"user_gpn", "user_email"}
    assert snapshot.tools["market_briefing"].context_names == {"user_email"}


def test_apps_are_skipped_when_invalid_or_disabled_and_optional() -> None:
    payload = example()
    page = "https://apps.example/x/index.html"
    payload["apps"] += [
        {"name": "relative", "title": "Relative", "html_url": "/x/index.html"},
        {"name": "off", "title": "Off", "html_url": page, "enabled": False},
        {"name": "extra", "title": "Extra", "html_url": page, "csp": {}},  # a field this server does not know
    ]
    with capture_logs() as logs:
        snapshot = build_snapshot(payload, settings_for(secrets={"briefings_api_key": "k3y"}))
    assert set(snapshot.apps) == {"product_card"}
    skipped = {entry["app"] for entry in logs if entry["event"] == "catalog app skipped: invalid"}
    assert skipped == {"relative", "extra"}

    # A catalog published before the API had apps, and a tool whose app is not served.
    payload = example()
    del payload["apps"]
    with capture_logs() as logs:
        snapshot = build_snapshot(payload, settings_for(secrets={"briefings_api_key": "k3y"}))
    assert snapshot.apps == {}
    assert "products_get" in snapshot.tools  # still served, without its app
    warning = next(entry for entry in logs if entry["log_level"] == "warning")
    assert warning["event"].startswith("catalog tool served without its app")
    assert (warning["tool"], warning["app"]) == ("products_get", "product_card")
    # A tool without a backend only opens its app: without the app it is not served at all.
    assert "show_product" not in snapshot.tools
    error = next(entry for entry in logs if entry["log_level"] == "error")
    assert error["event"] == "catalog tool skipped: it has no backend and its app is not published or enabled"
    assert (error["tool"], error["app"]) == ("show_product", "product_card")


def test_context_variables_are_skipped_when_invalid_and_optional() -> None:
    payload = example()
    payload["context"] += [
        {"name": "no_claims", "claims": []},
        {"name": "bad name", "claims": ["x"]},
    ]
    with capture_logs() as logs:
        snapshot = build_snapshot(payload, settings_for(secrets={"briefings_api_key": "k3y"}))
    assert set(snapshot.context) == {"user_gpn", "user_email"}
    skipped = {
        entry["context"] for entry in logs if entry["event"] == "catalog context variable skipped: invalid"
    }
    assert skipped == {"no_claims", "bad name"}

    # A catalog without the variable a tool names (published before the API had context variables,
    # or with a context record this server cannot read): the tool is skipped, not served without
    # the user's identity. The others still load.
    payload = example()
    del payload["context"]
    with capture_logs() as logs:
        snapshot = build_snapshot(payload, settings_for(secrets={"briefings_api_key": "k3y"}))
    assert snapshot.context == {}
    assert set(snapshot.tools) == {"products_get", "show_product"}
    error = next(entry for entry in logs if entry["log_level"] == "error")
    assert error["event"].startswith("catalog tool skipped: it names context variables")
    assert (error["tool"], error["context"]) == ("market_briefing", ["user_email"])


API_EXAMPLE_FILE = ROOT / "tests" / "data" / "catalog.api.example.json"


def test_agent_workspace_api_example_loads_completely() -> None:
    """A copy of agent-workspace-api's tests/data/catalog.example.json: what the API itself publishes
    (null for an empty query/headers/sse/select, every field spelled out)."""
    payload = json.loads(API_EXAMPLE_FILE.read_text())
    for record in payload["backends"]:
        BackendSpec.model_validate(record)
    tools = [ToolSpec.model_validate(record) for record in payload["tools"]]
    assert [(tool.query, tool.headers) for tool in tools] == [
        ({}, {"Accept": "text/event-stream"}),
        ({"lines": "${args.include_lines}"}, {}),  # "headers": null
        ({}, {}),  # show_order: no backend, so no call
    ]
    with capture_logs() as logs:
        snapshot = build_snapshot(payload, settings_for())
    assert [entry for entry in logs if entry["log_level"] in ("warning", "error")] == []
    assert set(snapshot.backends) == {"assistant", "orders"}
    assert sorted(snapshot.tools) == ["assistant_ask", "orders_get", "show_order"]
    assert snapshot.tools["show_order"].backend is None
    assert snapshot.apps["order_card"].tools == ["orders_get"]


def test_catalog_records_carry_no_secrets() -> None:
    backend_record = example()["backends"][1]
    with pytest.raises(ValidationError, match="api_key"):
        BackendSpec.model_validate(backend_record | {"api_key": "plain-secret"})


def test_backend_spec_reuses_the_backend_settings_fields() -> None:
    spec = BackendSpec.model_validate({"name": "svc", "base_url": "https://svc.example/api/", "auth": "app"})
    resolved = spec.resolve({})
    assert resolved.base_url == "https://svc.example/api"  # normalised like config.yaml backends
    assert resolved.timeout_seconds == 30.0
    with pytest.raises(ValidationError, match="absolute http"):
        BackendSpec.model_validate({"name": "svc", "base_url": "svc.example"})


def test_missing_secret_is_a_warning_not_a_skip() -> None:
    with capture_logs() as logs:
        snapshot = build_snapshot(example(), settings_for(secrets={}))
    assert "briefings" in snapshot.backends
    assert any("secret 'briefings_api_key' is not set" in entry["event"] for entry in logs)
    assert BackendSpec.model_validate(example()["backends"][1]).resolve(
        {"other": SecretStr("x")}
    ).api_key == (SecretStr(""))


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"input_schema": {"type": "string"}}, '"type": "object"'),
        ({"path": "orders/{id}"}, "must start with /"),
        ({"path": "/orders/{id.__class__}"}, "plain argument name"),
        ({"select": "items[?"}, "not a valid JMESPath"),
        ({"sse": {"decoder": "typed"}}, "only allowed with mode: sse"),
        ({"annotations": {"readOnlyHnt": True}}, "readOnlyHnt"),
        ({"name": "Get"}, "should match pattern"),
        ({"surprise": 1}, "Extra inputs"),
        ({"path": None}, "path is required with a backend"),
    ],
)
def test_invalid_tool_specs(fields: dict[str, Any], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        tool_spec(**fields)


def app_tool(**fields: Any) -> ToolSpec:
    """A tool without a backend: it calls nothing and opens its app."""
    return ToolSpec.model_validate(
        {"name": "card", "group": "show", "description": "Show a card.", "app": "card"} | fields
    )


def test_a_tool_without_a_backend_opens_an_app() -> None:
    # As the API publishes it: no backend, method or path; the other call fields empty or null.
    spec = app_tool(mode="rest", sse=None, query=None, body=None, headers=None, select=None, errors=[])
    assert (spec.backend, spec.path, spec.app) == (None, None, "card")
    assert spec.path_params == []


def test_a_tool_without_a_backend_needs_its_app() -> None:
    with pytest.raises(ValidationError, match="a tool without a backend opens an app: app is required"):
        app_tool(app=None)


def test_sse_mode_gets_default_sse_options() -> None:
    spec = tool_spec(mode="sse")
    assert spec.sse is not None
    assert (spec.sse.decoder, spec.sse.progress) == ("typed", "text")  # agent-workspace-api's defaults


# --- templates ---------------------------------------------------------------------------------


def test_whole_value_keeps_the_arguments_type() -> None:
    args = {"limit": 5, "flag": False, "ids": [1, 2], "filter": {"a": 1}}
    template = {"top": "${args.limit}", "flag": "${args.flag}", "ids": "${args.ids}", "f": "${args.filter}"}
    assert render(template, args) == {"top": 5, "flag": False, "ids": [1, 2], "f": {"a": 1}}


def test_inside_a_string_the_argument_is_interpolated_as_text() -> None:
    args = {"name": "Muster AG", "n": 3, "ok": True}
    assert render("Customer ${args.name}, ${args.n} orders, ok=${args.ok}", args) == (
        "Customer Muster AG, 3 orders, ok=true"
    )
    assert render("id-${args.missing}", {}) == "id-"


def test_empty_values_are_dropped_at_every_level() -> None:
    template = {
        "customer": "${args.customer}",
        "status": "${args.status}",
        "fixed": "always",
        "zero": "${args.zero}",
        "nested": {"a": "${args.a}"},
        "list": ["${args.a}", "x", "${args.b}"],
    }
    assert render(template, {"status": "", "zero": 0, "b": "y"}) == {
        "fixed": "always",
        "zero": 0,  # 0 and False are values, not "empty"
        "list": ["x", "y"],
    }


def test_headers_are_text() -> None:
    assert render_headers({"X-Top": "${args.n}", "X-Gone": "${args.no}"}, {"n": 5}) == {"X-Top": "5"}


def test_context_variables_are_rendered_like_arguments() -> None:
    context = {"user_gpn": "012323", "user_email": "jane@example.com", "user_upn": None}
    template = {
        "advisorGpn": "${context.user_gpn}",  # the whole value: as is, a GPN stays a string
        "note": "for ${context.user_email} (${args.user_gpn})",
        "upn": "${context.user_upn}",  # the token has no such claim: left out, like an empty argument
        "other": "${context.unknown}",  # not a context variable: left out too
    }
    # An argument of the same name cannot stand in for the context variable.
    assert render(template, {"user_gpn": "99999999"}, context) == {
        "advisorGpn": "012323",
        "note": "for jane@example.com (99999999)",
    }
    assert render(template, {}) == {"note": "for  ()"}  # no context (auth off): every value left out
    headers = {"X-User": "${context.user_email}", "X-Upn": "${context.user_upn}"}
    assert render_headers(headers, {}, context) == {"X-User": "jane@example.com"}


def test_context_values_come_from_the_first_claim_the_token_carries() -> None:
    claims_of = {
        "user_gpn": ["user_gpn", "extn.gpn"],
        "user_upn": ["upn", "preferred_username"],
        "user_email": ["email"],
        "group": ["groups"],
    }
    variables = {
        name: ContextSpec.model_validate({"name": name, "claims": claims})
        for name, claims in claims_of.items()
    }
    token = {
        "extn.gpn": "012323",
        "upn": "",  # empty counts as absent
        "preferred_username": "jane@example.com",
        "groups": ["g1", "g2"],  # a multi-valued claim: its first value
    }
    assert context_values(variables, token) == {
        "user_gpn": "012323",
        "user_upn": "jane@example.com",
        "user_email": None,
        "group": "g1",
    }
    assert context_values(variables, {}) == dict.fromkeys(variables)  # no token: nothing


# --- one call: path, query, body, select, error rules ------------------------------------------


def client_for(handler: Any) -> Any:
    settings = settings_for(backends={"svc": {"base_url": "https://svc.example/api", "auth": "none"}})
    set_runtime(
        Runtime(settings=settings, tokens=FakeTokens(settings), transport=httpx2.MockTransport(handler))
    )
    return backend("svc")


async def test_the_call_is_built_from_the_templates() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"ok": True})

    spec = tool_spec(
        method="POST",
        path="/orders/{order_id}/notes",
        query={"lang": "${args.lang}", "fmt": "json"},
        body={"text": "${args.text}", "tags": "${args.tags}", "by": "agent ${args.who}"},
        headers={"X-Order": "${args.order_id}"},
    )
    args = {"order_id": "ORD/1 x", "text": "Call back", "tags": ["vip"]}
    assert await execute(spec, args, client_for(handler)) == {"ok": True}

    request = seen[0]
    assert request.method == "POST"
    assert request.url.raw_path == b"/api/orders/ORD%2F1%20x/notes?fmt=json"  # one segment, lang dropped
    assert json.loads(request.content) == {"text": "Call back", "tags": ["vip"], "by": "agent "}
    assert request.headers["x-order"] == "ORD/1 x"


async def test_missing_path_argument_is_an_error_for_the_agent() -> None:
    spec = tool_spec(path="/orders/{order_id}")
    with pytest.raises(ToolError, match=r"Missing required argument\(s\): order_id"):
        await execute(spec, {}, client_for(lambda _: pytest.fail("no request expected")))


async def test_a_header_value_that_is_not_ascii_is_a_clear_error() -> None:
    """A header carries ASCII only: "Jürg" would fail inside the HTTP client as an unexpected error."""
    spec = tool_spec(headers={"X-User-Name": "${context.user_name}"})
    with capture_logs() as logs, pytest.raises(ToolError, match="cannot send"):
        await execute(
            spec,
            {},
            client_for(lambda _: pytest.fail("no request expected")),
            context={"user_name": "Jürg Müller"},
        )
    assert any(entry.get("headers") == ["X-User-Name"] for entry in logs)


async def test_select_reshapes_the_answer() -> None:
    answer = {"items": [{"id": 1, "name": "a", "secret": "x"}, {"id": 2, "name": "b", "secret": "y"}], "n": 2}
    client = client_for(lambda _: httpx2.Response(200, json=answer))
    spec = tool_spec(select="{total: n, names: items[].name}")
    assert await execute(spec, {}, client) == {"total": 2, "names": ["a", "b"]}
    # Without select the backend's JSON is returned as is.
    assert await execute(tool_spec(), {}, client) == answer


async def test_error_rules_match_status_and_body() -> None:
    bodies = iter([(404, "no such order"), (404, "route not found"), (500, "boom")])

    def handler(_: httpx2.Request) -> httpx2.Response:
        status, detail = next(bodies)
        return httpx2.Response(status, json={"title": "Error", "detail": detail})

    spec = tool_spec(
        path="/orders/{order_id}",
        errors=[
            {"status": 404, "contains": "no such order", "message": "There is no order ${args.order_id}."}
        ],
    )
    client = client_for(handler)
    with pytest.raises(ToolError, match=r"^There is no order ORD-9\.$"):
        await execute(spec, {"order_id": "ORD-9"}, client)
    # A 404 the rule does not match, and other statuses, keep the usual service-level text.
    with pytest.raises(
        BackendError, match=r"found nothing for this request \(404\): Error \| route not found"
    ):
        await execute(spec, {"order_id": "ORD-9"}, client)
    with pytest.raises(BackendError, match=r"failed \(500\)"):
        await execute(spec, {"order_id": "ORD-9"}, client)


def sse_response(*events: tuple[str, str]) -> httpx2.Response:
    body = "".join(f"event: {name}\ndata: {data}\n\n" for name, data in events)
    return httpx2.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


async def test_sse_array_returns_every_event() -> None:
    client = client_for(
        lambda _: sse_response(("step", '{"n": 1}'), ("note", "plain text"), ("done", "[1, 2]"))
    )
    spec = tool_spec(mode="sse", sse={"decoder": "array"})
    assert await execute(spec, {}, client) == [
        {"event": "step", "data": {"n": 1}},
        {"event": "note", "data": "plain text"},
        {"event": "done", "data": [1, 2]},
    ]
    # select applies to SSE results too.
    assert await execute(spec.model_copy(update={"select": "[?event=='step'].data.n"}), {}, client) == [1]


async def test_sse_typed_and_text_return_answer_and_followups() -> None:
    typed = sse_response(
        ("message", '{"type": "streaming", "value": "Hel"}'),
        ("message", '{"type": "streaming", "value": "lo"}'),
        ("message", '{"type": "followup", "value": ["Why?"]}'),
    )
    client = client_for(lambda _: typed)
    assert await execute(tool_spec(mode="sse", sse={"decoder": "typed"}), {}, client) == {
        "answer": "Hello",
        "followups": ["Why?"],
    }
    text = sse_response(("token", '{"delta": "Hi", "seq": 1}'), ("token", '{"other": "x"}'))
    client = client_for(lambda _: text)
    spec = tool_spec(mode="sse", sse={"decoder": "text", "text_field": "delta"})
    assert await execute(spec, {}, client) == {"answer": "Hi", "followups": []}
