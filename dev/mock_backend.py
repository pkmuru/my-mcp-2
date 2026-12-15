"""Stand-in for the real backends, so the server can be tried end to end on a laptop.

    uv run dev/mock_backend.py                 # http://localhost:9000
    uv run dev/mock_backend.py --require-auth  # 401 without a bearer token (to test obo/app/passthrough)

Endpoints of the Python samples (features/orders.py, features/assistant.py), and of the STAAT
catalog records (sql/seed_catalog_staat.sql of agent-workspace-api points their backends here):
    GET  /                  health
    GET  /orders            ?customer=&status=&top=  (backend field names: id, state, customerName, ...)
    GET  /orders/{id}       one order, or 404 problem+json
    POST /chat              {"question": "..."} -> typed SSE (start, status, streaming..., followup, end)
    POST /api/contact-lookup/search     {"text", "attributes", "top", "skip"} -> {total, top, skip, items}
    POST /api/insight-documents-lookup  {"clientId", "format"} -> {format, content}, or 404 problem+json
    ANY  /echo/{path}       what arrived: method, headers (Authorization decoded), body

Used only by catalog tools (tests/data/catalog.example.json), and the catalog itself:
    GET  /api/products/{sku}        ?currency=  one product, or 404 problem+json  (products_get)
    GET  /hello                     ?name= -> {greeting, servedAt}  (hello_greet, shown in the hello
                                    app: sql/seed_catalog_hello_app.sql of agent-workspace-api)
    POST /api/briefings/stream      {"topic", "length"} -> SSE: status, token {"delta"}..., done
    GET  /api/catalog/published     the example catalog file with an ETag; 304 on If-None-Match.
                                    Read on every request: edit the file and the server picks it up.

The two lookup endpoints stand in for the STAAT Assist Lookup Service (app-lookup-api). With the
seeded catalog, try `contacts_search last_name=gavinski` (two clients to choose from), then
`insights_get` with one of their client ids and format=markdown; 600112233 has no insight document.
"""

import argparse
import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from staat_mcp.core.tokens import summary

ORDERS: list[dict[str, Any]] = [
    {
        "id": "ORD-1001",
        "state": "shipped",
        "customerName": "Muster AG",
        "total": 1250.0,
        "items": [
            {"sku": "A-100", "description": "Desk lamp", "quantity": 10, "unitPrice": 45.0},
            {"sku": "B-200", "description": "Office chair", "quantity": 2, "unitPrice": 400.0},
        ],
    },
    {
        "id": "ORD-1002",
        "state": "open",
        "customerName": "Beispiel GmbH",
        "total": 89.9,
        "items": [{"sku": "C-300", "description": "Cable set", "quantity": 1, "unitPrice": 89.9}],
    },
    {
        "id": "ORD-1003",
        "state": "cancelled",
        "customerName": "Muster AG",
        "total": 0.0,
        "items": [],
    },
]

REQUIRE_AUTH = False
DELAY = 1.0  # multiplies the pauses in /chat; tests set 0


def _problem(status: int, title: str, detail: str) -> Response:
    return JSONResponse(
        {"title": title, "status": status, "detail": detail},
        status_code=status,
        media_type="application/problem+json",
    )


def _unauthorized(request: Request) -> Response | None:
    if REQUIRE_AUTH and not request.headers.get("authorization", "").lower().startswith("bearer "):
        return _problem(401, "Unauthorized", "A bearer token is required.")
    return None


async def health(_: Request) -> Response:
    return JSONResponse({"status": "ok", "service": "mock-backend"})


async def list_orders(request: Request) -> Response:
    if denied := _unauthorized(request):
        return denied
    customer = request.query_params.get("customer", "").lower()
    status = request.query_params.get("status")
    top = int(request.query_params.get("top", "50"))
    rows = [
        {k: v for k, v in order.items() if k != "items"}
        for order in ORDERS
        if customer in order["customerName"].lower() and (status is None or order["state"] == status)
    ]
    return JSONResponse(rows[:top])


async def get_order(request: Request) -> Response:
    if denied := _unauthorized(request):
        return denied
    order_id = request.path_params["order_id"]
    for order in ORDERS:
        if order["id"] == order_id:
            return JSONResponse(order)
    return _problem(404, "Not Found", f"Order {order_id} does not exist.")


def _event(payload: dict) -> str:
    return f"event: message\ndata: {json.dumps(payload)}\n\n"


