"""Quarrystone Valve Co.: every product page carries schema.org JSON-LD, and sitemap.xml lists them all.

The sitemap is the whole fetch plan: no category pages, no pagination. The parser reads only JSON-LD.
"""

import re

from harvest.extract import availability, first_offer, ld_of_type, name_of
from harvest.page import Page

NAME = "quarrystone"
HOSTS = {"quarrystone.test"}
SEEDS = ["https://quarrystone.test/sitemap.xml"]
PARSER_VERSION = 1

LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")


def is_item(url: str) -> bool:
    return "/valves/" in url


def links(page: Page):
    if page.url.endswith("sitemap.xml"):
        yield from LOC.findall(page.text)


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
            "image": image[0] if isinstance(image, list) else image,
        }
