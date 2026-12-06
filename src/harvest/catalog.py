"""From stored pages to rows. The nightly crawl and `harvest reparse` both come through here, so a
re-parse is the same code over the same bytes, only with a newer parser."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass

from .db import Database
from .page import Page
from .source import Source, parse_page
from .store import RawStore


@dataclass(frozen=True)
class ParseStats:
    item_pages: int
    ok: int
    rows: int

    @property
    def rate(self) -> float:
        return self.ok / self.item_pages if self.item_pages else 1.0


def stored_pages(db: Database, store: RawStore, run_id: str) -> Iterator[Page]:
    """Every page body a run stands for, including the stored copies behind its 304s."""
    for row in db.rows(
        """SELECT url, body_sha, headers, requested_at FROM fetches
           WHERE run_id = ? AND kind = 'page' AND outcome IN ('ok', 'not_modified') ORDER BY seq""",
        [run_id],
    ):
        headers = json.loads(row["headers"] or "{}")
        yield Page(row["url"], store.get(row["body_sha"]), headers, row["requested_at"], row["body_sha"])


def parse_run(db: Database, store: RawStore, source: Source, run_id: str) -> ParseStats:
    night = db.scalar("SELECT night FROM runs WHERE run_id = ?", [run_id])
    parses: list[list[object]] = []
    observations: dict[str, list[object]] = {}
    item_pages = ok = 0
    for page in stored_pages(db, store, run_id):
        if not source.is_item(page.url):
            continue
        item_pages += 1
        result = parse_page(source, page)
        ok += result.outcome == "ok"
        row = [run_id, page.url, page.sha256, source.parser_version, result.outcome, len(result.products)]
        parses.append([*row, result.detail])
        for p in result.products:
            # The same SKU on two pages (a product listed in two categories) is one row: the first page wins.
            observations.setdefault(
                p.sku, [run_id, night, source.name, *p.columns(), page.sha256, source.parser_version]
            )
    with db.tx() as cur:
        cur.execute("DELETE FROM parses WHERE run_id = ?", [run_id])
        cur.execute("DELETE FROM observations WHERE run_id = ?", [run_id])
        if parses:
            cur.executemany("INSERT INTO parses VALUES (?, ?, ?, ?, ?, ?, ?)", parses)
        if observations:
            cur.executemany(
                "INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                list(observations.values()),
            )
    return ParseStats(item_pages, ok, len(observations))
