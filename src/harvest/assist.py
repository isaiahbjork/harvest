"""Claude as an assistant to whoever maintains the parsers. It is never in the nightly path.

`harvest assist SOURCE --night N` gathers what a person would look at first, asks Claude once, and writes
three files to drafts/: SOURCE.py (a complete module, PARSER_VERSION raised), SOURCE.md (Claude's
explanation, with what the call cost) and SOURCE.json (the exact prompt and reply). Nothing is installed.
`harvest reparse SOURCE --module drafts/SOURCE.py` runs the draft over the stored pages as a dry run; a
person reads it, adds a test and moves it into sources/.

What Claude is given:
- the source module as it is (or the one passed with --module),
- that night's report for the source: alerts, fill rates, parse problems,
- up to `pages` stored item pages from that night, the alerts' example URLs first, without scripts, styles
  and SVG (JSON-LD and other embedded JSON are kept),
- for a drift alert, each page's previous stored version, so a layout change shows as before and after,
- the data contract and the helpers in harvest.extract.

The same command writes a first parser for a new source: crawl once with a parse() that yields nothing (the
pages are stored either way), then run it on that night.

Nothing in crawl, parse, reparse or report imports this module, and the crawler needs no key.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from selectolax.lexbor import LexborHTMLParser

from . import extract
from .catalog import stored_pages
from .contract import Product
from .db import Database
from .page import Page
from .report import SourceNight
from .source import Source
from .store import RawStore

MODEL = "claude-sonnet-5-5"
# US dollars per million tokens: input, output, cache read. Unknown models are reported without a cost.
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
}
PAGE_CHARS = 40_000  # per page, after trimming; a cut is marked in the prompt
DRIFT_CODES = ("fill_drop", "parse_drop", "rows_drop", "price_shift")
# What a parser may import. A draft that imports anything else is flagged in SOURCE.md.
ALLOWED_IMPORTS = {"re", "json", "decimal", "html", "datetime", "urllib.parse", "harvest.extract", "harvest.page"}

SYSTEM = """\
You maintain the source modules of harvest, a polite nightly crawler for public catalogs. A source module \
is a plain Python file: a fetch plan (NAME, HOSTS, SEEDS, links(), is_item()) and parse(), which turns one \
stored page into product rows. It runs unattended every night, so it has to be boring:
- no network, no clock, no randomness, no model calls; import only the standard library, harvest.extract \
and harvest.page;
- read JSON-LD first, then JSON the page embeds, then CSS selectors (selectolax, via page.tree);
- never invent a value the page does not show: leave the field as None;
- when a site changed its layout, keep reading the old layout too, so re-parsing older stored nights \
changes nothing;
- keep the fetch plan as it is unless the pages show it is wrong; raise PARSER_VERSION by one.

