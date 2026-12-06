from datetime import UTC, datetime, timedelta

import httpx
import pytest

from harvest.config import Politeness
from harvest.db import Database
from harvest.fetch import Fetcher, retry_after
from harvest.politeness import HostGate, VirtualClock
from harvest.store import RawStore

T0 = datetime(2026, 11, 16, 2, tzinfo=UTC)


class Site:
    """A tiny scripted host. `script[path]` is a list of responses served in order (the last one repeats)."""

    def __init__(self, clock: VirtualClock, robots: httpx.Response | None = None) -> None:
        self.clock = clock
        self.robots = robots or httpx.Response(404)
        self.script: dict[str, list[httpx.Response]] = {}
        self.log: list[tuple[datetime, httpx.Request]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.log.append((self.clock.now(), request))
        self.clock.advance(0.2)  # every response takes 200 ms
        if request.url.path == "/robots.txt":
            return self.robots
        responses = self.script.get(request.url.path, [httpx.Response(404)])
        return responses.pop(0) if len(responses) > 1 else responses[0]

    def pages(self) -> list[httpx.Request]:
        return [r for _, r in self.log if r.url.path != "/robots.txt"]


@pytest.fixture
def env(tmp_path):
    clock = VirtualClock(T0)
    site = Site(clock)
    db = Database(tmp_path / "h.duckdb")
    store = RawStore(tmp_path / "raw")
    polite = Politeness(min_delay_s=2.0, backoff_s=10.0)

    def fetcher(run_id: str = "s/2026-11-16") -> Fetcher:
        client = httpx.Client(transport=httpx.MockTransport(site))
        return Fetcher(
            run_id=run_id,
            client=client,
            db=db,
            store=store,
            politeness=polite,
            clock=clock,
            gate=HostGate(clock),
        )

    return clock, site, db, fetcher


def test_requests_to_one_host_are_spaced_and_identify_the_crawler(env):
    clock, site, db, fetcher = env
    site.script = {"/a": [httpx.Response(200, text="a")], "/b": [httpx.Response(200, text="b")]}
    f = fetcher()
    assert f.get("https://shop.test/a").outcome == "ok"
    assert f.get("https://shop.test/b").outcome == "ok"
    times = [t for t, _ in site.log]
    assert all((b - a).total_seconds() >= 2.2 for a, b in zip(times, times[1:], strict=False))
    assert {r.headers["user-agent"] for _, r in site.log} == {"harvest/0.1"}


def test_contact_is_added_to_the_user_agent_only_when_set():
    assert Politeness(contact="https://example.com/bot").header == "harvest/0.1 (+https://example.com/bot)"


def test_conditional_request_and_304_reuse_the_stored_body(env):
    _, site, db, fetcher = env
    site.script = {"/p": [httpx.Response(200, text="<h1>Bolt</h1>", headers={"ETag": '"v1"'}), httpx.Response(304)]}
    first = fetcher("s/2026-11-16").get("https://shop.test/p")
    second = fetcher("s/2026-11-17").get("https://shop.test/p")
    assert second.outcome == "not_modified"
    assert site.pages()[1].headers["if-none-match"] == '"v1"'
    assert second.page is not None and second.page.body == b"<h1>Bolt</h1>"
    assert second.page.sha256 == first.page.sha256
    assert db.scalar("SELECT bytes FROM fetches WHERE run_id = 's/2026-11-17' AND kind = 'page'") == 0


def test_503_is_waited_out_using_retry_after(env):
    clock, site, db, fetcher = env
    site.script = {"/p": [httpx.Response(503, headers={"Retry-After": "120"}), httpx.Response(200, text="ok")]}
    r = fetcher().get("https://shop.test/p")
    assert r.outcome == "ok"
    (t1, _), (t2, _) = [(t, q) for t, q in site.log if q.url.path == "/p"]
    assert (t2 - t1).total_seconds() >= 120
    row = db.one("SELECT attempts, note FROM fetches WHERE kind = 'page'")
    assert row == {"attempts": 2, "note": "503, waited 120 s"}


def test_repeated_429_stops_the_host_for_the_night(env):
    _, site, _, fetcher = env
    site.script = {"/p": [httpx.Response(429)]}
    r = fetcher().get("https://shop.test/p")
    assert r.outcome == "throttled" and r.stop == "429 3 times"
    assert len(site.pages()) == 3


def test_a_retry_after_longer_than_max_wait_stops_without_waiting(env):
    _, site, _, fetcher = env
    site.script = {"/p": [httpx.Response(503, headers={"Retry-After": "86400"})]}
    r = fetcher().get("https://shop.test/p")
    assert r.outcome == "throttled" and r.stop == "503 with Retry-After 86400 s, longer than max_wait_s"
    assert len(site.pages()) == 1


def test_403_stops_at_once_and_is_never_retried(env):
    _, site, _, fetcher = env
    site.script = {"/p": [httpx.Response(403)]}
    r = fetcher().get("https://shop.test/p")
    assert r.outcome == "refused" and r.stop
    assert len(site.pages()) == 1


def test_robots_disallow_means_no_request(env):
    _, site, db, fetcher = env
    site.robots = httpx.Response(200, text="User-agent: *\nDisallow: /search\nCrawl-delay: 5\n")
    site.script = {"/a": [httpx.Response(200, text="a")], "/b": [httpx.Response(200, text="b")]}
    f = fetcher()
    r = f.get("https://shop.test/search?q=bolt")
    assert r.outcome == "robots" and r.note == "Disallow: /search" and r.stop is None
    assert site.pages() == []
    f.get("https://shop.test/a")
    f.get("https://shop.test/b")
    t = [t for t, q in site.log if q.url.path in ("/a", "/b")]
    assert (t[1] - t[0]).total_seconds() >= 5  # Crawl-delay beats min_delay_s


def test_unreachable_robots_txt_blocks_the_host(env):
    _, site, _, fetcher = env
    site.robots = httpx.Response(503)
    r = fetcher().get("https://shop.test/a")
    assert r.outcome == "robots" and r.stop == "robots.txt returned 503"
    assert site.pages() == []


def test_robots_change_between_nights_is_recorded(env):
    clock, site, db, fetcher = env
    site.robots = httpx.Response(200, text="User-agent: *\nDisallow: /cart\n")
    site.script = {"/a": [httpx.Response(200, text="a")]}
    fetcher("s/2026-11-16").get("https://shop.test/a")
    clock.advance(timedelta(days=1).total_seconds())
    site.robots = httpx.Response(200, text="User-agent: *\nDisallow: /cart\nDisallow: /search\n")
    fetcher("s/2026-11-17").get("https://shop.test/a")
    assert db.one("SELECT run_id, lines FROM robots_changes") == {
        "run_id": "s/2026-11-17",
        "lines": ["+ Disallow: /search"],
    }


def test_server_errors_are_retried_with_backoff_then_logged(env):
    _, site, db, fetcher = env
    site.script = {"/p": [httpx.Response(500)]}
    r = fetcher().get("https://shop.test/p")
    assert r.outcome == "failed" and r.stop is None
    assert len(site.pages()) == 3
    assert "HTTP 500 3 times" in db.scalar("SELECT note FROM fetches WHERE kind = 'page'")


def test_retry_after_accepts_seconds_and_http_dates():
    now = datetime(2026, 11, 16, 2, tzinfo=UTC)
    assert retry_after("120", now) == 120
    assert retry_after("Mon, 16 Nov 2026 02:05:00 GMT", now) == 300
    assert retry_after("soon", now) is None


def test_two_sources_on_one_host_share_one_robots_fetch_per_night(env):
    clock, site, db, fetcher = env
    site.script["/a"] = [httpx.Response(200, text="a")]
    site.script["/b"] = [httpx.Response(200, text="b")]
    fetcher("shop-a/2026-11-16").get("https://shop.test/a")
    fetcher("shop-b/2026-11-16").get("https://shop.test/b")
    robots = [r for _, r in site.log if r.url.path == "/robots.txt"]
    assert len(robots) == 1 and len(site.pages()) == 2

    clock.advance(25 * 3600)  # the next night: older than robots_ttl_h, so it is asked for again
    fetcher("shop-a/2026-11-17").get("https://shop.test/a")
    assert len([r for _, r in site.log if r.url.path == "/robots.txt"]) == 2


def test_a_304_keeps_the_charset_of_the_stored_body(env):
    clock, site, db, fetcher = env
    body = "<p>señal</p>".encode("latin-1")
    site.script["/p"] = [
        httpx.Response(200, content=body, headers={"content-type": "text/html; charset=iso-8859-1", "etag": '"v1"'}),
        httpx.Response(304, headers={"etag": '"v1"'}),
    ]
    first = fetcher("s/2026-11-16").get("https://shop.test/p")
    clock.advance(25 * 3600)
    fetcher("s/2026-11-17").get("https://shop.test/p")
    from harvest.catalog import stored_pages

    again = next(stored_pages(db, RawStore(db.path.parent / "raw"), "s/2026-11-17"))
    assert first.page.text == again.text == "<p>señal</p>"


def test_a_meta_charset_is_used_when_the_header_has_none():
    from harvest.page import Page

    body = '<meta charset="windows-1252"><p>café</p>'.encode("cp1252")
    assert "café" in Page("https://x.test/", body).text


def test_gzip_bodies_are_stored_decoded_and_huge_ones_are_not_read(env, monkeypatch):
    import gzip

    import harvest.fetch

    clock, site, db, fetcher = env
    site.script["/z"] = [httpx.Response(200, content=gzip.compress(b"<p>hi</p>"), headers={"content-encoding": "gzip"})]
    assert fetcher().get("https://shop.test/z").page.body == b"<p>hi</p>"

    monkeypatch.setattr(harvest.fetch, "MAX_BODY", 100)
    site.script["/big"] = [httpx.Response(200, content=b"x" * 5000)]
    r = fetcher().get("https://shop.test/big")
    assert r.outcome == "failed" and r.note == "body over 100 bytes, not read"
