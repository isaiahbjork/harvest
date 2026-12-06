"""Report checks that the sample's fourteen nights do not trigger: wrong values that are still filled."""

from datetime import date
from pathlib import Path

import pytest

from harvest.config import Drift
from harvest.db import Database
from harvest.report import night_report
from harvest.sample.run import morning, run_nights
from harvest.store import RawStore

SOURCES = Path(__file__).parent.parent / "sources"
NIGHTS = (date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 19))


@pytest.fixture
def data(tmp_path):
    run_nights(tmp_path, SOURCES, nights=NIGHTS)
    return tmp_path


def quarrystone(data: Path):
    db = Database(data / "harvest.duckdb", read_only=True)
    try:
        rep = night_report(db, RawStore(data / "raw"), NIGHTS[-1], Drift(), morning(NIGHTS[-1]))
    finally:
        db.close()
    return next(s for s in rep.sources if s.source == "quarrystone")


def test_quiet_nights_have_no_churn(data):
    assert not [a for a in quarrystone(data).alerts if a.code == "value_churn"]


def test_prices_that_change_on_many_parts_at_once_are_flagged(data):
    """A third of the catalog switches to pack prices: every price is still filled, and the median barely moves."""
    db = Database(data / "harvest.duckdb")
    db.con.execute(
        """UPDATE observations SET price = price * 10
           WHERE run_id = 'quarrystone/2026-11-19' AND hash(sku) % 3 = 0"""
    )
    db.close()
    alert = next(a for a in quarrystone(data).alerts if a.code == "value_churn")
    assert alert.fields == ["price"] and alert.message.startswith("price changed on 3") and len(alert.examples) == 3


def test_a_catalog_larger_than_the_budget_rotates_without_false_alarms(tmp_path):
    """Pellbrook has 109 parts and 118 pages; 40 requests a night covers it over several nights."""
    from harvest.config import Politeness

    nights = tuple(date(2026, 11, d) for d in range(16, 22))
    reports = run_nights(tmp_path, SOURCES, nights=nights, politeness=Politeness(max_pages=40))
    seen = Database(tmp_path / "harvest.duckdb", read_only=True)
    try:
        parts = seen.scalar("SELECT count(DISTINCT sku) FROM observations WHERE source = 'pellbrook'")
    finally:
        seen.close()
    assert parts == 109  # every part reached within six nights
    for rep in reports:
        pb = next(s for s in rep.sources if s.source == "pellbrook")
        codes = {a.code for a in pb.alerts}
        assert "budget" in codes and pb.level == "info", (rep.night, pb.alerts)