Reply in two parts. First, in at most 200 words of Markdown: what changed on the pages (or, for a new \
source, where each field is found), what in the module no longer matches, and which nights a reparse would \
fix. Then the complete module in one ```python block."""


class AssistError(Exception):
    pass


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    request_id: str | None = None


# A model is anything that takes (system, prompt) and returns a Reply: Claude below, or a test double.
Model = Callable[[str, str], Reply]


class Claude:
    """One Messages API call per assist, through the official SDK (`uv sync --extra assist`)."""

    def __init__(self, model: str = MODEL, api_key: str | None = None, max_tokens: int = 16_000) -> None:
        self.model = model
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        self.max_tokens = max_tokens

    def __call__(self, system: str, prompt: str) -> Reply:
        try:
            import anthropic
        except ImportError:
            raise AssistError("harvest assist needs the anthropic package: uv sync --extra assist") from None
        if not self.api_key:
            raise AssistError(
                "harvest assist needs ANTHROPIC_API_KEY (in the environment or in .env; see .env.example). "
                "Nothing else in harvest calls a model."
            )
        client = anthropic.Anthropic(api_key=self.api_key)
        try:
            msg = client.beta.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",  # a safety decline is retried on a fallback model in the same call
            )
        except anthropic.AuthenticationError:
            raise AssistError("the Claude API rejected ANTHROPIC_API_KEY") from None
        except anthropic.APIStatusError as e:
            raise AssistError(f"Claude API error {e.status_code}: {e.message}") from None
        except anthropic.APIConnectionError as e:
            raise AssistError(f"could not reach the Claude API: {e}") from None
        if msg.stop_reason == "refusal":
            raise AssistError("Claude declined this request; nothing was written")
        if msg.stop_reason == "max_tokens":
            raise AssistError(f"the reply was cut off at max_tokens ({self.max_tokens}); nothing was written")
        text = "".join(b.text for b in msg.content if b.type == "text")
        u = msg.usage
        return Reply(
            text,
            msg.model,
            u.input_tokens,
            u.output_tokens,
            cost(msg.model, u.input_tokens, u.output_tokens, u.cache_read_input_tokens or 0),
            getattr(msg, "_request_id", None),
        )


def cost(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0) -> float | None:
    if model not in PRICES:
        return None
    pin, pout, pcache = PRICES[model]
    return round((input_tokens * pin + output_tokens * pout + cache_read * pcache) / 1e6, 4)


# what Claude is shown --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Shown:
    url: str
    night: date
    body: str
    before: tuple[date, str] | None = None  # the page's previous stored version, for drift


def trim(page: Page, limit: int = PAGE_CHARS) -> str:
    """The page without what a parser never reads. JSON bodies are pretty-printed."""
    head = page.text.lstrip()[:1]
    if "json" in page.headers.get("content-type", "") or head in ("{", "["):
        try:
            out = json.dumps(page.json(), indent=1, ensure_ascii=False)
        except ValueError:
            out = page.text
    else:
        tree = LexborHTMLParser(page.text)
        for node in tree.css("script"):
            if "json" not in (node.attributes.get("type") or "").lower():
                node.decompose()
        for node in tree.css("style, svg, noscript, link, iframe, template"):
            node.decompose()
        out = re.sub(r"<!--.*?-->", "", tree.html or "", flags=re.S)
        out = re.sub(r"[ \t]+", " ", re.sub(r"\s*\n\s*", "\n", out))
    if len(out) > limit:
        out = out[:limit] + f"\n[... cut here: {len(out) - limit:,} more characters]"
    return out


def gather(
    db: Database, store: RawStore, source: Source, night: date, report: SourceNight, pages: int = 3
) -> list[Shown]:
    run_id = f"{source.name}/{night}"
    drift = any(a.code in DRIFT_CODES for a in report.alerts)
    wanted = [u for a in report.alerts for u in a.examples]
    items = {p.url: p for p in stored_pages(db, store, run_id) if source.is_item(p.url)}
    if not items:
        raise AssistError(f"{run_id} has no stored item pages to show")
    order = list(dict.fromkeys([u for u in wanted if u in items] + list(items)))[:pages]
    shown = []
    for url in order:
        page = items[url]
        before = _previous(db, store, source.name, url, night, page.sha256) if drift else None
        shown.append(Shown(url, night, trim(page), before))
    return shown


def _previous(db: Database, store: RawStore, source: str, url: str, night: date, sha: str) -> tuple[date, str] | None:
    row = db.one(
        """SELECT r.night, f.body_sha, f.headers FROM fetches f JOIN runs r USING (run_id)
           WHERE r.source = ? AND f.url = ? AND r.night < ? AND f.kind = 'page'
             AND f.body_sha IS NOT NULL AND f.body_sha <> ?
           ORDER BY r.night DESC LIMIT 1""",
        [source, url, night, sha],
    )
    if row is None:
        return None
    page = Page(url, store.get(row["body_sha"]), json.loads(row["headers"] or "{}"))
    return row["night"], trim(page)


def _helpers() -> str:
    lines = []
    for name, fn in inspect.getmembers(extract, inspect.isfunction):
        if fn.__module__ == extract.__name__ and not name.startswith("_"):
            doc = (inspect.getdoc(fn) or "").split("\n")[0]
            lines.append(f"- `{name}{inspect.signature(fn)}`" + (f": {doc}" if doc else ""))
    return "\n".join(lines)


def build_prompt(source: Source, module_text: str, report: SourceNight, shown: list[Shown]) -> str:
    fence = "json" if shown and shown[0].body.lstrip()[:1] in "{[" else "html"
    alerts = [a for a in report.alerts if a.code != "baseline"]
    fills = ", ".join(f"{k} {v:.0%} (usually {report.fill_usual.get(k, v):.0%})" for k, v in report.fill.items())
    report_lines = [
        *(f"- {a.level}: {a.message}" for a in alerts),
        *([] if alerts else ["- no alerts"]),
        f"- parse rate {report.parse_rate:.0%} ({report.parsed_ok}/{report.item_pages} item pages), {report.rows} rows",
        f"- filled: {fills}",
        *(f"- parse problem: {p}" for p in report.parse_problems[:5]),
    ]
    parts = [
        f"# Source `{source.name}`, the night of {report.night}",
        f"## The module that ran ({source.path.name if source.path else source.name + '.py'})",
        f"```python\n{module_text.rstrip()}\n```",
        "## The morning report for this source",
        "\n".join(report_lines),
        "## Stored pages",
    ]
    for i, s in enumerate(shown, 1):
        parts += [f"### {i}. {s.url}, stored on {s.night}", f"```{fence}\n{s.body}\n```"]
        if s.before:
            was, body = s.before
            parts += [f"The same URL as stored on {was}, its previous version:", f"```{fence}\n{body}\n```"]
    parts += [
        "## The data contract every row must meet (harvest/contract.py)",
        f"```python\n{inspect.getsource(Product).rstrip()}\n```",
        "## Helpers in harvest.extract",
        _helpers(),
        "Page (harvest.page) has .url, .body (bytes), .text, .tree (a selectolax LexborHTMLParser), .json() "
        "and .headers.",
    ]
    return "\n\n".join(parts)


# what comes back ---------------------------------------------------------------------------------------------

_CODE = re.compile(r"```python[ \t]*\n(.*?)```", re.S)


def split_reply(text: str) -> tuple[str, str]:
    """(explanation, module): the last python block is the module; the text before it is the explanation."""
    blocks = list(_CODE.finditer(text))
    if not blocks:
        raise AssistError("the reply has no ```python block")
    last = blocks[-1]
    return text[: last.start()].strip(), last.group(1).rstrip() + "\n"


