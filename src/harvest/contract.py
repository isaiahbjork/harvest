"""The data contract every source's rows must meet before they are stored."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

Availability = Literal["in_stock", "out_of_stock", "preorder", "backorder", "discontinued"]

# Fields whose fill rate the morning report tracks. sku and name are required, so a row without them is invalid.
TRACKED = ("brand", "category", "price", "currency", "availability", "image")
COLUMNS = ("sku", "url", "name", *TRACKED)  # the order of the observations table


class Product(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)

    sku: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=500)
    url: str
    brand: str | None = None
    category: str | None = None
    price: Decimal | None = Field(None, ge=0, le=Decimal("9999999999.99"))
    currency: str | None = Field(None, pattern=r"^[A-Z]{3}$")
    availability: Availability | None = None
    image: str | None = None

    @field_validator("price", mode="before")
    @classmethod
    def _two_places(cls, v: Any) -> Any:
        if v is None or v == "":
            return None
        if isinstance(v, float):
            v = repr(v)
        try:
            return Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            raise ValueError(f"not a number: {v!r}") from None

    @field_validator("brand", "category", "image", "name", mode="before")
    @classmethod
    def _blank_is_none(cls, v: Any) -> Any:
        return None if isinstance(v, str) and not v.strip() else v

    def columns(self) -> tuple[object, ...]:
        """In the order of the observations table, between source and body_sha."""
        return tuple(getattr(self, c) for c in COLUMNS)

    @model_validator(mode="after")
    def _price_needs_currency(self) -> Product:
        if self.price is not None and self.currency is None:
            raise ValueError("price without currency")
        return self


def validate_rows(rows: list[dict[str, Any]], url: str) -> tuple[list[Product], list[str]]:
    """Valid products, and one readable line per invalid row ('NF-1022: price: not a number: "TBD"')."""
    ok: list[Product] = []
    problems: list[str] = []
    for row in rows:
        try:
            ok.append(Product.model_validate({"url": url, **row}))
        except ValidationError as e:
            label = str(row.get("sku") or "(no sku)")
            for err in e.errors():
                where = ".".join(str(p) for p in err["loc"]) or "row"
                problems.append(f"{label}: {where}: {err['msg'].removeprefix('Value error, ')}")
    return ok, problems
