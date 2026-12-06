"""harvest: the command line."""

from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

import httpx
import typer
from rich.console import Console
from rich.table import Table

from .assist import AssistError
from .config import ConfigError, Settings, load
from .contract import price_text
from .crawl import RunExists, RunResult, crawl
from .db import Database
from .politeness import HostGate, RealClock
from .reparse import reparse as do_reparse
from .report import NightReport, night_report, to_markdown
from .source import SourceError, load_file
from .source import load as load_source
from .store import RawStore

app = typer.Typer(no_args_is_help=True, add_completion=False, help="A polite nightly crawler for public catalogs.")
out = Console(highlight=False)
err = Console(stderr=True, highlight=False)

ConfigOpt = Annotated[Path | None, typer.Option("--config", "-c", help="harvest.toml (default: ./harvest.toml)")]
DataOpt = Annotated[Path | None, typer.Option("--data", help="data folder (default: data_dir from harvest.toml)")]
NightOpt = Annotated[str | None, typer.Option("--night", help="YYYY-MM-DD (default: today, UTC)")]

LEVEL_STYLE = {"ok": "green", "info": "cyan", "warn": "yellow", "alert": "bold red"}


def _settings(config: Path | None) -> Settings:
    return load(config)


def _data(settings: Settings, data: Path | None) -> Path:
    return data if data is not None else settings.data_dir


def _date(value: str | None, name: str = "--night") -> date:
    if value is None:
        return datetime.now(UTC).date()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise typer.BadParameter(f"{value!r} is not a date like 2026-11-27", param_hint=name) from None


def _open(data: Path, read_only: bool = False) -> tuple[Database, RawStore]:
    if read_only and not (data / "harvest.duckdb").exists():
        raise ConfigError(f"no harvest data in {data}/ (run `harvest sample` or `harvest nightly` first)")
    return Database(data / "harvest.duckdb", read_only=read_only), RawStore(data / "raw")


def _run_line(r: RunResult) -> str:
    stop = f" [yellow]stopped: {r.stop_reason}[/]" if r.stop_reason else ""
    return f"{r.run_id}: {r.requests} requests, {r.parsed.rows} rows, parse rate {r.parsed.rate:.0%}{stop}"


def _print_report(report: NightReport) -> None:
    out.print(f"[bold]The night of {report.night:%a %b %d, %Y}[/]")
    for s in report.sources:
        style = LEVEL_STYLE[s.level]
        out.print(
            f"  [{style}]{s.level.upper():5}[/] {s.source}: {s.requests} requests, {s.not_modified} not modified, "
            f"parse rate {s.parse_rate:.0%}, {s.rows} rows"
        )
        for a in s.alerts:
            if a.code != "baseline":
                out.print(f"        [{LEVEL_STYLE[a.level]}]{a.message}[/]")


# crawling ---------------------------------------------------------------------------------------------------


@app.command("crawl")
def crawl_source(
    source: Annotated[str, typer.Argument(help="a module name in sources/")],
    night: NightOpt = None,
    replace: Annotated[bool, typer.Option(help="fetch again if this source already ran that night")] = False,
    config: ConfigOpt = None,
    data: DataOpt = None,
) -> None:
    """Crawl one source now, over the network."""
    s = _settings(config)
    src = load_source(source, s.sources_dir)
    db, store = _open(_data(s, data))
    clock = RealClock()
    with httpx.Client(http2=False) as client:
        r = crawl(
            src,
            night=_date(night),
            db=db,
            store=store,
            client=client,
            politeness=s.politeness,
            clock=clock,
            replace=replace,
        )
    out.print(_run_line(r))


@app.command()
def nightly(
    night: NightOpt = None,
    replace: Annotated[bool, typer.Option(help="fetch again sources that already ran that night")] = False,
    config: ConfigOpt = None,
    data: DataOpt = None,
) -> None:
    """Crawl every source in harvest.toml (one thread per source, one request at a time per host), then
    write and print the morning report."""
    s = _settings(config)
    if not s.sources:
        raise ConfigError("harvest.toml lists no sources")
    sources = [load_source(name, s.sources_dir) for name in s.sources]
    folder = _data(s, data)
    db, store = _open(folder)
    when = _date(night)
    clock = RealClock()
    gate = HostGate(clock)  # shared: two sources on one host still take turns
    with httpx.Client() as client, ThreadPoolExecutor(max_workers=len(sources)) as pool:
        jobs = [
            pool.submit(
                crawl,
                src,
                night=when,
                db=db,
                store=store,
                client=client,
                politeness=s.politeness,
                clock=clock,
                gate=gate,
                replace=replace,
            )
            for src in sources
        ]
        for src, job in zip(sources, jobs, strict=True):
            try:
                out.print(_run_line(job.result()))
            except RunExists as e:
                err.print(f"[yellow]{src.name}:[/] {e}")
            except Exception as e:  # crawl() records its own failures; this is anything before the run began
                err.print(f"[red]{src.name}: {type(e).__name__}: {e}[/]")
    report = night_report(db, store, when, s.drift, clock.now())
    reports = folder / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / f"{when}.json").write_text(report.model_dump_json(indent=1))
    (reports / f"{when}.md").write_text(to_markdown(report))
    _print_report(report)
    out.print(f"[dim]Report: {reports / f'{when}.md'}[/]")


