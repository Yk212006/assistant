"""NICO price watch and cart preparation.

Shopping integrations here are affiliate/catalogue APIs, not checkout APIs. This
module therefore does two honest things:

* it tracks a wishlist locally, recording real catalogue prices over time and
  reporting drops against a target price;
* it prepares a reviewed cart plan with exact product URLs and totals, and stops
  before checkout. NICO never places an order, and any browser-assisted add to
  cart remains a user-approved action through the permission gateway.

Nothing here reads or stores marketplace credentials; the connector owns those.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from openjarvis.nico.shopping import (
    NicoShopping,
    NicoShoppingError,
    ShoppingNotConfiguredError,
)

logger = logging.getLogger("openjarvis.nico.price_watch")

_MAX_ITEMS = 200
_MAX_HISTORY = 120
_ALLOWED_STATUS = frozenset({"watching", "paused"})


class PriceWatchError(RuntimeError):
    """Raised for an invalid watch entry or store."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _store_path(value: Any = None) -> Path:
    if value:
        return Path(str(value)).expanduser()
    default = Path.home() / ".openjarvis" / "nico_price_watch.json"
    return default


class PriceWatch:
    """A small durable wishlist with real price history per item."""

    def __init__(
        self,
        path: Any = None,
        *,
        shopping: Optional[NicoShopping] = None,
    ) -> None:
        self._path = _store_path(path)
        self._shopping = shopping or NicoShopping()

    # -- persistence -------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        if not self._path.exists():
            return {"items": {}}
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PriceWatchError(f"The price watch file is unreadable: {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), dict):
            raise PriceWatchError("The price watch file is malformed.")
        return payload

    def _save(self, payload: Dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(self._path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary.replace(self._path)

    @staticmethod
    def _key(item_id: str, provider: str) -> str:
        return f"{provider}:{item_id}"

    # -- watch list --------------------------------------------------------
    def add(
        self,
        item_id: str,
        *,
        provider: str = "",
        target_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Add one product to the wishlist and record its current price."""
        try:
            document = self._shopping.product(item_id, provider=provider)
        except (NicoShoppingError, ValueError) as exc:
            raise PriceWatchError(
                f"Could not read the product from the catalogue: {exc}"
            ) from exc
        metadata = dict(document.metadata or {})
        price = metadata.get("price")
        if price is None:
            raise PriceWatchError(
                "The catalogue returned no price for this product, so it cannot "
                "be tracked yet."
            )
        provider_name = str(metadata.get("provider") or provider or "unknown")
        payload = self._load()
        items = payload["items"]
        if len(items) >= _MAX_ITEMS and self._key(item_id, provider_name) not in items:
            raise PriceWatchError(f"The wishlist is limited to {_MAX_ITEMS} items.")
        key = self._key(item_id, provider_name)
        entry = items.get(key, {})
        entry.update(
            {
                "item_id": item_id,
                "provider": provider_name,
                "title": document.title,
                "url": document.url,
                "currency": str(metadata.get("currency") or ""),
                "target_price": (
                    float(target_price)
                    if target_price is not None
                    else entry.get("target_price")
                ),
                "status": "watching",
                "added_at": entry.get("added_at") or _now(),
                "updated_at": _now(),
            }
        )
        history = list(entry.get("history") or [])
        history.append({"at": _now(), "price": float(price)})
        entry["history"] = history[-_MAX_HISTORY:]
        entry["last_price"] = float(price)
        entry["lowest_price"] = min(
            float(point["price"]) for point in entry["history"] if "price" in point
        )
        items[key] = entry
        self._save(payload)
        return self._summary(key, entry)

    def list(self) -> List[Dict[str, Any]]:
        payload = self._load()
        return [
            self._summary(key, entry) for key, entry in sorted(payload["items"].items())
        ]

    def remove(self, item_id: str, *, provider: str = "") -> Dict[str, Any]:
        payload = self._load()
        keys = [
            key
            for key in payload["items"]
            if key.endswith(f":{item_id}")
            and (not provider or key.startswith(f"{provider}:"))
        ]
        if not keys:
            raise PriceWatchError("That product is not on the wishlist.")
        for key in keys:
            payload["items"].pop(key, None)
        self._save(payload)
        return {"removed": keys}

    def set_status(self, item_id: str, status: str, *, provider: str = "") -> Any:
        if status not in _ALLOWED_STATUS:
            raise PriceWatchError("Status must be 'watching' or 'paused'.")
        payload = self._load()
        key = self._find(payload, item_id, provider)
        payload["items"][key]["status"] = status
        payload["items"][key]["updated_at"] = _now()
        self._save(payload)
        return self._summary(key, payload["items"][key])

    # -- checks ------------------------------------------------------------
    def check(self, *, only_watching: bool = True) -> Dict[str, Any]:
        """Refresh every watched product and report price movements."""
        payload = self._load()
        updates: List[Dict[str, Any]] = []
        errors: List[str] = []
        changed = False
        for key, entry in sorted(payload["items"].items()):
            if only_watching and entry.get("status", "watching") != "watching":
                continue
            try:
                document = self._shopping.product(
                    str(entry["item_id"]), provider=str(entry.get("provider") or "")
                )
            except (NicoShoppingError, ShoppingNotConfiguredError, ValueError) as exc:
                errors.append(f"{key}: {exc}")
                continue
            metadata = dict(document.metadata or {})
            price = metadata.get("price")
            if price is None:
                errors.append(f"{key}: the catalogue returned no price")
                continue
            previous = entry.get("last_price")
            entry["last_price"] = float(price)
            history = list(entry.get("history") or [])
            history.append({"at": _now(), "price": float(price)})
            entry["history"] = history[-_MAX_HISTORY:]
            entry["lowest_price"] = min(
                float(point["price"]) for point in entry["history"] if "price" in point
            )
            entry["updated_at"] = _now()
            changed = True
            summary = self._summary(key, entry)
            summary["previous_price"] = previous
            summary["changed"] = previous is not None and float(price) != float(
                previous
            )
            updates.append(summary)
        if changed:
            self._save(payload)
        return {
            "checked": len(updates),
            "errors": errors,
            "items": updates,
            "drops": [item for item in updates if item.get("target_met")],
        }

    # -- cart preparation --------------------------------------------------
    def plan_cart(
        self,
        item_ids: Optional[List[str]] = None,
        *,
        provider: str = "",
        quantity: int = 1,
    ) -> Dict[str, Any]:
        """Prepare a reviewed cart without ordering anything.

        Returns the exact product pages, current prices and totals, plus the
        explicit statement that checkout needs the user. When the catalogue has
        no live URL, the plan says so rather than inventing one.
        """
        count = max(1, min(int(quantity), 20))
        payload = self._load()
        selected: List[Dict[str, Any]] = []
        if item_ids:
            for item_id in item_ids:
                key = self._find(payload, str(item_id), provider)
                selected.append((key, payload["items"][key]))
        else:
            selected = [
                (key, entry)
                for key, entry in sorted(payload["items"].items())
                if entry.get("status", "watching") == "watching"
            ]
        if not selected:
            raise PriceWatchError("There is nothing on the wishlist to prepare.")

        lines: List[Dict[str, Any]] = []
        total = 0.0
        currency = ""
        missing_urls: List[str] = []
        for key, entry in selected:
            price = entry.get("last_price")
            url = str(entry.get("url") or "")
            if not url:
                missing_urls.append(key)
            if price is not None:
                total += float(price) * count
                currency = currency or str(entry.get("currency") or "")
            lines.append(
                {
                    "key": key,
                    "title": entry.get("title"),
                    "url": url or None,
                    "unit_price": price,
                    "quantity": count,
                    "line_total": (float(price) * count if price is not None else None),
                }
            )
        steps = [f"Open {line['url']}" for line in lines if line["url"]] + [
            "Add each item to the cart on its product page.",
            "Stop at the cart review. Checkout and payment stay with the user.",
        ]
        return {
            "items": lines,
            "quantity": count,
            "estimated_total": round(total, 2) if total else None,
            "currency": currency,
            "browser_steps": steps,
            "missing_urls": missing_urls,
            "requires_user_approval": True,
            "orders_placed": False,
            "limitation": (
                "Amazon PA-API and the Flipkart affiliate API expose catalogues, "
                "not checkout. NICO prepares and reviews the cart; placing the "
                "order always stays a user action."
            ),
        }

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _find(payload: Mapping[str, Any], item_id: str, provider: str) -> str:
        items = payload.get("items") or {}
        for key in items:
            if key.endswith(f":{item_id}") and (
                not provider or key.startswith(f"{provider}:")
            ):
                return key
        raise PriceWatchError("That product is not on the wishlist.")

    @staticmethod
    def _summary(key: str, entry: Mapping[str, Any]) -> Dict[str, Any]:
        target = entry.get("target_price")
        last = entry.get("last_price")
        target_met = bool(
            target is not None and last is not None and float(last) <= float(target)
        )
        return {
            "key": key,
            "item_id": entry.get("item_id"),
            "provider": entry.get("provider"),
            "title": entry.get("title"),
            "url": entry.get("url"),
            "currency": entry.get("currency"),
            "status": entry.get("status", "watching"),
            "last_price": last,
            "lowest_price": entry.get("lowest_price"),
            "target_price": target,
            "target_met": target_met,
            "updated_at": entry.get("updated_at"),
        }


__all__ = ["PriceWatch", "PriceWatchError"]
