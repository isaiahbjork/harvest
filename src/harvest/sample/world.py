"""Three invented manufacturers' catalogs over fourteen nights, generated from a seed.

The sites in sites.py render this state, and the sample's accuracy check compares harvest's rows with it.
What happens, night by night, is in EVENTS.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from functools import cache

SEED = 20261116
NIGHTS = tuple(date(2026, 11, 16) + timedelta(days=i) for i in range(14))

ROBOTS_CHANGE = date(2026, 11, 19)  # Quarrystone adds Disallow: /search and Crawl-delay: 5
NEW_PARTS = date(2026, 11, 20)  # Ferrowind lists 40 new bearings
MAINTENANCE = date(2026, 11, 23)  # Pellbrook answers 503 (Retry-After: 120) from its 60th request on
REDESIGN_START = date(2026, 11, 27)  # Pellbrook's new buy box, on three categories first
REDESIGN_ALL = date(2026, 11, 28)  # ...then on every product page
REDESIGN_FIRST = ("hex-cap-screws", "lag-screws", "carriage-bolts")

EVENTS = {
    ROBOTS_CHANGE: "Quarrystone's robots.txt adds Disallow: /search and Crawl-delay: 5.",
    NEW_PARTS: "Ferrowind lists 40 new bearings.",
    MAINTENANCE: "Pellbrook goes into maintenance mid-crawl: 503 with Retry-After: 120.",
    REDESIGN_START: "Pellbrook ships a new buy box on three of its seven categories. Price and stock move.",
    REDESIGN_ALL: "Pellbrook's new buy box is on every product page.",
}


@dataclass(frozen=True)
class Part:
    sku: str
    name: str
    category: str  # display name
    slug: str
    price: Decimal
    availability: str  # in_stock | out_of_stock | backorder | preorder
    image: str  # path on the site
    unit: str = ""
    updated: date = NIGHTS[0]  # last night its price, stock or page changed
    specs: tuple[tuple[str, str], ...] = ()


def _cents(x: float) -> Decimal:
    return Decimal(f"{x:.2f}")


def _pellbrook(rng: random.Random) -> list[Part]:
    sizes = [("1/4", "20", 0.25), ("5/16", "18", 0.3125), ("3/8", "16", 0.375), ("1/2", "13", 0.5)]
    lengths = [("3/4", 0.75), ("1", 1.0), ("1-1/2", 1.5), ("2", 2.0), ("3", 3.0)]
    finishes = [("zinc", "Z", 1.0), ("18-8 stainless", "SS", 3.1)]
    lines = [
        ("Hex cap screws", "hex-cap-screws", "HX", "Hex cap screw", sizes, lengths, finishes),
        (
            "Socket head cap screws",
            "socket-head-cap-screws",
            "SH",
            "Socket head cap screw",
            sizes[:3],
            lengths[:4],
            [("black oxide", "BO", 1.4)],
        ),
        ("Lag screws", "lag-screws", "LG", "Hex lag screw", sizes[1:], lengths[2:], finishes[:1]),
        ("Carriage bolts", "carriage-bolts", "CB", "Carriage bolt", sizes, lengths[1:], finishes[:1]),
    ]
    parts: list[Part] = []
    for cat, slug, code, noun, szs, lens, fins in lines:
        for d, tpi, dia in szs:
            for ln, inches in lens:
                for fin, fcode, mult in fins:
                    sku = f"PB-{code}-{d.replace('/', '')}-{ln.replace('-', '').replace('/', '')}-{fcode}"
                    price = (4.0 + dia * inches * 38) * mult * rng.uniform(0.92, 1.08)
                    parts.append(
                        Part(
                            sku,
                            f'{noun}, {d}"-{tpi} x {ln}", {fin}',
                            cat,
                            slug,
                            _cents(price),
                            _stock(rng),
                            f"/img/{code.lower()}.png",
                            "box of 100",
                            specs=(("Thread", f"{d}-{tpi} UNC"), ("Length", f'{ln}"'), ("Finish", fin.capitalize())),
                        )
                    )
    for d, _, dia in sizes:
        for fin, fcode, mult in finishes:
            parts.append(
                Part(
                    f"PB-FN-{d.replace('/', '')}-{fcode}",
                    f'Serrated flange nut, {d}", {fin}',
                    "Flange nuts",
                    "flange-nuts",
                    _cents((3.2 + dia * 14) * mult),
                    _stock(rng),
                    "/img/fn.png",
                    "box of 100",
                    specs=(("Thread", f"{d} UNC"), ("Finish", fin.capitalize())),
                )
            )
            parts.append(
                Part(
                    f"PB-FW-{d.replace('/', '')}-{fcode}",
                    f'Flat washer, {d}", {fin}',
                    "Flat washers",
                    "flat-washers",
                    _cents((1.6 + dia * 6) * mult),
                    _stock(rng),
                    "/img/fw.png",
                    "box of 100",
                    specs=(("Fits", f'{d}" bolt'), ("Finish", fin.capitalize())),
                )
            )
            for feet in (3, 6):
                parts.append(
                    Part(
                        f"PB-TR-{d.replace('/', '')}-{feet}-{fcode}",
                        f'Threaded rod, {d}" x {feet} ft, {fin}',
                        "Threaded rod",
                        "threaded-rod",
                        _cents((2.1 + dia * feet * 2.4) * mult),
                        _stock(rng),
                        "/img/tr.png",
                        "each",
                        specs=(("Thread", f"{d} UNC"), ("Length", f"{feet} ft")),
                    )
                )
    return parts


def _quarrystone(rng: random.Random) -> list[Part]:
    sizes = [
        ("1/4", "025"),
        ("3/8", "038"),
        ("1/2", "050"),
        ("3/4", "075"),
        ("1", "100"),
        ("1-1/2", "150"),
        ("2", "200"),
    ]
    kinds = [
        ("Ball valves", "BV2", "Two-piece ball valve, brass", 14.0),
        ("Ball valves", "BV3", "Three-piece ball valve, 316 stainless", 46.0),
        ("Check valves", "CK", "Swing check valve, bronze", 22.0),
        ("Gate valves", "GT", "Gate valve, bronze, rising stem", 31.0),
    ]
    parts = []
    for cat, code, noun, base in kinds:
        for size, scode in sizes:
            for end in ("NPT", "SW"):
                if end == "SW" and code in ("CK", "GT"):
                    continue
                factor = 1 + sizes.index((size, scode)) * 0.55
                parts.append(
                    Part(
                        f"QV-{code}-{scode}-{end}",
                        f'{noun}, {size}" {end}',
                        cat,
                        cat.lower().replace(" ", "-"),
                        _cents(base * factor * rng.uniform(0.95, 1.05)),
                        _stock(rng),
                        f"/img/{code.lower()}-{scode}.jpg",
                        specs=(("Size", f'{size}"'), ("Ends", end)),
                    )
                )
    for volts in ("12V DC", "24V DC", "120V AC"):
        for size, scode in sizes[:5]:
            parts.append(
                Part(
                    f"QV-SOL-{scode}-{volts.split('V')[0]}",
                    f'Solenoid valve, {size}" NPT, {volts} coil',
                    "Solenoid valves",
                    "solenoid-valves",
                    _cents(38 + sizes.index((size, scode)) * 11.5),
                    _stock(rng),
                    f"/img/sol-{scode}.jpg",
                    specs=(("Size", f'{size}"'), ("Coil", volts)),
                )
            )
    return parts


def _ferrowind(rng: random.Random, extra: bool = False) -> list[Part]:
    series = {"60": 0.8, "62": 1.0, "63": 1.35, "68": 0.7, "69": 0.75}
    seals = [("2RS", "rubber seals"), ("ZZ", "metal shields"), ("", "open")]
    clearances = [("", ""), ("-C3", ", C3 clearance")]
    parts = []
    bores = ["00", "01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "12"]
    if extra:
        series = {"16": 0.9, "60": 0.8}
        bores = ["13", "14", "15", "16", "17", "18", "19", "20", "21", "22"]
        clearances = clearances[:1]
    for s, mult in series.items():
        for i, b in enumerate(bores):
            for seal, seal_name in seals:
                for clr, clr_name in clearances:
                    pn = f"{s}{b}{'-' + seal if seal else ''}{clr}"
                    price = (2.4 + (i + 1) * 1.9 * mult) * (1.25 if clr else 1) * rng.uniform(0.95, 1.05)
                    parts.append(
                        Part(
                            pn,
                            f"Deep groove ball bearing {s}{b}, {seal_name}{clr_name}",
                            "Deep groove ball bearings",
                            "deep-groove",
                            _cents(price),
                            _stock(rng),
                            f"/img/{s}xx.png",
                            updated=NEW_PARTS if extra else NIGHTS[0],
                        )
                    )
    return parts


def _stock(rng: random.Random) -> str:
    return rng.choices(["in_stock", "out_of_stock", "backorder"], weights=[86, 8, 6])[0]


@cache
def catalog(site: str, night: date) -> tuple[Part, ...]:
    """The site's catalog on `night`. Each night after the first re-prices about 3% of parts and changes the
    stock status of about 2%, from a generator seeded by the site and the night."""
    if night == NIGHTS[0]:
        rng = random.Random(f"{SEED}:{site}")
        return tuple({"pellbrook": _pellbrook, "quarrystone": _quarrystone, "ferrowind": _ferrowind}[site](rng))
    parts = list(catalog(site, night - timedelta(days=1)))
    rng = random.Random(f"{SEED}:{site}:{night}")
    for i, p in enumerate(parts):
        roll = rng.random()
        if roll < 0.03:
            pct = rng.choice([-1, 1]) * rng.uniform(0.02, 0.12)
            parts[i] = replace(p, price=_cents(float(p.price) * (1 + pct)), updated=night)
        elif roll < 0.05:
            new = rng.choice([s for s in ("in_stock", "out_of_stock", "backorder") if s != p.availability])
            parts[i] = replace(p, availability=new, updated=night)
    if site == "ferrowind" and night == NEW_PARTS:
        parts += _ferrowind(random.Random(f"{SEED}:{site}:new"), extra=True)[:40]
    return tuple(parts)


BRANDS = {"pellbrook": "Pellbrook", "quarrystone": "Quarrystone", "ferrowind": "Ferrowind"}


def truth(site: str, night: date) -> dict[str, dict[str, object]]:
    """What a correct parser would store for each part on `night`."""
    out = {}
    for p in catalog(site, night):
        out[p.sku] = {
            "name": p.name,
            "brand": BRANDS[site],
            "category": p.category,
            "price": p.price,
            "currency": "USD",
            "availability": p.availability,
            "image": f"https://{site}.test{p.image}",
        }
    return out
