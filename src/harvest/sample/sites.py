"""The three sample sites, served in-process through an httpx transport (and over HTTP by `harvest sample-sites`).

- pellbrook.test   plain HTML: category pages, product pages, a spec table. ETag / If-None-Match.
- quarrystone.test product pages with JSON-LD, found through sitemap.xml. Last-Modified / If-Modified-Since.
- ferrowind.test   a JavaScript app: /parts is an empty shell that loads /api/v1/parts. ETag.
"""

from __future__ import annotations

import hashlib
import html
import json
import random
from datetime import UTC, date, datetime, time
from email.utils import format_datetime, parsedate_to_datetime

import httpx

from ..politeness import VirtualClock
from .world import (
    MAINTENANCE,
    REDESIGN_ALL,
    REDESIGN_FIRST,
    REDESIGN_START,
    ROBOTS_CHANGE,
    Part,
    catalog,
)

HOSTS = ("pellbrook.test", "quarrystone.test", "ferrowind.test")
PER_PAGE = 24
API_PAGE = 50

CSS = """body{font:15px/1.5 system-ui,sans-serif;margin:0;color:#1d232a;background:#f6f5f1}
header{background:#1d3b53;color:#fff;padding:14px 32px;font-weight:600}header a{color:#fff;text-decoration:none}
main{max-width:960px;margin:0 auto;padding:24px 32px}a{color:#1d5b8c}table{border-collapse:collapse}
td,th{padding:6px 12px;border-bottom:1px solid #ddd;text-align:left}.crumbs,.breadcrumb{font-size:13px;color:#666}
.price{font-size:22px;font-weight:700}.stock{font-weight:600}.in-stock{color:#2e7d32}.out-of-stock{color:#b3261e}
.buy-box{border:1px solid #d6d2c4;background:#fff;padding:16px 20px;border-radius:8px;display:inline-block}
.buy-box__price{font-size:26px;font-weight:800}.badge{margin-left:12px;padding:3px 9px;border-radius:99px;
font-size:12px;font-weight:700;background:#e8f2e8}.badge--out{background:#f9e2e0}.badge--back{background:#fff1d6}
ol.breadcrumb{list-style:none;padding:0;display:flex;gap:6px}ol.breadcrumb li+li:before{content:"/ "}"""

STOCK_TEXT = {
    "in_stock": "In stock",
    "out_of_stock": "Out of stock",
    "backorder": "Backordered",
    "preorder": "Preorder",
}
BADGE = {
    "in_stock": ("ok", "Ships today"),
    "out_of_stock": ("out", "Out of stock"),
    "backorder": ("back", "Backordered: ships in 3 weeks"),
    "preorder": ("back", "Preorder"),
}
SCHEMA_AVAIL = {
    "in_stock": "https://schema.org/InStock",
    "out_of_stock": "https://schema.org/OutOfStock",
    "backorder": "https://schema.org/BackOrder",
    "preorder": "https://schema.org/PreOrder",
}


def _page(title: str, brand: str, body: str) -> str:
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)} | {brand}</title>'
        f'<meta name="viewport" content="width=device-width,initial-scale=1"><style>{CSS}</style></head>'
        f'<body><header><a href="/">{brand}</a></header><main>{body}</main></body></html>'
    )


def _slug(sku: str) -> str:
    return sku.lower()


