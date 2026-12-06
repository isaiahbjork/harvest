"""Fourteen nights over the three sample sites, at the real politeness settings, on a virtual clock.

Pellbrook is crawled with the module it had before its redesign (pellbrook_v1.py), because that is what
would have run those nights. Afterwards `harvest reparse pellbrook --since 2026-11-27` applies the fix, and
`git diff --no-index src/harvest/sample/pellbrook_v1.py sources/pellbrook.py` is the whole of it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

import httpx

from ..config import Drift, Politeness
from ..crawl import RunResult, crawl
from ..db import Database
from ..politeness import VirtualClock
from ..report import NightReport, night_report, to_markdown
from ..source import Source, from_module, load
from ..store import RawStore
from . import pellbrook_v1
from .sites import SampleSites
from .world import NIGHTS, truth

SOURCES = ("pellbrook", "quarrystone", "ferrowind")
V1_PATH = Path(pellbrook_v1.__file__)


def sample_sources(sources_dir: Path, current_pellbrook: bool = False) -> list[Source]:
    out = [load(name, sources_dir) for name in SOURCES]
    if not current_pellbrook:
        out[0] = from_module(pellbrook_v1, V1_PATH)
    return out


def morning(night: date) -> datetime:
    return datetime.combine(night, time(6, 0), tzinfo=UTC)


def run_nights(
    data: Path,
    sources_dir: Path,
    nights: tuple[date, ...] = NIGHTS,
    politeness: Politeness | None = None,
    drift: Drift | None = None,
    on_run: Callable[[RunResult], None] | None = None,
    current_pellbrook: bool = False,
) -> list[NightReport]:
    politeness = politeness or Politeness()
    drift = drift or Drift()
    db = Database(data / "harvest.duckdb")
    store = RawStore(data / "raw")
    reports_dir = data / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    sources = sample_sources(sources_dir, current_pellbrook)
    reports = []
    try:
        for night in nights:
            for source in sources:  # different hosts: in a real night these run side by side
                clock = VirtualClock(datetime.combine(night, time(2, 0), tzinfo=UTC))
                client = httpx.Client(transport=httpx.MockTransport(SampleSites(night, clock)))
                result = crawl(
                    source,
                    night=night,
                    db=db,
                    store=store,
                    client=client,
                    politeness=politeness,
                    clock=clock,
                    replace=True,
                )
                if on_run:
                    on_run(result)
            report = night_report(db, store, night, drift, morning(night))
            (reports_dir / f"{night}.json").write_text(report.model_dump_json(indent=1))
            (reports_dir / f"{night}.md").write_text(to_markdown(report))
            reports.append(report)
    finally:
        db.close()
    return reports


def accuracy(db: Database, source: str, night: date) -> dict[str, object]:
    """harvest's rows for one source and night against the sample site's real state that night.

    coverage: share of the catalog with a row. fields: share of compared cells in those rows equal to the truth.
    """
    want = truth(source, night)
    got = {r["sku"]: r for r in db.rows("SELECT * FROM observations WHERE source = ? AND night = ?", [source, night])}
    cells = correct = 0
    wrong: dict[str, int] = {}
    for sku, row in got.items():
        expected = want.get(sku)
        if expected is None:
            wrong["unknown sku"] = wrong.get("unknown sku", 0) + 1
            continue
        for f, v in expected.items():
            cells += 1
            have = row[f]
            same = (Decimal(str(have)) == v) if (f == "price" and have is not None) else have == v
            correct += same
            if not same:
                wrong[f] = wrong.get(f, 0) + 1
    return {
        "source": source,
        "night": night.isoformat(),
        "catalog": len(want),
        "rows": len(got),
        "coverage": round(len(set(got) & set(want)) / len(want), 4) if want else 1.0,
        "cells": cells,
        "correct": correct,
        "field_accuracy": round(correct / cells, 4) if cells else 1.0,
        "wrong": wrong,
    }


def accuracy_table(data: Path) -> list[dict[str, object]]:
    db = Database(data / "harvest.duckdb", read_only=True)
    try:
        runs = db.rows("SELECT source, night FROM runs ORDER BY night, source")
        return [accuracy(db, r["source"], r["night"]) for r in runs if r["source"] in SOURCES]
    finally:
        db.close()


def write_accuracy(data: Path, name: str) -> Path:
    path = data / f"accuracy-{name}.json"
    path.write_text(json.dumps(accuracy_table(data), indent=1))
    return path
