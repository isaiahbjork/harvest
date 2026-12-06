# Drafted by claude-sonnet-5-5 with `harvest assist signal_loss --night 2026-12-06` on 2026-12-06T19:13:40+00:00.
# Not installed. Read it, run `harvest reparse signal_loss --since 2026-12-06 --module examples/assist/signal_loss-2026-12-06/signal_loss.py`, add a test, then move it to sources/.
"""Signal Loss: a streetwear storefront on GitHub Pages. Product data comes from the Product JSON-LD block;
the buy-box markup and the data-pdp attributes are the fallback."""

import re
from urllib.parse import urljoin

from harvest.extract import attr, availability, first_offer, ld_of_type, money, name_of, text
from harvest.page import Page

NAME = "signal_loss"
HOSTS = {"isaiahbjork.github.io"}
SEEDS = ["https://isaiahbjork.github.io/signal-loss/shop.html"]
PARSER_VERSION = 1

ITEM = re.compile(r"^https://isaiahbjork\.github\.io/signal-loss/products/[\w-]+\.html$")


def is_item(url: str) -> bool:
    return bool(ITEM.match(url))


def links(page: Page):
    if is_item(page.url):
        return
    for a in page.tree.css("a[href]"):
        href = a.attributes.get("href") or ""
        if "/signal-loss/products/" in href and href.endswith(".html"):
            yield href


def _first_str(value):
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("url")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def parse(page: Page):
    if not is_item(page.url):
        return []

    product = {}
    for p in ld_of_type(page, "Product"):
        product = p
        break
    offer = first_offer(product) if product else {}
    offer = offer or {}

    # name
    name = name_of(product.get("name")) if product else None
    if not name:
        name = text(page.tree, "h1.buy__title") or attr(page.tree, "[data-pdp]", "data-title")
    if not name:
        return []

    # sku
    sku = product.get("sku") if product else None
    sku = str(sku).strip() if sku not in (None, "") else None
    if not sku:
        raw = text(page.tree, ".buy__sku")
        if raw:
            sku = raw.split("·")[0].strip() or None
    if not sku:
        return []

    # price and currency
    price = offer.get("price")
    currency = offer.get("priceCurrency")
    if price in (None, ""):
        price, cur = money(text(page.tree, ".buy__price"))
        currency = currency or cur
        if price is None:
            price, cur = money(attr(page.tree, "[data-pdp]", "data-price"))
            currency = currency or cur
    if isinstance(currency, str):
        currency = currency.strip().upper() or None
    if price in (None, "") or currency is None:
        price = None
        currency = currency if price is not None else currency
    if price is None:
        currency = currency  # a lone currency is harmless

    # image
    image = _first_str(product.get("image")) if product else None
    if not image:
        rel = attr(page.tree, "[data-pdp]", "data-img")
        image = urljoin(page.url, rel) if rel else None

    return [
        {
            "sku": sku,
            "name": name,
            "url": page.url,
            "brand": name_of(product.get("brand")) if product else None,
            "category": None,
            "price": price,
            "currency": currency,
            "availability": availability(offer.get("availability")),
            "image": image,
        }
    ]
