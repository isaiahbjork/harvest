"""One run: one source, one night. Breadth-first, one request at a time, then parse.

A run that stops early (the page budget, a host that asked to be left alone, errors) saves what was still
queued, and the next night starts there before going back to the seeds. So a catalog larger than one night's
budget is covered over several nights instead of the same first pages being fetched every night.
"""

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
    status: str  # complete | stopped | failed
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
            "INSERT INTO runs (run_id, source, night, started_at, status, user_agent) VALUES (?, ?, ?, ?, ?, ?)",
            [run_id, source.name, night, clock.now(), "running", politeness.header],
        )
    # Last night's leftovers, and everything they lead to, come before the seeds.
    queue = deque(dict.fromkeys(_queue_left(db, source.name, night)))
    seeds = [s for s in source.seeds if s not in queue]
    seen = {*queue, *seeds}
    requests, status, stop = 0, "complete", None
    left: list[str] = []
    link_errors, link_error = 0, None
    try:
        fetcher = Fetcher(
            run_id=run_id,
            client=client,
            db=db,
            store=store,
            politeness=politeness,
            clock=clock,
            gate=gate or HostGate(clock),
        )
        while queue or seeds:
            if not queue:
                queue.extend(seeds)
                seeds = []
            if requests >= politeness.max_pages:
                status, stop, left = "stopped", f"page budget ({politeness.max_pages}) reached", list(queue)
                break
            url = queue.popleft()
            result = fetcher.get(url)
            requests += 1
            try:
                found = source.next_urls(result.page) if result.page is not None else []
            except Exception as e:  # a bug in links() costs that page's links, not the night
                link_errors += 1
                link_error = link_error or f"{url}: {type(e).__name__}: {e}"
                found = []
            if result.location and source.in_scope(result.location):
                found.append(result.location)
            for nxt in found:
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
            if result.stop:
                unfetched = [url] if result.outcome in ("throttled", "refused", "robots") else []
                status, stop, left = "stopped", result.stop, [*unfetched, *queue]
                break
    except Exception as e:  # recorded and reported; the other sources' nights go on
        status, stop, left = "failed", f"{type(e).__name__}: {e}", list(queue)

    with db.tx() as cur:
        cur.execute(
            """UPDATE runs SET finished_at = ?, status = ?, stop_reason = ?, pages_left = ?, link_errors = ?,
               link_error = ? WHERE run_id = ?""",
            [clock.now(), status, stop, len(left), link_errors, link_error, run_id],
        )
        if left:
            cur.executemany("INSERT INTO queue_left VALUES (?, ?, ?)", [[run_id, i, u] for i, u in enumerate(left)])
    try:
        parsed = parse_run(db, store, source, run_id)
    except Exception as e:  # parse() errors are caught per page; this is is_item() or the database
        status, stop = "failed", f"parsing crashed: {type(e).__name__}: {e}"
        with db.tx() as cur:
            cur.execute("UPDATE runs SET status = ?, stop_reason = ? WHERE run_id = ?", [status, stop, run_id])
        parsed = ParseStats(0, 0, 0)
    return RunResult(run_id, status, stop, len(left), requests, parsed)


def _queue_left(db: Database, source: str, night: date) -> list[str]:
    """What the source's previous run had not fetched, if it stopped early."""
    last = db.one(
        "SELECT run_id, status FROM runs WHERE source = ? AND night < ? ORDER BY night DESC LIMIT 1", [source, night]
    )
    if last is None or last["status"] == "complete":
        return []
    return [r["url"] for r in db.rows("SELECT url FROM queue_left WHERE run_id = ? ORDER BY pos", [last["run_id"]])]


def delete_run(db: Database, run_id: str) -> None:
    with db.tx() as cur:
        for table in ("fetches", "parses", "observations", "robots_changes", "queue_left", "runs"):
            cur.execute(f"DELETE FROM {table} WHERE run_id = ?", [run_id])
