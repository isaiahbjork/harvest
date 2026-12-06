from decimal import Decimal

import pytest

from harvest.contract import validate_rows
from harvest.extract import assigned_json, availability, first_offer, json_ld, ld_of_type, money, name_of, script_json
from harvest.page import Page


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$1,234.50", (Decimal("1234.50"), "USD")),
        ("1.234,50 €", (Decimal("1234.50"), "EUR")),
        ("USD 12", (Decimal("12"), "USD")),
        ("£9.99 per box", (Decimal("9.99"), "GBP")),
        ("12,5", (Decimal("12.5"), None)),
        ("1,000", (Decimal("1000"), None)),
        ("$1.234", (Decimal("1.234"), "USD")),
        ("$4.50 PER BOX", (Decimal("4.50"), "USD")),
        ("BOX OF 100 $9.99", (Decimal("9.99"), "USD")),
        ("9,99 €", (Decimal("9.99"), "EUR")),
        ("1.234 €", (Decimal("1234"), "EUR")),
        ("Call for price", (None, None)),
        (None, (None, None)),
    ],
)
def test_money(raw, expected):
    assert money(raw) == expected


def test_availability_from_schema_org_and_phrases():
    assert availability("https://schema.org/InStock") == "in_stock"
    assert availability("http://schema.org/OutOfStock") == "out_of_stock"
    assert availability("Backordered: ships in 3 weeks") == "backorder"
    assert availability("Sold out") == "out_of_stock"
    assert availability("Not in stock") == "out_of_stock"
    assert availability("Currently unavailable") == "out_of_stock"
    assert availability("In stock") == "in_stock"
    assert availability("No longer in stock") == "out_of_stock"
    assert availability("Not currently in stock") == "out_of_stock"
    assert availability("No longer available") == "discontinued"
    assert availability("Ships today") is None  # unknown phrases stay empty rather than guessed


PAGE = Page(
    "https://shop.test/p/1",
    b"""<html><head>
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[
  {"@type":"BreadcrumbList"},
  {"@type":["Product","Thing"],"sku":"A-1","name":"Valve","brand":{"@type":"Brand","name":"Q"},
   "offers":[{"@type":"Offer","price":"4.50","priceCurrency":"USD"}]}]}</script>
<script type="application/ld+json">{ not json </script>
<script id="__NEXT_DATA__" type="application/json">{"props":{"sku":"A-1"}}</script>
<script>window.__STATE__ = {"cart": [1, 2]}; var x = 1;</script>
</head></html>""",
)


def test_json_ld_flattens_graphs_and_skips_broken_blocks():
    assert [o["@type"] for o in json_ld(PAGE)] == ["BreadcrumbList", ["Product", "Thing"]]
    (product,) = ld_of_type(PAGE, "Product")
    assert first_offer(product)["price"] == "4.50"
    assert name_of(product["brand"]) == "Q" and name_of("Q") == "Q" and name_of({}) is None


def test_embedded_json():
    assert script_json(PAGE, "script#__NEXT_DATA__") == {"props": {"sku": "A-1"}}
    assert assigned_json(PAGE, "window.__STATE__") == {"cart": [1, 2]}
    assert assigned_json(PAGE, "window.__MISSING__") is None


def test_contract_rounds_prices_and_explains_bad_rows():
    ok, problems = validate_rows(
        [
            {"sku": "A-1", "name": "Valve", "price": 4.5, "currency": "USD"},
            {"sku": "A-2", "name": "Valve", "price": "TBD", "currency": "USD"},
            {"sku": "A-3", "name": "Valve", "price": "4.00"},
            {"name": "No sku"},
            {"sku": "A-5", "name": "Valve", "availability": "maybe"},
        ],
        "https://shop.test/p",
    )
    assert [p.sku for p in ok] == ["A-1"] and ok[0].price == Decimal("4.50")
    assert problems[0] == "A-2: price: not a number: 'TBD'"
    assert problems[1] == "A-3: price without currency"
    assert problems[2] == "(no sku): sku: Field required"
    assert problems[3].startswith("A-5: availability: Input should be 'in_stock'")