async def chat(request: Request) -> Response:
    if denied := _unauthorized(request):
        return denied
    body = await request.json()
    question = str(body.get("question", ""))
    words = f"You asked: {question!r}. Here is a streamed answer, one word at a time.".split(" ")

    async def stream() -> AsyncIterator[str]:
        yield _event({"key": "answer", "type": "start", "value": None})
        yield _event({"key": "answer", "type": "status", "value": "thinking"})
        await asyncio.sleep(0.3 * DELAY)
        for index, word in enumerate(words):
            yield _event({"key": "answer", "type": "streaming", "value": word if index == 0 else f" {word}"})
            await asyncio.sleep(0.08 * DELAY)
        # Some backends JSON-encode this list a second time; the typed decoder accepts both.
        yield _event({"key": "suggest", "type": "followup", "value": json.dumps(["Tell me more", "Why?"])})
        yield _event({"key": "answer", "type": "end", "value": None})

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# --- lookup service: contact search and insight documents, in its JSON (camelCase) -------------------

SPLIT_ACCESS = True  # False: the caller has no split, contact search answers 403 (tests switch it)
GPN: str | None = "12345678"  # the GPN claim of the caller's token; None: insight documents answer 400

CONTACTS: list[dict[str, Any]] = [
    {
        "clientId": "512937600",
        "prefix": "MR",
        "firstName": "JAMES",
        "middleName": "R",
        "lastName": "GAVINSKI",
        "status": "A",
        "dateOfBirth": "04/17/1978",
        "employer": "Gavinski Logistics LLC",
        "addresses": [
            {
                "line": "1200 Park Road",
                "city": "Charlotte",
                "state": "NC",
                "zip": "28209",
                "countryCode": "US",
            }
        ],
        "phones": [{"countryCode": "1", "areaCode": "980", "number": "639-7810", "label": "MOBILE"}],
        "accounts": [{"split": "Q5AM", "accountNumber": "9361832300", "status": "A"}],
    },
    {
        "clientId": "512937611",
        "firstName": "JAMIE",
        "lastName": "GAVINSKI",
        "status": "A",
        "dateOfBirth": "09/02/1981",
        "addresses": [
            {
                "line": "88 Lake Shore Drive",
                "city": "Chicago",
                "state": "IL",
                "zip": "60611",
                "countryCode": "US",
            }
        ],
        "phones": [
            {"countryCode": "1", "areaCode": "312", "number": "555-0142", "extension": "12", "label": "WORK"}
        ],
        "accounts": [{"split": "Q5AN", "accountNumber": "9361832411", "status": "A"}],
    },
    {
        "clientId": "600112233",  # no insight document
        "firstName": "ANNA",
        "lastName": "MUSTER",
        "status": "A",
        "dateOfBirth": "12/01/1965",
        "addresses": [{"line": "Bahnhofstrasse 1", "city": "Zurich", "zip": "8001", "countryCode": "CH"}],
        "phones": [],
        "accounts": [{"split": "Q5AM", "accountNumber": "9361800001", "status": "A"}],
    },
]

# Markdown; the mock returns it for every format.
INSIGHTS = {
    "512937600": """# Retention pack: James R. Gavinski

Household relationship since 2009, two accounts.

## Highlights

- Total assets up 6% year to date
- Large cash position: 14% of assets
- Annual review due in December

## Assets

| Asset class | Value (USD) | Share |
| --- | --- | --- |
| Equities | 1,250,000 | 55% |
| Fixed income | 700,000 | 31% |
| Cash | 320,000 | 14% |
""",
    "512937611": """# Retention pack: Jamie Gavinski

New relationship since 2024, one account.

## Highlights

- Recurring monthly deposits since March
- No fixed income allocation yet

## Assets

| Asset class | Value (USD) | Share |
| --- | --- | --- |
| Equities | 410,000 | 82% |
| Cash | 90,000 | 18% |
""",
}


def _matches(value: str | None, wanted: str) -> bool:
    """Case-insensitive; a trailing * matches by prefix."""
    have, wanted = (value or "").upper(), wanted.upper()
    return have.startswith(wanted[:-1]) if wanted.endswith("*") else have == wanted


def _contact_matches(contact: dict[str, Any], text: str, attributes: dict[str, str]) -> bool:
    words = f"{contact['clientId']} {contact['firstName']} {contact['lastName']}".split()
    if not all(any(_matches(word, term) for word in words) for term in text.split()):
        return False
    for name, wanted in attributes.items():
        if name in ("phone", "areaCode"):
            values = [phone.get("number" if name == "phone" else "areaCode") for phone in contact["phones"]]
        else:
            values = [contact.get(name)]
        if not any(_matches(value, wanted) for value in values):
            return False
    return True


async def search_contacts(request: Request) -> Response:
    if denied := _unauthorized(request):
        return denied
    if not SPLIT_ACCESS:
        return _problem(403, "No split access", "The signed-in user is not provisioned for any split.")
    body = await request.json()
    text, attributes = body.get("text") or "", body.get("attributes") or {}
    rows = [contact for contact in CONTACTS if _contact_matches(contact, text, attributes)]
    top, skip = int(body.get("top", 20)), int(body.get("skip", 0))
    return JSONResponse({"total": len(rows), "top": top, "skip": skip, "items": rows[skip : skip + top]})


