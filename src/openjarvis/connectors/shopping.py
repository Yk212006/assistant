"""Shopping connector — read-only Amazon and Flipkart catalogue search.

Amazon uses the Product Advertising API 5.0 (AWS Signature V4). Flipkart uses
the Affiliate API. Both are read-only catalogue APIs: neither offers a public
cart or checkout endpoint, so NICO never purchases anything here.

Credentials are read from ``credentials.toml`` (``[shopping]``) or the
environment:

* ``AMAZON_ACCESS_KEY``, ``AMAZON_SECRET_KEY``, ``AMAZON_PARTNER_TAG``
* ``FLIPKART_AFFILIATE_ID``, ``FLIPKART_AFFILIATE_TOKEN``
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

import httpx

from openjarvis.connectors._stubs import BaseConnector, Document, SyncStatus
from openjarvis.core.credentials import get_tool_credential
from openjarvis.core.registry import ConnectorRegistry

_AMAZON_HOST = "webservices.amazon.com"
_AMAZON_REGION = "us-east-1"
_AMAZON_SERVICE = "ProductAdvertisingAPI"
_AMAZON_MARKETPLACE = "www.amazon.com"
_AMAZON_RESOURCES = [
    "ItemInfo.Title",
    "ItemInfo.ByLineInfo",
    "ItemInfo.ProductInfo",
    "Offers.Listings.Price",
    "Offers.Listings.Availability.Message",
    "Images.Primary.Large",
]
_FLIPKART_BASE = "https://affiliate-api.flipkart.net"
_TIMEOUT = 20.0

PROVIDERS = ("amazon", "flipkart")


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _amazon_headers(
    access_key: str,
    secret_key: str,
    payload: Dict[str, Any],
    *,
    target: str,
    path: str,
    host: str = _AMAZON_HOST,
    region: str = _AMAZON_REGION,
    now: Optional[datetime] = None,
) -> tuple[Dict[str, str], bytes]:
    """Build signed Amazon PA-API headers and the exact request body."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    moment = now or datetime.now(timezone.utc)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    headers = {
        "content-encoding": "amz-1.0",
        "content-type": "application/json; charset=utf-8",
        "host": host,
        "x-amz-date": amz_date,
        "x-amz-target": target,
    }
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(
        f"{name}:{headers[name]}\n" for name in sorted(headers)
    )
    canonical_request = "\n".join(
        (
            "POST",
            path,
            "",
            canonical_headers,
            signed_headers,
            hashlib.sha256(body).hexdigest(),
        )
    )
    scope = f"{date}/{region}/{_AMAZON_SERVICE}/aws4_request"
    string_to_sign = "\n".join(
        (
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        )
    )
    key = _hmac(f"AWS4{secret_key}".encode("utf-8"), date)
    key = _hmac(key, region)
    key = _hmac(key, _AMAZON_SERVICE)
    key = _hmac(key, "aws4_request")
    signature = hmac.new(
        key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return headers, body


def _shopping_request(
    method: str,
    url: str,
    *,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]] = None,
    content: Optional[bytes] = None,
) -> Any:
    """Perform one catalogue API request (module-level for tests)."""
    response = httpx.request(
        method,
        url,
        headers=headers,
        params=params or {},
        content=content,
        timeout=_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def _parse_price(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _product_document(
    provider: str,
    *,
    item_id: str,
    title: str,
    url: str,
    price: Optional[float],
    currency: str,
    brand: str = "",
    in_stock: bool = True,
    extra: Optional[Dict[str, Any]] = None,
) -> Document:
    lines = []
    if price is not None:
        lines.append(f"price: {price:.2f} {currency}".strip())
    if brand:
        lines.append(f"brand: {brand}")
    lines.append(f"in stock: {'yes' if in_stock else 'no'}")
    metadata: Dict[str, Any] = {
        "provider": provider,
        "item_id": item_id,
        "price": price,
        "currency": currency,
        "brand": brand,
        "in_stock": in_stock,
        "checkout": "manual",
    }
    for key, value in (extra or {}).items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            metadata[str(key)] = value
    return Document(
        doc_id=f"shopping:{provider}:{item_id}",
        source="shopping",
        doc_type="product",
        content="\n".join(lines),
        title=title or item_id,
        timestamp=datetime.now(timezone.utc),
        url=url,
        metadata=metadata,
    )


def _amazon_product(item: Dict[str, Any]) -> Document:
    item_id = str(item.get("ASIN") or "")
    info = item.get("ItemInfo") or {}
    title = str((info.get("Title") or {}).get("DisplayValue") or item_id)
    byline = info.get("ByLineInfo") or {}
    brand = str(
        (byline.get("Brand") or {}).get("DisplayValue")
        or (byline.get("Manufacturer") or {}).get("DisplayValue")
        or ""
    )
    listings = (item.get("Offers") or {}).get("Listings") or []
    price = None
    currency = ""
    in_stock = bool(listings)
    if listings and isinstance(listings[0], dict):
        price_info = listings[0].get("Price") or {}
        price = _parse_price(price_info.get("Amount"))
        currency = str(price_info.get("Currency") or "")
    return _product_document(
        "amazon",
        item_id=item_id,
        title=title,
        url=str(item.get("DetailPageURL") or ""),
        price=price,
        currency=currency,
        brand=brand,
        in_stock=in_stock,
    )


def _flipkart_product(item: Dict[str, Any]) -> Document:
    base = item.get("productBaseInfoV1") or {}
    item_id = str(base.get("productId") or "")
    title = str(base.get("title") or item_id)
    price_info = base.get("sellingPrice") or base.get("maximumRetailPrice") or {}
    price = _parse_price(price_info.get("amount"))
    currency = str(price_info.get("currency") or "INR")
    images = base.get("imageUrls") or {}
    url = str(base.get("productUrl") or images.get("400x400") or "")
    return _product_document(
        "flipkart",
        item_id=item_id,
        title=title,
        url=url,
        price=price,
        currency=currency,
        brand=str(base.get("productBrand") or ""),
        in_stock=bool(base.get("inStock", True)),
        extra={"category": str(base.get("categoryPath") or "")},
    )


@ConnectorRegistry.register("shopping")
class ShoppingConnector(BaseConnector):
    """Read-only Amazon and Flipkart catalogue access."""

    connector_id = "shopping"
    display_name = "Shopping"
    auth_type = "token"

    def __init__(self, *, credentials: Optional[Dict[str, str]] = None) -> None:
        self._credentials = dict(credentials or {})
        self._status = SyncStatus()

    def _credential(self, key: str) -> str:
        if key in self._credentials:
            return str(self._credentials[key] or "")
        return str(get_tool_credential("shopping", key) or "")

    def providers(self) -> List[str]:
        """Return the providers whose credentials are complete."""
        available: List[str] = []
        if all(
            self._credential(key)
            for key in (
                "AMAZON_ACCESS_KEY",
                "AMAZON_SECRET_KEY",
                "AMAZON_PARTNER_TAG",
            )
        ):
            available.append("amazon")
        if all(
            self._credential(key)
            for key in ("FLIPKART_AFFILIATE_ID", "FLIPKART_AFFILIATE_TOKEN")
        ):
            available.append("flipkart")
        return available

    def is_connected(self) -> bool:
        return bool(self.providers())

    def disconnect(self) -> None:
        from openjarvis.core.credentials import delete_credential

        for key in (
            "AMAZON_ACCESS_KEY",
            "AMAZON_SECRET_KEY",
            "AMAZON_PARTNER_TAG",
            "FLIPKART_AFFILIATE_ID",
            "FLIPKART_AFFILIATE_TOKEN",
        ):
            try:
                delete_credential("shopping", key)
            except (OSError, ValueError):
                pass
        self._credentials.clear()

    # -- Amazon ------------------------------------------------------------

    def _amazon_search(self, query: str, max_results: int) -> List[Document]:
        access_key = self._credential("AMAZON_ACCESS_KEY")
        secret_key = self._credential("AMAZON_SECRET_KEY")
        partner_tag = self._credential("AMAZON_PARTNER_TAG")
        payload = {
            "Keywords": query,
            "Resources": _AMAZON_RESOURCES,
            "PartnerTag": partner_tag,
            "PartnerType": "Associates",
            "Marketplace": _AMAZON_MARKETPLACE,
            "SearchIndex": "All",
            "ItemCount": max_results,
        }
        headers, body = _amazon_headers(
            access_key,
            secret_key,
            payload,
            target=(
                "com.amazon.paapi5.v1.ProductAdvertisingAPIv1.SearchItems"
            ),
            path="/paapi5/searchitems",
        )
        data = _shopping_request(
            "POST",
            f"https://{_AMAZON_HOST}/paapi5/searchitems",
            headers=headers,
            content=body,
        )
        items = (data.get("SearchResult") or {}).get("Items") or []
        return [
            _amazon_product(item)
            for item in items
            if isinstance(item, dict) and item.get("ASIN")
        ][:max_results]

    def _amazon_product(self, item_id: str) -> Document:
        access_key = self._credential("AMAZON_ACCESS_KEY")
        secret_key = self._credential("AMAZON_SECRET_KEY")
        partner_tag = self._credential("AMAZON_PARTNER_TAG")
        payload = {
            "ItemIds": [item_id],
            "Resources": _AMAZON_RESOURCES,
            "PartnerTag": partner_tag,
            "PartnerType": "Associates",
            "Marketplace": _AMAZON_MARKETPLACE,
        }
        headers, body = _amazon_headers(
            access_key,
            secret_key,
            payload,
            target="com.amazon.paapi5.v1.ProductAdvertisingAPIv1.GetItems",
            path="/paapi5/getitems",
        )
        data = _shopping_request(
            "POST",
            f"https://{_AMAZON_HOST}/paapi5/getitems",
            headers=headers,
            content=body,
        )
        items = (data.get("ItemsResult") or {}).get("Items") or []
        for item in items:
            if isinstance(item, dict) and item.get("ASIN"):
                return _amazon_product(item)
        raise ValueError(f"Amazon returned no item for {item_id}")

    # -- Flipkart ----------------------------------------------------------

    def _flipkart_search(self, query: str, max_results: int) -> List[Document]:
        headers = {
            "Fk-Affiliate-Id": self._credential("FLIPKART_AFFILIATE_ID"),
            "Fk-Affiliate-Token": self._credential("FLIPKART_AFFILIATE_TOKEN"),
            "Accept": "application/json",
        }
        data = _shopping_request(
            "GET",
            f"{_FLIPKART_BASE}/affiliate/1.0/search.json",
            headers=headers,
            params={"query": query, "resultCount": max_results},
        )
        products = data.get("products") if isinstance(data, dict) else None
        return [
            _flipkart_product(product)
            for product in (products or [])
            if isinstance(product, dict)
        ][:max_results]

    def _flipkart_product(self, item_id: str) -> Document:
        headers = {
            "Fk-Affiliate-Id": self._credential("FLIPKART_AFFILIATE_ID"),
            "Fk-Affiliate-Token": self._credential("FLIPKART_AFFILIATE_TOKEN"),
            "Accept": "application/json",
        }
        data = _shopping_request(
            "GET",
            f"{_FLIPKART_BASE}/affiliate/1.0/product.json",
            headers=headers,
            params={"id": item_id},
        )
        product = data.get("productBaseInfoV1") if isinstance(data, dict) else None
        if not isinstance(product, dict):
            raise ValueError(f"Flipkart returned no product for {item_id}")
        return _flipkart_product({"productBaseInfoV1": product})

    # -- public API --------------------------------------------------------

    def search(
        self, provider: str, query: str, *, max_results: int = 10
    ) -> List[Document]:
        """Search one provider's catalogue."""
        if provider not in self.providers():
            raise ValueError(f"{provider} is not configured")
        if provider == "amazon":
            return self._amazon_search(query, max_results)
        return self._flipkart_search(query, max_results)

    def product(self, provider: str, item_id: str) -> Document:
        """Read one product from one provider's catalogue."""
        if provider not in self.providers():
            raise ValueError(f"{provider} is not configured")
        if provider == "amazon":
            return self._amazon_product(item_id)
        return self._flipkart_product(item_id)

    # -- connector protocol ------------------------------------------------

    def sync(
        self, *, since: Optional[datetime] = None, cursor: Optional[str] = None
    ) -> Iterator[Document]:
        """Shopping is queried on demand; there is nothing to bulk-sync."""
        self._status = SyncStatus(state="complete", last_sync=datetime.now())
        return iter(())

    def sync_status(self) -> SyncStatus:
        return self._status


__all__ = [
    "PROVIDERS",
    "ShoppingConnector",
]
