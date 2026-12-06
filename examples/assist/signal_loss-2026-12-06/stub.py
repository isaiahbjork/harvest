"""Signal Loss: a streetwear storefront on GitHub Pages. A new source: the fetch plan is written, the parser
is not. Crawling with this stores every page; `harvest assist` then drafts parse() from the stored pages."""

import re

from harvest.page import Page

NAME = "signal_loss"
HOSTS = {"isaiahbjork.github.io"}
SEEDS = ["https://isaiahbjork.github.io/signal-loss/shop.html"]
PARSER_VERSION = 0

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
    return []  # not written yet