def check_module(code: str) -> list[str]:
    """What a person should know before running the draft, found without running it."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"line {e.lineno}: syntax error: {e.msg}"]
    notes = []
    names = {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    funcs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    for need in ("NAME", "HOSTS", "SEEDS", "PARSER_VERSION"):
        if need not in names:
            notes.append(f"{need} is not assigned at the top level")
    for need in ("links", "is_item", "parse"):
        if need not in funcs:
            notes.append(f"no function {need}()")
    for node in ast.walk(tree):
        mods = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods = [node.module]
        notes += [f"imports {m}, which a parser should not need" for m in mods if m not in ALLOWED_IMPORTS]
    return notes


@dataclass(frozen=True)
class Draft:
    module: Path
    notes: Path
    record: Path
    warnings: list[str]


def assist(
    *,
    source: Source,
    module_text: str,
    report: SourceNight,
    db: Database,
    store: RawStore,
    model: Model,
    out_dir: Path,
    pages: int = 3,
    now: datetime | None = None,
) -> tuple[Draft, Reply]:
    shown = gather(db, store, source, report.night, report, pages)
    prompt = build_prompt(source, module_text, report, shown)
    reply = model(SYSTEM, prompt)
    split_reply(reply.text)  # fail before writing anything if there is no module in the reply
    record = {
        "source": source.name,
        "night": str(report.night),
        "requested_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "model": reply.model,
        "request_id": reply.request_id,
        "input_tokens": reply.input_tokens,
        "output_tokens": reply.output_tokens,
        "cost_usd": reply.cost_usd,
        "pages": [s.url for s in shown],
        "system": SYSTEM,
        "prompt": prompt,
        "reply": reply.text,
    }
    return write_draft(out_dir, record), reply


def write_draft(out_dir: Path, record: dict[str, Any]) -> Draft:
    """SOURCE.py, SOURCE.md and SOURCE.json from one exchange. The reply is written as it came."""
    name, night = record["source"], record["night"]
    explanation, code = split_reply(record["reply"])
    warnings = check_module(code)
    out_dir.mkdir(parents=True, exist_ok=True)
    module, notes, rec = (out_dir / f"{name}{ext}" for ext in (".py", ".md", ".json"))
    try_it = f"harvest reparse {name} --since {night} --module {module}"
    module.write_text(
        f"# Drafted by {record['model']} with `harvest assist {name} --night {night}` on {record['requested_at']}.\n"
        f"# Not installed. Read it, run `{try_it}`, add a test, then move it to sources/.\n" + code
    )
    spent = f"${record['cost_usd']:.4f}" if record["cost_usd"] is not None else "cost unknown"
    usage = f"{record['model']}, {record['input_tokens']:,} tokens in, {record['output_tokens']:,} out, {spent}"
    if warnings:
        checks = "\n".join(f"- {w}" for w in warnings)
    else:
        checks = "- none: the module has the required names and imports only the standard library and harvest helpers."
    notes.write_text(
        f"# {name}, the night of {night}\n\n{explanation}\n\n"
        f"## Checks on the draft (static, nothing was run)\n\n{checks}\n\n"
        f"## Next\n\n```sh\n{try_it}\n```\n\n"
        f"{usage}. Pages shown: {', '.join(record['pages'])}.\n"
    )
    rec.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    return Draft(module, notes, rec, warnings)