# looking at the data ----------------------------------------------------------------------------------------


@app.command()
def report(
    night: NightOpt = None,
    as_json: Annotated[bool, typer.Option("--json", help="print the report as JSON")] = False,
    markdown: Annotated[bool, typer.Option("--md", help="print the report as Markdown")] = False,
    config: ConfigOpt = None,
    data: DataOpt = None,
) -> None:
    """The morning report for a night, computed from the data as it is now (after any reparse)."""
    s = _settings(config)
    db, store = _open(_data(s, data), read_only=True)
    when = _date(night) if night else db.scalar("SELECT max(night) FROM runs")
    if when is None or not db.one("SELECT 1 FROM runs WHERE night = ?", [when]):
        raise ConfigError(f"no runs on {when}")
    rep = night_report(db, store, when, s.drift, datetime.now(UTC))
    if as_json:
        print(rep.model_dump_json(indent=1))
    elif markdown:
        print(to_markdown(rep))
    else:
        _print_report(rep)


@app.command()
def reparse(
    source: Annotated[str, typer.Argument(help="a module name in sources/")],
    since: Annotated[str, typer.Option(help="first night to re-parse, YYYY-MM-DD")],
    until: Annotated[str | None, typer.Option(help="last night (default: the latest)")] = None,
    dry_run: Annotated[bool, typer.Option(help="show the diff, change nothing")] = False,
    module: Annotated[
        Path | None, typer.Option(help="try a module outside sources/, e.g. a draft; always a dry run")
    ] = None,
    show: Annotated[int, typer.Option(help="changes to list")] = 8,
    config: ConfigOpt = None,
    data: DataOpt = None,
) -> None:
    """Run the source's current parser over pages already stored. Nothing is fetched."""
    s = _settings(config)
    if module is not None:
        src = load_file(module)
        if src.name != source:
            raise ConfigError(f"{module}: NAME is {src.name!r}, not {source!r}")
        dry_run = True  # only modules in sources/ write rows
    else:
        src = load_source(source, s.sources_dir)
    folder = _data(s, data)
    db, store = _open(folder)
    first = _date(since, "--since")
    before = {n: _stored_level(folder, n, source) for n in _nights(db, source, first, until)}
    r = do_reparse(db, store, src, first, _date(until, "--until") if until else None, datetime.now(UTC), dry_run)
    out.print(
        f"[bold]reparse {source}[/], {r.since} to {r.until}, parser {r.versions}: "
        f"{r.pages} stored pages, nothing fetched"
    )
    t = Table(box=None, pad_edge=False, header_style="bold")
    for col in ("night", "rows", "filled", "changed", "cleared", "added", "removed"):
        t.add_column(col, justify="left" if col == "night" else "right")
    for n in r.nights:
        t.add_row(
            str(n.night),
            str(n.rows_after),
            *(str(getattr(n, k)) for k in ("filled", "changed", "cleared", "added", "removed")),
        )
    out.print(t)
    if r.changes:
        out.print(f"first {min(show, len(r.changes))} of {len(r.changes)} changes:")
        for c in r.changes[:show]:
            out.print(f"  {c.night}  {c.sku:<16} {c.field:<13} {c.old or '(empty)':>10} -> {c.new or '(empty)'}")
    if dry_run:
        why = f" ({module} is not in sources/)" if module else ""
        out.print(f"[yellow]dry run: nothing written{why}[/]")
        return
    out.print(f"[green]saved as reparse #{r.reparse_id}[/]")
    for n in r.nights:
        now = night_report(db, store, n.night, s.drift, datetime.now(UTC))
        level = next((x.level for x in now.sources if x.source == source), "ok")
        was = before.get(n.night)
        if was and was != level:
            out.print(
                f"  report for {n.night}: {source} was [{LEVEL_STYLE[was]}]{was}[/], "
                f"now [{LEVEL_STYLE[level]}]{level}[/]"
            )


