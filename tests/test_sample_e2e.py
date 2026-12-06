"""Fourteen nights over the three sample sites, then the parser fix and a reparse: the whole story, checked."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from harvest.config import Drift
from harvest.db import Database
from harvest.reparse import reparse
from harvest.report import NightReport, night_report
from harvest.sample.run import accuracy, run_nights
from harvest.sample.world import MAINTENANCE, NIGHTS, REDESIGN_START, ROBOTS_CHANGE
from harvest.source import load
from harvest.store import RawStore

SOURCES = Path(__file__).parent.parent / "sources"


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    data = tmp_path_factory.mktemp("sample")
    reports = {r.night: r for r in run_nights(data, SOURCES)}
    return data, reports


def by_source(report: NightReport, name: str):
    return next(s for s in report.sources if s.source == name)


def codes(report: NightReport, name: str) -> set[str]:
    return {a.code for a in by_source(report, name).alerts} - {"baseline"}


def test_quiet_nights_raise_nothing(sample):
    _, reports = sample
    for night in (date(2026, 11, 18), date(2026, 11, 21), date(2026, 11, 26)):
        assert reports[night].level == "ok", night


def test_robots_change_is_reported_and_obeyed(sample):
    data, reports = sample
    q = by_source(reports[ROBOTS_CHANGE], "quarrystone")
    assert q.robots_changes == ["+ Disallow: /search", "+ Crawl-delay: 5"]
    db = Database(data / "harvest.duckdb", read_only=True)
    gaps = db.rows(
        """SELECT run_id, min(gap) AS gap FROM (
             SELECT run_id, requested_at - lag(requested_at) OVER (PARTITION BY run_id ORDER BY seq) AS gap
             FROM fetches WHERE run_id LIKE 'quarrystone/%') WHERE gap IS NOT NULL GROUP BY run_id ORDER BY run_id"""
    )
    db.close()
    before = [g["gap"].total_seconds() for g in gaps if g["run_id"] < f"quarrystone/{ROBOTS_CHANGE}"]
    after = [g["gap"].total_seconds() for g in gaps if g["run_id"] > f"quarrystone/{ROBOTS_CHANGE}"]
    assert min(before) >= 2.0 and min(after) >= 5.0  # Crawl-delay: 5 obeyed from the next request on


def test_maintenance_night_stops_politely_and_says_why(sample):
    _, reports = sample
    p = by_source(reports[MAINTENANCE], "pellbrook")
    assert p.status == "stopped" and p.stop_reason == "503 3 times (Retry-After 120 s)"
    assert p.pages_left > 0
    assert codes(reports[MAINTENANCE], "pellbrook") == {"stopped", "rows_drop"}
    assert {a.level for a in p.alerts if a.code == "rows_drop"} == {"warn"}  # explained by the stop, not drift
    assert by_source(reports[MAINTENANCE + (NIGHTS[1] - NIGHTS[0])], "pellbrook").level == "ok"


def test_redesign_is_caught_as_fill_drop_with_since(sample):
    _, reports = sample
    first = by_source(reports[REDESIGN_START], "pellbrook")
    alert = next(a for a in first.alerts if a.code == "fill_drop")
    assert alert.fields == ["price", "currency", "availability"] and alert.level == "alert"
    assert 0.5 < 1 - first.fill["price"] < 0.7  # three of seven categories first
    assert codes(reports[REDESIGN_START], "pellbrook") == {"fill_drop"}  # no false price_shift on top
    last = by_source(reports[NIGHTS[-1]], "pellbrook")
    assert next(a for a in last.alerts if a.code == "fill_drop").since == REDESIGN_START
    assert last.fill["price"] == 0
    assert last.parse_rate == 1.0  # rows still land: this is the quiet kind of breakage


def test_conditional_requests_save_most_fetches(sample):
    _, reports = sample
    q = by_source(reports[NIGHTS[5]], "quarrystone")
    assert q.not_modified >= 0.9 * q.requests


def test_reparse_fixes_the_missed_nights_and_changes_nothing_else(sample):
    data, _ = sample
    db = Database(data / "harvest.duckdb")
    store = RawStore(data / "raw")
    fixed = load("pellbrook", SOURCES)
    now = datetime(2026, 11, 30, 9, tzinfo=UTC)

    everything = reparse(db, store, fixed, NIGHTS[0], None, now, dry_run=True)
    untouched = [n for n in everything.nights if n.night < REDESIGN_START]
    assert all(n.filled == n.changed == n.cleared == n.added == n.removed == 0 for n in untouched)

    before = {n: accuracy(db, "pellbrook", n)["field_accuracy"] for n in NIGHTS}
    assert before[REDESIGN_START] < 0.8 and before[NIGHTS[-1]] < 0.6
    r = reparse(db, store, fixed, REDESIGN_START, None, now)
    assert r.versions == "1 -> 2"
    assert r.total("changed") == r.total("cleared") == 0
    assert r.total("filled") == db.scalar("SELECT count(*) FROM reparse_changes WHERE reparse_id = ?", [r.reparse_id])
    for night in NIGHTS:
        a = accuracy(db, "pellbrook", night)
        assert a["field_accuracy"] == 1.0, a
    for night in NIGHTS[NIGHTS.index(REDESIGN_START) :]:
        assert by_source(night_report(db, store, night, Drift(), now), "pellbrook").level == "ok"
    db.close()


def test_reports_written_each_morning(sample):
    data, _ = sample
    sent = json.loads((data / "reports" / f"{REDESIGN_START}.json").read_text())
    assert any(a["code"] == "fill_drop" for s in sent["sources"] for a in s["alerts"])
    assert (data / "reports" / f"{REDESIGN_START}.md").read_text().startswith("# harvest: the night of")
