# harvest

A polite nightly crawler for public catalogs. It obeys robots.txt, keeps every page it fetches, re-parses stored pages when a parser turns out to be wrong, and writes a morning health report that catches the breakage a parse rate hides. Python and DuckDB, one process, no keys needed.

<p align="center"><img src="docs/flow.gif" width="900" alt="The site built by CI. Fourteen nights of morning reports over three sample catalogs; on Nov 27 a redesign empties price and stock while the parse rate stays at 100%. Claude's recorded explanation and drafted fix. The reparse over 327 stored pages fills 849 cells without fetching anything, and the three alert nights turn OK."></p>

**[Open the reports](https://isaiahbjork.github.io/harvest/)** (fourteen nights of sample data, rebuilt by CI on every push) · [The fix](https://isaiahbjork.github.io/harvest/fix.html) · [A recorded live crawl](https://isaiahbjork.github.io/harvest/live.html) · [Claude's drafts](https://isaiahbjork.github.io/harvest/assist.html) · [Writing a source](docs/PLAYBOOK.md)

- **Polite by construction.** robots.txt per RFC 9309, cached for at most a day, with changes quoted in the report. One request at a time per host, 2 seconds apart or the site's Crawl-delay. Conditional requests (ETag, If-Modified-Since). A 429 or 503 is waited out a few times, then the host is left alone until tomorrow; a 401 or 403 stops it at once. No proxy rotation, no CAPTCHA solving, no retrying under another identity.
- **Every page kept, so bad data can be fixed.** Each page body that comes back is stored compressed and named by its SHA-256, with its URL, headers and time in the fetch log (a 304 points at the stored copy). `harvest reparse acme --since 2026-11-15` runs a fixed parser over the stored pages, replaces the rows in one transaction and records every changed cell. Nothing is fetched again.
- **A morning report per source.** Pages fetched, not modified and failed; parse rate; how often each field was filled, against the last seven nights; row count; robots.txt changes; price shifts; parts whose price or stock changed overnight far more often than usual. Field alerts list example URLs to open first.
- **AI stays out of the nightly path.** Parsers are plain Python with tests. `harvest assist` asks Claude to explain an alert and draft the fix from stored pages; it writes `drafts/` and installs nothing.

The sample is three invented parts catalogs, each built the way real ones are: plain HTML with a spec table (Pellbrook), product pages with JSON-LD behind a sitemap (Quarrystone), and a JavaScript app that renders nothing without a browser (Ferrowind, read through the JSON endpoint the app itself loads). They are crawled for fourteen nights at the real politeness settings, on a virtual clock, while things happen to them: a robots.txt change, forty new parts, a maintenance window answering 503, and a redesign on night 12 that moves price and stock into a new buy box.

## Quickstart

Python 3.12 and [uv](https://docs.astral.sh/uv/). No keys, no network.

```sh
git clone https://github.com/isaiahbjork/harvest && cd harvest && uv sync
uv run harvest sample                                                     # 14 nights over the sample sites, 10 to 20 s
uv run harvest reparse pellbrook --since 2026-11-27 --data data/sample    # the parser fix, applied to stored pages
```

Then look around:

```sh
uv run harvest report --night 2026-11-27 --data data/sample        # the morning report, as the data stands now
uv run harvest history pellbrook PB-CB-12-1-Z --data data/sample   # one part's price and stock, night by night
uv run harvest serve --data data/sample                            # read-only lookup API, docs at /docs
uv run harvest sample-sites                                        # the sample sites themselves, in a browser
```

`uv run harvest nightly` crawls the sources listed in [`harvest.toml`](harvest.toml) over the real network: two storefronts the author built on GitHub Pages. To crawl something else, write a source ([the playbook](docs/PLAYBOOK.md) is one page) and set `contact` so site owners can reach you.

## How it works

```mermaid
flowchart LR
  SRC["sources/acme.py<br/>fetch plan + parse()"] --> CR["crawl.py<br/>breadth-first from the seeds"]
  CR --> FE["fetch.py"]
  FE -->|"robots.txt, one at a time per host,<br/>ETag / If-Modified-Since, Retry-After"| WEB(("the site"))
  FE --> RAW[("raw store<br/>zstd, by SHA-256")]
  FE --> LOG[("DuckDB<br/>fetch log")]
  RAW --> PA["catalog.py + contract.py<br/>parse, validate"]
  PA --> OBS[("observations<br/>a row per product per night")]
  OBS --> REP["report.py<br/>morning report"]
  OBS --> API["api.py<br/>FastAPI lookup"]
  RAW --> RE["reparse.py<br/>fixed parser, stored pages"]
  RE --> OBS
  REP -. "an alert" .-> AS["assist.py<br/>Claude drafts a fix"]
  AS -. "drafts/" .-> YOU["a person reviews,<br/>tests, installs"]
  YOU -.-> SRC
```

The runtime is about 2,400 lines. A source is one file in `sources/`; nothing in the runtime knows about any site (the sample sites live in `src/harvest/sample/`).

| File | What it does |
|---|---|
| [`robots.py`](src/harvest/robots.py) | RFC 9309: groups, longest match, `*` and `$`, status codes (a missing robots.txt allows all; 5xx, 429 or no answer disallows all; 401 and 403 too, which is stricter than the RFC on purpose), Crawl-delay, a cache with change notices. |
| [`fetch.py`](src/harvest/fetch.py), [`politeness.py`](src/harvest/politeness.py) | The only code that talks to the network. The per-host gate, conditional requests, Retry-After and backoff, when to stop for the night. Every request goes to the fetch log, and every page body that comes back to the raw store. |
| [`store.py`](src/harvest/store.py) | The raw store: zstd-compressed bodies named by SHA-256, written atomically, checked on read. |
| [`source.py`](src/harvest/source.py), [`extract.py`](src/harvest/extract.py), [`page.py`](src/harvest/page.py) | Loading a source module and checking it; helpers for JSON-LD, embedded JSON, selectors, prices and stock phrases. A parser sees only a stored page. |
| [`contract.py`](src/harvest/contract.py) | The Pydantic row every parser must produce. A row that fails is dropped with a reason, which shows in the report. |
| [`crawl.py`](src/harvest/crawl.py), [`catalog.py`](src/harvest/catalog.py) | One run: fetch, then parse what was stored. A run that stops early saves its queue for the next night; a crash marks the run failed instead of taking the other sources down. Reparse goes through the same parse code. |
| [`reparse.py`](src/harvest/reparse.py) | A newer parser over stored pages, a cell-by-cell diff, one transaction. |
| [`report.py`](src/harvest/report.py) | The morning report. Every number is a query over the fetch log, the parse outcomes and the rows; each check is one small function. |
| [`assist.py`](src/harvest/assist.py) | `harvest assist`: one Claude call, a draft module, static checks on it. Nothing else imports it. |
| [`api.py`](src/harvest/api.py) | Read-only FastAPI: `/sources`, `/products`, `/products/{source}/{sku}` with price history, `/reports/{night}`. |

## Why it's built this way

**Pacing.** Requests to a host go through one gate: the next starts at least 2 seconds after the last response ended, longer if robots.txt asks for a Crawl-delay, and never before a time the site asked for with Retry-After. A 503 is waited out up to three attempts; a Retry-After longer than ten minutes, or five failures in a row, ends that host's night, and the run records how many pages were left. A 401 or 403 ends it at once. Two sources on one host share the gate and one robots.txt request. In the sample, Quarrystone's new `Crawl-delay: 5` took effect the night it appeared, and Pellbrook's maintenance window cost one run that stopped after three polite attempts, with 60 pages left for the next night.

**Storage before parsing.** Parsing never happens during fetching: the night fetches and stores, then parses what it stored. So a reparse is exactly what the night would have produced with the fixed parser, from the same bytes. Unchanged pages are answered with 304 Not Modified and their stored copy is parsed again; in the sample, 85% of page requests after the first night were 304s.

**Fill rates, not only the parse rate.** When Pellbrook moved its price into a new buy box, every page still parsed: the rows came back with a name, a SKU, a category and no price. So the report compares each field's fill rate with its median over the last seven nights (a median, so a few bad nights do not become the new normal) and alerts when it drops by 20 points. On Nov 27 that read "price, currency and availability empty on 60% of rows (usually 0%)", with three URLs to look at.

**JSON before selectors, no browser.** Parsers read JSON-LD first, then JSON the page embeds, then the JSON endpoint a JavaScript page loads, and CSS selectors last. Ferrowind's parts page is an empty shell; its own script calls `/api/v1/parts?page=N`, so the source crawls that: 430 parts in 9 requests. A headless browser is not built in.

**Claude, off the nightly path.** The parsers that run unattended are plain code with tests, because a nightly job has to give the same rows from the same bytes. `harvest assist` is for the person who maintains them: it shows Claude the night's report, up to three stored pages (with each page's previous version when the layout changed) and the module that ran, and writes a draft to `drafts/`. The draft is checked statically for the required names and for imports a parser should not need, and the findings go into `drafts/acme.md`; they are warnings, so read the draft before running it. `harvest reparse --module drafts/acme.py` then runs it in-process over the stored pages, always as a dry run; only modules in `sources/` write rows.

## Results

From the sample run CI does on every push, and the recorded runs in [`examples/`](examples):

| | |
|---|---|
| Page requests over 14 nights | 2,527; 79% answered 304 Not Modified; 1 failed (the 503 night) |
| Raw store | 540 distinct bodies, 0.5 MB |
| Cells equal to the sample sites' real state, as crawled | 98.51% |
| The same, after the Pellbrook reparse | 100.00%; 60 parts have no row on Nov 23 because the run stopped on a 503 before fetching them |
| The reparse | 327 stored pages, 849 cells filled, 0 changed, 0 cleared; Nov 27, 28 and 29 go from ALERT to OK |

The sample sites and the parsers are written by the same person, so a perfect score after the fix is expected. What the sample does show is the drop the redesign caused, that the report flagged it the first morning, and that the fix took effect over the stored pages without fetching anything.

**Two recorded Claude runs** ([`examples/assist/`](examples/assist), prompt and reply word for word):

| Run | What Claude was shown | Draft vs the hand-written parser | Cost |
|---|---|---|---:|
| `harvest assist pellbrook --night 2026-11-27` | The alert, three of its example pages as stored that night and the night before, and the module that ran | 0 cells differ over all 14 nights (1,466 stored pages): old layout, mixed night, new layout | $0.04 |
| `harvest assist signal_loss --night 2026-12-06` | A new source with only a fetch plan, crawled once; three stored product pages | 0 cells differ over the 6 product pages | $0.11 |

Both used `claude-sonnet-5-5`. The Pellbrook draft is re-checked against the hand-written fix in CI. Neither is perfect: Claude's Pellbrook explanation guesses that the 40% of rows still filled were not recrawled yet (they still had the old layout), and the Signal Loss draft drops a price that has no currency instead of letting the contract reject the row, and has two lines that do nothing. That is why drafts are reviewed before they run.

**A recorded live night** ([`examples/live/`](examples/live)): `harvest nightly` over two GitHub Pages storefronts, 20 requests to one host in 41 seconds, 2 seconds apart, sent as `harvest/0.1 (+https://github.com/isaiahbjork/harvest)`, one robots.txt request (404, so everything is allowed), 17 products parsed from JSON-LD. It is one night, so every page was a 200; conditional requests start paying off from the second night, as in the sample. Category is empty on both shops because their pages do not state one, and the parsers leave it empty rather than guess.

## Limits

- One process and one DuckDB file. Sources run in parallel threads, but each host gets one request at a time: at 2 seconds a request, about 43,000 pages a day per host. A catalog larger than a night's page budget (`max_pages`, 5,000 by default) is covered over several nights, because a stopped run's queue is where the next night starts; on those nights the report compares fill rates and per-part changes, not row counts or median prices, which describe a different slice each night. Postgres and multiple machines are not built.
- `harvest serve` and `harvest nightly` cannot open the same DuckDB file at once (one writer process at a time). Serve a copy made after each night, or move the tables to Postgres.
- No headless browser. A page that renders only with JavaScript needs its JSON endpoint found (the playbook says how).
- Sitemap `lastmod` is not used to skip unchanged pages yet; a 304 still costs a request.
- The raw store has no retention policy: 14 nights of the sample take 0.5 MB, but a large catalog over months needs pruning by date, which is not built.
- The data contract is the common product fields. Pack quantity, manufacturer part number and price breaks are not in it yet, only a product's first offer is read, and when one SKU appears on two pages the first page wins. Prices keep up to four decimal places.
- Drift checks start on the third night of a source; thresholds are in `[drift]` in `harvest.toml`.
- A value that is wrong but stable is not caught. The churn check warns on the night prices or stock change for far more parts than usual, across the whole source, so a single category switching to box prices, or a field read wrong from the first night, gets no alert. Hand-labelled pages to check each night against are not built.
- A reparse cannot recover pages that were never fetched.
- The report is Markdown and JSON in `data/reports/`. Nothing sends it anywhere; run `harvest nightly` from cron, a systemd timer or a scheduled CI job and mail or post the Markdown.
- `harvest assist` makes one Claude call with your own key (`ANTHROPIC_API_KEY`, see [`.env.example`](.env.example)) and needs `uv sync --extra assist`. Its drafts are as good as the pages it is shown, and they are drafts.

## Layout

```
src/harvest/          the runtime, the CLI, assist, and the static site generator (site/)
src/harvest/sample/   the three sample sites, served in-process, and the fourteen-night run
sources/              one module per source: the three sample catalogs and two live storefronts
examples/             recorded runs: the live night and the two assist exchanges
docs/PLAYBOOK.md      how to write a source
tests/                robots.txt, fetching, contract, crawl failures and resume, report checks, reparse, assist, the API, and the fourteen nights end to end
```

The code is MIT licensed. The Bjork Grotesk font files in `src/harvest/site/assets/fonts/` are under their own license: [LICENSE-BJORK-GROTESK.md](src/harvest/site/assets/fonts/LICENSE-BJORK-GROTESK.md). Built by [Isaiah Bjorklund](https://isaiahbjork.com).
