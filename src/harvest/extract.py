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
_NEGATED = re.compile(r"\b(not|no longer|no)\b[\w\s]*\b(in stock|instock|available)\b")
# ISO 4217 codes in use. A three-letter word that is not one of these ('PER', 'BOX', 'EAN') is not a currency.
_ISO_4217 = """
    AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN
    BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS
    GIP GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW
    KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD
    NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD
    SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VES
    VND VUV WST XAF XCD XOF XPF YER ZAR ZMW ZWL
"""
CURRENCIES = frozenset(_ISO_4217.split())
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
    'Box of 100: $9.99' -> (9.99, 'USD'); 'Call for price' -> (None, None).

    The currency is a symbol or an ISO 4217 code ('PER' and 'BOX' are not). When there is one, the amount is the
    number written next to it, so a pack size elsewhere in the text is not read as the price."""
    if not raw:
        return None, None
    raw = raw.strip()
    found = _currency_mark(raw)
    currency = found[0] if found else None
    m = _amount_near(raw, found[1], found[2]) if found else _NUMBER.search(raw)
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


def _currency_mark(raw: str) -> tuple[str, int, int] | None:
    """(ISO code, start, end) of the first currency code or symbol in `raw`."""
    marks = [(m.group(1), m.start(), m.end()) for m in re.finditer(r"\b([A-Z]{3})\b", raw) if m.group(1) in CURRENCIES]
    for sym, code in sorted(_SYMBOLS.items(), key=lambda kv: -len(kv[0])):
        i = raw.find(sym)
        if i >= 0 and not any(a <= i < b for _, a, b in marks):
            marks.append((code, i, i + len(sym)))
    return min(marks, key=lambda x: x[1]) if marks else None


def _amount_near(raw: str, start: int, end: int) -> re.Match[str] | None:
    """The number right after the currency mark ('$9.99', 'USD 12'), else the one right before it ('9,99 €')."""
    after = _NUMBER.match(raw, end + len(raw[end:]) - len(raw[end:].lstrip()))
    if after:
        return after
    before = list(_NUMBER.finditer(raw[:start]))
    return before[-1] if before and not raw[before[-1].end() : start].strip() else None


def availability(raw: str | None) -> str | None:
    """schema.org URLs ('https://schema.org/InStock') and common phrases ('Sold out')."""
    if not raw:
        return None
    key = raw.strip().rsplit("/", 1)[-1].lower()
    if key in _AVAILABILITY:
        return _AVAILABILITY[key]
    if "discontinued" in key or "no longer available" in key:
        return "discontinued"
    if _NEGATED.search(key):  # "not in stock", "no longer in stock", "not currently available"
        return "out_of_stock"
    for phrase in sorted(_AVAILABILITY, key=len, reverse=True):
        if phrase in key:
            return _AVAILABILITY[phrase]
    return None
