"""robots.txt, as RFC 9309 defines it, plus the Crawl-delay line most sites still use.

Parsing is pure (`parse`). Fetching, caching and the status-code rules live in `RobotsCache`, which takes a
fetch function so it goes through the same per-host gate and user agent as every other request.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote, unquote, urlsplit

MAX_BYTES = 500 * 1024  # RFC 9309 section 2.5: parse at least the first 500 KiB
_UNRESERVED = re.compile(r"%([0-9A-Fa-f]{2})")
_CANONICAL = {
    "user-agent": "User-agent",
    "allow": "Allow",
    "disallow": "Disallow",
    "crawl-delay": "Crawl-delay",
    "sitemap": "Sitemap",
}


@dataclass(frozen=True)
class Rule:
    allow: bool
    pattern: str
    regex: re.Pattern[str]

    @property
    def length(self) -> int:
        return len(self.pattern)


@dataclass
class Group:
    agents: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    crawl_delay: float | None = None


@dataclass(frozen=True)
class Robots:
    """The rules that apply to one product token on one origin."""

    rules: tuple[Rule, ...] = ()
    crawl_delay: float | None = None
    sitemaps: tuple[str, ...] = ()
    disallow_all: bool = False  # set when robots.txt could not be read (5xx, network error, 401/403)
    reason: str = "parsed"

    def allowed(self, url: str) -> bool:
        if _target(url) == "/robots.txt":
            return True
        if self.disallow_all:
            return False
        rule = self.deciding_rule(url)
        return rule is None or rule.allow

    def deciding_rule(self, url: str) -> Rule | None:
        """The longest matching rule; on a tie, Allow wins (RFC 9309 section 2.2.2)."""
        target = _target(url)
        best: Rule | None = None
        for rule in self.rules:
            if rule.regex.match(target) and (
                best is None or rule.length > best.length or (rule.length == best.length and rule.allow)
            ):
                best = rule
        return best

    def explain(self, url: str) -> str:
        """Why `url` is allowed or not, for log lines like 'Disallow: /search'."""
        if self.disallow_all:
            return self.reason
        rule = self.deciding_rule(url)
        if rule is None:
            return "no rule matches"
        return f"{'Allow' if rule.allow else 'Disallow'}: {rule.pattern}"

    @classmethod
    def allow_all(cls, reason: str) -> Robots:
        return cls(reason=reason)

    @classmethod
    def blocked(cls, reason: str) -> Robots:
        return cls(disallow_all=True, reason=reason)


def _target(url: str) -> str:
    parts = urlsplit(url)
    return _normalize(parts.path or "/") + (f"?{_normalize(parts.query)}" if parts.query else "")


def _normalize(path: str) -> str:
    """Percent-encode what RFC 3986 says must be, and decode escapes of unreserved characters,
    so '/a%7Eb' and '/a~b' compare equal and escapes compare case-insensitively."""

    def unescape(m: re.Match[str]) -> str:
        ch = chr(int(m.group(1), 16))
        return ch if ch.isascii() and (ch.isalnum() or ch in "-._~") else f"%{m.group(1).upper()}"

    return _UNRESERVED.sub(unescape, quote(path, safe="/?&=%:@!$'()*+,;~-._"))


def _compile(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = _normalize(pattern[:-1] if anchored else pattern)
    regex = ".*".join(re.escape(part) for part in body.split("*"))
    return re.compile(regex + ("$" if anchored else ""))


def parse_groups(text: str) -> tuple[list[Group], list[str]]:
    groups: list[Group] = []
    sitemaps: list[str] = []
    current: Group | None = None
    last_was_agent = False
    for raw in text[:MAX_BYTES].splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (s.strip() for s in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if current is None or not last_was_agent:
                current = Group()
                groups.append(current)
            current.agents.append(value.lower())
            last_was_agent = True
            continue
        if key == "sitemap":
            if value:
                sitemaps.append(value)
            continue
        last_was_agent = False
        if current is None:
            continue  # rules before any user-agent line belong to no group
        if key in ("allow", "disallow"):
            if value:  # an empty Disallow means "nothing is disallowed"
                current.rules.append(Rule(key == "allow", value, _compile(value)))
        elif key == "crawl-delay":
            try:
                delay = float(value)
            except ValueError:
                continue
            if delay >= 0:
                current.crawl_delay = max(delay, current.crawl_delay or 0)
    return groups, sitemaps


def parse(text: str, product_token: str, reason: str = "parsed") -> Robots:
    """Rules for `product_token` (e.g. 'harvest'). Every group naming the token is combined; if none does,
    every '*' group is (RFC 9309 section 2.2.1)."""
    groups, sitemaps = parse_groups(text)
    token = product_token.lower()
    matched = [g for g in groups if token in g.agents] or [g for g in groups if "*" in g.agents]
    delays = [g.crawl_delay for g in matched if g.crawl_delay is not None]
    return Robots(
        rules=tuple(r for g in matched for r in g.rules),
        crawl_delay=max(delays) if delays else None,
        sitemaps=tuple(sitemaps),
        reason=reason,
    )


@dataclass(frozen=True)
class RobotsFetch:
    """What a fetch of /robots.txt returned. `body` is None unless the status was 2xx."""

    status: int | None  # None: network error
    body: bytes | None
    error: str | None = None


@dataclass
class CachedRobots:
    robots: Robots
    fetched_at: datetime
    sha256: str | None
    text: str | None


def interpret(fetched: RobotsFetch, product_token: str) -> Robots:
    """RFC 9309 section 2.3.1: 2xx parse; 4xx means no rules; 5xx or unreachable means disallow everything.
    One deliberate difference: 401 and 403 also disallow everything. A site that refuses robots.txt to a
    crawler is refusing the crawler, and harvest does not try to find out otherwise."""
    if fetched.status is None:
        return Robots.blocked(f"robots.txt unreachable ({fetched.error or 'network error'})")
    if 200 <= fetched.status < 300:
        text = (fetched.body or b"").decode("utf-8", errors="replace")
        return parse(text, product_token)
    if fetched.status in (401, 403):
        return Robots.blocked(f"robots.txt returned {fetched.status}")
    if fetched.status == 429 or fetched.status >= 500:
        return Robots.blocked(f"robots.txt returned {fetched.status}")
    if 400 <= fetched.status < 500:
        return Robots.allow_all(f"robots.txt returned {fetched.status}: no rules")
    return Robots.blocked(f"robots.txt returned {fetched.status}")


class RobotsCache:
    """One robots.txt per origin, refreshed after `ttl` (RFC 9309 asks for at most 24 hours).

    `fetch(origin_url)` must follow up to five redirects and return a `RobotsFetch`. `on_change` is called
    with (origin, old_text, new_text) when a refreshed robots.txt differs from the cached one.
    """

    def __init__(
        self,
        fetch: Callable[[str], RobotsFetch],
        product_token: str,
        now: Callable[[], datetime],
        ttl: timedelta = timedelta(hours=24),
        on_change: Callable[[str, str | None, str | None], None] | None = None,
    ) -> None:
        self._fetch = fetch
        self._token = product_token
        self._now = now
        self._ttl = ttl
        self._on_change = on_change
        self._cache: dict[str, CachedRobots] = {}

    def seed(self, origin: str, text: str | None, fetched_at: datetime) -> None:
        """Start from a robots.txt stored by an earlier run, so changes since then are noticed."""
        robots = parse(text, self._token) if text is not None else Robots.allow_all("seeded: no robots.txt")
        sha = hashlib.sha256(text.encode()).hexdigest() if text is not None else None
        self._cache[origin] = CachedRobots(robots, fetched_at, sha, text)

    def for_url(self, url: str) -> Robots:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        cached = self._cache.get(origin)
        if cached is not None and self._now() - cached.fetched_at < self._ttl:
            return cached.robots
        fetched = self._fetch(origin + "/robots.txt")
        robots = interpret(fetched, self._token)
        if not _answered(fetched):
            # 5xx, 429, 401/403 or no answer: everything is disallowed for now, but that is not a change to the
            # site's rules, so keep the last text to compare the next answer with.
            text, sha = (cached.text, cached.sha256) if cached is not None else (None, None)
        else:
            text = fetched.body.decode("utf-8", errors="replace") if fetched.body is not None else None
            sha = hashlib.sha256(text.encode()).hexdigest() if text is not None else None
            if cached is not None and sha != cached.sha256 and self._on_change is not None:
                self._on_change(origin, cached.text, text)
        self._cache[origin] = CachedRobots(robots, self._now(), sha, text)
        return robots

    def text_for(self, origin: str) -> str | None:
        cached = self._cache.get(origin)
        return cached.text if cached else None


def _answered(fetched: RobotsFetch) -> bool:
    """A 2xx (rules) or a 4xx other than 401, 403 and 429 (no rules): the site said what its rules are."""
    status = fetched.status
    return status is not None and (200 <= status < 300 or (400 <= status < 500 and status not in (401, 403, 429)))


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def describe_change(old: str | None, new: str | None) -> list[str]:
    """Rule lines added (+) and removed (-), ignoring comments, blank lines and order."""

    def lines(text: str | None) -> list[str]:
        out = []
        for raw in (text or "").splitlines():
            line = raw.split("#", 1)[0].strip()
            if line:
                key, _, value = line.partition(":")
                key = key.strip().lower()
                out.append(f"{_CANONICAL.get(key, key)}: {unquote(value.strip())}")
        return out

    before, after = lines(old), lines(new)
    return [f"- {x}" for x in before if x not in after] + [f"+ {x}" for x in after if x not in before]
