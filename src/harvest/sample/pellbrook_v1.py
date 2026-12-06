"""The Pellbrook parser as it was before Pellbrook's Nov 27 redesign (PARSER_VERSION 1).

The sample's fourteen nights run with this parser, because it is the one that was in place. The fixed one,
sources/pellbrook.py, is what `harvest reparse` runs afterwards. `git diff --no-index` between the two files
is the whole fix.
"""

from harvest.extract import attr, availability, money, text
from harvest.page import Page

PARSER_VERSION = 1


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
