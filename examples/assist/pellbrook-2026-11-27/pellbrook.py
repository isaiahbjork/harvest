# Drafted by claude-sonnet-5-5 with `harvest assist pellbrook --night 2026-11-27` on 2026-12-06T19:11:47+00:00.
# Not installed. Read it, run `harvest reparse pellbrook --since 2026-11-27 --module examples/assist/pellbrook-2026-11-27/pellbrook.py`, add a test, then move it to sources/.
"""Pellbrook Fasteners: plain HTML. Category pages list parts; each part has its own page with a spec table.

Layouts:
- until 2026-11-26: p.price and p.stock
- from 2026-11-27: div.buy-box with span.buy-box__price[data-price, data-currency] and span.badge
"""

import re
from decimal import Decimal, InvalidOperation

from harvest.extract import attr, availability, money, text
from harvest.page import Page

NAME = "pellbrook"
HOSTS = {"pellbrook.test"}
SEEDS = ["https://pellbrook.test/catalog/"]
PARSER_VERSION = 2

ITEM = re.compile(r"^https://pellbrook\.test/p/[\w-]+$")

# State carried by the badge class in the new layout, expressed as the phrase the old layout showed.
BADGE_STATES = {
    "badge--ok": "In stock",
    "badge--back": "Backordered",
}


def is_item(url: str) -> bool:
    return bool(ITEM.match(url))


def links(page: Page):
    if is_item(page.url):
        return
    for a in page.tree.css("main a[href]"):
        href = a.attributes.get("href") or ""
        if href.startswith(("/catalog/", "/p/", "?page=")):
            yield href


def _buy_box(t):
    """Price, currency, availability from the layout introduced on 2026-11-27."""
    price = currency = stock = None
    node = t.css_first("div.buy-box span.buy-box__price")
    if node is not None:
        raw = (node.attributes.get("data-price") or "").strip()
        if raw:
            try:
                price = Decimal(raw)
            except InvalidOperation:
                price = None
        cur = (node.attributes.get("data-currency") or "").strip().upper()
        currency = cur or None
        if price is None or currency is None:
            shown_price, shown_currency = money(node.text(strip=True))
            if price is None:
                price = shown_price
            if currency is None:
                currency = shown_currency
    badge = t.css_first("div.buy-box .badge")
    if badge is not None:
        classes = (badge.attributes.get("class") or "").split()
        for cls in classes:
            if cls in BADGE_STATES:
                stock = availability(BADGE_STATES[cls])
                break
        else:
            stock = availability(badge.text(strip=True))
    return price, currency, stock


def parse(page: Page):
    t = page.tree
    spec = {}
    for row in t.css("table.specs tr"):
        key, value = row.css_first("th"), row.css_first("td")
        if key is not None and value is not None:
            spec[key.text(strip=True)] = value.text(strip=True)
    crumbs = [a.text(strip=True) for a in t.css("nav.crumbs a")]
    image = attr(t, "img.product-photo", "src")

    price, currency, stock = _buy_box(t)
    if price is None:
        # Layout up to 2026-11-26.
        price, currency = money(text(t, "p.price"))
    if stock is None:
        stock = availability(text(t, "p.stock"))

    sku = spec.get("Part number") or attr(t, "div.buy-box", "data-sku")

    yield {
        "sku": sku,
        "name": text(t, "h1"),
        "brand": "Pellbrook",
        "category": crumbs[-1] if len(crumbs) >= 3 else None,
        "price": price,
        "currency": currency,
        "availability": stock,
        "image": f"https://pellbrook.test{image}" if image and image.startswith("/") else image,
    }
