"""Pellbrook Fasteners: plain HTML. Category pages list parts; each part has its own page with a spec table."""

# This is sources/pellbrook.py as it was before Pellbrook's Nov 27 redesign, kept so the sample can run the
# module that was in place those nights (see harvest/sample/run.py).

import re

from harvest.extract import attr, availability, money, text
from harvest.page import Page

NAME = "pellbrook"
HOSTS = {"pellbrook.test"}
SEEDS = ["https://pellbrook.test/catalog/"]
PARSER_VERSION = 1

ITEM = re.compile(r"^https://pellbrook\.test/p/[\w-]+$")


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
    price, currency = money(text(t, "p.price"))
    yield {
        "sku": spec.get("Part number"),
        "name": text(t, "h1"),
        "brand": "Pellbrook",
        "category": crumbs[-1] if len(crumbs) >= 3 else None,
        "price": price,
        "currency": currency,
        "availability": availability(text(t, "p.stock")),
        "image": f"https://pellbrook.test{image}" if image and image.startswith("/") else image,
    }
