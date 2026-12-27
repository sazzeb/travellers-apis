"""Checkout, funding and quote request contracts."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from travel import booking_provider as provider


class Quote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["booking", "fund", "card"]
    trip: str | None = Field(None, min_length=1, max_length=300)
    zone: str = Field("UTC", max_length=100)
    items: list[provider.RequestedItem] = Field(default_factory=list, max_length=100)
    amount: int | None = Field(None, ge=100, le=500_000, strict=True)


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID


class Checkout(Order):
    method: Literal["wallet", "stripe"]


class Refresh(Order):
    cancel: bool = False
