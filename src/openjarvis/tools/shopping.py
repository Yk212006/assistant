"""Gateway-ready shopping tools — catalogue search, price watch, cart plan.

Amazon and Flipkart do not expose public purchase APIs, so no tool places an
order. ``shopping_cart_plan`` prepares a reviewed cart with exact product URLs
and totals and always stops before checkout.
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from openjarvis.connectors._stubs import Document
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.nico.google import document_to_dict
from openjarvis.nico.price_watch import PriceWatch, PriceWatchError
from openjarvis.nico.shopping import NicoShopping, NicoShoppingError
from openjarvis.tools._stubs import BaseTool, ToolSpec


def _error(tool_name: str, exc: Exception) -> ToolResult:
    return ToolResult(tool_name=tool_name, content=str(exc), success=False)


def _documents_payload(operation: str, documents: List[Document]) -> str:
    return json.dumps(
        {
            "operation": operation,
            "count": len(documents),
            "items": [
                document_to_dict(document, content_limit=1200) for document in documents
            ],
        },
        ensure_ascii=False,
    )


class _ShoppingTool(BaseTool):
    is_local = False
    operation = ""

    def __init__(self, service: Optional[NicoShopping] = None) -> None:
        self._service = service

    def _shopping(self) -> NicoShopping:
        return self._service if self._service is not None else NicoShopping()

    def _documents(self, call: Any, *, operation: str) -> ToolResult:
        try:
            documents = call()
        except (NicoShoppingError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=_documents_payload(operation, documents),
            success=True,
            metadata={"operation": operation, "count": len(documents)},
        )


@ToolRegistry.register("shopping_search")
class ShoppingSearchTool(_ShoppingTool):
    """Search an Amazon or Flipkart catalogue."""

    tool_id = "shopping_search"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Search Amazon or Flipkart product listings and return titles, "
                "prices, availability and product URLs. Read-only; nothing is "
                "added to a cart or purchased."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Product search text.",
                    },
                    "provider": {
                        "type": "string",
                        "enum": ["", "amazon", "flipkart"],
                        "description": (
                            "Catalogue to search; empty uses the first "
                            "configured provider."
                        ),
                        "default": "",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum products to return (1-50).",
                        "default": 10,
                    },
                },
                "required": ["query"],
            },
            category="shopping",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._shopping().search(
                str(params.get("query", "")),
                provider=str(params.get("provider", "") or ""),
                max_results=params.get("max_results", 10),
            ),
            operation="shopping.search",
        )


@ToolRegistry.register("shopping_product")
class ShoppingProductTool(_ShoppingTool):
    """Read one product's details."""

    tool_id = "shopping_product"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Read one Amazon ASIN or Flipkart product id: title, price, "
                "brand, availability and URL. Read-only."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "item_id": {
                        "type": "string",
                        "description": "Amazon ASIN or Flipkart product id.",
                    },
                    "provider": {
                        "type": "string",
                        "enum": ["", "amazon", "flipkart"],
                        "description": (
                            "Catalogue to query; empty uses the first "
                            "configured provider."
                        ),
                        "default": "",
                    },
                },
                "required": ["item_id"],
            },
            category="shopping",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: [
                self._shopping().product(
                    str(params.get("item_id", "")),
                    provider=str(params.get("provider", "") or ""),
                )
            ],
            operation="shopping.product",
        )


class _PriceWatchTool(_ShoppingTool):
    def __init__(self, service=None, watch=None) -> None:
        super().__init__(service=service)
        self._watch = watch

    def _watcher(self) -> PriceWatch:
        return (
            self._watch
            if self._watch is not None
            else PriceWatch(shopping=self._shopping())
        )

    def _json(self, call: Any, *, operation: str) -> ToolResult:
        try:
            result = call()
        except (PriceWatchError, NicoShoppingError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=json.dumps(
                {"operation": operation, "result": result}, ensure_ascii=False
            ),
            success=True,
            metadata={"operation": operation},
        )


