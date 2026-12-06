from datetime import UTC, date, datetime, time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from harvest.api import create_app
from harvest.config import ConfigError, Drift, load
from harvest.crawl import RunExists, crawl
from harvest.db import Database
from harvest.politeness import VirtualClock
from harvest.sample.run import run_nights
from harvest.sample.sites import SampleSites
from harvest.source import SourceError, parse_page
from harvest.source import load as load_source
from harvest.store import RawStore

SOURCES = Path(__file__).parent.parent / "sources"


def test_config_errors_name_the_file_and_field(tmp_path):
    cfg = tmp_path / "harvest.toml"
    cfg.write_text('[politeness]\nmin_delay_s = 0.2\nuser_agent = "Mozilla/5.0 (Windows NT 10.0)"\n')
    with pytest.raises(ConfigError) as e:
        load(cfg)
    msg = str(e.value)
    assert "politeness.min_delay_s: Input should be greater than or equal to 1" in msg
    assert "politeness.user_agent" in msg  # a browser-like user agent is rejected
    cfg.write_text("sources = ['a']\ndata_dir = 'out'\n")
    s = load(cfg)
    assert s.data_dir == tmp_path / "out" and s.politeness.header == "harvest/0.1"


def test_repo_config_loads():
    s = load(Path(__file__).parent.parent / "harvest.toml")
    assert s.sources == ["hearthwood", "signal_loss"]
    for name in s.sources:
        assert load_source(name, SOURCES).hosts == {"isaiahbjork.github.io"}


def test_source_loader_explains_mistakes(tmp_path):
    (tmp_path / "bad.py").write_text("NAME = 'bad'\nHOSTS = {'a.test'}\nSEEDS = ['https://a.test/']\n")
    with pytest.raises(SourceError, match="PARSER_VERSION"):
        load_source("bad", tmp_path)
    (tmp_path / "stray.py").write_text(
        "NAME='stray'\nHOSTS={'a.test'}\nSEEDS=['https://b.test/']\nPARSER_VERSION=1\n"
        "def links(p): return []\ndef is_item(u): return True\ndef parse(p): return []\n"
    )
    with pytest.raises(SourceError, match="not on one of HOSTS"):
        load_source("stray", tmp_path)
    with pytest.raises(SourceError, match="found: bad, stray"):
        load_source("missing", tmp_path)


def test_parser_crash_is_an_outcome_not_an_exception():
    src = load_source("ferrowind", SOURCES)
    from harvest.page import Page

    result = parse_page(src, Page("https://ferrowind.test/api/v1/parts?page=1", b"<html>not json</html>"))
    assert result.outcome == "error" and result.detail.startswith("JSONDecodeError")


def test_a_run_is_not_repeated_by_accident(tmp_path):
    night = date(2026, 11, 16)
    clock = VirtualClock(datetime.combine(night, time(2), tzinfo=UTC))
    db, store = Database(tmp_path / "h.duckdb"), RawStore(tmp_path / "raw")
    client = httpx.Client(transport=httpx.MockTransport(SampleSites(night, clock)))
    src = load_source("ferrowind", SOURCES)
    from harvest.config import Politeness

    kw = dict(night=night, db=db, store=store, client=client, politeness=Politeness(), clock=clock)
    first = crawl(src, **kw)
    with pytest.raises(RunExists):
        crawl(src, **kw)
    again = crawl(src, **kw, replace=True)
    assert first.parsed.rows == again.parsed.rows == 390
    assert db.scalar("SELECT count(*) FROM runs") == 1


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    data = tmp_path_factory.mktemp("api")
    run_nights(data, SOURCES, nights=(date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)))
    return TestClient(create_app(data))


def test_api_lookup(api):
    sources = api.get("/sources").json()
    assert [s["source"] for s in sources] == ["ferrowind", "pellbrook", "quarrystone"]
    found = api.get("/products", params={"q": "6204-2RS", "source": "ferrowind"}).json()
    assert {p["sku"] for p in found} == {"6204-2RS", "6204-2RS-C3"}
    assert isinstance(found[0]["price"], str)
    one = api.get("/products/ferrowind/6204-2RS").json()
    assert one["product"]["sku"] == "6204-2RS" and one["changes"][0]["night"] == "2026-11-16"
    assert api.get("/products/ferrowind/nope").status_code == 404
    rep = api.get("/reports/2026-11-18").json()
    assert {s["source"] for s in rep["sources"]} == {"ferrowind", "pellbrook", "quarrystone"}
    assert api.get("/reports/2026-12-01").status_code == 404


def _night_kit(tmp_path, night, transport=None, **polite):
    from harvest.config import Politeness

    clock = VirtualClock(datetime.combine(night, time(2), tzinfo=UTC))
    db, store = Database(tmp_path / "h.duckdb"), RawStore(tmp_path / "raw")
    client = httpx.Client(transport=transport or httpx.MockTransport(SampleSites(night, clock)))
    return dict(night=night, db=db, store=store, client=client, politeness=Politeness(**polite), clock=clock)


def test_a_bug_in_links_costs_that_page_not_the_night(tmp_path):
    import dataclasses

    from harvest.report import night_report

    src = load_source("ferrowind", SOURCES)

    def links(page):
        if page.url.endswith("page=3"):
            raise KeyError("next")
        return src.links(page)

    kit = _night_kit(tmp_path, date(2026, 11, 16))
    r = crawl(dataclasses.replace(src, links=links), **kit)
    assert r.status == "complete" and r.requests == 3  # page 3's link to page 4 was lost, and nothing else
    rep = night_report(kit["db"], kit["store"], date(2026, 11, 16), Drift(), datetime.now(UTC))
    alert = next(a for a in rep.sources[0].alerts if a.code == "links_error")
    assert "page=3: KeyError" in alert.message


def test_a_crash_is_recorded_as_a_failed_run(tmp_path):
    def transport(request):
        raise RuntimeError("disk full")

    kit = _night_kit(tmp_path, date(2026, 11, 16), transport=httpx.MockTransport(transport))
    r = crawl(load_source("ferrowind", SOURCES), **kit)
    run = kit["db"].one("SELECT * FROM runs")
    assert r.status == run["status"] == "failed" and "RuntimeError: disk full" in run["stop_reason"]


def test_a_stopped_run_resumes_where_it_stopped(tmp_path):
    src = load_source("ferrowind", SOURCES)  # 9 API pages, each linking the next
    fetched = []
    for night in (date(2026, 11, 20), date(2026, 11, 21)):
        kit = _night_kit(tmp_path, night, max_pages=5)
        r = crawl(src, **kit)
        assert r.status == "stopped"
        sql = "SELECT url FROM fetches WHERE run_id = ? AND kind = 'page' ORDER BY seq"
        urls = [x["url"] for x in kit["db"].rows(sql, [r.run_id])]
        fetched.append([u.rsplit("=", 1)[1] for u in urls])
        kit["db"].close()
    assert fetched == [["1", "2", "3", "4", "5"], ["6", "7", "8", "9", "1"]]
