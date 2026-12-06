"""Hearthwood Coffee Roasters: a storefront on GitHub Pages (built by the author of this repo, so crawling
it bothers no one). Collection pages link to product pages; each product page has schema.org JSON-LD.

Two things about this site's real JSON-LD, and how the parser handles them:
- there is no "sku", so the product's handle (the file name in its URL) is the id;
- the offer's "url" is malformed ("hearthwood-coffee../products/..."), so it is ignored; the page URL is kept.
"""

import re

from harvest.extract import availability, first_offer, ld_of_type, name_of
from harvest.page import Page

NAME = "hearthwood"
HOSTS = {"isaiahbjork.github.io"}
SEEDS = ["https://isaiahbjork.github.io/hearthwood-coffee/collections/all.html"]
PARSER_VERSION = 1

ITEM = re.compile(r"^https://isaiahbjork\.github\.io/hearthwood-coffee/products/([\w-]+)\.html$")


def is_item(url: str) -> bool:
    return bool(ITEM.match(url))


def links(page: Page):
    if is_item(page.url):
        return
    for a in page.tree.css("a[href]"):
        href = a.attributes.get("href") or ""
        if "products/" in href and href.endswith(".html"):
            yield href


def parse(page: Page):
    handle = ITEM.match(page.url).group(1)
    for product in ld_of_type(page, "Product"):
        offer = first_offer(product)
        image = product.get("image")
        yield {
            "sku": product.get("sku") or handle,
            "name": product.get("name"),
            "brand": name_of(product.get("brand")),
            "category": product.get("category"),
            "price": offer.get("price"),
            "currency": offer.get("priceCurrency"),
            "availability": availability(offer.get("availability")),
            "image": image[0] if isinstance(image, list) and image else image,
        }
