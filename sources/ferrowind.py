"""Ferrowind Bearings: /parts is a JavaScript app that renders nothing without a browser.

The app's script (/static/parts.js) loads /api/v1/parts?page=N, so harvest reads that JSON directly:
430 parts in 9 requests, no headless browser. The endpoint is on the same host, and robots.txt allows it.
"""

from harvest.page import Page

NAME = "ferrowind"
HOSTS = {"ferrowind.test"}
SEEDS = ["https://ferrowind.test/api/v1/parts?page=1"]
PARSER_VERSION = 1


def is_item(url: str) -> bool:
    return "/api/v1/parts" in url


def links(page: Page):
    nxt = page.json().get("next")
    if nxt:
        yield nxt


def parse(page: Page):
    for item in page.json().get("items", []):
        price = item.get("list_price") or {}
        img = item.get("img")
        yield {
            "sku": item.get("part_number"),
            "name": item.get("title"),
            "brand": "Ferrowind",
            "category": item.get("family"),
            "price": price.get("amount"),
            "currency": price.get("currency"),
            "availability": (item.get("stock") or {}).get("status"),
            "image": f"https://ferrowind.test{img}" if img else None,
        }
