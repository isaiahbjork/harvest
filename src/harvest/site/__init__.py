"""The GitHub Pages site: the sample's fourteen morning reports, the reparse that fixed three of them, a real
crawl of two storefronts, and the two recorded `harvest assist` runs.

Python writes static HTML from the data folders. There is no build step and no script on the pages.
"""

from __future__ import annotations

import difflib
import html
import json
import re
import shutil
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ..config import Drift
from ..contract import price_text
from ..db import Database
from ..report import LEVELS, NightReport, SourceNight, night_report
from ..sample.run import V1_PATH, accuracy_table, morning
from ..sample.world import EVENTS
from ..store import RawStore

ASSETS = Path(__file__).parent / "assets"
REPO = "https://github.com/isaiahbjork/harvest"
PAGES = [("index.html", "Mornings"), ("fix.html", "The fix"), ("live.html", "Live crawl"), ("assist.html", "Claude")]
KIND = {
    "pellbrook": "plain HTML, a spec table per part",
    "quarrystone": "JSON-LD, found through sitemap.xml",
    "ferrowind": "a JavaScript app, read through the JSON endpoint it loads",
    "hearthwood": "a GitHub Pages storefront, JSON-LD",
    "signal_loss": "a GitHub Pages storefront, JSON-LD",
}
MARK = (
    '<svg viewBox="0 0 20 20" aria-hidden="true"><rect x="1" y="1" width="18" height="18" rx="5" fill="#1a1a1a" '
    'stroke="#343434"/><path d="M10 16.5V4.5M10 9 7 6.5M10 9l3-2.5M10 13l-3-2.5M10 13l3-2.5" fill="none" '
    'stroke="#ec5c13" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


def h(x: Any) -> str:
    return html.escape("" if x is None else str(x))


def a(x: str) -> str:
    """For meta content: apostrophes stay as they are, because link previews (Upwork's among them) show an
    escaped one as &#x27;."""
    return html.escape(x, quote=False).replace('"', "&quot;")


def n(x: Any) -> str:
    return f"{int(x):,}"


def pct(x: float, places: int = 0) -> str:
    return f"{x:.{places}%}"


def day(d: date) -> str:
    return f"{d:%b} {d.day}"


def page(name: str, title: str, desc: str, body: str, base_url: str, current: str | None = None) -> str:
    current = current or name
    nav = "".join(f'<a href="{f}"{" aria-current=page" if f == current else ""}>{label}</a>' for f, label in PAGES)
    og = base_url.rstrip("/") + "/" if base_url else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{h(title)}</title>
<meta name="description" content="{a(desc)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="harvest">
<meta property="og:title" content="{a(title)}">
<meta property="og:description" content="{a(desc)}">
<meta property="og:url" content="{a(og + ("" if name == "index.html" else name))}">
<meta property="og:image" content="{h(og)}og.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="harvest: a polite nightly crawler with a morning health report. Signed Isaiah Bjorklund.">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{a(title)}">
<meta name="twitter:description" content="{a(desc)}">
<meta name="twitter:image" content="{h(og)}og.png">
<meta name="author" content="Isaiah Bjorklund">
<link rel="icon" href="data:image/svg+xml,{h(MARK.replace('"', "'").replace("#", "%23"))}">
<link rel="stylesheet" href="assets/style.css">
</head>
<body>
<header class="shell top">
  <a class="brand" href="index.html">{MARK}harvest</a>
  <nav>{nav}</nav>
  <a class="gh" href="{REPO}">GitHub</a>
</header>
<main class="shell">
{body}
</main>
<footer class="foot shell">
  <span>Sample data: Pellbrook Fasteners, Quarrystone Valve Co. and Ferrowind Bearings are invented; their catalogs
  are generated from a seed and served in-process. The live crawl reads two storefronts the author built on GitHub
  Pages.</span>
  <span>Built by <a href="https://isaiahbjork.com">Isaiah Bjorklund</a> · <a href="{REPO}">source</a> · MIT</span>
</footer>
</body>
</html>
"""


def level_tag(level: str) -> str:
    return f'<span class="lv lv-{level}">{level.upper()}</span>'


def md(text: str) -> str:
    """The little Markdown the recorded replies use: paragraphs, bullets, **bold**, `code`."""

    def inline(s: str) -> str:
        s = h(s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        return re.sub(r"`([^`]+)`", r"<code>\1</code>", s)

    out, items = [], []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.strip().splitlines()
        if all(line.lstrip().startswith(("- ", "* ")) for line in lines):
            items = [f"<li>{inline(line.lstrip()[2:])}</li>" for line in lines]
            out.append(f"<ul>{''.join(items)}</ul>")
        elif lines[0].startswith("#"):
            out.append(f"<h3>{inline(lines[0].lstrip('# '))}</h3>")
        else:
            head = [x for x in lines if not x.lstrip().startswith(("- ", "* "))]
            rest = [x for x in lines if x.lstrip().startswith(("- ", "* "))]
            out.append(f"<p>{inline(' '.join(head))}</p>")
            if rest:
                out.append(f"<ul>{''.join(f'<li>{inline(x.lstrip()[2:])}</li>' for x in rest)}</ul>")
    return "\n".join(out)


# the data -----------------------------------------------------------------------------------------------------


class Sample:
    """Everything the sample pages show, read once."""

    def __init__(self, data: Path, drift: Drift) -> None:
        reports = sorted((data / "reports").glob("*.json"))
        if not reports:
            raise SystemExit(f"no reports in {data}/reports: run `harvest sample` first")
        self.sent = {r.night: r for r in (NightReport.model_validate_json(p.read_text()) for p in reports)}
        db = Database(data / "harvest.duckdb", read_only=True)
        store = RawStore(data / "raw")
        try:
            self.now = {d: night_report(db, store, d, drift, morning(d)) for d in self.sent}
            self.reparses = db.rows("SELECT * FROM reparses ORDER BY reparse_id")
            self.changes = db.rows("SELECT * FROM reparse_changes ORDER BY reparse_id, night, sku, field LIMIT 9")
            self.per_night = db.rows(
                """SELECT reparse_id, night, count(*) FILTER (WHERE old IS NULL) AS filled,
                          count(*) FILTER (WHERE old IS NOT NULL AND new IS NOT NULL) AS changed,
                          count(*) FILTER (WHERE new IS NULL) AS cleared
                   FROM reparse_changes GROUP BY ALL ORDER BY reparse_id, night"""
            )
            self.totals = (
                db.one(
                    """SELECT count(*) AS requests,
                          count(*) FILTER (WHERE outcome = 'not_modified') AS not_modified,
                          count(*) FILTER (WHERE outcome IN ('failed', 'throttled', 'refused')) AS failed,
                          count(*) FILTER (WHERE outcome = 'robots') AS robots,
                          sum(bytes) AS bytes
                   FROM fetches WHERE kind = 'page'"""
                )
                or {}
            )
            self.gaps = db.rows(
                """SELECT split_part(url, '/', 3) AS host, min(gap) AS gap FROM (
                     SELECT url, epoch(requested_at - lag(requested_at) OVER (PARTITION BY run_id ORDER BY seq)) AS gap
                     FROM fetches) WHERE gap IS NOT NULL GROUP BY host ORDER BY host"""
            )
        finally:
            db.close()
        self.blobs, self.raw_bytes = store.stats()
        before = data / "accuracy-nightly.json"
        self.acc_before = json.loads(before.read_text()) if before.exists() else []
        self.acc_after: list[dict[str, Any]] = accuracy_table(data)

    def acc(self, rows: list[dict[str, Any]], source: str | None = None, night: date | None = None) -> float:
        pick = [
            a for a in rows if (source is None or a["source"] == source) and (night is None or a["night"] == str(night))
        ]
        cells = sum(a["cells"] for a in pick)
        return sum(a["correct"] for a in pick) / cells if cells else 1.0


def snapshot_live(data: Path, night: date) -> dict[str, Any]:
    """One real night as plain JSON (the report, the fetch log and the rows), small enough to commit."""
    sent = NightReport.model_validate_json((data / "reports" / f"{night}.json").read_text())
    db = Database(data / "harvest.duckdb", read_only=True)
    try:
        fetches = db.rows(
            """SELECT r.source, f.seq, f.url, f.kind, f.status, f.outcome, f.bytes, f.attempts,
                      round(f.waited_s, 2) AS waited_s, f.requested_at, r.user_agent
               FROM fetches f JOIN runs r USING (run_id) WHERE r.night = ? ORDER BY f.requested_at""",
            [night],
        )
        rows = db.rows(
            """SELECT source, sku, name, brand, category, price, currency, availability, url
               FROM observations WHERE night = ? ORDER BY source, sku""",
            [night],
        )
    finally:
        db.close()
    for f in fetches:
        f["requested_at"] = f["requested_at"].astimezone(UTC).isoformat()
    for r in rows:
        r["price"] = price_text(r["price"])
    return {"night": str(night), "report": json.loads(sent.model_dump_json()), "fetches": fetches, "rows": rows}


# pages --------------------------------------------------------------------------------------------------------


def grid(s: Sample) -> str:
    nights = sorted(s.sent)
    names = [x.source for x in s.sent[nights[-1]].sources]
    names = sorted(names, key=lambda x: (x != "pellbrook", x))
    marks = {d: i for i, d in enumerate(sorted(EVENTS), 1)}
    head = "".join(
        f'<th><a href="night-{d}.html">{d.day}</a>{f"<sup>{marks[d]}</sup>" if d in marks else ""}</th>' for d in nights
    )

    def cell(rep: NightReport, src: str, d: date) -> str:
        one = next((x for x in rep.sources if x.source == src), None)
        lv = one.level if one else "none"
        return f'<td><a class="sq sq-{lv}" href="night-{d}.html" title="{h(src)}, {day(d)}: {lv}"></a></td>'

    body = []
    for src in names:
        body.append(f'<tr><th class="src">{h(src)}</th>{"".join(cell(s.sent[d], src, d) for d in nights)}</tr>')
        if any(_level(s.sent[d], src) != _level(s.now[d], src) for d in nights):
            after = "".join(
                cell(s.now[d], src, d) if _level(s.sent[d], src) != _level(s.now[d], src) else "<td></td>"
                for d in nights
            )
            body.append(f'<tr class="after"><th class="src">after the reparse</th>{after}</tr>')
    events = "".join(f"<li><sup>{marks[d]}</sup> {day(d)}: {h(EVENTS[d])}</li>" for d in sorted(EVENTS))
    legend = "".join(f'<span><i class="sq sq-{lv}"></i>{lv}</span>' for lv in LEVELS)
    return f"""<div class="grid scroll"><table>
<thead><tr><th class="src">Nov</th>{head}</tr></thead>
<tbody>{"".join(body)}</tbody></table></div>
<div class="legend">{legend}<span class="muted">INFO on the first two nights: building a baseline</span></div>
<ol class="events">{events}</ol>"""


def _level(rep: NightReport, src: str) -> str:
    return next((x.level for x in rep.sources if x.source == src), "none")


def index_page(s: Sample, base_url: str) -> str:
    t = s.totals
    first, last = min(s.sent), max(s.sent)
    alerts = sum(1 for r in s.sent.values() for x in r.sources if x.level == "alert")
    fixed = sum(
        1 for d in s.sent for x in s.sent[d].sources if x.level == "alert" and _level(s.now[d], x.source) != "alert"
    )
    before, after = s.acc(s.acc_before), s.acc(s.acc_after)
    missing = sum(a["catalog"] - round(a["coverage"] * a["catalog"]) for a in s.acc_after)
    gaps = "".join(f"<dt>{h(g['host'])}</dt><dd>{g['gap']:.1f} s</dd>" for g in s.gaps)
    body = f"""
<section class="head">
  <div>
    <p class="label">Morning health reports · sample data · {day(first)} to {day(last)}, 2026</p>
    <h1>Fourteen nights over three catalogs</h1>
    <p>harvest crawled three parts catalogs every night at its real politeness settings, on a virtual clock: plain
    HTML (Pellbrook), JSON-LD behind a sitemap (Quarrystone) and a JavaScript app read through the JSON endpoint it
    loads (Ferrowind). Each square is one source's morning report. On night 12 Pellbrook redesigned its product
    pages; the parser kept running and the rows came back without prices.</p>
  </div>
  <div class="verdict"><span class="dot"></span>{alerts} alerts, {fixed} fixed by one reparse</div>
</section>
{grid(s)}
<div class="flow">
  <div><p class="label">fetching</p><div class="big">{n(t.get("requests", 0))}<span>page requests</span></div>
    <dl><dt>answered 304 Not Modified</dt><dd>{pct(t.get("not_modified", 0) / max(t.get("requests", 1), 1))}</dd>
    <dt>failed, throttled or refused</dt><dd>{n(t.get("failed", 0))}</dd>
    <dt>raw store</dt><dd>{n(s.blobs)} bodies, {s.raw_bytes / 1e6:.1f} MB</dd></dl></div>
  <div><p class="label">rows vs the sites' real state</p><div class="big">{pct(after, 2)}<span>of cells right</span></div>
    <dl><dt>as crawled</dt><dd>{pct(before, 2)}</dd>
    <dt>after the reparse</dt><dd>{pct(after, 2)}</dd>
    <dt>parts with no row</dt><dd>{n(missing)}, all on {day(date(2026, 11, 23))}</dd></dl></div>
  <div><p class="label">politeness</p><div class="big">1<span>request at a time per host</span></div>
    <dl><dt class="muted">shortest gap between requests</dt><dd></dd>{gaps}</dl></div>
</div>
<h2>What the reports caught</h2>
<div class="cards3">
  <a class="card" href="night-2026-11-19.html"><p class="label">{day(date(2026, 11, 19))} · info</p>
    <p>Quarrystone's robots.txt added <code>Disallow: /search</code> and <code>Crawl-delay: 5</code>. The report quotes
    the change; the crawler slowed to one request every 5 seconds the same night.</p></a>
  <a class="card" href="night-2026-11-23.html"><p class="label">{day(date(2026, 11, 23))} · warn</p>
    <p>Pellbrook answered 503 with <code>Retry-After: 120</code>. harvest waited it out three times, then stopped and
    left 60 pages for the next night instead of pressing on.</p></a>
  <a class="card" href="night-2026-11-27.html"><p class="label">{day(date(2026, 11, 27))} · alert</p>
    <p>Pellbrook's new buy box: price, currency and stock empty on 60% of rows, then 100%. Parse rate stayed at 100%,
    which is why harvest checks fill rates per field.</p></a>
</div>
<p class="sub more"><a href="fix.html">How the three alert nights were fixed without fetching anything again →</a></p>
"""
    return page(
        "index.html",
        "harvest · fourteen morning reports",
        "A polite nightly crawler with a morning health report, over 14 nights of sample data: a robots.txt change, "
        "a 503, and a redesign that emptied prices for three nights, fixed by re-parsing the stored pages "
        f"({pct(before, 2)} of cells right before the fix, {pct(after, 2)} after) without fetching again.",
        body,
        base_url,
    )


def fill_rows(x: SourceNight) -> str:
    out = []
    for f, v in x.fill.items():
        usual = x.fill_usual.get(f)
        mark = f'<b style="left:{usual * 100:.1f}%"></b>' if usual is not None else ""
        low = " low" if usual is not None and v < usual - 0.2 else ""
        out.append(
            f'<div class="fill{low}"><span>{h(f)}</span><span class="bar"><i style="width:{v * 100:.1f}%"></i>{mark}'
            f'</span><span class="num">{pct(v)}</span></div>'
        )
    return "".join(out)


def source_card(x: SourceNight, after: SourceNight | None = None) -> str:
    alerts = "".join(
        f'<li class="al al-{a.level}"><span>{h(a.message)}</span>'
        + "".join(f"<code>{h(u)}</code>" for u in a.examples)
        + "</li>"
        for a in x.alerts
    )
    started = x.started_at.astimezone(UTC)
    change = f" ({x.rows - x.rows_prev:+d})" if x.rows_prev is not None else ""
    note = ""
    if after is not None and after.level != x.level:
        fills = ", ".join(f"{f} {pct(v)}" for f, v in after.fill.items() if v != x.fill.get(f))
        note = (
            f'<p class="after-note">After the reparse: {level_tag(after.level)} '
            f"<span>{h(fills)}. Same stored pages, parser v{max(after.parser_versions or [0])}.</span></p>"
        )
    return f"""<article class="src-card">
<header>{level_tag(x.level)}<h3>{h(x.source)}</h3><span class="muted">{h(KIND.get(x.source, ""))}</span></header>
{f'<ul class="alerts">{alerts}</ul>' if alerts else ""}
<div class="src-body">
<dl class="kv">
<dt>started</dt><dd>{started:%H:%M} UTC, {h(x.status)}</dd>
<dt>requests</dt><dd>{x.requests} in {x.seconds / 60:.1f} min</dd>
<dt>fetched / 304 / failed</dt><dd>{x.fetched} / {x.not_modified} / {x.failed}</dd>
<dt>received</dt><dd>{x.kilobytes:.0f} KB</dd>
<dt>parse rate</dt><dd>{pct(x.parse_rate)} ({x.parsed_ok}/{x.item_pages})</dd>
<dt>rows</dt><dd>{x.rows}{change}</dd>
</dl>
<div class="fills"><p class="label">fields filled · <b class="tick"></b> usual</p>{fill_rows(x)}</div>
</div>
{note}
</article>"""


def night_page(s: Sample, d: date, base_url: str) -> str:
    nights = sorted(s.sent)
    i = nights.index(d)
    prev = f'<a href="night-{nights[i - 1]}.html">← {day(nights[i - 1])}</a>' if i else "<span></span>"
    nxt = f'<a href="night-{nights[i + 1]}.html">{day(nights[i + 1])} →</a>' if i + 1 < len(nights) else "<span></span>"
    rep = s.sent[d]
    event = f'<p class="event">On the sample sites that night: {h(EVENTS[d])}</p>' if d in EVENTS else ""
    cards = "".join(
        source_card(x, next((y for y in s.now[d].sources if y.source == x.source), None)) for x in rep.sources
    )
    body = f"""
<section class="head">
  <div>
    <p class="label">Morning report · night {i + 1} of {len(nights)} · sample data · as sent at
    {rep.generated_at.astimezone(UTC):%H:%M} UTC</p>
    <h1>The night of {d:%a %b} {d.day}, {d.year}</h1>
    {event}
  </div>
  <div class="verdict">{level_tag(rep.level)}</div>
</section>
<div class="pager">{prev}<a href="index.html">all nights</a>{nxt}</div>
{cards}
<p class="sub end">The same report as Markdown and JSON is what <code>harvest nightly</code> writes to
<code>data/reports/</code>; <code>harvest report --night {d}</code> recomputes it from the data as it is now.</p>
"""
    alerts = [a.message for x in rep.sources for a in x.alerts if a.code != "baseline"]
    desc = f"harvest's morning report for {d:%b} {d.day}, 2026 (sample data). " + (
        " ".join(alerts[:2]) if alerts else "All sources OK."
    )
    return page(f"night-{d}.html", f"harvest · the night of {day(d)}", desc, body, base_url, current="index.html")


def fix_page(s: Sample, v1: str, v2: str, base_url: str) -> str:
    r = s.reparses[0] if s.reparses else None
    if r is None:
        raise SystemExit("no reparse in the sample data: run `harvest reparse pellbrook --since 2026-11-27` first")
    rows = "".join(
        f'<tr><td class="k">{p["night"]}</td><td class="num">{p["filled"]}</td><td class="num">{p["changed"]}</td>'
        f'<td class="num">{p["cleared"]}</td><td>{level_tag(_level(s.sent[p["night"]], r["source"]))} → '
        f"{level_tag(_level(s.now[p['night']], r['source']))}</td></tr>"
        for p in s.per_night
        if p["reparse_id"] == r["reparse_id"]
    )
    changes = "".join(
        f'<tr><td class="k">{c["night"]}</td><td class="k">{h(c["sku"])}</td><td>{h(c["field"])}</td>'
        f'<td class="zero">{h(c["old"] or "(empty)")}</td><td>{h(c["new"])}</td></tr>'
        for c in s.changes
    )
    diff = diff_html(_code(v1), _code(v2), "src/harvest/sample/pellbrook_v1.py", "sources/pellbrook.py")
    before = s.acc(s.acc_before, "pellbrook")
    after = s.acc(s.acc_after, "pellbrook")
    body = f"""
<section class="head">
  <div>
    <p class="label">Reparse · sample data</p>
    <h1>Three wrong nights, fixed from the raw store</h1>
    <p>Every page body harvest receives is kept, compressed and named by its SHA-256, with its URL, headers and time in
    the fetch log. So when a parser turns out to have been wrong, the fix is a code change plus one command that runs
    the new parser over the pages already stored. Nothing is fetched again, and every changed cell is recorded.</p>
  </div>
  <div class="verdict"><span class="dot"></span>{n(r["cells_filled"])} cells filled, {n(r["cells_changed"])} changed</div>
</section>
<pre class="cmd"><span class="muted">$</span> harvest reparse {h(r["source"])} --since {r["since"]}</pre>
<div class="two">
<div>
<h2>Per night</h2>
<p class="sub">{r["pages"]} stored pages, parser {h(r["parser_versions"])}. The report for each night is recomputed
from the corrected rows.</p>
<table class="tbl"><thead><tr><th>night</th><th class="num">filled</th><th class="num">changed</th>
<th class="num">cleared</th><th>report</th></tr></thead><tbody>{rows}</tbody></table>
</div>
<div>
<h2>Pellbrook's rows against the site</h2>
<p class="sub">Share of cells equal to what the sample site really showed, all fourteen nights.</p>
<div class="bars2">
<div><span>as crawled</span><span class="bar"><i style="width:{before * 100:.1f}%"></i></span><span class="num">{pct(before, 2)}</span></div>
<div><span>after the reparse</span><span class="bar acc"><i style="width:{after * 100:.1f}%"></i></span><span class="num">{pct(after, 2)}</span></div>
</div>
<p class="sub">What stays wrong is Nov 23: the run stopped on a 503 and never fetched 60 pages, so there is nothing
stored to re-parse. The next night fetched them.</p>
</div>
</div>
<h2>The first changes</h2>
<p class="sub">From the <code>reparse_changes</code> table: night, part, field, old value, new value.</p>
<div class="scroll"><table class="tbl"><thead><tr><th>night</th><th>sku</th><th>field</th><th>was</th><th>now</th></tr>
</thead><tbody>{changes}</tbody></table></div>
<h2>The fix</h2>
<p class="sub">Read the new buy box, and keep reading the old layout so a reparse of older nights changes nothing.
Claude wrote the same fix from the alert and three stored pages: <a href="assist.html">see the recorded run</a>.</p>
{diff}
"""
    return page(
        "fix.html",
        "harvest · fixing three nights with a reparse",
        f"A redesign emptied prices for three nights. The fixed parser re-ran over {r['pages']} stored pages: "
        f"{r['cells_filled']} cells filled, nothing fetched again, and the reports went from alert to OK.",
        body,
        base_url,
    )


def _code(module: str) -> str:
    """A module from its first import on: the docstrings say different things and are not the fix."""
    lines = module.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(("import ", "from "))), 0)
    return "\n".join(lines[start:])


def given_module(prompt: str) -> str:
    """The module text as it was in a recorded prompt: the first python block."""
    m = re.search(r"```python\n(.*?)\n```", prompt, re.S)
    return m.group(1) + "\n" if m else ""


def diff_html(a: str, b: str, name_a: str, name_b: str) -> str:
    lines = []
    for line in difflib.unified_diff(a.splitlines(), b.splitlines(), name_a, name_b, n=2, lineterm=""):
        cls = "add" if line.startswith("+") else "del" if line.startswith("-") else "hunk" if line[:2] == "@@" else ""
        if line.startswith(("+++", "---")):
            cls = "file"
        lines.append(f'<span class="{cls}">{h(line)}</span>')
    return f'<pre class="diff">{"".join(lines)}</pre>'


def live_page(live: dict[str, Any], base_url: str) -> str:
    rep = NightReport.model_validate(live["report"])
    fetches = live["fetches"]
    t0 = datetime.fromisoformat(fetches[0]["requested_at"])
    span = (datetime.fromisoformat(fetches[-1]["requested_at"]) - t0).total_seconds() or 1
    colors = {name: i for i, name in enumerate(sorted({f["source"] for f in fetches}))}
    ticks = "".join(
        f'<line class="t{colors[f["source"]]}" x1="{x:.1f}" x2="{x:.1f}" y1="8" y2="40"><title>{h(f["url"])}</title></line>'
        for f in fetches
        for x in [20 + 960 * (datetime.fromisoformat(f["requested_at"]) - t0).total_seconds() / span]
    )
    axis = "".join(f'<text x="{20 + 960 * s / span:.1f}" y="58">{s:.0f} s</text>' for s in range(0, int(span) + 1, 10))
    key = "".join(f'<span><i class="t{i}"></i>{h(name)}</span>' for name, i in colors.items())
    log = "".join(
        f'<tr><td class="num">{(datetime.fromisoformat(f["requested_at"]) - t0).total_seconds():.1f}</td>'
        f'<td class="k">{h(f["source"])}</td><td class="k url">{h(f["url"].replace("https://isaiahbjork.github.io", ""))}</td>'
        f'<td class="num">{f["status"]}</td><td>{h(f["outcome"] if f["kind"] == "page" else "robots.txt: none, all allowed")}</td>'
        f'<td class="num">{f["bytes"] / 1000:.0f} KB</td><td class="num">{f["waited_s"]:.1f} s</td></tr>'
        for f in fetches
    )
    rows = "".join(
        f'<tr><td class="k">{h(r["source"])}</td><td class="k">{h(r["sku"])}</td><td>{h(r["name"])}</td>'
        f'<td class="num">{h(r["price"])} {h(r["currency"])}</td><td>{h(r["availability"])}</td>'
        f'<td class="{"zero" if r["category"] is None else ""}">{h(r["category"] or "(not on the page)")}</td></tr>'
        for r in live["rows"]
    )
    cards = "".join(source_card(x) for x in rep.sources)
    ua = fetches[0]["user_agent"]
    body = f"""
<section class="head">
  <div>
    <p class="label">Recorded run · real network · {day(rep.night)}, {rep.night.year}</p>
    <h1>A real night, two storefronts</h1>
    <p><code>harvest nightly</code> over two shops the author built on GitHub Pages, from a laptop, with the settings in
    <code>harvest.toml</code>. Both sources live on one host, so they took turns: one request at a time, two seconds
    apart, {len(fetches)} requests in {span:.0f} seconds. The host has no robots.txt (404), which RFC 9309 reads as
    "everything allowed".</p>
  </div>
  <div class="verdict">{level_tag(rep.level)}</div>
</section>
<div class="timeline">
<svg viewBox="0 0 1000 64" role="img" aria-label="{len(fetches)} requests to one host, evenly spaced">
<line class="base" x1="20" x2="980" y1="24" y2="24"></line>{ticks}{axis}</svg>
<div class="legend">{key}<span class="muted">user agent <code>{h(ua)}</code></span></div>
</div>
<h2>The morning report</h2>
<p class="sub">The first night of a source builds its baseline, so the drift checks are quiet. Category is empty on both
shops because their pages do not state one; the parsers leave it empty rather than guess.</p>
{cards}
<h2>Fetch log</h2>
<p class="sub">Every request, in order, from the <code>fetches</code> table. Waited is the time spent on politeness
before the request went out.</p>
<div class="scroll"><table class="tbl"><thead><tr><th class="num">t</th><th>source</th><th>path</th><th class="num">status</th>
<th>outcome</th><th class="num">size</th><th class="num">waited</th></tr></thead><tbody>{log}</tbody></table></div>
<h2>Rows</h2>
<div class="scroll"><table class="tbl"><thead><tr><th>source</th><th>sku</th><th>name</th><th class="num">price</th>
<th>availability</th><th>category</th></tr></thead><tbody>{rows}</tbody></table></div>
"""
    return page(
        "live.html",
        "harvest · a recorded crawl of two storefronts",
        f"A real harvest night over two GitHub Pages storefronts: {len(fetches)} requests to one host, one at a time, "
        f"2 seconds apart; robots.txt checked; {len(live['rows'])} products parsed from JSON-LD.",
        body,
        base_url,
    )


def assist_page(runs: list[tuple[dict[str, Any], str, str, str]], base_url: str) -> str:
    """runs: (record, the module Claude was given, its name, a sentence on how the draft scored)."""
    parts = []
    spent = sum(r[0]["cost_usd"] or 0 for r in runs)
    for rec, given, given_name, score in runs:
        explanation, code = _split(rec["reply"])
        parts.append(f"""
<section class="run">
<header><p class="label">{h(rec["model"])} · {n(rec["input_tokens"])} tokens in · {n(rec["output_tokens"])} out ·
${rec["cost_usd"]:.4f} · {h(rec["requested_at"][:10])}</p>
<h2>{h(rec["source"])}, the night of {h(rec["night"])}</h2></header>
<p class="sub ctx">{CONTEXT.get(rec["source"], "")}</p>
<pre class="cmd"><span class="muted">$</span> harvest assist {h(rec["source"])} --night {h(rec["night"])}</pre>
<div class="two">
<div class="reply">{md(explanation)}</div>
<div><p class="label">the draft against the hand-written parser</p><p class="score">{score}</p>
<p class="sub">Pages Claude was shown: {"".join(f"<code>{h(u)}</code> " for u in rec["pages"])}</p></div>
</div>
<details><summary>The draft, as a diff against the module that ran ({h(given_name)})</summary>
{diff_html(given, code, given_name, "drafts/" + rec["source"] + ".py")}</details>
</section>""")
    body = f"""
<section class="head">
  <div>
    <p class="label">Recorded runs · Claude Sonnet 5.5 · ${spent:.2f} for both</p>
    <h1>Claude drafts parsers, off the nightly path</h1>
    <p>The nightly crawl never calls a model: parsers are plain Python with tests. <code>harvest assist</code> is for the
    person who maintains them. It shows Claude the night's report, a few stored pages (with their previous versions when
    a layout changed) and the module that ran, and writes a draft to <code>drafts/</code>. Nothing is installed:
    <code>harvest reparse --module drafts/…</code> tries the draft over the stored pages as a dry run.</p>
  </div>
