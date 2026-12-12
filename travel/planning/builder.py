"""Wire format for Browse continents + the Android SearchDraft filter sections."""

from datetime import date
from functools import lru_cache
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from travel.search.geography import gazetteer, normalize


@lru_cache(maxsize=1)
def filter_options():
    return json.loads(Path(__file__).with_name("builder_options.json").read_bytes())


class Builder(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    continents: list[str] = Field(
        default_factory=list, max_length=7, description="GeoNames continent codes"
    )
    countries: list[str] = Field(
        default_factory=list, max_length=250, description="ISO alpha-2 codes"
    )
    regions: list[str] = Field(
        default_factory=list, max_length=30, description="State/region names"
    )
    city: str | None = Field(default=None, max_length=120)
    start_date: date | None = None
    end_date: date | None = Field(
        default=None, description="Local checkout date, included in the daily plan"
    )
    days: int | None = Field(default=None, ge=1, le=61)
    party: str | None = Field(default=None, max_length=60)
    adults: int | None = Field(default=None, ge=1, le=100)
    children: int = Field(default=0, ge=0, le=99)
    rooms: int | None = Field(default=None, ge=1, le=100)
    total_budget_usd: float | None = Field(default=None, gt=0, le=1e8)
    minimum_rating: float | None = Field(default=None, ge=0, le=5)
    minimum_spacing_miles: float = Field(default=3, gt=0, le=200)
    max_leg_miles: float | None = Field(default=None, gt=0, le=100)
    activity_window_minutes: tuple[int, int] | None = Field(
        default=None,
        description="Local minutes from midnight; end may extend into next day",
    )
    selections: dict[str, dict[str, list[str]]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_choices(self):
        if self.activity_window_minutes:
            a, b = self.activity_window_minutes
            if not 0 <= a < 1440 or not a < b <= min(1680, a + 1440):
                raise ValueError("Invalid local activity window")
        countries = gazetteer()[1]
        if any(code not in countries for code in self.countries):
            raise ValueError("Unknown ISO country")
        if set(self.continents) - {r["continentcode"] for r in countries.values()}:
            raise ValueError("Unknown continent")
        if self.continents and any(
            countries[c]["continentcode"] not in self.continents for c in self.countries
        ):
            raise ValueError("Selected country is outside selected continents")
        if self.end_date:
            if (
                not self.start_date
                or not 0 <= (self.end_date - self.start_date).days <= 60
            ):
                raise ValueError("Checkout must be within 60 nights of check-in")
            if self.days and self.days != (self.end_date - self.start_date).days + 1:
                raise ValueError("days does not agree with start_date/end_date")
        for group, sections in self.selections.items():
            if group not in filter_options():
                raise ValueError(f"Unknown filter group: {group}")
            for section, labels in sections.items():
                if section not in filter_options()[group] or set(labels) - set(
                    filter_options()[group][section]
                ):
                    raise ValueError(f"Unknown section or option in {group}/{section}")
        return self

    def labels(self, group, section=None):
        sections = self.selections.get(group, {})
        if section:
            return sections.get(section, [])
        return [label for labels in sections.values() for label in labels]

    def overrides(self):
        values = {}
        if self.countries or self.continents:
            values.update(
                countries=self.countries
                or [
                    c
                    for c, r in gazetteer()[1].items()
                    if r["continentcode"] in self.continents
                ],
                destination=self.city,
                us_states=[],
            )
        if self.city:
            values["destination"] = self.city
        if (
            self.adults
            or self.children
            or (self.party and normalize(self.party) == "solo")
        ):
            values["travelers"] = (self.adults or 1) + self.children
        if self.start_date:
            values.update(month=self.start_date.month, year=self.start_date.year)
        if self.end_date:
            values["nights"] = (self.end_date - self.start_date).days
        elif self.days:
            values["nights"] = self.days - 1
        for key in ("rooms", "total_budget_usd"):
            if getattr(self, key) is not None:
                values[key] = getattr(self, key)
        transport = self.labels("TRANSPORTATION", "Getting to the destination")
        if transport == ["Flight"]:
            values["mode"] = "fly"
        elif transport == ["Drive"]:
            values["mode"] = "drive"
        return values
