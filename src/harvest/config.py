"""Typed settings from harvest.toml. Every field has a default; the file only lists what differs."""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ConfigError(Exception):
    pass


class Politeness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_agent: str = Field("harvest/0.1", pattern=r"^[A-Za-z][A-Za-z0-9_-]*/\S+$")
    contact: str | None = None  # a URL or address site owners can reach you at, sent as "(+contact)"
    min_delay_s: float = Field(2.0, ge=1.0)  # between requests to one host; a robots.txt Crawl-delay can raise it
    max_attempts: int = Field(3, ge=1, le=6)  # for 429, 503, other 5xx and network errors
    backoff_s: float = Field(30.0, ge=1.0)  # first wait when a 429/503 has no Retry-After; doubles each time
    max_wait_s: float = Field(600.0, ge=0)  # a longer Retry-After stops the host for tonight instead
    robots_ttl_h: float = Field(24.0, gt=0, le=24)  # RFC 9309 asks for at most 24 hours
    timeout_s: float = Field(20.0, gt=0)
    max_pages: int = Field(5000, ge=1)  # per source per night; what's left waits for tomorrow
    stop_after_errors: int = Field(5, ge=1)  # consecutive failed pages before giving up on a host tonight

    @property
    def product_token(self) -> str:
        """The name robots.txt groups are matched against: 'harvest' for 'harvest/0.1'."""
        return self.user_agent.split("/", 1)[0].lower()

    @property
    def header(self) -> str:
        return f"{self.user_agent} (+{self.contact})" if self.contact else self.user_agent


class Drift(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window_nights: int = Field(7, ge=2)  # what tonight is compared against
    fill_drop_points: float = Field(20.0, gt=0)  # a field's fill rate this far below its window median
    parse_rate_min: float = Field(0.95, gt=0, le=1)
    rows_drop_pct: float = Field(10.0, gt=0)  # row count this far below the window median
    price_shift_pct: float = Field(40.0, gt=0)  # median price this far from the window median
    churn_pct: float = Field(20.0, gt=0)  # parts whose price or stock changed overnight (and 3x usual)
    fetch_fail_pct: float = Field(2.0, gt=0)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data_dir: Path = Path("data")
    sources_dir: Path = Path("sources")
    sources: list[str] = []
    politeness: Politeness = Politeness()
    drift: Drift = Drift()


def load(path: Path | None = None) -> Settings:
    """Read `path` (default ./harvest.toml if it exists). Relative paths resolve against the file's folder."""
    if path is None:
        path = Path("harvest.toml")
        if not path.exists():
            return Settings()
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"{path}: file not found") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    try:
        settings = Settings.model_validate(raw)
    except ValidationError as e:
        lines = [f"{path}:"]
        for err in e.errors():
            where = ".".join(str(p) for p in err["loc"])
            got = f" (got {err['input']!r})" if err["type"] != "missing" else ""
            lines.append(f"  {where}: {err['msg']}{got}")
        raise ConfigError("\n".join(lines)) from None
    base = path.parent
    return settings.model_copy(
        update={"data_dir": base / settings.data_dir, "sources_dir": base / settings.sources_dir}
    )
