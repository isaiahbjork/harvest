"""Clocks and the per-host gate: one request at a time per host, with a pause between them."""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...
    def sleep(self, seconds: float) -> None: ...


class RealClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class VirtualClock:
    """Time that moves only when something waits. The sample runs fourteen nights at the real delays,
    and their logs carry the times a real night would have, in a few seconds of wall time."""

    def __init__(self, start: datetime) -> None:
        self._t = start

    def now(self) -> datetime:
        return self._t

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self._t += timedelta(seconds=seconds)

    advance = sleep


class HostGate:
    """Serializes requests per host. A request starts at least `delay` seconds after the previous response
    from that host ended, and not before a time the host asked for (Retry-After)."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        self._last_end: dict[str, datetime] = {}
        self._hold: dict[str, datetime] = {}
        self._guard = threading.Lock()
        self._first: dict[str, threading.Lock] = {}

    def _lock(self, host: str) -> threading.Lock:
        with self._guard:
            return self._locks[host]

    @contextmanager
    def slot(self, host: str, delay: float) -> Iterator[float]:
        """Yields the seconds waited before the request could start."""
        with self._lock(host):
            now = self._clock.now()
            ready = now
            if host in self._last_end:
                ready = max(ready, self._last_end[host] + timedelta(seconds=delay))
            with self._guard:
                ready = max(ready, self._hold.get(host, ready))
            waited = (ready - now).total_seconds()
            self._clock.sleep(waited)
            try:
                yield waited
            finally:
                self._last_end[host] = self._clock.now()

    @contextmanager
    def first(self, key: str) -> Iterator[None]:
        """One caller at a time for `key`, so a robots.txt that two sources on one host both need is
        fetched by the first and read from the fetch log by the second."""
        with self._guard:
            lock = self._first.setdefault(key, threading.Lock())
        with lock:
            yield

    def hold(self, host: str, seconds: float) -> None:
        """No request to `host` before `seconds` from now, e.g. for a Retry-After."""
        until = self._clock.now() + timedelta(seconds=seconds)
        with self._guard:
            self._hold[host] = max(until, self._hold.get(host, until))