def _nights(db: Database, source: str, since: date, until: str | None) -> list[date]:
    last = _date(until) if until else date.max
    rows = db.rows("SELECT night FROM runs WHERE source = ? AND night BETWEEN ? AND ?", [source, since, last])
    return [r["night"] for r in rows]


def _stored_level(data: Path, night: date, source: str) -> str | None:
    """The level a source had in the report as it was sent that morning."""
    sent = _stored_report(data, night)
    if sent is None:
        return None
    return next((s.level for s in sent.sources if s.source == source), None)


@app.command()
def history(
    source: str,
    sku: str,
    config: ConfigOpt = None,
    data: DataOpt = None,
) -> None:
    """Every night's price and stock for one product."""
    s = _settings(config)
    db, _ = _open(_data(s, data), read_only=True)
    rows = db.rows(
        "SELECT night, price, currency, availability FROM observations WHERE source = ? AND sku = ? ORDER BY night",
        [source, sku],
    )
    if not rows:
        raise ConfigError(f"no rows for {sku} in {source}")
    prev = None
    for r in rows:
        mark = "" if prev is None or (r["price"], r["availability"]) == prev else "  [yellow]changed[/]"
        price = f"{price_text(r['price'])} {r['currency']}" if r["price"] is not None else "(empty)"
        out.print(f"{r['night']}  {price:>14}  {r['availability'] or '(empty)'}{mark}")
        prev = (r["price"], r["availability"])


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
    config: ConfigOpt = None,
    data: DataOpt = None,
) -> None:
    """The read-only lookup API (FastAPI). Docs at /docs."""
    import uvicorn

    from .api import create_app

    s = _settings(config)
    folder = _data(s, data)
    _open(folder, read_only=True)[0].close()
    uvicorn.run(create_app(folder, s.drift), host=host, port=port)


# Claude, off the nightly path --------------------------------------------------------------------------------


@app.command("assist")
def assist_cmd(
    source: Annotated[str, typer.Argument(help="a module name in sources/")],
    night: Annotated[str, typer.Option(help="the night whose report and pages Claude reads, YYYY-MM-DD")],
    module: Annotated[Path | None, typer.Option(help="the module that ran (default: sources/SOURCE.py)")] = None,
    pages: Annotated[int, typer.Option(min=1, max=6, help="stored item pages to show")] = 3,
    model: Annotated[str, typer.Option(help="Claude model")] = "claude-sonnet-5-5",
    out_dir: Annotated[Path, typer.Option("--out", help="where the draft goes")] = Path("drafts"),
    config: ConfigOpt = None,
    data: DataOpt = None,
) -> None:
    """Ask Claude to explain a night's alert and draft the parser fix (or a first parser for a new source).
    One API call. It writes drafts/ and installs nothing."""
    from .assist import Claude, assist

    s = _settings(config)
    folder = _data(s, data)
    src = load_file(module) if module else load_source(source, s.sources_dir)
    if src.name != source:
        raise ConfigError(f"{module}: NAME is {src.name!r}, not {source!r}")
    db, store = _open(folder, read_only=True)
    when = _date(night)
    sent = _stored_report(folder, when)
    rep = sent if sent is not None else night_report(db, store, when, s.drift, datetime.now(UTC))
    mine = next((x for x in rep.sources if x.source == source), None)
    if mine is None:
        raise ConfigError(f"no run of {source} on {when}")
    _load_dotenv(Path(".env"))
    out.print(f"Asking {model} about {source} on {when} ({len(mine.alerts)} alerts, up to {pages} pages)...")
    assert src.path is not None
    d, r = assist(
        source=src,
        module_text=src.path.read_text(),
        report=mine,
        db=db,
        store=store,
        model=Claude(model),
        out_dir=out_dir,
        pages=pages,
    )
    spent = f"${r.cost_usd:.4f}" if r.cost_usd is not None else "cost unknown"
    out.print(f"{r.model}: {r.input_tokens:,} tokens in, {r.output_tokens:,} out, {spent}")
    for w in d.warnings:
        out.print(f"  [yellow]check:[/] {w}")
    out.print(f"Wrote {d.notes}, {d.module} and {d.record}. Nothing is installed. Next:")
    out.print(f"  harvest reparse {source} --since {when} --module {d.module} --data {folder}")


def _stored_report(data: Path, night: date) -> NightReport | None:
    path = data / "reports" / f"{night}.json"
    return NightReport.model_validate_json(path.read_text()) if path.exists() else None


