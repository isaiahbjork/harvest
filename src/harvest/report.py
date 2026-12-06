"""The morning health report: per source, what was fetched, how well it parsed, and what drifted.

Every number is a query over the fetch log, the parse outcomes and the observations. Tonight is compared with
the previous `window_nights` runs of the same source, and each check below is one small function. The
thresholds live in harvest.toml under [drift].
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date, datetime

from pydantic import BaseModel

from .config import Drift
from .contract import TRACKED
from .db import Database
from .robots import parse as parse_robots
from .store import RawStore

LEVELS = {"ok": 0, "info": 1, "warn": 2, "alert": 3}


class Alert(BaseModel):
    level: str  # info | warn | alert
    code: str  # stopped, failed, links_error, fetch_errors, robots_changed, baseline, parse_drop, fill_drop, ...
    message: str
    fields: list[str] = []
    since: date | None = None
    examples: list[str] = []  # URLs to look at first


class SourceNight(BaseModel):
    source: str
    night: date
    run_id: str
    status: str
    stop_reason: str | None
    pages_left: int
    started_at: datetime
    finished_at: datetime | None
    seconds: float
    requests: int
    fetched: int  # 2xx with a body
    not_modified: int  # 304: the stored copy was reused
    failed: int  # failed, throttled or refused
    gone: int
    robots_skipped: int
    kilobytes: float
    item_pages: int
    parsed_ok: int
    parse_rate: float
    parse_problems: list[str]
    parser_versions: list[int]
    rows: int
    rows_prev: int | None
    rows_usual: float | None  # median over the window's complete runs
    fill: dict[str, float]
    fill_usual: dict[str, float]  # median over the window: a few bad nights do not move it
    price_median: float | None
    robots_changes: list[str]
    alerts: list[Alert]

    @property
    def level(self) -> str:
        return max((a.level for a in self.alerts), key=LEVELS.__getitem__, default="ok")


class NightReport(BaseModel):
    night: date
    generated_at: datetime
    sources: list[SourceNight]

    @property
    def level(self) -> str:
        return max((s.level for s in self.sources), key=LEVELS.__getitem__, default="ok")


# metrics ----------------------------------------------------------------------------------------------------


@dataclass
class Metrics:
    run: dict
    requests: int
    outcomes: dict[str, int]
    kilobytes: float
    item_pages: int
    parsed_ok: int
    parse_problems: list[str]
    versions: list[int]
    rows: int
    price_median: float | None
    fill: dict[str, float]

    @property
    def parse_rate(self) -> float:
        return self.parsed_ok / self.item_pages if self.item_pages else 1.0

    def n(self, *outcomes: str) -> int:
        return sum(self.outcomes.get(o, 0) for o in outcomes)


def metrics(db: Database, run_id: str) -> Metrics:
    run = db.one("SELECT * FROM runs WHERE run_id = ?", [run_id])
    if run is None:
        raise KeyError(f"no run {run_id}")
    outcomes = {
        r["outcome"]: r["n"]
        for r in db.rows(
            "SELECT outcome, count(*) AS n FROM fetches WHERE run_id = ? AND kind = 'page' GROUP BY outcome", [run_id]
        )
    }
    parse = {
        r["outcome"]: r["n"]
        for r in db.rows("SELECT outcome, count(*) AS n FROM parses WHERE run_id = ? GROUP BY outcome", [run_id])
    }
    problems = db.rows(
        """SELECT detail FROM parses WHERE run_id = ? AND outcome <> 'ok'
           GROUP BY detail ORDER BY count(*) DESC, detail LIMIT 3""",
        [run_id],
    )
    fills = ", ".join(f"avg(CASE WHEN {f} IS NULL THEN 0 ELSE 1 END) AS {f}" for f in TRACKED)
    obs = (
        db.one(
            f"SELECT count(*) AS n, median(price)::DOUBLE AS pm, {fills} FROM observations WHERE run_id = ?", [run_id]
        )
        or {}
    )
    versions = db.rows("SELECT DISTINCT parser_version AS v FROM parses WHERE run_id = ? ORDER BY v", [run_id])
    return Metrics(
        run=run,
        requests=sum(outcomes.values()),
        outcomes=outcomes,
        kilobytes=round(db.scalar("SELECT coalesce(sum(bytes), 0) FROM fetches WHERE run_id = ?", [run_id]) / 1024, 1),
        item_pages=sum(parse.values()),
        parsed_ok=parse.get("ok", 0),
        parse_problems=[p["detail"] for p in problems],
        versions=[v["v"] for v in versions],
        rows=obs.get("n", 0),
        price_median=obs.get("pm"),
        fill={f: round(float(obs[f] or 0), 4) for f in TRACKED},
    )


# checks -----------------------------------------------------------------------------------------------------


@dataclass
class Context:
    db: Database
    store: RawStore
    drift: Drift
    night: date
    now: Metrics
    history: list[Metrics]  # newest first, at most window_nights

    @property
    def with_rows(self) -> list[Metrics]:
        return [h for h in self.history if h.rows]

    @property
    def stopped(self) -> bool:
        """Cut short by the site or a failure (not by the page budget)."""
        return self.now.run["status"] in ("stopped", "failed", "running") and not self.budget_limited

    @property
    def budget_limited(self) -> bool:
        """Tonight, or a night it is compared with, covered only part of the catalog because of max_pages.
        Then whole-catalog numbers (row count, median price) describe different slices and are not compared."""
        return any(_budget(m.run) for m in (self.now, *self.with_rows))


def _budget(run: dict[str, object]) -> bool:
    return str(run.get("stop_reason") or "").startswith("page budget")


def check_stopped(c: Context) -> list[Alert]:
    run = c.now.run
    out = []
    if run["status"] == "failed":
        out.append(
            Alert(
                level="alert",
                code="failed",
                message=(
                    f"The run failed after {c.now.requests} requests: {run['stop_reason']}. "
                    f"The next night starts with the {run['pages_left']} pages still queued."
                ),
            )
        )
    elif run["status"] == "running":
        out.append(
            Alert(
                level="alert",
                code="failed",
                message="The run never finished (still marked running): the process was stopped or is still going.",
            )
        )
    elif _budget(run):
        out.append(
            Alert(
                level="info",
                code="budget",
                message=(
                    f"Page budget reached after {c.now.requests} requests. The {run['pages_left']} pages still "
                    "queued start the next night's run."
                ),
            )
        )
    elif run["status"] == "stopped":
        out.append(
            Alert(
                level="warn",
                code="stopped",
                message=(
                    f"Stopped after {c.now.requests} requests: {run['stop_reason']}. "
                    f"The next night starts with the {run['pages_left']} pages still queued."
                ),
            )
        )
    if run.get("link_errors"):
        out.append(
            Alert(
                level="warn",
                code="links_error",
                message=f"links() raised on {run['link_errors']} pages, so links on them were not followed. "
                f"First: {run['link_error']}",
            )
        )
    return out


def check_fetch_errors(c: Context) -> list[Alert]:
    failed = c.now.n("failed", "throttled", "refused")
    if c.stopped or not c.now.requests or failed / c.now.requests * 100 <= c.drift.fetch_fail_pct:
        return []
    return [Alert(level="warn", code="fetch_errors", message=f"{failed} of {c.now.requests} requests failed.")]


def check_robots(c: Context) -> list[Alert]:
    """info when robots.txt changed; warn when it now disallows URLs this source fetched last time."""
    run_id = c.now.run["run_id"]
    lines = [x for r in c.db.rows("SELECT lines FROM robots_changes WHERE run_id = ?", [run_id]) for x in r["lines"]]
    if not lines:
        return []
    message = "robots.txt changed: " + "; ".join(lines) + "."
    sha = c.db.scalar(
        "SELECT body_sha FROM fetches WHERE run_id = ? AND kind = 'robots' AND outcome = 'ok' LIMIT 1", [run_id]
    )
    if sha and c.history:
        robots = parse_robots(c.store.get(sha).decode("utf-8", "replace"), c.now.run["user_agent"].split("/")[0])
        before = c.db.rows("SELECT url FROM fetches WHERE run_id = ? AND kind = 'page'", [c.history[0].run["run_id"]])
        blocked = [r["url"] for r in before if not robots.allowed(r["url"])]
        if blocked:
            return [
                Alert(
                    level="warn",
                    code="robots_changed",
                    examples=blocked[:3],
                    message=(
                        f"{message} {len(blocked)} URLs fetched last time are now disallowed and will be skipped."
                    ),
                )
            ]
    return [Alert(level="info", code="robots_changed", message=message)]


def check_parse_rate(c: Context) -> list[Alert]:
    """Runs from the first night: a parser that reads nothing needs no baseline to be wrong."""
    usual = statistics.fmean(h.parse_rate for h in c.with_rows) if c.with_rows else None
    rate = c.now.parse_rate
    if not c.now.item_pages or rate >= c.drift.parse_rate_min or (usual is not None and rate >= usual - 0.05):
        return []
    bad = c.now.item_pages - c.now.parsed_ok
    top = c.now.parse_problems[0] if c.now.parse_problems else "no detail"
    was = f" (usually {usual:.0%})" if usual is not None else ""
    return [
        Alert(
            level="alert",
            code="parse_drop",
            message=(
                f"Parse rate {rate:.0%}{was}: {bad} of {c.now.item_pages} item pages gave no valid rows. "
                f"Most common: {top}"
            ),
        )
    ]


def fill_threshold(c: Context, field: str) -> tuple[float, float] | None:
    """(usual fill rate, the rate at or under which tonight is a drop), for fields that are normally filled."""
    usual = statistics.median(h.fill[field] for h in c.with_rows)
    return (usual, usual - c.drift.fill_drop_points / 100) if usual >= 0.5 else None


def check_fill(c: Context) -> list[Alert]:
    """One alert per group of fields that dropped together (price, currency and stock usually go as one)."""
    groups: dict[tuple[float, float, date], list[str]] = {}
    for field in TRACKED:
        t = fill_threshold(c, field)
        if t is None or not c.now.rows or c.now.fill[field] > t[1]:
            continue
        since = c.night
        for h in c.history:  # walk back while the drop was already there
            if h.rows and h.fill[field] <= t[1]:
                since = h.run["night"]
            else:
                break
        groups.setdefault((c.now.fill[field], t[0], since), []).append(field)
    alerts = []
    run_id = c.now.run["run_id"]
    for (tonight, usual, since), fields in groups.items():
        empty = " OR ".join(f"{f} IS NULL" for f in fields)
        examples = c.db.rows(
            f"SELECT url FROM observations WHERE run_id = ? AND ({empty}) ORDER BY url LIMIT 3", [run_id]
        )
        alerts.append(
            Alert(
                level="alert",
                code="fill_drop",
                fields=fields,
                since=since,
                examples=[e["url"] for e in examples],
                message=(
                    f"{_join(fields)} empty on {1 - tonight:.0%} of rows (usually {1 - usual:.0%})"
                    + (f", since {since:%b %d}" if since != c.night else "")
                    + "."
                ),
            )
        )
    return alerts


def check_rows(c: Context) -> list[Alert]:
    complete = [h.rows for h in c.with_rows if h.run["status"] == "complete"]
    if not complete or c.budget_limited:
        return []
    usual = statistics.median(complete)
    if c.now.rows >= usual * (1 - c.drift.rows_drop_pct / 100):
        return []
    why = " (the run stopped early)." if c.stopped else "."
    return [
        Alert(
            level="warn" if c.stopped else "alert",
            code="rows_drop",
            message=f"{c.now.rows} rows, {1 - c.now.rows / usual:.0%} under the usual {usual:.0f}{why}",
        )
    ]


def check_price(c: Context) -> list[Alert]:
    """A median price far from usual, while prices are still being filled: the parser may be reading the wrong
    number, or the site changed units (cents, per box instead of each). Skipped when price is already flagged
    as empty, because then the median is over a different set of products."""
    t = fill_threshold(c, "price")
    medians = [h.price_median for h in c.with_rows if h.price_median]
    if not c.now.price_median or not medians or (t is not None and c.now.fill["price"] <= t[1]) or c.budget_limited:
        return []
    usual = statistics.median(medians)
    shift = abs(c.now.price_median - usual) / usual * 100
    if shift <= c.drift.price_shift_pct:
        return []
    return [
        Alert(
            level="alert",
            code="price_shift",
            fields=["price"],
            message=(f"Median price {c.now.price_median:.2f}, {shift:.0f}% from the usual {usual:.2f}."),
        )
    ]


def _churn(db: Database, tonight: str, before: str, field: str) -> tuple[int, int, list[str]]:
    """(parts with the field filled both nights, how many of them changed, a few of their URLs)."""
    row = db.one(
        f"""SELECT count(*) AS both,
                   count(*) FILTER (WHERE a.{field} <> b.{field}) AS changed,
                   list(a.url ORDER BY a.sku) FILTER (WHERE a.{field} <> b.{field})[1:3] AS urls
            FROM observations a JOIN observations b ON a.sku = b.sku AND a.source = b.source
            WHERE a.run_id = ? AND b.run_id = ? AND a.{field} IS NOT NULL AND b.{field} IS NOT NULL""",
        [tonight, before],
    )
    return (row["both"], row["changed"], row["urls"] or []) if row else (0, 0, [])


def check_churn(c: Context) -> list[Alert]:
    """Wrong values that are still filled do not move fill rates: a category switched to pack prices, stock
    read from the wrong element. So compare tonight's rows with the previous night's, part by part, and flag a
    field that changed on many more parts than it usually does."""
    runs = [c.now.run["run_id"], *(h.run["run_id"] for h in c.with_rows)]
    alerts = []
    for field in ("price", "availability"):
        pairs = [_churn(c.db, a, b, field) for a, b in zip(runs, runs[1:], strict=False)]
        if len(pairs) < 2 or not pairs[0][0]:
            continue
        both, changed, urls = pairs[0]
        rate = changed / both
        usual = statistics.median(ch / bo for bo, ch, _ in pairs[1:] if bo) if any(bo for bo, _, _ in pairs[1:]) else 0
        if rate * 100 < c.drift.churn_pct or rate < usual * 3:
            continue
        alerts.append(
            Alert(
                level="warn",
                code="value_churn",
                fields=[field],
                examples=urls,
                message=f"{field} changed on {rate:.0%} of parts since the night before (usually {usual:.0%}).",
            )
        )
    return alerts


ALWAYS = (check_stopped, check_fetch_errors, check_robots, check_parse_rate)
DRIFT = (check_fill, check_rows, check_price, check_churn)


def source_night(db: Database, store: RawStore, source: str, night: date, drift: Drift) -> SourceNight:
    run_id = f"{source}/{night.isoformat()}"
    now = metrics(db, run_id)
    earlier = db.rows(
        "SELECT run_id FROM runs WHERE source = ? AND night < ? ORDER BY night DESC LIMIT ?",
        [source, night, drift.window_nights],
    )
    c = Context(db, store, drift, night, now, [metrics(db, r["run_id"]) for r in earlier])
    alerts = [a for check in ALWAYS for a in check(c)]
    if len(c.with_rows) < 2:
        alerts.append(
            Alert(
                level="info",
                code="baseline",
                message=(f"Building a baseline: {len(c.with_rows)} earlier night(s). Drift checks start after two."),
            )
        )
    else:
        alerts += [a for check in DRIFT for a in check(c)]

    run = now.run
    complete = [h.rows for h in c.with_rows if h.run["status"] == "complete"]
    return SourceNight(
        source=source,
        night=night,
        run_id=run_id,
        status=run["status"],
        stop_reason=run["stop_reason"],
        pages_left=run["pages_left"],
        started_at=run["started_at"],
        finished_at=run["finished_at"],
        seconds=(run["finished_at"] - run["started_at"]).total_seconds() if run["finished_at"] else 0.0,
        requests=now.requests,
        fetched=now.n("ok"),
        not_modified=now.n("not_modified"),
        failed=now.n("failed", "throttled", "refused"),
        gone=now.n("gone"),
        robots_skipped=now.n("robots"),
        kilobytes=now.kilobytes,
        item_pages=now.item_pages,
        parsed_ok=now.parsed_ok,
        parse_rate=round(now.parse_rate, 4),
        parse_problems=now.parse_problems,
        parser_versions=now.versions,
        rows=now.rows,
        rows_prev=c.history[0].rows if c.history else None,
        rows_usual=statistics.median(complete) if complete else None,
        fill=now.fill,
        fill_usual={f: statistics.median(h.fill[f] for h in c.with_rows) for f in TRACKED} if c.with_rows else {},
        price_median=now.price_median,
        robots_changes=[
            x for r in db.rows("SELECT lines FROM robots_changes WHERE run_id = ?", [run_id]) for x in r["lines"]
        ],
        alerts=alerts,
    )


def night_report(db: Database, store: RawStore, night: date, drift: Drift, generated_at: datetime) -> NightReport:
    names = [r["source"] for r in db.rows("SELECT source FROM runs WHERE night = ? ORDER BY source", [night])]
    sources = [source_night(db, store, s, night, drift) for s in names]
    sources.sort(key=lambda s: (-LEVELS[s.level], s.source))  # what needs a person first
    return NightReport(night=night, generated_at=generated_at, sources=sources)


# text -------------------------------------------------------------------------------------------------------


def _join(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    m, s = divmod(round(seconds), 60)
    return f"{m} min {s:02d} s" if m < 60 else f"{m // 60} h {m % 60:02d} min"


def to_markdown(report: NightReport) -> str:
    out = [f"# harvest: the night of {report.night:%a %b %d, %Y}", ""]
    for s in report.sources:
        out.append(f"## {s.source}: {s.level.upper()}")
        for a in s.alerts:
            if a.code != "baseline":
                out.append(f"- **{a.level}** {a.message}")
                out.extend(f"  - {u}" for u in a.examples)
        out.append(
            f"- {s.requests} requests in {duration(s.seconds)}: {s.fetched} fetched, {s.not_modified} not modified, "
            f"{s.failed} failed, {s.kilobytes:.0f} KB."
        )
        change = f" ({s.rows - s.rows_prev:+d})" if s.rows_prev is not None else ""
        fill = ", ".join(f"{f} {v:.0%}" for f, v in s.fill.items())
        out.append(f"- Parse rate {s.parse_rate:.0%} ({s.parsed_ok}/{s.item_pages} item pages), {s.rows} rows{change}.")
        out.append(f"- Filled: {fill}.")
        out.append("")
    return "\n".join(out)