async def insight_document(request: Request) -> Response:
    if denied := _unauthorized(request):
        return denied
    if GPN is None:
        return _problem(400, "Validation failed", "The caller's token has no gpn claim.")
    body = await request.json()
    document = INSIGHTS.get(body["clientId"])
    if document is None:
        return _problem(
            404, "Relationship not found", "STAAT insights holds no relationship for this client."
        )
    return JSONResponse({"format": body["format"], "content": document})


# --- catalog: two backends that only catalog tools call, and the published catalog ----------------

CATALOG_FILE = Path(__file__).resolve().parents[1] / "tests" / "data" / "catalog.example.json"

PRODUCTS: dict[str, dict[str, Any]] = {
    "A-100": {"title": "Desk lamp", "price_chf": 45.0, "available": 120, "supplier": "Lux AG"},
    "B-200": {"title": "Office chair", "price_chf": 400.0, "available": 0, "supplier": "Sitz GmbH"},
}
RATES = {"CHF": 1.0, "EUR": 1.07, "USD": 0.89}  # CHF per unit of the currency


async def get_product(request: Request) -> Response:
    if denied := _unauthorized(request):
        return denied
    sku = request.path_params["sku"]
    product = PRODUCTS.get(sku)
    if product is None:
        return _problem(404, "Not Found", f"Product {sku} does not exist.")
    currency = request.query_params.get("currency", "CHF")
    if currency not in RATES:
        return _problem(400, "Validation failed", f"Unknown currency {currency}.")
    # More than the tool returns: its `select` picks and renames what the agent sees.
    return JSONResponse(
        {
            "sku": sku,
            "title": product["title"],
            "price": {"amount": round(product["price_chf"] / RATES[currency], 2), "currency": currency},
            "stock": {"available": product["available"], "warehouse": "ZRH-1"},
            "supplier": product["supplier"],
            "language": request.headers.get("accept-language"),
        }
    )


async def hello(request: Request) -> Response:
    if denied := _unauthorized(request):
        return denied
    name = request.query_params.get("name", "").strip() or "there"
    return JSONResponse({"greeting": f"Hello, {name}!", "servedAt": datetime.now(UTC).isoformat()})


async def briefing_stream(request: Request) -> Response:
    """A token stream in another dialect than /chat: named events, the text in "delta"."""
    if denied := _unauthorized(request):
        return denied
    body = await request.json()
    topic = str(body.get("topic", ""))
    sentences = [f"Briefing on {topic}.", "Markets were calm this week."]
    if body.get("length") == "long":
        sentences.append("Volatility stayed below its yearly average.")
    words = " ".join(sentences).split(" ")

    async def stream() -> AsyncIterator[str]:
        yield f"event: status\ndata: {json.dumps({'stage': 'collecting sources'})}\n\n"
        await asyncio.sleep(0.2 * DELAY)
        for index, word in enumerate(words):
            yield f"event: token\ndata: {json.dumps({'delta': word if index == 0 else f' {word}'})}\n\n"
            await asyncio.sleep(0.05 * DELAY)
        yield f"event: done\ndata: {json.dumps({'words': len(words)})}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


async def published_catalog(request: Request) -> Response:
    """Stands in for agent-workspace-api's GET /api/catalog/published."""
    if denied := _unauthorized(request):
        return denied
    content = CATALOG_FILE.read_bytes()
    etag = f'"{hashlib.sha256(content).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    return Response(content, media_type="application/json", headers={"ETag": etag})


async def echo(request: Request) -> Response:
    authorization = request.headers.get("authorization", "")
    token = (
        authorization.removeprefix("Bearer ").strip() if authorization.lower().startswith("bearer ") else ""
    )
    return JSONResponse(
        {
            "method": request.method,
            "path": request.url.path,
            "query": dict(request.query_params),
            "headers": dict(request.headers),
            "token": summary(token) if token else None,
            "body": (await request.body()).decode(errors="replace"),
        }
    )


app = Starlette(
    routes=[
        Route("/", health),
        Route("/orders", list_orders),
        Route("/orders/{order_id}", get_order),
        Route("/chat", chat, methods=["POST"]),
        Route("/api/contact-lookup/search", search_contacts, methods=["POST"]),
        Route("/api/insight-documents-lookup", insight_document, methods=["POST"]),
        Route("/api/products/{sku}", get_product),
        Route("/hello", hello),
        Route("/api/briefings/stream", briefing_stream, methods=["POST"]),
        Route("/api/catalog/published", published_catalog),
        Route("/echo/{path:path}", echo, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
    ]
)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--require-auth", action="store_true", help="401 for requests without a bearer token")
    args = parser.parse_args()
    REQUIRE_AUTH = args.require_auth
    uvicorn.run(app, host="127.0.0.1", port=args.port)
