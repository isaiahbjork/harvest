"""One run: one source, one night. Breadth-first from the seeds, one request at a time, then parse."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import date

import httpx

from .catalog import ParseStats, parse_run
from .config import Politeness
from .db import Database
from .fetch import Fetcher
from .politeness import Clock, HostGate
from .source import Source
from .store import RawStore


class RunExists(Exception):
    pass


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: str  # complete | stopped
    stop_reason: str | None
    pages_left: int
    requests: int
    parsed: ParseStats


def run_id_for(source: str, night: date) -> str:
    return f"{source}/{night.isoformat()}"


def crawl(
    source: Source,
    *,
    night: date,
    db: Database,
    store: RawStore,
    client: httpx.Client,
    politeness: Politeness,
    clock: Clock,
    gate: HostGate | None = None,
    replace: bool = False,
) -> RunResult:
    run_id = run_id_for(source.name, night)
    if db.one("SELECT 1 FROM runs WHERE run_id = ?", [run_id]):
        if not replace:
            raise RunExists(f"{run_id} already ran; pass --replace to fetch it again")
        delete_run(db, run_id)
    with db.tx() as cur:
        cur.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, NULL, 'running', NULL, 0, ?)",
            [run_id, source.name, night, clock.now(), politeness.header],
        )
    fetcher = Fetcher(
        run_id=run_id,
        client=client,
        db=db,
        store=store,
        politeness=politeness,
        clock=clock,
        gate=gate or HostGate(clock),
    )

    queue = deque(source.seeds)
    seen = set(queue)
    requests, status, stop, left = 0, "complete", None, 0
    while queue:
        if requests >= politeness.max_pages:
            status, stop, left = "stopped", f"page budget ({politeness.max_pages}) reached", len(queue)
            break
        url = queue.popleft()
        result = fetcher.get(url)
        requests += 1
        found = source.next_urls(result.page) if result.page is not None else []
        if result.location and source.in_scope(result.location):
            found.append(result.location)
        for nxt in found:
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
        if result.stop:
            unfetched = 1 if result.outcome in ("throttled", "refused", "robots") else 0
            status, stop, left = "stopped", result.stop, len(queue) + unfetched
            break

    with db.tx() as cur:
        cur.execute(
            "UPDATE runs SET finished_at = ?, status = ?, stop_reason = ?, pages_left = ? WHERE run_id = ?",
            [clock.now(), status, stop, left, run_id],
        )
    parsed = parse_run(db, store, source, run_id)
    return RunResult(run_id, status, stop, left, requests, parsed)


def delete_run(db: Database, run_id: str) -> None:
    with db.tx() as cur:
        for table in ("fetches", "parses", "observations", "robots_changes", "runs"):
            cur.execute(f"DELETE FROM {table} WHERE run_id = ?", [run_id])
