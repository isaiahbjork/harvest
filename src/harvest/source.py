"""A source is one Python module: where to start, which links to follow, and a parser. docs/PLAYBOOK.md
is the one page that explains how to write one."""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

from .contract import Product, validate_rows
from .page import Page


class SourceError(Exception):
    pass


@dataclass(frozen=True)
class Source:
    name: str
    hosts: frozenset[str]
    seeds: tuple[str, ...]
    parser_version: int
    links: Callable[[Page], Iterable[str]]
    is_item: Callable[[str], bool]
    parse: Callable[[Page], Iterable[Mapping[str, Any]]]
    path: Path | None = None

    def in_scope(self, url: str) -> bool:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and parts.netloc in self.hosts

    def next_urls(self, page: Page) -> list[str]:
        """The source's links, made absolute, without fragments, and only on the source's own hosts."""
        out = []
        for link in self.links(page):
            url = urldefrag(urljoin(page.url, link)).url
            if self.in_scope(url):
                out.append(url)
        return out


@dataclass
class ParseResult:
    outcome: str  # ok | empty | invalid | error
    products: list[Product] = field(default_factory=list)
    detail: str | None = None


def parse_page(source: Source, page: Page) -> ParseResult:
    """Run the source's parser on one stored page and hold every row to the data contract."""
    try:
        rows = [dict(r) for r in source.parse(page)]
    except Exception as e:  # a parser bug must not stop the night; it shows up in the report instead
        return ParseResult("error", detail=f"{type(e).__name__}: {e}")
    if not rows:
        return ParseResult("empty", detail="parser returned no rows")
    products, problems = validate_rows(rows, page.url)
    if not products:
        return ParseResult("invalid", detail=_summarize(problems))
    return ParseResult("ok", products, _summarize(problems) if problems else None)


def _summarize(problems: list[str], keep: int = 3) -> str:
    more = f" (+{len(problems) - keep} more)" if len(problems) > keep else ""
    return "; ".join(problems[:keep]) + more


REQUIRED: dict[str, tuple[type | tuple[type, ...], str]] = {
    "NAME": (str, "a short id, the same as the file name"),
    "HOSTS": ((set, frozenset, list, tuple), "the hosts this source may fetch from"),
    "SEEDS": ((list, tuple), "the URLs each night starts from"),
    "PARSER_VERSION": (int, "an int you raise whenever parse() changes"),
}


def from_module(module: ModuleType, path: Path | None = None) -> Source:
    where = str(path or module.__name__)
    for attr, (types, meaning) in REQUIRED.items():
        if not isinstance(getattr(module, attr, None), types):
            raise SourceError(f"{where}: missing or wrong type: {attr} ({meaning})")
    for fn in ("links", "is_item", "parse"):
        if not callable(getattr(module, fn, None)):
            raise SourceError(f"{where}: missing function {fn}() (see docs/PLAYBOOK.md)")
    source = Source(
        name=module.NAME,
        hosts=frozenset(module.HOSTS),
        seeds=tuple(module.SEEDS),
        parser_version=module.PARSER_VERSION,
        links=module.links,
        is_item=module.is_item,
        parse=module.parse,
        path=path,
    )
    if stray := [s for s in source.seeds if not source.in_scope(s)]:
        raise SourceError(f"{where}: seed {stray[0]} is not on one of HOSTS {sorted(source.hosts)}")
    return source


def load(name: str, sources_dir: Path) -> Source:
    path = sources_dir / f"{name}.py"
    if not path.exists():
        found = sorted(p.stem for p in sources_dir.glob("*.py") if not p.stem.startswith("_"))
        raise SourceError(f"no source {name!r} in {sources_dir}/ (found: {', '.join(found) or 'none'})")
    source = load_file(path)
    if source.name != name:
        raise SourceError(f"{path}: NAME is {source.name!r} but the file is {name}.py")
    return source


def load_file(path: Path) -> Source:
    """A source module from any path, e.g. a draft in drafts/ that is not installed yet."""
    if not path.is_file():
        raise SourceError(f"{path}: file not found")
    spec = importlib.util.spec_from_file_location(f"harvest_sources.{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except SyntaxError as e:
        raise SourceError(f"{path}:{e.lineno}: {e.msg}") from None
    return from_module(module, path)
