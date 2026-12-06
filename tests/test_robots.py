from datetime import UTC, datetime, timedelta

from harvest.robots import RobotsCache, RobotsFetch, describe_change, interpret, parse

TEXT = """
# comments and blank lines are ignored
User-agent: *
Disallow: /cart
Disallow: /search
Allow: /search/help
Crawl-delay: 4

User-agent: harvest
User-agent: otherbot
Disallow: /private/
Allow: /private/catalog$
Disallow: /*.pdf$
Crawl-delay: 2

User-agent: HARVEST
Disallow: /tmp

Sitemap: https://example.test/sitemap.xml
"""


def test_named_groups_are_combined_and_star_is_ignored():
    r = parse(TEXT, "harvest")
    assert not r.allowed("https://example.test/private/x")
    assert not r.allowed("https://example.test/tmp/a")  # second group for the same token, case-insensitive
    assert r.allowed("https://example.test/cart")  # only the '*' group disallows /cart
    assert r.crawl_delay == 2
    assert r.sitemaps == ("https://example.test/sitemap.xml",)


def test_unknown_agent_falls_back_to_star():
    r = parse(TEXT, "somebot")
    assert not r.allowed("https://example.test/cart?id=1")
    assert not r.allowed("https://example.test/search?q=bolts")
    assert r.allowed("https://example.test/search/help")  # longer Allow beats shorter Disallow
    assert r.crawl_delay == 4


def test_wildcards_and_end_anchor():
    r = parse(TEXT, "harvest")
    assert not r.allowed("https://example.test/specs/sheet.pdf")
    assert r.allowed("https://example.test/specs/sheet.pdf?v=2")  # '$' anchors the end, query included
    assert r.allowed("https://example.test/private/catalog")
    assert not r.allowed("https://example.test/private/catalog/2")


def test_equal_length_tie_goes_to_allow():
    r = parse("User-agent: *\nDisallow: /page\nAllow: /page\n", "harvest")
    assert r.allowed("https://example.test/page")


def test_empty_disallow_allows_everything():
    r = parse("User-agent: *\nDisallow:\n", "harvest")
    assert r.allowed("https://example.test/anything")


def test_percent_encoding_is_normalized():
    r = parse("User-agent: *\nDisallow: /a%7eb\n", "harvest")
    assert not r.allowed("https://example.test/a~b")
    r = parse("User-agent: *\nDisallow: /caf%C3%A9\n", "harvest")
    assert not r.allowed("https://example.test/café")


def test_robots_txt_itself_is_always_allowed():
    assert interpret(RobotsFetch(503, None), "harvest").allowed("https://e.test/robots.txt")


def test_status_codes():
    assert interpret(RobotsFetch(404, None), "harvest").allowed("https://e.test/x")
    assert interpret(RobotsFetch(410, None), "harvest").allowed("https://e.test/x")
    for status in (401, 403, 429, 500, 503):
        r = interpret(RobotsFetch(status, None), "harvest")
        assert not r.allowed("https://e.test/x"), status
        assert str(status) in r.reason
    r = interpret(RobotsFetch(None, None, "connection refused"), "harvest")
    assert not r.allowed("https://e.test/x")
    assert r.explain("https://e.test/x") == "robots.txt unreachable (connection refused)"


def test_explain_names_the_rule():
    r = parse(TEXT, "somebot")
    assert r.explain("https://example.test/search?q=1") == "Disallow: /search"
    assert r.explain("https://example.test/") == "no rule matches"


def test_cache_refreshes_after_ttl_and_reports_changes():
    now = [datetime(2026, 11, 16, 2, tzinfo=UTC)]
    bodies = [
        b"User-agent: *\nDisallow: /a\n",
        b"User-agent: *\nDisallow: /a\nDisallow: /search\nCrawl-delay: 5\n",
    ]
    calls: list[str] = []
    changes: list[list[str]] = []

    def fetch(url: str) -> RobotsFetch:
        calls.append(url)
        return RobotsFetch(200, bodies[min(len(calls) - 1, 1)])

    cache = RobotsCache(
        fetch, "harvest", now=lambda: now[0], on_change=lambda o, a, b: changes.append(describe_change(a, b))
    )
    assert cache.for_url("https://e.test/search").allowed("https://e.test/search")
    now[0] += timedelta(hours=23)
    cache.for_url("https://e.test/x")
    assert calls == ["https://e.test/robots.txt"]
    now[0] += timedelta(hours=2)
    r = cache.for_url("https://e.test/x")
    assert len(calls) == 2
    assert not r.allowed("https://e.test/search") and r.crawl_delay == 5
    assert changes == [["+ Disallow: /search", "+ Crawl-delay: 5"]]


def test_an_unreachable_robots_txt_blocks_the_host_but_is_not_a_rules_change():
    now = [datetime(2026, 11, 16, 2, tzinfo=UTC)]
    rules = RobotsFetch(200, b"User-agent: *\nDisallow: /a\n")
    answers = [rules, RobotsFetch(503, None), rules]
    changes: list[tuple[str | None, str | None]] = []
    cache = RobotsCache(
        lambda url: answers.pop(0), "harvest", now=lambda: now[0], on_change=lambda o, a, b: changes.append((a, b))
    )
    assert cache.for_url("https://e.test/x").allowed("https://e.test/x")
    now[0] += timedelta(hours=25)
    assert not cache.for_url("https://e.test/x").allowed("https://e.test/x")  # 503: nothing tonight
    now[0] += timedelta(hours=25)
    assert cache.for_url("https://e.test/x").allowed("https://e.test/x")  # back, with the same rules
    assert changes == []
