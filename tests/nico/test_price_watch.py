"""Tests for the wishlist, price history and cart preparation."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from openjarvis.connectors._stubs import Document
from openjarvis.nico.price_watch import PriceWatch, PriceWatchError
from openjarvis.security.permission_gateway import ActionRequest, classify_risk
from openjarvis.tools.shopping import shopping_tools


class FakeShopping:
    def __init__(self, prices=None) -> None:
        self.prices = dict(prices or {"B0TEST": 1999.0})
        self.calls = 0

    def product(self, item_id, *, provider=""):
        self.calls += 1
        if item_id not in self.prices:
            raise ValueError("unknown product")
        price = self.prices[item_id]
        return Document(
            doc_id=f"shopping:{item_id}",
            source="shopping",
            doc_type="product",
            content=f"price: {price}",
            title="Noise cancelling headphones",
            author="",
            timestamp=datetime(2026, 6, 1, tzinfo=timezone.utc),
            url=f"https://example.test/product/{item_id}",
            metadata={
                "price": price,
                "currency": "INR",
                "provider": provider or "amazon",
            },
        )


def _watch(tmp_path, prices=None):
    fake = FakeShopping(prices)
    return PriceWatch(tmp_path / "watch.json", shopping=fake), fake


def test_add_records_real_price_and_history(tmp_path):
    watch, _ = _watch(tmp_path)
    entry = watch.add("B0TEST", target_price=1500)
    assert entry["last_price"] == 1999.0
    assert entry["lowest_price"] == 1999.0
    assert entry["target_met"] is False
    assert len(json.loads((tmp_path / "watch.json").read_text())["items"]) == 1
    assert [item["item_id"] for item in watch.list()] == ["B0TEST"]


def test_missing_price_is_refused(tmp_path):
    watch, _ = _watch(tmp_path)
    with pytest.raises(PriceWatchError, match="Could not read"):
        watch.add("MISSING")


def test_catalogue_entry_without_a_price_is_refused(tmp_path):
    fake = FakeShopping()
    original = fake.product

    def product_without_price(item_id, *, provider=""):
        document = original(item_id, provider=provider)
        document.metadata.pop("price", None)
        return document

    fake.product = product_without_price
    watch = PriceWatch(tmp_path / "watch.json", shopping=fake)
    with pytest.raises(PriceWatchError, match="no price"):
        watch.add("B0TEST")


def test_check_reports_drops_and_targets(tmp_path):
    watch, fake = _watch(tmp_path)
    watch.add("B0TEST", target_price=1500)
    fake.prices["B0TEST"] = 1400.0
    report = watch.check()
    assert report["checked"] == 1
    assert report["items"][0]["previous_price"] == 1999.0
    assert report["items"][0]["target_met"] is True
    assert report["drops"][0]["item_id"] == "B0TEST"


def test_paused_items_are_skipped(tmp_path):
    watch, fake = _watch(tmp_path)
    watch.add("B0TEST")
    watch.set_status("B0TEST", "paused")
    assert watch.check()["checked"] == 0
    with pytest.raises(PriceWatchError):
        watch.set_status("B0TEST", "ignored")


def test_remove_and_unknown_items(tmp_path):
    watch, _ = _watch(tmp_path)
    watch.add("B0TEST")
    assert watch.remove("B0TEST")["removed"]
    with pytest.raises(PriceWatchError, match="not on the wishlist"):
        watch.remove("B0TEST")


def test_cart_plan_never_orders_and_reports_totals(tmp_path):
    watch, _ = _watch(tmp_path)
    watch.add("B0TEST")
    plan = watch.plan_cart(quantity=2)
    assert plan["orders_placed"] is False
    assert plan["requires_user_approval"] is True
    assert plan["estimated_total"] == 3998.0
    assert plan["currency"] == "INR"
    assert plan["items"][0]["url"].startswith("https://example.test/")
    assert any("Stop at the cart review" in step for step in plan["browser_steps"])
    assert "checkout" in plan["limitation"].lower()


def test_cart_plan_marks_missing_urls(tmp_path):
    watch, fake = _watch(tmp_path)
    watch.add("B0TEST")
    payload = json.loads((tmp_path / "watch.json").read_text())
    entry = next(iter(payload["items"].values()))
    entry["url"] = ""
    (tmp_path / "watch.json").write_text(json.dumps(payload))
    plan = watch.plan_cart()
    assert plan["missing_urls"]
    assert plan["items"][0]["url"] is None


def test_tools_are_registered_with_risk_tiers(tmp_path):
    watch, _ = _watch(tmp_path)
    tools = {tool.tool_id: tool for tool in shopping_tools(service=FakeShopping())}
    for name in (
        "shopping_watch_add",
        "shopping_watches",
        "shopping_watch_remove",
        "shopping_watch_check",
        "shopping_cart_plan",
    ):
        assert name in tools
        assert classify_risk(ActionRequest(name, {}, capabilities=())).name in {
            "LOW",
            "READ_ONLY",
        }
    assert tools["shopping_cart_plan"].spec.requires_confirmation is True
