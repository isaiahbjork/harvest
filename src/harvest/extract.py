"""Helpers parsers use, in the order to reach for them: JSON-LD, then JSON the page embeds, then selectors."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode as Node

from .page import Page

_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "C$": "CAD", "A$": "AUD", "US$": "USD"}
_NUMBER = re.compile(r"\d[\d.,\s]*")
_DOT_DECIMAL = {"USD", "GBP", "CAD", "AUD", "JPY", "CNY", "INR", "MXN"}  # "." is the decimal mark

# Phrases are tried longest first, so "not in stock" wins over "in stock".
_AVAILABILITY = {
    "not in stock": "out_of_stock",
    "not available": "out_of_stock",
    "unavailable": "out_of_stock",
    "no longer available": "discontinued",
    "instock": "in_stock",
    "in stock": "in_stock",
    "limitedavailability": "in_stock",
    "onlineonly": "in_stock",
    "outofstock": "out_of_stock",
    "out of stock": "out_of_stock",
    "soldout": "out_of_stock",
    "sold out": "out_of_stock",
    "preorder": "preorder",
    "pre-order": "preorder",
    "presale": "preorder",
    "backorder": "backorder",
    "discontinued": "discontinued",
}


# JSON-LD ----------------------------------------------------------------------------------------------------


def json_ld(page: Page) -> list[dict[str, Any]]:
    """Every JSON-LD object on the page, with @graph and top-level arrays flattened. Invalid blocks are skipped."""
    out: list[dict[str, Any]] = []
    for node in page.tree.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.text(deep=True) or "")
        except json.JSONDecodeError:
            continue
        stack = data if isinstance(data, list) else [data]
        for item in stack:
            if isinstance(item, dict):
                out.extend(g for g in item.get("@graph", []) if isinstance(g, dict))
                if "@graph" not in item:
                    out.append(item)
    return out


def ld_of_type(page: Page, type_: str) -> list[dict[str, Any]]:
    def is_type(obj: dict[str, Any]) -> bool:
        t = obj.get("@type")
        return t == type_ or (isinstance(t, list) and type_ in t)

    return [obj for obj in json_ld(page) if is_type(obj)]


def first_offer(product: dict[str, Any]) -> dict[str, Any]:
    """The first Offer of a schema.org Product (offers may be one object or a list)."""
    offers = product.get("offers")
    if isinstance(offers, list):
        offers = offers[0] if offers else None
    return offers if isinstance(offers, dict) else {}


def name_of(value: Any) -> str | None:
    """schema.org lets brand be a string or {"@type": "Brand", "name": ...}."""
    if isinstance(value, dict):
        value = value.get("name")
    return value if isinstance(value, str) and value.strip() else None


# embedded JSON ----------------------------------------------------------------------------------------------


def script_json(page: Page, css: str) -> Any:
    """JSON inside a script tag, e.g. script#__NEXT_DATA__. None if absent or invalid."""
    node = page.tree.css_first(css)
    if node is None:
        return None
    try:
        return json.loads(node.text(deep=True) or "")
    except json.JSONDecodeError:
        return None


def assigned_json(page: Page, variable: str) -> Any:
    """JSON assigned in a script: window.__STATE__ = {...};"""
    m = re.search(rf"{re.escape(variable)}\s*=\s*", page.text)
    if m is None:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(page.text, m.end())
    except json.JSONDecodeError:
        return None
    return value


# selectors --------------------------------------------------------------------------------------------------


def text(root: HTMLParser | Node, css: str) -> str | None:
    node = root.css_first(css)
    if node is None:
        return None
    value = " ".join(node.text(deep=True, separator=" ").split())
    return value or None


def attr(root: HTMLParser | Node, css: str, name: str) -> str | None:
    node = root.css_first(css)
    value = node.attributes.get(name) if node is not None else None
    return value.strip() if value else None


# values -----------------------------------------------------------------------------------------------------


def money(raw: str | None, default_currency: str | None = None) -> tuple[Decimal | None, str | None]:
    """'$1,234.50' -> (1234.50, 'USD'); '1.234,50 €' -> (1234.50, 'EUR'); '$1.234' -> (1.234, 'USD');
    'Call for price' -> (None, None)."""
    if not raw:
        return None, None
    raw = raw.strip()
    currency = next((code for sym, code in sorted(_SYMBOLS.items(), key=lambda kv: -len(kv[0])) if sym in raw), None)
    code = re.search(r"\b([A-Z]{3})\b", raw)
    if code:
        currency = code.group(1)
    m = _NUMBER.search(raw)
    if m is None:
        return None, None
    number = re.sub(r"\s", "", m.group(0)).rstrip(".,")
    if "," in number and "." in number:
        decimal_sep = "," if number.rfind(",") > number.rfind(".") else "."
    elif "," in number:
        decimal_sep = "," if len(number.rsplit(",", 1)[1]) in (1, 2) else ""
    elif "." in number:
        # "1.234" is 1234 in Germany and 1.234 in the US: the currency decides.
        dot_decimal = (currency or default_currency) in _DOT_DECIMAL
        decimal_sep = "." if dot_decimal or len(number.rsplit(".", 1)[1]) != 3 else ""
    else:
        decimal_sep = ""
    thousands = {",", "."} - {decimal_sep}
    for sep in thousands:
        number = number.replace(sep, "")
    if decimal_sep == ",":
        number = number.replace(",", ".")
    try:
        return Decimal(number), currency or default_currency
    except InvalidOperation:
        return None, None


def availability(raw: str | None) -> str | None:
    """schema.org URLs ('https://schema.org/InStock') and common phrases ('Sold out')."""
    if not raw:
        return None
    key = raw.strip().rsplit("/", 1)[-1].lower()
    if key in _AVAILABILITY:
        return _AVAILABILITY[key]
    for phrase in sorted(_AVAILABILITY, key=len, reverse=True):
        if phrase in key:
            return _AVAILABILITY[phrase]
    return None
