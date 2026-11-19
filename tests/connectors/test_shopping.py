"""Offline tests for the Amazon/Flipkart shopping connector."""

from __future__ import annotations

import pytest

from openjarvis.connectors import shopping as module
from openjarvis.connectors.shopping import ShoppingConnector

_CREDS = {
    "AMAZON_ACCESS_KEY": "access",
    "AMAZON_SECRET_KEY": "secret",
    "AMAZON_PARTNER_TAG": "tag-20",
    "FLIPKART_AFFILIATE_ID": "affiliate",
    "FLIPKART_AFFILIATE_TOKEN": "token",
}


def test_amazon_search_shapes_results(monkeypatch) -> None:
    calls = []

    def fake_request(method, url, *, headers, params=None, content=None):
        calls.append((method, url, headers, content))
        return {
            "SearchResult": {
                "Items": [
                    {
                        "ASIN": "B000TEST",
                        "DetailPageURL": "https://amazon.com/dp/B000TEST",
                        "ItemInfo": {
                            "Title": {"DisplayValue": "A lamp"},
                            "ByLineInfo": {
                                "Brand": {"DisplayValue": "Bright Co"}
                            },
                        },
                        "Offers": {
                            "Listings": [
                                {
                                    "Price": {
                                        "Amount": 19.99,
                                        "Currency": "USD",
                                    }
                                }
                            ]
                        },
                    }
                ]
            }
        }

    monkeypatch.setattr(module, "_shopping_request", fake_request)
    connector = ShoppingConnector(credentials=_CREDS)
    documents = connector.search("amazon", "lamp", max_results=3)
    assert documents[0].doc_id == "shopping:amazon:B000TEST"
    assert documents[0].metadata["price"] == 19.99
    assert documents[0].title == "A lamp"
    assert calls[0][0] == "POST"
    assert calls[0][1].endswith("/paapi5/searchitems")
    assert calls[0][2]["authorization"].startswith("AWS4-HMAC-SHA256 ")


def test_flipkart_search_shapes_results(monkeypatch) -> None:
    def fake_request(method, url, *, headers, params=None, content=None):
        assert method == "GET"
        assert params == {"query": "kettle", "resultCount": 2}
        assert headers["Fk-Affiliate-Id"] == "affiliate"
        return {
            "products": [
                {
                    "productBaseInfoV1": {
                        "productId": "ITM1",
                        "title": "Kettle",
                        "productBrand": "Brand",
                        "inStock": False,
                        "maximumRetailPrice": {
                            "amount": 1000,
                            "currency": "INR",
                        },
                        "productUrl": "https://flipkart.com/kettle",
                    }
                }
            ]
        }

    monkeypatch.setattr(module, "_shopping_request", fake_request)
    documents = ShoppingConnector(credentials=_CREDS).search(
        "flipkart", "kettle", max_results=2
    )
    assert documents[0].doc_id == "shopping:flipkart:ITM1"
    assert documents[0].metadata["in_stock"] is False
    assert documents[0].metadata["checkout"] == "manual"


def test_unconfigured_provider_is_refused() -> None:
    connector = ShoppingConnector(
        credentials={
            "AMAZON_ACCESS_KEY": "a",
            "AMAZON_SECRET_KEY": "b",
            "AMAZON_PARTNER_TAG": "c",
        }
    )
    with pytest.raises(ValueError, match="flipkart is not configured"):
        connector.search("flipkart", "kettle")
