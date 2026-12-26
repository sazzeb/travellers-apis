"""Shared inventory contract for guide listings, licensed supplier feeds and dated events."""

from datetime import date, datetime
from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

DINING = frozenset({"eat", "drink"})
OUTINGS = frozenset({"see", "do", "buy", "event"})


class Quote(BaseModel):
    checkin: date
    checkout: date
    guests: int = Field(gt=0)
    rooms: int = Field(gt=0)
    total_usd_including_fees: float = Field(ge=0)
    expires_at: AwareDatetime
    booking_url: str

    @field_validator("booking_url")
    @classmethod
    def validate_booking(cls, value):
        HttpUrl(value)
        return value


class Upgrade(BaseModel):
    """Mutually exclusive, incremental options for the same stay or visit and times."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    name: str = Field(min_length=1)
    extra_usd: float = Field(ge=0, le=1e7)
    unit: Literal["person", "room_night", "party"]
    benefit: int = Field(ge=1, le=100, description="Curated incremental quality points, independent of price")
    tags: list[str] = Field(default_factory=list)


class Place(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: str
    name: str
    kind: Literal["stay", "eat", "drink", "buy", "see", "do", "event"]
    country: str
    city: str
    regions: list[str] = Field(default_factory=list)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    source: str
    attribution: str
    last_updated: str | None = None
    tags: list[str] = Field(default_factory=list)
    stay_type: str | None = None
    amenities: list[str] = Field(default_factory=list)
    merchandise: list[dict] = Field(
        default_factory=list,
        description="Supplier-reported goods, prices and currency, when supplied",
    )
    menu_items: list[dict] = Field(default_factory=list)
    booking_policies: dict = Field(default_factory=dict)
    room_types: list[str] = Field(default_factory=list)
    quality_notes: str | None = None
    rating_out_of_five: float | None = Field(default=None, ge=0, le=5)
    description: str | None = None
    address: str | None = None
    phone: str | None = None
    website: str | None = None
    booking_url: str | None = None
    photos: list[str] = Field(default_factory=list)
    hours: str | None = None
    # ISO weekday (1=Monday); local 24-hour intervals. Unknown != closed.
    opening_windows: dict[int, list[tuple[int, int]]] | None = None
    published_price: str | None = None
    visit_price_per_person_usd: float | None = Field(default=None, ge=0, le=1e7)
    upgrades: list[Upgrade] = Field(default_factory=list)
    checkin: str | None = None
    checkout: str | None = None
    quote: Quote | None = None
    menu: str | None = None
    reviews: list[str] = Field(default_factory=list)
    seat_map: str | None = None
    event_start: datetime | None = None
    event_end: datetime | None = None
    event_category: str | None = None
    details: dict = Field(default_factory=dict)

    @field_validator("photos")
    @classmethod
    def distinct_photos(cls, values):
        for value in values:
            HttpUrl(value)
        return list(dict.fromkeys(values))

    @field_validator("booking_url")
    @classmethod
    def validate_booking(cls, value):
        if value is not None:
            HttpUrl(value)
        return value

    @model_validator(mode="after")
    def validate_hours(self):
        for weekday, intervals in (self.opening_windows or {}).items():
            if weekday not in range(1, 8) or any(
                not 0 <= a < b <= 1440 for a, b in intervals
            ):
                raise ValueError(
                    "Use ISO weekdays and same-day opening intervals in minutes"
                )
        return self
