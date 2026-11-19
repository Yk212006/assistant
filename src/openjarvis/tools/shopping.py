"""Gateway-ready shopping tools — read-only catalogue search.

Both tools are read-only. No cart, checkout or purchase tool exists: Amazon
and Flipkart do not expose public purchase APIs, so buying stays a manual
action in the user's browser.
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from openjarvis.connectors._stubs import Document
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.nico.google import document_to_dict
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
                document_to_dict(document, content_limit=1200)
                for document in documents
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


SHOPPING_TOOL_CLASSES = (ShoppingSearchTool, ShoppingProductTool)


def shopping_tools(service: Optional[NicoShopping] = None) -> List[BaseTool]:
    """Return one instance of every shopping tool."""
    return [tool_class(service=service) for tool_class in SHOPPING_TOOL_CLASSES]


__all__ = [
    "SHOPPING_TOOL_CLASSES",
    "ShoppingProductTool",
    "ShoppingSearchTool",
    "shopping_tools",
]