class SampleSites:
    """httpx transport handler for one night of the sample. Every response takes a little virtual time."""

    def __init__(self, night: date, clock: VirtualClock | None = None) -> None:
        self.night = night
        self.clock = clock
        self.requests: dict[str, int] = {h: 0 for h in HOSTS}
        self._rng = random.Random(f"latency:{night}")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host not in HOSTS:
            return httpx.Response(404, text="unknown host")
        self.requests[host] += 1
        if self.clock is not None:
            self.clock.advance(self._rng.uniform(0.08, 0.45))
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text=self.robots(host), headers={"content-type": "text/plain"})
        if host == "pellbrook.test" and self.night == MAINTENANCE and self.requests[host] >= 60:
            body = _page("Down for maintenance", "Pellbrook Fasteners", "<h1>Back shortly</h1>")
            return httpx.Response(503, text=body, headers={"retry-after": "120", "content-type": "text/html"})
        handler = {"pellbrook.test": self.pellbrook, "quarrystone.test": self.quarrystone}.get(host, self.ferrowind)
        return handler(request)

    # robots.txt ---------------------------------------------------------------------------------------------

    def robots(self, host: str) -> str:
        if host == "pellbrook.test":
            return "User-agent: *\nDisallow: /cart\nDisallow: /account/\n"
        if host == "quarrystone.test":
            extra = "Disallow: /search\nCrawl-delay: 5\n" if self.night >= ROBOTS_CHANGE else ""
            return f"User-agent: *\nDisallow: /cart\n{extra}\nSitemap: https://quarrystone.test/sitemap.xml\n"
        return "User-agent: *\nDisallow: /account/\n"

    # pellbrook.test: plain HTML, ETag ---------------------------------------------------------------------

    def pellbrook(self, request: httpx.Request) -> httpx.Response:
        parts = catalog("pellbrook", self.night)
        brand = "Pellbrook Fasteners"
        path = request.url.path
        cats: dict[str, list[Part]] = {}
        for p in parts:
            cats.setdefault(p.slug, []).append(p)
        if path in ("/", "/catalog/"):
            items = "".join(
                f'<li><a href="/catalog/{slug}/">{html.escape(ps[0].category)}</a> ({len(ps)})</li>'
                for slug, ps in cats.items()
            )
            return self._etag(request, _page("Catalog", brand, f"<h1>Catalog</h1><ul>{items}</ul>"))
        if path.startswith("/catalog/"):
            slug = path.strip("/").split("/")[-1]
            if slug not in cats:
                return httpx.Response(404, text="not found")
            n = int(request.url.params.get("page", "1"))
            ps = cats[slug]
            pages = (len(ps) + PER_PAGE - 1) // PER_PAGE
            if not 1 <= n <= pages:
                return httpx.Response(404, text="not found")
            rows = "".join(
                f'<tr><td><a href="/p/{_slug(p.sku)}">{p.sku}</a></td><td>{html.escape(p.name)}</td>'
                f"<td>${p.price}</td></tr>"
                for p in ps[(n - 1) * PER_PAGE : n * PER_PAGE]
            )
            nav = f'<a rel="next" href="?page={n + 1}">Next page</a>' if n < pages else ""
            crumbs = '<nav class="crumbs"><a href="/">Home</a> / <a href="/catalog/">Catalog</a></nav>'
            body = f"{crumbs}<h1>{html.escape(ps[0].category)}</h1><table>{rows}</table>{nav}"
            return self._etag(request, _page(ps[0].category, brand, body))
        if path.startswith("/p/"):
            part = next((p for p in parts if _slug(p.sku) == path[3:]), None)
            if part is None:
                return httpx.Response(404, text="not found")
            new_buy_box = self.night >= REDESIGN_ALL or (self.night >= REDESIGN_START and part.slug in REDESIGN_FIRST)
            return self._etag(request, _page(part.name, brand, self._pellbrook_product(part, new_buy_box)))
        return httpx.Response(404, text="not found")

    def _pellbrook_product(self, p: Part, new_buy_box: bool) -> str:
        crumbs = (
            f'<nav class="crumbs"><a href="/">Home</a> / <a href="/catalog/">Catalog</a> / '
            f'<a href="/catalog/{p.slug}/">{html.escape(p.category)}</a></nav>'
        )
        specs = "".join(f"<tr><th>{k}</th><td>{html.escape(v)}</td></tr>" for k, v in p.specs)
        table = f'<table class="specs"><tr><th>Part number</th><td>{p.sku}</td></tr>{specs}</table>'
        if new_buy_box:
            kind, label = BADGE[p.availability]
            buy = (
                f'<div class="buy-box" data-sku="{p.sku}"><span class="buy-box__price" data-price="{p.price}" '
                f'data-currency="USD">${p.price}</span> <span class="buy-box__unit">/ {p.unit}</span>'
                f'<span class="badge badge--{kind}">{label}</span></div>'
            )
        else:
            cls = p.availability.replace("_", "-")
            buy = (
                f'<p class="price">${p.price} <span class="per">per {p.unit}</span></p>'
                f'<p class="stock {cls}">{STOCK_TEXT[p.availability]}</p>'
            )
        return (
            f'{crumbs}<h1 class="product-title">{html.escape(p.name)}</h1>'
            f'<img class="product-photo" src="{p.image}" alt="" width="240" height="240">{table}{buy}'
        )

    # quarrystone.test: JSON-LD + sitemap, Last-Modified -------------------------------------------------------

    def quarrystone(self, request: httpx.Request) -> httpx.Response:
        parts = catalog("quarrystone", self.night)
        path = request.url.path
        if path == "/sitemap.xml":
            urls = "".join(
                f"<url><loc>https://quarrystone.test/valves/{_slug(p.sku)}</loc>"
                f"<lastmod>{p.updated.isoformat()}</lastmod></url>"
                for p in parts
            )
            xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
            latest = max(p.updated for p in parts)
            return self._last_modified(request, xml, latest, "application/xml")
        if path.startswith("/valves/"):
            part = next((p for p in parts if _slug(p.sku) == path[8:]), None)
            if part is None:
                return httpx.Response(404, text="not found")
            return self._last_modified(request, self._quarrystone_product(part), part.updated, "text/html")
        return httpx.Response(404, text="not found")

    def _quarrystone_product(self, p: Part) -> str:
        url = f"https://quarrystone.test/valves/{_slug(p.sku)}"
        ld = {
            "@context": "https://schema.org",
            "@graph": [
                {
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {"@type": "ListItem", "position": 1, "name": "Valves", "item": "https://quarrystone.test/"},
                        {"@type": "ListItem", "position": 2, "name": p.category},
                    ],
                },
                {
                    "@type": "Product",
                    "sku": p.sku,
                    "name": p.name,
                    "brand": {"@type": "Brand", "name": "Quarrystone"},
                    "category": p.category,
                    "image": f"https://quarrystone.test{p.image}",
                    "offers": {
                        "@type": "Offer",
                        "url": url,
                        "price": str(p.price),
                        "priceCurrency": "USD",
                        "availability": SCHEMA_AVAIL[p.availability],
                    },
                },
            ],
        }
        specs = "".join(f"<li>{k}: {html.escape(v)}</li>" for k, v in p.specs)
        body = (
            f'<script type="application/ld+json">{json.dumps(ld)}</script>'
            f"<h1>{html.escape(p.name)}</h1><p>{p.category}</p><ul>{specs}</ul>"
            f"<p><strong>${p.price}</strong> · {STOCK_TEXT[p.availability]}</p>"
        )
        return _page(p.name, "Quarrystone Valve Co.", body)

    # ferrowind.test: a JavaScript app over a JSON endpoint, ETag -------------------------------------------

    def ferrowind(self, request: httpx.Request) -> httpx.Response:
        parts = catalog("ferrowind", self.night)
        path = request.url.path
        if path in ("/", "/parts"):
            shell = (
                '<div id="app">Loading parts...</div><script src="/static/parts.js" defer></script>'
                "<noscript>This catalog needs JavaScript.</noscript>"
            )
            return self._etag(request, _page("Parts", "Ferrowind Bearings", shell))
        if path == "/static/parts.js":
            js = (
                "async function load(page){const r=await fetch(`/api/v1/parts?page=${page}`);return r.json()}\n"
                "load(1).then(d=>{document.getElementById('app').innerHTML=d.items.map(p=>"
                "`<div class=part>${p.part_number} ${p.title} ${p.list_price.amount}</div>`).join('')})\n"
            )
            return self._etag(request, js, "application/javascript")
        if path == "/api/v1/parts":
            n = int(request.url.params.get("page", "1"))
            pages = (len(parts) + API_PAGE - 1) // API_PAGE
            if not 1 <= n <= pages:
                return httpx.Response(404, json={"error": "no such page"})
            items = [
                {
                    "part_number": p.sku,
                    "title": p.name,
                    "family": p.category,
                    "list_price": {"amount": str(p.price), "currency": "USD"},
                    "stock": {"status": p.availability, "warehouse": "Dayton, OH"},
                    "img": p.image,
                }
                for p in parts[(n - 1) * API_PAGE : n * API_PAGE]
            ]
            nxt = f"/api/v1/parts?page={n + 1}" if n < pages else None
            payload = {"page": n, "pages": pages, "total": len(parts), "next": nxt, "items": items}
            return self._etag(request, json.dumps(payload, separators=(",", ":")), "application/json")
        return httpx.Response(404, text="not found")

    # conditional responses ----------------------------------------------------------------------------------

    def _etag(self, request: httpx.Request, body: str, ctype: str = "text/html") -> httpx.Response:
        tag = '"' + hashlib.sha1(body.encode()).hexdigest()[:16] + '"'
        headers = {"etag": tag, "content-type": f"{ctype}; charset=utf-8", "cache-control": "max-age=300"}
        if request.headers.get("if-none-match") == tag:
            return httpx.Response(304, headers=headers)
        return httpx.Response(200, text=body, headers=headers)

    def _last_modified(self, request: httpx.Request, body: str, changed: date, ctype: str) -> httpx.Response:
        stamp = datetime.combine(changed, time(1, 30), tzinfo=UTC)
        headers = {"last-modified": format_datetime(stamp, usegmt=True), "content-type": f"{ctype}; charset=utf-8"}
        since = request.headers.get("if-modified-since")
        if since:
            try:
                if parsedate_to_datetime(since) >= stamp:
                    return httpx.Response(304, headers=headers)
            except (TypeError, ValueError):
                pass
        return httpx.Response(200, text=body, headers=headers)
