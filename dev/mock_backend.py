"""Stand-in for the real backends, so the server can be tried end to end on a laptop.

    uv run dev/mock_backend.py                 # http://localhost:9000
    uv run dev/mock_backend.py --require-auth  # 401 without a bearer token (to test obo/app/passthrough)

Endpoints (the shapes features/orders.py and features/assistant.py expect):
    GET  /                  health
    GET  /orders            ?customer=&status=&top=  (backend field names: id, state, customerName, ...)
    GET  /orders/{id}       one order, or 404 problem+json
    POST /chat              {"question": "..."} -> typed SSE (start, status, streaming..., followup, end)
    ANY  /echo/{path}       what arrived: method, headers (Authorization decoded), body
"""

import argparse
import asyncio
import json
from collections.abc import AsyncIterator

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from staat_mcp.core.tokens import summary

ORDERS = [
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


def _unauthorized(request: Request) -> Response | None:
    if REQUIRE_AUTH and not request.headers.get("authorization", "").lower().startswith("bearer "):
        return JSONResponse(
            {"title": "Unauthorized", "detail": "A bearer token is required."},
            status_code=401,
            media_type="application/problem+json",
        )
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
    return JSONResponse(
        {"title": "Not Found", "detail": f"Order {order_id} does not exist."},
        status_code=404,
        media_type="application/problem+json",
    )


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
