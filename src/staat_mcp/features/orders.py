"""Orders: look up and search customer orders. THE SAMPLE FOR REST TOOLS.

REFERENCE SAMPLE: not a real STAAT service. It calls dev/mock_backend.py and exists to show how a
tool is written in Python (the "custom code" way; the other way is a catalog record). Copy it for
a real code tool. On in config.yaml for local runs, off on Azure (config.azure.yaml).

Tools (agent-facing names): orders_get, orders_search.

Shows the patterns most tools need:
  - an agent-facing response model whose names and descriptions explain the data, mapped from the
    backend's own field names with validation_alias (the backend's JSON is not the agent's contract),
  - endpoints named, not spelled out: the paths are backends.orders.endpoints in config.yaml, and
    the order id is a path parameter filled into /orders/{order_id},
  - query parameters, optional filters, and a bounded result size,
  - a backend 404 turned into an answer the agent can act on.
"""

from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from ..core.backend import backend
from ..core.errors import BackendError

mcp = FastMCP("orders", instructions="Look up a customer order, or search orders by customer and status.")

OrderStatus = Literal["open", "shipped", "delivered", "cancelled"]


class OrderLine(BaseModel):
    sku: str = Field(description="Article number")
    description: str
    quantity: int
    unit_price_chf: float = Field(validation_alias="unitPrice", description="Price of one unit in CHF")


class Order(BaseModel):
    """One order with its lines."""

    order_id: str = Field(validation_alias="id", description="Order id, e.g. ORD-1001")
    status: OrderStatus = Field(validation_alias="state")
    customer: str = Field(validation_alias="customerName")
    total_chf: float = Field(validation_alias="total", description="Order total in CHF, VAT included")
    lines: list[OrderLine] = Field(validation_alias="items")


class OrderSummary(BaseModel):
    order_id: str = Field(validation_alias="id")
    status: OrderStatus = Field(validation_alias="state")
    customer: str = Field(validation_alias="customerName")
    total_chf: float = Field(validation_alias="total")


class OrderSearch(BaseModel):
    """Orders matching a search, newest first."""

    orders: list[OrderSummary]
    truncated: bool = Field(description="True when more orders matched than were returned; narrow the search")


@mcp.tool(annotations={"readOnlyHint": True})
async def get(
    order_id: Annotated[str, Field(description="Order id, e.g. ORD-1001", pattern=r"^ORD-\d+$")],
) -> Order:
    """Get one order with its lines, status and total.

    Use when the user names a specific order. To find an order id, use orders_search first.
    """
    try:
        data = await backend("orders").get("order", path_params={"order_id": order_id})
    except BackendError as exc:
        if exc.status == 404:
            raise ToolError(f"There is no order {order_id}. Use orders_search to find the right id.") from exc
        raise
    return Order.model_validate(data)


@mcp.tool(annotations={"readOnlyHint": True})
async def search(
    customer: Annotated[str | None, Field(description="Part of the customer name, case-insensitive")] = None,
    status: Annotated[OrderStatus | None, Field(description="Only orders in this status")] = None,
    limit: Annotated[int, Field(ge=1, le=50, description="Maximum number of orders to return")] = 10,
) -> OrderSearch:
    """Search orders by customer and/or status. Returns summaries; use orders_get for the lines."""
    params = {"customer": customer, "status": status, "top": limit + 1}
    rows = await backend("orders").get("search", params={k: v for k, v in params.items() if v is not None})
    return OrderSearch(
        orders=[OrderSummary.model_validate(row) for row in rows[:limit]],
        truncated=len(rows) > limit,
    )
