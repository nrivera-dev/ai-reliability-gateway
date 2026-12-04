"""MCP 2.x stdio server exposing authenticated, read-only B2B tools over `data/business.db`."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from ai_gateway.config import get_settings
from ai_gateway.mcp_server.security import B2BMCPToolbox

_settings = get_settings()
_toolbox = B2BMCPToolbox(
    db_path=_settings.sqlite_db_path,
    auth_token=_settings.mcp_auth_token,
    rate_limit_per_minute=_settings.mcp_rate_limit_per_minute,
)

mcp = MCPServer("ai-reliability-b2b-mcp")


@mcp.tool()
def lookup_product_by_sku(sku: str, auth_token: str, session_id: str = "stdio") -> dict[str, Any]:
    """Read-only lookup of a product's price, stock quantity, and required certification."""
    return _toolbox.lookup_product_by_sku(sku=sku, auth_token=auth_token, session_id=session_id)


@mcp.tool()
def get_purchase_order(order_id: str, auth_token: str, session_id: str = "stdio") -> dict[str, Any]:
    """Read-only lookup of a B2B purchase order's status, terms, and delivery address."""
    return _toolbox.get_purchase_order(order_id=order_id, auth_token=auth_token, session_id=session_id)


@mcp.tool()
def list_low_stock_products(
    max_stock: int = 30,
    auth_token: str = "",
    session_id: str = "stdio",
) -> dict[str, Any]:
    """List up to 25 SKUs with stock at or below `max_stock`."""
    return _toolbox.list_low_stock_products(
        max_stock=max_stock,
        auth_token=auth_token,
        session_id=session_id,
    )


@mcp.tool()
def propose_order_dispatch_note(
    order_id: str,
    note: str,
    auth_token: str,
    session_id: str = "stdio",
) -> dict[str, Any]:
    """Stage a purchase order dispatch note awaiting Human-in-the-Loop approval."""
    staged = _toolbox.propose_order_dispatch_note(
        order_id=order_id,
        note=note,
        auth_token=auth_token,
        session_id=session_id,
    )
    return staged.model_dump()


if __name__ == "__main__":
    mcp.run()
