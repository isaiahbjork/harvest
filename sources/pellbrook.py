"""Pellbrook Fasteners: plain HTML. Category pages list parts; each part has its own page with a spec table.

v2 (2026-11-29): reads the new buy box Pellbrook rolled out from Nov 27 (price in data-price, stock as a
badge), and still reads the old layout, so a reparse of older nights changes nothing.
"""

import re

from harvest.extract import attr, availability, money, text
from harvest.page import Page

NAME = "pellbrook"
HOSTS = {"pellbrook.test"}
SEEDS = ["https://pellbrook.test/catalog/"]
PARSER_VERSION = 2

ITEM = re.compile(r"^https://pellbrook\.test/p/[\w-]+$")
BADGES = {"badge--ok": "in_stock", "badge--out": "out_of_stock", "badge--back": "backorder"}


def is_item(url: str) -> bool:
    return bool(ITEM.match(url))


def links(page: Page):
    if is_item(page.url):
        return
    for a in page.tree.css("main a[href]"):
        href = a.attributes.get("href") or ""
        if href.startswith(("/catalog/", "/p/", "?page=")):
            yield href


def parse(page: Page):
    t = page.tree
    spec = {}
    for row in t.css("table.specs tr"):
        key, value = row.css_first("th"), row.css_first("td")
        if key is not None and value is not None:
            spec[key.text(strip=True)] = value.text(strip=True)
    crumbs = [a.text(strip=True) for a in t.css("nav.crumbs a")]
    image = attr(t, "img.product-photo", "src")

    price_node = t.css_first(".buy-box__price[data-price]")
    if price_node is not None:  # the buy box from Nov 27 on
        price, currency = price_node.attributes.get("data-price"), price_node.attributes.get("data-currency")
        badge = t.css_first(".buy-box .badge")
        classes = (badge.attributes.get("class") or "").split() if badge is not None else []
        stock = next((BADGES[c] for c in classes if c in BADGES), None)
    else:  # the layout before
        price, currency = money(text(t, "p.price"))
        stock = availability(text(t, "p.stock"))

    yield {
        "sku": spec.get("Part number"),
        "name": text(t, "h1"),
        "brand": "Pellbrook",
        "category": crumbs[-1] if len(crumbs) >= 3 else None,
        "price": price,
        "currency": currency,
        "availability": stock,
        "image": f"https://pellbrook.test{image}" if image and image.startswith("/") else image,
    }
