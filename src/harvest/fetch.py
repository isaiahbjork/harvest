"""The only code that talks to the network.

Each request: robots.txt allows it, the host's gate has opened (one request at a time, `min_delay_s` or the
site's Crawl-delay apart), and it carries If-None-Match / If-Modified-Since from the last time. A 429 or 503
is waited out (Retry-After, or backoff), a few times at most; then the host is left alone until tomorrow.
A 401 or 403 stops the host at once. There is no proxy rotation, no browser fingerprinting and no retry
under another identity.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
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
_TRANSPORT_HEADERS = {"content-encoding", "content-length", "transfer-encoding"}


@dataclass(frozen=True)
class FetchResult:
    url: str
    outcome: str  # ok | not_modified | gone | redirect | failed | throttled | refused | robots
    status: int | None = None
    page: Page | None = None
    location: str | None = None
    stop: str | None = None  # set when the host must not be asked again tonight
    note: str | None = None


@dataclass
class _Sent:
    """What came back after the retries, and why they stopped."""

    requested_at: datetime
    resp: httpx.Response | None = None
    attempts: int = 0
    waited: float = 0.0
    notes: list[str] = field(default_factory=list)
    gave_up: str | None = None  # throttled | failed
    stop: str | None = None

    @property
    def status(self) -> int | None:
        return self.resp.status_code if self.resp is not None else None

    def give_up(self, outcome: str, stop: str) -> _Sent:
        self.gave_up, self.stop = outcome, stop
        self.notes.append(stop)
        return self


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
        with self.gate.first(url):
            recent = self._recent_robots(url)
            return recent if recent is not None else self._request_robots(url)

    def _recent_robots(self, url: str) -> RobotsFetch | None:
        """The same robots.txt fetched by another run within the TTL (two sources on one host, one night)."""
        since = self.clock.now() - timedelta(hours=self.p.robots_ttl_h)
        row = self.db.one(
            """SELECT status, outcome, body_sha FROM fetches
               WHERE url = ? AND kind = 'robots' AND outcome IN ('ok', 'gone') AND requested_at > ?
               ORDER BY requested_at DESC LIMIT 1""",
            [url, since],
        )
        if row is None:
            return None
        return RobotsFetch(row["status"], self.store.get(row["body_sha"]) if row["outcome"] == "ok" else None)

    def _request_robots(self, url: str) -> RobotsFetch:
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

        sent = self._send(url, host, delay, headers)
        resp, status = sent.resp, sent.status

        def log(
            outcome: str, sha: str | None = None, note: str | None = None, headers: dict[str, str] | None = None
        ) -> str | None:
            text = "; ".join([*sent.notes, note] if note else sent.notes) or None
            self._log(
                url,
                "page",
                sent.requested_at,
                status,
                outcome,
                resp,
                sha=sha,
                attempts=sent.attempts,
                waited_s=sent.waited,
                note=text,
                headers=headers,
            )
            return text

        if sent.gave_up == "throttled":
            return FetchResult(url, "throttled", status, stop=sent.stop, note=log("throttled"))
        if sent.gave_up == "failed" or resp is None or status is None:
            self._errors += 1
            stop = f"{self._errors} pages in a row failed" if self._errors >= self.p.stop_after_errors else None
            return FetchResult(url, "failed", status, stop=stop, note=log("failed"))
        self._errors = 0

        if status in (401, 403):
            stop = f"{status}: the host refused the crawler; not retried"
            log("refused", note=stop)
            return FetchResult(url, "refused", status, stop=stop)
        if status == 304 and prev is not None:
            # A 304 carries validators, not Content-Type: keep the stored body's headers (its charset among
            # them), updated with whatever the 304 did send.
            kept = {k: v for k, v in prev.items() if k in KEEP_HEADERS}
            log("not_modified", sha=prev["body_sha"], headers={**kept, **_keep(resp)})
            return FetchResult(url, "not_modified", status, page=self._page(url, prev, sent.requested_at))
        if resp.is_redirect and "location" in resp.headers:
            location = urljoin(url, resp.headers["location"])
            log("redirect", note=location)
            return FetchResult(url, "redirect", status, location=location)
        if status in (404, 410):
            log("gone")
            return FetchResult(url, "gone", status)
        if resp.is_success and not resp.extensions.get("too_large"):
            sha = self.store.put(resp.content)
            log("ok", sha=sha)
            return FetchResult(url, "ok", status, page=Page(url, resp.content, _keep(resp), sent.requested_at, sha))
        why = f"body over {MAX_BODY:,} bytes, not read" if resp.is_success else f"HTTP {status}"
        return FetchResult(url, "failed", status, note=log("failed", note=why))

    def _send(self, url: str, host: str, delay: float, headers: dict[str, str]) -> _Sent:
        """One GET through the host's gate, repeated for 429, 503, other 5xx and network errors, a few times
        at most. A 429/503 waits for Retry-After (or a doubling backoff); one longer than max_wait_s ends it."""
        sent = _Sent(requested_at=self.clock.now())
        while True:
            sent.attempts += 1
            with self.gate.slot(host, delay) as waited:
                sent.waited += waited
                if sent.attempts == 1:
                    sent.requested_at = self.clock.now()
                try:
                    sent.resp, error = self._get(url, headers), None
                except httpx.TransportError as e:
                    sent.resp, error = None, _err(e)
            status = sent.status
            backoff = self.p.backoff_s * 2 ** (sent.attempts - 1)
            if status in (429, 503):
                assert sent.resp is not None
                ra = retry_after(sent.resp.headers.get("retry-after"), self.clock.now())
                if ra is not None and ra > self.p.max_wait_s:
                    return sent.give_up("throttled", f"{status} with Retry-After {ra:.0f} s, longer than max_wait_s")
                if sent.attempts >= self.p.max_attempts:
                    asked = f" (Retry-After {ra:.0f} s)" if ra is not None else ""
                    return sent.give_up("throttled", f"{status} {sent.attempts} times{asked}")
                wait = ra if ra is not None else backoff
                self.gate.hold(host, wait)
                sent.notes.append(f"{status}, waited {wait:.0f} s")
                continue
            if status is None or status >= 500:
                why = error or f"HTTP {status}"
                if sent.attempts >= self.p.max_attempts:
                    sent.notes.append(f"{why} {sent.attempts} times")
                    sent.gave_up = "failed"
                    return sent
                self.gate.hold(host, backoff)
                sent.notes.append(f"{why}, retried after {backoff:.0f} s")
                continue
            return sent

    # helpers ------------------------------------------------------------------------------------------------

    def _get(self, url: str, headers: dict[str, str]) -> httpx.Response:
        """A GET that stops reading at MAX_BODY: a body that large comes back empty, marked too_large."""
        with self.client.stream("GET", url, headers=headers, timeout=self.p.timeout_s) as resp:
            declared = resp.headers.get("content-length", "")
            body, too_large = bytearray(), declared.isdigit() and int(declared) > MAX_BODY
            if not too_large:
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY:
                        too_large = True
                        break
            # The body is already decoded, so the rebuilt response must not claim an encoding or a length.
            kept = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in _TRANSPORT_HEADERS]
            out = httpx.Response(resp.status_code, headers=kept, content=b"" if too_large else bytes(body))
            out.request = resp.request
            out.extensions["too_large"] = too_large
            return out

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

    def _page(self, url: str, prev: dict[str, str], at: datetime) -> Page:
        kept = {k: v for k, v in prev.items() if k in KEEP_HEADERS}
        return Page(url, self.store.get(prev["body_sha"]), kept, at, prev["body_sha"])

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
        headers: dict[str, str] | None = None,
    ) -> None:
        self._seq += 1
        size = len(resp.content) if resp is not None else 0
        if headers is None and resp is not None:
            headers = _keep(resp)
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
                    json.dumps(headers) if headers is not None else None,
                    note,
                ],
            )


def _keep(resp: httpx.Response) -> dict[str, str]:
    return {k: resp.headers[k] for k in KEEP_HEADERS if k in resp.headers}


def _err(e: Exception) -> str:
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
