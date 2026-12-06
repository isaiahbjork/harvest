"""A stored response as a parser sees it. Parsers get only this: no network, no clock, no database."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import Any

from selectolax.lexbor import LexborHTMLParser as HTMLParser

_CHARSET = re.compile(r"charset=([\w-]+)", re.I)
_META_CHARSET = re.compile(rb"<meta[^>]+charset=[\"']?([\w-]+)", re.I)


@dataclass
class Page:
    url: str
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)
    fetched_at: datetime | None = None
    sha256: str = ""

    @cached_property
    def text(self) -> str:
        """The body decoded with the charset from Content-Type, else from a <meta> tag, else UTF-8."""
        header = _CHARSET.search(self.headers.get("content-type", ""))
        meta = _META_CHARSET.search(self.body[:4096])
        charset = header.group(1) if header else meta.group(1).decode("ascii") if meta else "utf-8"
        try:
            return self.body.decode(charset)
        except (LookupError, UnicodeDecodeError):
            return self.body.decode("utf-8", errors="replace")

    @cached_property
    def tree(self) -> HTMLParser:
        return HTMLParser(self.text)

    def json(self) -> Any:
        return json.loads(self.text)
