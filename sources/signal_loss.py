"""Signal Loss: a streetwear drop storefront on GitHub Pages (built by the author of this repo). The shop
page links every product; each product page has schema.org JSON-LD with a SKU and a preorder offer."""

import re

from harvest.extract import availability, first_offer, ld_of_type, name_of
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


def parse(page: Page):
    for product in ld_of_type(page, "Product"):
        offer = first_offer(product)
        image = product.get("image")
        yield {
            "sku": product.get("sku"),
            "name": product.get("name"),
            "brand": name_of(product.get("brand")),
            "category": product.get("category"),
            "price": offer.get("price"),
            "currency": offer.get("priceCurrency"),
            "availability": availability(offer.get("availability")),
            "image": image[0] if isinstance(image, list) and image else image,
        }