def _load_dotenv(path: Path) -> None:
    """ANTHROPIC_API_KEY from .env, unless the environment already has it. Nothing else is read."""
    if os.environ.get("ANTHROPIC_API_KEY") or not path.exists():
        return
    for line in path.read_text().splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "ANTHROPIC_API_KEY" and value.strip():
            os.environ["ANTHROPIC_API_KEY"] = value.strip().strip("\"'")


# publishing ---------------------------------------------------------------------------------------------------


@app.command()
def export(
    night: Annotated[str, typer.Argument(help="YYYY-MM-DD")],
    out_dir: Annotated[Path, typer.Option("--out", help="folder for NIGHT.json and NIGHT.md")] = Path("examples/live"),
    config: ConfigOpt = None,
    data: DataOpt = None,
) -> None:
    """One night as plain files to commit: the report, the fetch log and the rows (no page bodies)."""
    from .site import snapshot_live

    s = _settings(config)
    folder = _data(s, data)
    when = _date(night)
    sent = _stored_report(folder, when)
    if sent is None:
        raise ConfigError(f"no report for {when} in {folder}/reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{when}.json").write_text(json.dumps(snapshot_live(folder, when), indent=1, default=str) + "\n")
    (out_dir / f"{when}.md").write_text(to_markdown(sent))
    out.print(f"Wrote {out_dir / f'{when}.json'} and {out_dir / f'{when}.md'}")


@app.command()
def site(
    out_dir: Annotated[Path, typer.Option("--out", help="output folder")] = Path("_site"),
    sample_data: Annotated[Path, typer.Option("--sample", help="the sample's data folder")] = Path("data/sample"),
    live: Annotated[Path, typer.Option(help="a night written by `harvest export`")] = Path(
        "examples/live/2026-12-06.json"
    ),
    assist_dir: Annotated[Path, typer.Option("--assist", help="recorded assist runs")] = Path("examples/assist"),
    base_url: Annotated[str, typer.Option(help="where the site is served")] = "https://isaiahbjork.github.io/harvest/",
    config: ConfigOpt = None,
) -> None:
    """The static site on GitHub Pages: the sample's reports, the reparse, the live night and the assist runs."""
    from .site import build

    s = _settings(config)
    written = build(sample_data, live, assist_dir, s.sources_dir, out_dir, base_url, s.drift)
    out.print(f"Wrote {len(written)} pages to {out_dir}/")


# the sample -------------------------------------------------------------------------------------------------


@app.command()
def sample(
    data: Annotated[Path, typer.Option(help="where the sample's data goes")] = Path("data/sample"),
    config: ConfigOpt = None,
) -> None:
    """Fourteen nights over the three local sample sites, at the real politeness settings, on a virtual clock."""
    from .sample.run import run_nights, write_accuracy
    from .sample.world import EVENTS

    s = _settings(config)
    for f in ("harvest.duckdb", "harvest.duckdb.wal"):
        (data / f).unlink(missing_ok=True)
    reports = run_nights(data, s.sources_dir, politeness=s.politeness, drift=s.drift)
    for rep in reports:
        if rep.night in EVENTS:
            out.print(f"[dim]  (on the sample sites: {EVENTS[rep.night]})[/]")
        _print_report(rep)
    acc = json.loads(write_accuracy(data, "nightly").read_text())
    cells = sum(a["cells"] for a in acc)
    correct = sum(a["correct"] for a in acc)
    blobs, size = RawStore(data / "raw").stats()
    out.print(
        f"\n{len(reports)} nights. Raw store: {blobs} distinct bodies, {size / 1e6:.1f} MB. "
        f"Rows match the sample sites on {correct / cells:.2%} of cells. Reports: {data}/reports/"
    )
    out.print(
        "Pellbrook ran with src/harvest/sample/pellbrook_v1.py. The fix for its Nov 27 redesign is "
        "sources/pellbrook.py (parser v2). Apply it to the stored pages:\n"
        f"  harvest reparse pellbrook --since 2026-11-27 --data {data}"
    )


@app.command("sample-sites")
def sample_sites(
    night: Annotated[str, typer.Option(help="which night's catalogs to serve")] = "2026-11-27",
    port: int = 8001,
) -> None:
    """Serve the sample sites over HTTP to look at them in a browser: /pellbrook.test/, /quarrystone.test/, ..."""
    from .sample.serve import serve_sites

    serve_sites(_date(night), port)


def main() -> None:
    try:
        app()
    except (ConfigError, SourceError, RunExists, AssistError, ValueError, KeyError) as e:
        err.print(f"[red]error:[/] {e}")
        sys.exit(2)
