"""Re-run a source's current parser over pages already stored, and say exactly what changed.

Nothing is fetched. The new rows replace the old ones for each run in the range, in one transaction, and
every changed cell is kept in reparse_changes so the correction itself has a record.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from .catalog import Parsed, parse_stored, write_parsed
from .contract import COLUMNS
from .db import Database
from .source import Source
from .store import RawStore

COMPARED = tuple(c for c in COLUMNS if c not in ("sku", "url"))
_OFFSET = 3  # observations rows start with run_id, night, source; then COLUMNS


@dataclass(frozen=True)
class Change:
    night: date
    sku: str
    field: str  # a column, or '*row*' when a whole row appeared or disappeared
    old: str | None
    new: str | None

    @property
    def kind(self) -> str:
        if self.field == "*row*":
            return "added" if self.old is None else "removed"
        return "filled" if self.old is None else "cleared" if self.new is None else "changed"


@dataclass
class NightDiff:
    night: date
    rows_before: int
    rows_after: int
    filled: int = 0
    changed: int = 0
    cleared: int = 0
    added: int = 0
    removed: int = 0


@dataclass
class ReparseResult:
    reparse_id: int | None  # None for a dry run
    source: str
    since: date
    until: date
    versions: str
    pages: int
    nights: list[NightDiff]
    changes: list[Change] = field(default_factory=list)

    def total(self, kind: str) -> int:
        return sum(getattr(n, kind) for n in self.nights)


def _value(row: list[object] | None, col: str) -> str | None:
    if row is None:
        return None
    v = row[_OFFSET + COLUMNS.index(col)]
    return None if v is None else str(v)


def diff_rows(night: date, old: dict[str, list[object]], new: dict[str, list[object]]) -> list[Change]:
    out: list[Change] = []
    for sku in sorted(old.keys() | new.keys()):
        a, b = old.get(sku), new.get(sku)
        if a is None or b is None:
            out.append(Change(night, sku, "*row*", None if a is None else sku, None if b is None else sku))
            continue
        for col in COMPARED:
            va, vb = _value(a, col), _value(b, col)
            if va != vb:
                out.append(Change(night, sku, col, va, vb))
    return out


def _stored_rows(db: Database, run_id: str) -> dict[str, list[object]]:
    cols = ", ".join(("run_id", "night", "source", *COLUMNS))
    return {r["sku"]: list(r.values()) for r in db.rows(f"SELECT {cols} FROM observations WHERE run_id = ?", [run_id])}


def reparse(
    db: Database,
    store: RawStore,
    source: Source,
    since: date,
    until: date | None,
    now: datetime,
    dry_run: bool = False,
) -> ReparseResult:
    until = until or date.max
    runs = db.rows(
        "SELECT run_id, night FROM runs WHERE source = ? AND night BETWEEN ? AND ? ORDER BY night",
        [source.name, since, until],
    )
    if not runs:
        raise ValueError(f"no runs of {source.name} between {since} and {until if until != date.max else 'now'}")
    old_versions = sorted(
        {
            r["v"]
            for r in db.rows(
                "SELECT DISTINCT parser_version AS v FROM parses WHERE run_id IN (SELECT unnest(?))",
                [[r["run_id"] for r in runs]],
            )
        }
    )
    versions = f"{', '.join(map(str, old_versions)) or 'none'} -> {source.parser_version}"

    nights: list[NightDiff] = []
    changes: list[Change] = []
    parsed: dict[str, Parsed] = {}
    pages = 0
    for run in runs:
        before = _stored_rows(db, run["run_id"])
        p = parse_stored(db, store, source, run["run_id"])
        parsed[run["run_id"]] = p
        pages += p.stats.item_pages
        found = diff_rows(run["night"], before, p.observations)
        changes += found
        nd = NightDiff(run["night"], len(before), len(p.observations))
        for c in found:
            kind = c.kind
            setattr(nd, kind, getattr(nd, kind) + 1)
        nights.append(nd)

    last = runs[-1]["night"]
    result = ReparseResult(None, source.name, since, last, versions, pages, nights, changes)
    if dry_run:
        return result
    with db.tx() as cur:
        (reparse_id,) = cur.execute("SELECT coalesce(max(reparse_id), 0) + 1 FROM reparses").fetchone() or (1,)
        for run_id, p in parsed.items():
            write_parsed(cur, run_id, p)
        cur.execute(
            "INSERT INTO reparses VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                reparse_id,
                source.name,
                since,
                last,
                versions,
                now,
                len(runs),
                pages,
                sum(n.rows_before for n in nights),
                sum(n.rows_after for n in nights),
                result.total("filled"),
                result.total("changed"),
                result.total("cleared"),
            ],
        )
        if changes:
            cur.executemany(
                "INSERT INTO reparse_changes VALUES (?, ?, ?, ?, ?, ?)",
                [[reparse_id, c.night, c.sku, c.field, c.old, c.new] for c in changes],
            )
    result.reparse_id = reparse_id
    return result