@ToolRegistry.register("shopping_watch_add")
class ShoppingWatchAddTool(_PriceWatchTool):
    """Track one product's price."""

    tool_id = "shopping_watch_add"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Add a product to the local wishlist and record its current "
                "catalogue price, optionally with a target price."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "item_id": {"type": "string"},
                    "provider": {"type": "string"},
                    "target_price": {"type": "number"},
                },
                "required": ["item_id"],
            },
            category="integration",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        target = params.get("target_price")
        return self._json(
            lambda: self._watcher().add(
                str(params.get("item_id", "")),
                provider=str(params.get("provider", "") or ""),
                target_price=float(target) if target is not None else None,
            ),
            operation="shopping.watch.add",
        )


@ToolRegistry.register("shopping_watches")
class ShoppingWatchesTool(_PriceWatchTool):
    """List watched products."""

    tool_id = "shopping_watches"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List wishlist products with last price, lowest price and "
                "target status."
            ),
            parameters={"type": "object", "properties": {}},
            category="integration",
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._json(
            lambda: self._watcher().list(), operation="shopping.watch.list"
        )


@ToolRegistry.register("shopping_watch_remove")
class ShoppingWatchRemoveTool(_PriceWatchTool):
    """Remove a watched product."""

    tool_id = "shopping_watch_remove"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Remove one product from the wishlist by item id.",
            parameters={
                "type": "object",
                "properties": {
                    "item_id": {"type": "string"},
                    "provider": {"type": "string"},
                },
                "required": ["item_id"],
            },
            category="integration",
            requires_confirmation=True,
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._json(
            lambda: self._watcher().remove(
                str(params.get("item_id", "")),
                provider=str(params.get("provider", "") or ""),
            ),
            operation="shopping.watch.remove",
        )


@ToolRegistry.register("shopping_watch_check")
class ShoppingWatchCheckTool(_PriceWatchTool):
    """Refresh watched prices."""

    tool_id = "shopping_watch_check"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Re-read catalogue prices for watched products and report price "
                "drops and products that met their target price."
            ),
            parameters={"type": "object", "properties": {}},
            category="integration",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._json(
            lambda: self._watcher().check(), operation="shopping.watch.check"
        )


@ToolRegistry.register("shopping_cart_plan")
class ShoppingCartPlanTool(_PriceWatchTool):
    """Prepare a reviewed cart; never orders."""

    tool_id = "shopping_cart_plan"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Prepare a cart plan from wished items or explicit item ids with "
                "product URLs, quantities and totals. Stops before checkout and "
                "never places an order."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "item_ids": {"type": "array", "items": {"type": "string"}},
                    "provider": {"type": "string"},
                    "quantity": {"type": "integer", "default": 1},
                },
            },
            category="integration",
            requires_confirmation=True,
        )

    def execute(self, **params: Any) -> ToolResult:
        items = params.get("item_ids") or None
        return self._json(
            lambda: self._watcher().plan_cart(
                list(items) if items else None,
                provider=str(params.get("provider", "") or ""),
                quantity=int(params.get("quantity", 1) or 1),
            ),
            operation="shopping.cart.plan",
        )


SHOPPING_TOOL_CLASSES = (
    ShoppingSearchTool,
    ShoppingProductTool,
    ShoppingWatchAddTool,
    ShoppingWatchesTool,
    ShoppingWatchRemoveTool,
    ShoppingWatchCheckTool,
    ShoppingCartPlanTool,
)


def shopping_tools(service: Optional[NicoShopping] = None) -> List[BaseTool]:
    """Return one instance of every shopping tool."""
    return [tool_class(service=service) for tool_class in SHOPPING_TOOL_CLASSES]


__all__ = [
    "SHOPPING_TOOL_CLASSES",
    "ShoppingCartPlanTool",
    "ShoppingProductTool",
    "ShoppingSearchTool",
    "ShoppingWatchAddTool",
    "ShoppingWatchCheckTool",
    "ShoppingWatchRemoveTool",
    "ShoppingWatchesTool",
    "shopping_tools",
]
