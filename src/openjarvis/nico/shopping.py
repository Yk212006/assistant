"""NICO shopping operations — validated, read-only catalogue access.

Only search and product-detail reads are implemented. Amazon and Flipkart do
not expose a public cart or checkout API; automating a purchase would require
storing payment credentials and working around bot protections, so NICO does
not do it. Checkout stays a manual action in the user's browser.
"""

from __future__ import annotations

import re
from typing import Any, List, Mapping, Optional

from openjarvis.connectors._stubs import Document

PROVIDERS = ("amazon", "flipkart")
_MAX_QUERY_CHARS = 200
_MAX_RESULTS = 50
_ITEM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class NicoShoppingError(RuntimeError):
    """Raised when a shopping request is invalid or cannot run."""


class ShoppingNotConfiguredError(NicoShoppingError):
    """Raised when no shopping provider has credentials."""


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _clean_provider(value: Any) -> str:
    provider = str(value or "").strip().lower()
    if provider and provider not in PROVIDERS:
        raise NicoShoppingError(
            "Provider must be 'amazon' or 'flipkart'."
        )
    return provider


def _clean_query(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise NicoShoppingError("A product search query is required.")
    if len(text) > _MAX_QUERY_CHARS:
        raise NicoShoppingError(
            f"The search query is too long ({len(text)} > {_MAX_QUERY_CHARS})."
        )
    if _CONTROL_CHARS.search(text):
        raise NicoShoppingError("The search query contains control characters.")
    return text


def _clean_item_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise NicoShoppingError("A product id is required.")
    if not _ITEM_ID.fullmatch(text):
        raise NicoShoppingError(
            "The product id contains unsupported characters."
        )
    return text


class NicoShopping:
    """Validated read-only shopping search and product lookup."""

    def __init__(self, connectors: Optional[Mapping[str, Any]] = None) -> None:
        self._connectors = dict(connectors or {})

    def _connector(self) -> Any:
        if "shopping" in self._connectors:
            connector = self._connectors["shopping"]
        else:
            from openjarvis.connectors.shopping import ShoppingConnector

            connector = ShoppingConnector()
        if not connector.is_connected():
            raise ShoppingNotConfiguredError(
                "shopping is not configured. Set AMAZON_ACCESS_KEY, "
                "AMAZON_SECRET_KEY and AMAZON_PARTNER_TAG, or the Flipkart "
                "affiliate credentials, in credentials.toml."
            )
        return connector

    def providers(self) -> List[str]:
        """Return configured providers without raising when none is set."""
        try:
            return list(self._connector().providers())
        except (NicoShoppingError, ValueError):
            return []

    def _provider(self, requested: str) -> str:
        provider = _clean_provider(requested)
        available = self.providers()
        if not available:
            raise ShoppingNotConfiguredError(
                "shopping is not configured. Add Amazon PA-API or Flipkart "
                "affiliate credentials in credentials.toml."
            )
        if not provider:
            return available[0]
        if provider not in available:
            raise NicoShoppingError(f"{provider} is not configured.")
        return provider

    def search(
        self,
        query: str,
        *,
        provider: str = "",
        max_results: int = 10,
    ) -> List[Document]:
        """Search one provider's catalogue."""
        cleaned_query = _clean_query(query)
        selected = self._provider(provider)
        try:
            return self._connector().search(
                selected,
                cleaned_query,
                max_results=_bounded_int(max_results, 10, 1, _MAX_RESULTS),
            )
        except NicoShoppingError:
            raise
        except Exception as exc:
            raise NicoShoppingError(
                f"{selected} search failed: {type(exc).__name__}: {exc}"
            ) from exc

    def product(self, item_id: str, *, provider: str = "") -> Document:
        """Read one product's details."""
        cleaned_id = _clean_item_id(item_id)
        selected = self._provider(provider)
        try:
            return self._connector().product(selected, cleaned_id)
        except NicoShoppingError:
            raise
        except Exception as exc:
            raise NicoShoppingError(
                f"{selected} product lookup failed: {type(exc).__name__}: {exc}"
            ) from exc


__all__ = [
    "NicoShopping",
    "NicoShoppingError",
    "PROVIDERS",
    "ShoppingNotConfiguredError",
]
