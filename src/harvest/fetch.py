"""The only code that talks to the network.

Each request: robots.txt allows it, the host's gate has opened (one request at a time, `min_delay_s` or the
site's Crawl-delay apart), and it carries If-None-Match / If-Modified-Since from the last time. A 429 or 503
is waited out (Retry-After, or backoff), a few times at most; then the host is left alone until tomorrow.
A 401 or 403 stops the host at once. There is no proxy rotation, no browser fingerprinting and no retry
under another identity: a site that says no gets no.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpx

from .config import Politeness
from .db import Database
from .page import Page
from .politeness import Clock, HostGate
from .robots import RobotsCache, RobotsFetch, describe_change, origin_of
from .store import RawStore

KEEP_HEADERS = (
    "content-type",
    "etag",
    "last-modified",
    "cache-control",
    "retry-after",
    "location",
    "date",
    "x-robots-tag",
)
MAX_BODY = 10 * 1024 * 1024


@dataclass(frozen=True)
class FetchResult:
    url: str
    outcome: str  # ok | not_modified | gone | redirect | failed | throttled | refused | robots
    status: int | None = None
    page: Page | None = None
    location: str | None = None
    stop: str | None = None  # set when the host must not be asked again tonight
    note: str | None = None


def retry_after(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - now).total_seconds())


class Fetcher:
    """Fetches for one run (one source, one night) and writes every response to the fetch log."""

    def __init__(
        self,
        *,
        run_id: str,
        client: httpx.Client,
        db: Database,
        store: RawStore,
        politeness: Politeness,
        clock: Clock,
        gate: HostGate,
    ) -> None:
        self.run_id = run_id
        self.client = client
        self.db = db
        self.store = store
        self.p = politeness
        self.clock = clock
        self.gate = gate
        self._seq = int(db.scalar("SELECT coalesce(max(seq), 0) FROM fetches WHERE run_id = ?", [run_id]))
        self._errors = 0
        self._validators: dict[str, dict[str, str]] | None = None
        self.robots = RobotsCache(
            self._fetch_robots,
            politeness.product_token,
            now=clock.now,
            ttl=timedelta(hours=politeness.robots_ttl_h),
            on_change=self._robots_changed,
        )
        self._seed_robots()

    # robots.txt ---------------------------------------------------------------------------------------------

    def _seed_robots(self) -> None:
        """Start from the robots.txt each origin had last time, so tonight's copy can be compared with it."""
        for row in self.db.rows(
            """SELECT url, requested_at, outcome, body_sha FROM fetches
               WHERE kind = 'robots' AND outcome IN ('ok', 'gone')
               QUALIFY row_number() OVER (PARTITION BY url ORDER BY requested_at DESC) = 1"""
        ):
            text = self.store.get(row["body_sha"]).decode("utf-8", "replace") if row["outcome"] == "ok" else None
            self.robots.seed(origin_of(row["url"]), text, row["requested_at"])

    def _fetch_robots(self, url: str) -> RobotsFetch:
        host = urlsplit(url).netloc
        for _hop in range(5):
            with self.gate.slot(host, self.p.min_delay_s) as waited:
                requested_at = self.clock.now()
                try:
                    resp = self.client.get(url, headers=self._headers(), timeout=self.p.timeout_s)
                except httpx.TransportError as e:
                    self._log(url, "robots", requested_at, None, "failed", waited_s=waited, note=_err(e))
                    return RobotsFetch(None, None, _err(e))
            if resp.is_redirect and "location" in resp.headers:
                self._log(url, "robots", requested_at, resp.status_code, "redirect", resp=resp, waited_s=waited)
                url = urljoin(url, resp.headers["location"])
                continue
            if resp.is_success:
                sha = self.store.put(resp.content)
                self._log(url, "robots", requested_at, resp.status_code, "ok", resp=resp, sha=sha, waited_s=waited)
                return RobotsFetch(resp.status_code, resp.content)
            outcome = "gone" if resp.status_code in (404, 410) else "failed"
            self._log(url, "robots", requested_at, resp.status_code, outcome, resp=resp, waited_s=waited)
            return RobotsFetch(resp.status_code, None)
        return RobotsFetch(None, None, "more than five redirects")

    def _robots_changed(self, origin: str, old: str | None, new: str | None) -> None:
        lines = describe_change(old, new)
        if old is None:
            lines = [f"robots.txt appeared ({len(lines)} lines)"]
        elif new is None:
            lines = ["robots.txt is gone (no rules now)"]
        with self.db.tx() as cur:
            cur.execute("INSERT INTO robots_changes VALUES (?, ?, ?)", [self.run_id, origin, lines])

    # pages --------------------------------------------------------------------------------------------------

    def get(self, url: str) -> FetchResult:
        robots = self.robots.for_url(url)
        if not robots.allowed(url):
            note = robots.explain(url)
            self._log(url, "page", self.clock.now(), None, "robots", note=note)
            stop = robots.reason if robots.disallow_all else None
            return FetchResult(url, "robots", stop=stop, note=note)
        host = urlsplit(url).netloc
        delay = max(self.p.min_delay_s, robots.crawl_delay or 0.0)
        prev = self._previous(url)
        headers = self._headers()
        if prev is not None:
            if prev.get("etag"):
                headers["If-None-Match"] = prev["etag"]
            if prev.get("last-modified"):
                headers["If-Modified-Since"] = prev["last-modified"]

        attempts, waited, notes = 0, 0.0, []
        requested_at: datetime | None = None
        while True:
            attempts += 1
            with self.gate.slot(host, delay) as w:
                waited += w
                requested_at = requested_at or self.clock.now()
                try:
                    resp: httpx.Response | None = self.client.get(url, headers=headers, timeout=self.p.timeout_s)
                    error = None
                except httpx.TransportError as e:
                    resp, error = None, _err(e)
            status = resp.status_code if resp is not None else None

            if resp is None or (status is not None and status >= 500 and status != 503):
                why = error or f"HTTP {status}"
                if attempts < self.p.max_attempts:
                    wait = self.p.backoff_s * 2 ** (attempts - 1)
                    self.gate.hold(host, wait)
                    notes.append(f"{why}, retried after {wait:.0f} s")
                    continue
                self._errors += 1
                notes.append(f"{why} {attempts} times")
                stop = (
                    f"{self._errors} pages in a row failed ({why})"
                    if self._errors >= self.p.stop_after_errors
                    else None
                )
                self._log(
                    url,
                    "page",
                    requested_at,
                    status,
                    "failed",
                    resp,
                    attempts=attempts,
                    waited_s=waited,
                    note="; ".join(notes),
                )
                return FetchResult(url, "failed", status, stop=stop, note="; ".join(notes))
            assert resp is not None and status is not None

            if status in (429, 503):
                ra = retry_after(resp.headers.get("retry-after"), self.clock.now())
                if ra is not None and ra > self.p.max_wait_s:
                    stop = f"{status} with Retry-After {ra:.0f} s, longer than max_wait_s"
                elif attempts >= self.p.max_attempts:
                    stop = f"{status} {attempts} times" + (f" (Retry-After {ra:.0f} s)" if ra is not None else "")
                else:
                    wait = ra if ra is not None else self.p.backoff_s * 2 ** (attempts - 1)
                    self.gate.hold(host, wait)
                    notes.append(f"{status}, waited {wait:.0f} s")
                    continue
                notes.append(stop)
                self._log(
                    url,
                    "page",
                    requested_at,
                    status,
                    "throttled",
                    resp,
                    attempts=attempts,
                    waited_s=waited,
                    note="; ".join(notes),
                )
                return FetchResult(url, "throttled", status, stop=stop, note="; ".join(notes))

            self._errors = 0
            note = "; ".join(notes) or None
            kw = {"attempts": attempts, "waited_s": waited}
            if status in (401, 403):
                stop = f"{status}: the host refused the crawler; not retried"
                self._log(url, "page", requested_at, status, "refused", resp, note=stop, **kw)
                return FetchResult(url, "refused", status, stop=stop)
            if status == 304 and prev is not None:
                self._log(
                    url,
                    "page",
                    requested_at,
                    status,
                    "not_modified",
                    resp,
                    sha=prev["body_sha"],
                    note=note,
                    **kw,
                )
                page = self._page(url, prev["body_sha"], prev, requested_at)
                return FetchResult(url, "not_modified", status, page=page)
            if resp.is_redirect and "location" in resp.headers:
                location = urljoin(url, resp.headers["location"])
                self._log(url, "page", requested_at, status, "redirect", resp, note=location, **kw)
                return FetchResult(url, "redirect", status, location=location)
            if status in (404, 410):
                self._log(url, "page", requested_at, status, "gone", resp, note=note, **kw)
                return FetchResult(url, "gone", status)
            if resp.is_success and len(resp.content) <= MAX_BODY:
                sha = self.store.put(resp.content)
                kept = _keep(resp)
                self._log(url, "page", requested_at, status, "ok", resp, sha=sha, note=note, **kw)
                return FetchResult(url, "ok", status, page=Page(url, resp.content, kept, requested_at, sha))
            why = "body over 10 MB" if resp.is_success else f"HTTP {status}"
            self._log(url, "page", requested_at, status, "failed", resp, note=why, **kw)
            return FetchResult(url, "failed", status, note=why)

    # helpers ------------------------------------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": self.p.header, "Accept-Encoding": "gzip, deflate"}

    def _previous(self, url: str) -> dict[str, str] | None:
        """Validators and body of the last 200 for `url`, from any earlier run of this source."""
        if self._validators is None:
            source = self.run_id.split("/", 1)[0]
            self._validators = {
                r["url"]: {**json.loads(r["headers"] or "{}"), "body_sha": r["body_sha"]}
                for r in self.db.rows(
                    """SELECT url, headers, body_sha FROM fetches
                       WHERE run_id LIKE ? AND run_id <> ? AND kind = 'page' AND outcome = 'ok'
                       QUALIFY row_number() OVER (PARTITION BY url ORDER BY requested_at DESC) = 1""",
                    [f"{source}/%", self.run_id],
                )
            }
        prev = self._validators.get(url)
        return prev if prev is not None and prev["body_sha"] in self.store else None

    def _page(self, url: str, sha: str, headers: dict[str, str], at: datetime) -> Page:
        kept = {k: v for k, v in headers.items() if k in KEEP_HEADERS}
        return Page(url, self.store.get(sha), kept, at, sha)

    def _log(
        self,
        url: str,
        kind: str,
        requested_at: datetime,
        status: int | None,
        outcome: str,
        resp: httpx.Response | None = None,
        *,
        sha: str | None = None,
        attempts: int = 1,
        waited_s: float = 0.0,
        note: str | None = None,
    ) -> None:
        self._seq += 1
        size = len(resp.content) if resp is not None else 0
        headers = json.dumps(_keep(resp)) if resp is not None else None
        with self.db.tx() as cur:
            cur.execute(
                "INSERT INTO fetches VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    self.run_id,
                    self._seq,
                    url,
                    kind,
                    requested_at,
                    status,
                    outcome,
                    sha,
                    size,
                    attempts,
                    round(waited_s, 3),
                    headers,
                    note,
                ],
            )


def _keep(resp: httpx.Response) -> dict[str, str]:
    return {k: resp.headers[k] for k in KEEP_HEADERS if k in resp.headers}


def _err(e: Exception) -> str:
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
