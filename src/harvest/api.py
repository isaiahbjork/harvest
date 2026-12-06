"""A read-only lookup over the catalog: current rows, one product's history, and the morning reports."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from . import __version__
from .config import Drift
from .contract import price_text
from .db import Database
from .report import night_report
from .store import RawStore


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    """Prices as strings ('12.40'), so no client sees 12.399999."""
    return {k: (price_text(v) if isinstance(v, Decimal) else v) for k, v in row.items()}


def create_app(data: Path, drift: Drift | None = None) -> FastAPI:
    db = Database(data / "harvest.duckdb", read_only=True)
    store = RawStore(data / "raw")
    drift = drift or Drift()
    app = FastAPI(title="harvest", version=__version__, description="Read-only lookup over harvested catalogs.")

    @app.get("/sources")
    def sources() -> list[dict[str, Any]]:
        return db.rows(
            """SELECT r.source, max(r.night) AS last_night, count(*) AS runs,
                      (SELECT count(*) FROM products_current p WHERE p.source = r.source) AS products
               FROM runs r GROUP BY r.source ORDER BY r.source"""
        )

    @app.get("/products")
    def products(
        source: str | None = None,
        q: str | None = Query(None, description="matches SKU or name, case-insensitive"),
        limit: int = Query(50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        sql = """SELECT source, sku, name, price, currency, availability, night AS seen, url
                 FROM products_current WHERE 1=1"""
        params: list[Any] = []
        if source:
            sql += " AND source = ?"
            params.append(source)
        if q:
            sql += " AND (sku ILIKE ? OR name ILIKE ?)"
            params += [f"%{q}%", f"%{q}%"]
        sql += " ORDER BY source, sku LIMIT ?"
        return [_plain(r) for r in db.rows(sql, [*params, limit])]

    @app.get("/products/{source}/{sku}")
    def product(source: str, sku: str) -> dict[str, Any]:
        current = db.one("SELECT * FROM products_current WHERE source = ? AND sku = ?", [source, sku])
        if current is None:
            raise HTTPException(404, f"no product {sku!r} in {source!r}")
        changes = db.rows(
            """SELECT night, price, prev_price, availability, prev_availability FROM product_history
               WHERE source = ? AND sku = ? AND (prev_price IS NULL OR price IS DISTINCT FROM prev_price
                     OR availability IS DISTINCT FROM prev_availability)
               ORDER BY night""",
            [source, sku],
        )
        return {"product": _plain(current), "changes": [_plain(c) for c in changes]}

    @app.get("/reports/{night}")
    def report(night: date) -> dict[str, Any]:
        if not db.one("SELECT 1 FROM runs WHERE night = ?", [night]):
            raise HTTPException(404, f"no runs on {night}")
        return night_report(db, store, night, drift, datetime.now(UTC)).model_dump(mode="json")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "last_night": db.scalar("SELECT max(night) FROM runs")}

    return app
