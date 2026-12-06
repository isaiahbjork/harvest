# Writing a source

A source is one Python file in `sources/`: a fetch plan (where to start, which links to follow, which pages are products) and a parser (one stored page in, product rows out). harvest does everything else: robots.txt, pacing, conditional requests, backoff, storage, validation, the report and reparse. This page is the whole procedure.

## 1. Check that you may crawl it

- Read the site's terms. If they forbid automated access, stop here.
- Look for a feed or an API first: a product feed, a sitemap, a public JSON endpoint. It is kinder to the site and breaks less.
- harvest obeys robots.txt (RFC 9309), sends one request at a time per host, and stops for the night on a 401 or 403, or after a 429/503 that keeps coming. It has no proxy rotation, no CAPTCHA solving and no way to log in. A site that needs those is not a site for harvest.
- Set `contact` in `harvest.toml` so a site owner can reach you; it is sent in the User-Agent.

## 2. Find where the data is, in this order

1. **JSON-LD.** `<script type="application/ld+json">` with a schema.org `Product`. Most shop platforms emit it. `ld_of_type(page, "Product")` and `first_offer(product)`.
2. **A sitemap.** `/sitemap.xml` often lists every product page; then the fetch plan is the sitemap and nothing else (see `sources/quarrystone.py`).
3. **JSON the page embeds.** `script#__NEXT_DATA__` (`script_json`) or `window.__STATE__ = {...}` (`assigned_json`).
4. **The JSON endpoint a JavaScript page loads.** If the HTML is an empty shell, open the browser's network tab and find the request that returns the data. Crawl that URL instead, if robots.txt allows it (see `sources/ferrowind.py`: 430 parts in 9 requests, no browser).
5. **CSS selectors** on the HTML (`text`, `attr`, `page.tree.css(...)`), when nothing above exists (see `sources/pellbrook.py`).

A headless browser is not built in. If a page truly renders only in a browser and the site allows it, that is a separate fetcher to add, and the last resort.

## 3. Write the fetch plan

```python
"""Acme Supply: product pages with JSON-LD, listed by category pages."""

import re

from harvest.extract import availability, first_offer, ld_of_type, name_of
from harvest.page import Page

NAME = "acme"                                    # the file name, acme.py
HOSTS = {"www.acme.example"}                     # nothing outside these is fetched
SEEDS = ["https://www.acme.example/catalog/"]    # where each night starts
PARSER_VERSION = 1                               # raise it whenever parse() changes

ITEM = re.compile(r"^https://www\.acme\.example/p/[\w-]+$")


def is_item(url: str) -> bool:
    """Pages that hold products. Only these are parsed and counted in the parse rate."""
    return bool(ITEM.match(url))


def links(page: Page):
    """Links to follow from a page. Relative links are fine; harvest makes them absolute, drops fragments,
    keeps only HOSTS, and fetches each URL once a night."""
    if is_item(page.url):
        return
    for a in page.tree.css("main a[href]"):
        yield a.attributes.get("href") or ""
```

## 4. Crawl once before writing the parser

Start with `def parse(page): return []`, add the source to `sources` in `harvest.toml`, and run `harvest crawl acme`. Every page is stored, the report says parse rate 0%, and you can now write the parser against real stored pages without fetching again. `harvest assist acme --night YYYY-MM-DD` asks Claude for a first draft from those pages (see the README); it writes `drafts/acme.py` and installs nothing.

## 5. Write `parse(page)`

```python
def parse(page: Page):
    for product in ld_of_type(page, "Product"):
        offer = first_offer(product)
        yield {
            "sku": product.get("sku"),
            "name": product.get("name"),
            "brand": name_of(product.get("brand")),
            "category": product.get("category"),
            "price": offer.get("price"),
            "currency": offer.get("priceCurrency"),
            "availability": availability(offer.get("availability")),
            "image": product.get("image"),
        }
```

Rules, because this runs unattended every night:

- **Only the page.** No network, no clock, no randomness, no model calls. Import the standard library, `harvest.extract` and `harvest.page`. A reparse months later must give the same rows from the same bytes.
- **Never invent a value.** If the page does not show it, leave it `None`. An empty field is visible in the report; a guessed one is not.
- **Let the contract judge.** Every row is checked against `harvest/contract.py` before it is stored. A row that fails is dropped with a reason (`PB-1022: price: not a number: 'TBD'`), and the reason shows in the report.
- **Exceptions are fine.** A parser that raises on one page costs that page, not the night; the error is in the report.

| Field | Type | Notes |
|---|---|---|
| `sku` | text, required | The site's part number. If the site has none, a stable id such as the URL's handle. |
| `name` | text, required | |
| `brand`, `category` | text | |
| `price` | decimal, two places | Strings, numbers and `Decimal` are accepted. `money("$1,234.50")` reads displayed prices. |
| `currency` | ISO 4217 code | Required whenever there is a price. |
| `availability` | `in_stock`, `out_of_stock`, `preorder`, `backorder`, `discontinued` | `availability()` maps schema.org URLs and common phrases. |
| `image` | URL | |

The page's URL is added to each row by harvest.

## 6. Test it

Save one or two product pages from the raw store (or the browser) under `tests/pages/`, then:

```python
from decimal import Decimal
from pathlib import Path

from harvest.page import Page
from harvest.source import load, parse_page


def test_acme_reads_a_product_page():
    acme = load("acme", Path("sources"))
    page = Page("https://www.acme.example/p/hx-1022", Path("tests/pages/acme-hx-1022.html").read_bytes())
    result = parse_page(acme, page)
    assert result.outcome == "ok"
    assert result.products[0].price == Decimal("12.40")
```

## 7. When a morning report says something broke

1. Open the example URLs in the alert. They are the pages as stored that night; `harvest history acme SKU` shows the product over time.
2. Fix `parse()`. Keep reading the old layout too, so older nights still parse the same. Raise `PARSER_VERSION`.
3. `harvest reparse acme --since NIGHT --dry-run` shows every cell the fix would change, over the pages already stored.
4. Run it without `--dry-run`. The rows are replaced in one transaction, each changed cell is kept in `reparse_changes`, and the command says how each night's report level changed. `harvest report --night NIGHT` now shows the corrected rows.

Nothing is fetched again. Nights the crawler never fetched (a run that stopped on a 503, say) cannot be re-parsed; the next night picks those pages up.
