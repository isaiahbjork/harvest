"""The DuckDB file: the fetch log, parse outcomes, observations (one row per product per night) and reparses."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id       VARCHAR PRIMARY KEY,   -- '<source>/<night>'
    source       VARCHAR NOT NULL,
    night        DATE NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL,
    finished_at  TIMESTAMPTZ,
    status       VARCHAR NOT NULL,      -- running | complete | stopped | failed
    stop_reason  VARCHAR,
    pages_left   INTEGER DEFAULT 0,     -- queued URLs not fetched because the run stopped
    user_agent   VARCHAR NOT NULL,
    link_errors  INTEGER DEFAULT 0,     -- pages where the source's links() raised
    link_error   VARCHAR                -- the first of them
);
CREATE TABLE IF NOT EXISTS queue_left (
    run_id  VARCHAR NOT NULL,           -- a run that stopped; the next night starts with its queue
    pos     INTEGER NOT NULL,
    url     VARCHAR NOT NULL
);
CREATE TABLE IF NOT EXISTS fetches (
    run_id       VARCHAR NOT NULL,
    seq          INTEGER NOT NULL,
    url          VARCHAR NOT NULL,
    kind         VARCHAR NOT NULL,      -- robots | page
    requested_at TIMESTAMPTZ NOT NULL,
    status       INTEGER,               -- final HTTP status; NULL for a network error or a robots skip
    outcome      VARCHAR NOT NULL,      -- ok | not_modified | gone | redirect | failed | throttled | refused | robots
    body_sha     VARCHAR,               -- the body this fetch stands for (for 304, the stored one)
    bytes        INTEGER NOT NULL DEFAULT 0,  -- body bytes received over the wire
    attempts     INTEGER NOT NULL DEFAULT 1,
    waited_s     DOUBLE NOT NULL DEFAULT 0,   -- time spent waiting on politeness and Retry-After
    headers      JSON,
    note         VARCHAR,
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS robots_changes (
    run_id   VARCHAR NOT NULL,
    origin   VARCHAR NOT NULL,
    lines    VARCHAR[] NOT NULL
);
CREATE TABLE IF NOT EXISTS parses (
    run_id          VARCHAR NOT NULL,
    url             VARCHAR NOT NULL,
    body_sha        VARCHAR NOT NULL,
    parser_version  INTEGER NOT NULL,
    outcome         VARCHAR NOT NULL,   -- ok | empty | invalid | error
    rows            INTEGER NOT NULL,
    detail          VARCHAR
);
CREATE TABLE IF NOT EXISTS observations (
    run_id          VARCHAR NOT NULL,
    night           DATE NOT NULL,
    source          VARCHAR NOT NULL,
    sku             VARCHAR NOT NULL,
    url             VARCHAR NOT NULL,
    name            VARCHAR,
    brand           VARCHAR,
    category        VARCHAR,
    price           DECIMAL(14, 4),
    currency        VARCHAR,
    availability    VARCHAR,
    image           VARCHAR,
    body_sha        VARCHAR NOT NULL,
    parser_version  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reparses (
    reparse_id      INTEGER PRIMARY KEY,
    source          VARCHAR NOT NULL,
    since           DATE NOT NULL,
    until           DATE NOT NULL,
    parser_versions VARCHAR NOT NULL,   -- e.g. '1 -> 2'
    created_at      TIMESTAMPTZ NOT NULL,
    runs            INTEGER NOT NULL,
    pages           INTEGER NOT NULL,
    rows_before     INTEGER NOT NULL,
    rows_after      INTEGER NOT NULL,
    cells_filled    INTEGER NOT NULL,
    cells_changed   INTEGER NOT NULL,
    cells_cleared   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reparse_changes (
    reparse_id  INTEGER NOT NULL,
    night       DATE NOT NULL,
    sku         VARCHAR NOT NULL,
    field       VARCHAR NOT NULL,       -- a column name, or '*row*' for a row added or removed
    old         VARCHAR,
    new         VARCHAR
);
CREATE OR REPLACE VIEW product_history AS
    SELECT source, sku, night, name, price, currency, availability,
           lag(price) OVER w AS prev_price, lag(availability) OVER w AS prev_availability
    FROM observations
    WINDOW w AS (PARTITION BY source, sku ORDER BY night);
CREATE OR REPLACE VIEW products_current AS
    SELECT * EXCLUDE (rn) FROM (
        SELECT *, row_number() OVER (PARTITION BY source, sku ORDER BY night DESC) AS rn FROM observations
    ) WHERE rn = 1;
"""

FIELDS = ("name", "brand", "category", "price", "currency", "availability", "image")


class Database:
    """One DuckDB connection per process. Writes from crawl threads go through a lock."""

    def __init__(self, path: Path, read_only: bool = False) -> None:
        self.path = path
        if not read_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect(str(path), read_only=read_only)
        if not read_only:
            self.con.execute(SCHEMA)
        self._lock = threading.Lock()

    @contextmanager
    def tx(self) -> Iterator[duckdb.DuckDBPyConnection]:
        with self._lock:
            cur = self.con.cursor()
            cur.execute("BEGIN")
            try:
                yield cur
                cur.execute("COMMIT")
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            finally:
                cur.close()

    def rows(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self.con.cursor()
            try:
                cur.execute(sql, params)
                cols = [d[0] for d in cur.description or []]
                return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
            finally:
                cur.close()

    def one(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> dict[str, Any] | None:
        found = self.rows(sql, params)
        return found[0] if found else None

    def scalar(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> Any:
        row = self.one(sql, params)
        return next(iter(row.values())) if row else None

    def close(self) -> None:
        self.con.close()