</section>
{"".join(parts)}
<p class="sub">Each exchange (system prompt, prompt and reply, word for word) is in
<a href="{REPO}/tree/main/examples/assist">examples/assist/</a>. CI checks the recorded Pellbrook draft against the
hand-written fix on every push.</p>
"""
    return page(
        "assist.html",
        "harvest · Claude drafts parsers, off the nightly path",
        "Two recorded Claude runs: explaining a drift alert and drafting the fix, and writing a first parser for a new "
        f"source from stored pages. Both drafts match the hand-written parsers cell for cell. ${spent:.2f} in total.",
        body,
        base_url,
    )


def _split(reply: str) -> tuple[str, str]:
    from ..assist import split_reply

    return split_reply(reply)


def build(
    sample: Path,
    live: Path,
    assist_dir: Path,
    sources_dir: Path,
    out: Path,
    base_url: str,
    drift: Drift | None = None,
) -> list[Path]:
    drift = drift or Drift()
    s = Sample(sample, drift)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(ASSETS, out / "assets")
    if (ASSETS / "og.png").exists():
        shutil.copy(ASSETS / "og.png", out / "og.png")
    pages: dict[str, str] = {
        "index.html": index_page(s, base_url),
        "fix.html": fix_page(s, V1_PATH.read_text(), (sources_dir / "pellbrook.py").read_text(), base_url),
        "live.html": live_page(json.loads(live.read_text()), base_url),
    }
    for d in s.sent:
        pages[f"night-{d}.html"] = night_page(s, d, base_url)
    runs = []
    for rec_path in sorted(assist_dir.glob("*/*.json")):
        rec = json.loads(rec_path.read_text())
        ran = re.search(r"## The module that ran \((.+?)\)", rec["prompt"])
        score = (SCORES.get(rec["source"]) or "").strip()
        runs.append((rec, given_module(rec["prompt"]), ran.group(1) if ran else "the module", score))
    pages["assist.html"] = assist_page(runs, base_url)
    written = []
    for name, text in pages.items():
        (out / name).write_text(text)
        written.append(out / name)
    return written


# What each recorded run was asked about.
CONTEXT = {
    "pellbrook": "The sample's first alert night. The module that ran was <code>pellbrook_v1.py</code>; Claude was shown "
    "the alert, three of its example pages as stored that night, and each page's previous version.",
    "signal_loss": "A new source: <code>stub.py</code> has the fetch plan and a <code>parse()</code> that returns "
    "nothing. It was crawled once, so the pages were stored and the report said parse rate 0%; then Claude was asked "
    "for the parser.",
}

# How each recorded draft scored, measured with `harvest reparse SOURCE --module DRAFT` (a dry run) against the
# rows of the hand-written parser. tests/test_assist.py re-checks the Pellbrook one on every push.
SCORES = {
    "pellbrook": "Over all 14 nights, 1,466 stored pages: <strong>0 cells differ</strong> from the hand-written fix, "
    "on the old layout, the mixed night and the new one. It reads stock from the badge's class, as the hand-written "
    "fix does, and falls back to the badge text for a class it had not seen. One thing its explanation gets wrong: "
    "it guesses the 40% of rows still filled were not recrawled yet. They had been; those categories still had the "
    "old layout, because the redesign reached three of seven categories first.",
    "signal_loss": "Over the 6 stored product pages of the live crawl: <strong>0 cells differ</strong> from the "
    "hand-written parser. It reads the JSON-LD, falls back to the page's markup, and leaves category empty because "
    "the pages state none. What a reviewer would change: it drops a price that has no currency instead of letting "
    "the contract reject the row, and two of its lines do nothing.",
}
