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


@dataclass
class Page:
    url: str
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)
    fetched_at: datetime | None = None
    sha256: str = ""

    @cached_property
    def text(self) -> str:
        m = _CHARSET.search(self.headers.get("content-type", ""))
        try:
            return self.body.decode(m.group(1) if m else "utf-8")
        except (LookupError, UnicodeDecodeError):
            return self.body.decode("utf-8", errors="replace")

    @cached_property
    def tree(self) -> HTMLParser:
        return HTMLParser(self.text)

    def json(self) -> Any:
        return json.loads(self.text)
