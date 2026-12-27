"""Wire format for Browse continents + the Android SearchDraft filter sections."""

import json
import re
from datetime import date
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from travel.search.geography import gazetteer, normalize


@lru_cache(maxsize=1)
def filter_options():
    return json.loads(Path(__file__).with_name("builder_options.json").read_bytes())


def recover_form_choices(request):
    """The web form forwards unmatched fields as 'section: value, value; ...'."""
    if not request.builder or ":" not in request.query:
        return request
    data = request.builder.model_dump(exclude_unset=True)
    selections = data.setdefault("selections", {})
    remaining = []
    for field in request.query.split(";"):
        title, separator, values = field.partition(":")
        if (
            normalize(title.strip()) == "preferred"
            and normalize(values.strip()) == "markets, culture and morning activities"
        ):
            selections.setdefault("MUST_HAVES_EXCLUSIONS", {})["Preferred"] = [
                "Markets, culture and morning activities"
            ]
            continue
        sections = [
            (g, s, options)
            for g, groups in filter_options().items()
            for s, options in groups.items()
            if normalize(s) == normalize(title.strip())
        ]
        if not separator or not sections:
            remaining.append(field.strip())
            continue
        unmatched = []
        for raw in values.split(","):
            choices = [
                (g, s, label)
                for g, s, options in sections
                for label in options
                if normalize(label) == normalize(raw.strip())
            ]
            if len(choices) > 1 and title.strip() in {"Must have", "Exclude"}:
                choices = [c for c in choices if c[0] == "MUST_HAVES_EXCLUSIONS"]
            if len(choices) != 1:
                unmatched.append(raw.strip())
                continue
            group, section, label = choices[0]
            labels = selections.setdefault(group, {}).setdefault(section, [])
            if label not in labels:
                labels.append(label)
        if unmatched:
            remaining.append(title.strip() + ": " + ", ".join(unmatched))
    return request.model_copy(
        update={"builder": Builder.model_validate(data), "query": "; ".join(remaining)}
    )


class DestinationChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str = Field(pattern="^[A-Z]{2}$")
    region: str = Field(max_length=160)
    city: str = Field(max_length=160)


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
    destination_choices: list[DestinationChoice] = Field(default_factory=list)
    cities: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list,
        description="Any of these cities within the selected country and region",
    )
    departure_from: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Departure city or scheduled-airport IATA code, e.g. DFW. Required unless supplied by query or constraints.origins.",
    )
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
    shopping_budget_usd: float | None = Field(
        default=None,
        ge=0,
        le=1e8,
        description="Whole-party merchandise allowance for the entire trip, excluding visit fees.",
    )
    minimum_rating: float | None = Field(default=None, ge=0, le=5)
    require_complete_stay: bool = Field(
        default=False,
        description="Only return stays with a guest rating, booking link and at least two distinct photos.",
    )
    minimum_spacing_miles: float = Field(default=3, gt=0, le=200)
    max_leg_miles: float | None = Field(default=None, gt=0, le=100)
    activity_window_minutes: tuple[int, int] | None = Field(
        default=None,
        description="Local minutes from midnight; end may extend into next day",
    )
    selections: dict[str, dict[str, list[str]]] = Field(default_factory=dict)
    exact_matches_only: bool = False
    include_alternatives: bool = Field(
        default=False,
        description="Return reviewable plans separately when no exact plan qualifies.",
    )
    additional_preferences: dict[str, list[str]] = Field(
        default_factory=dict,
        max_length=100,
        description="Unmapped form selections that cannot be confirmed by the planner.",
    )

    @cached_property
    def city_names(self):
        return frozenset(normalize(name) for name in self.cities)

    @model_validator(mode="after")
    def validate_choices(self):
        if self.destination_choices:
            if self.city or self.cities or self.regions:
                raise ValueError("Choose either specific destinations or general area filters")
            if any(
                p.code not in self.countries or not (p.region or p.city)
                for p in self.destination_choices
            ):
                raise ValueError("Check each destination and its country")
        if self.city and self.cities:
            raise ValueError("Use either city or cities, not both")
        for field in ("Apply to", "Budget limit", "Currency"):
            if len(set(self.labels("BUDGET_CURRENCY", field))) > 1:
                raise ValueError(f"Choose one option for {field}")
        if set(self.labels("BUDGET_CURRENCY", "Currency")) - {"USD"} and self.total_budget_usd:
            raise ValueError(
                "Convert the trip budget to USD before searching; no exchange rate was supplied"
            )
        if self.start_bound("Earliest start", 0) > self.start_bound("Latest start", 1560):
            raise ValueError("Latest start must not precede earliest start")
        choices = self.labels("SHOPPING", "Purchase budget")
        if len(set(choices)) > 1:
            raise ValueError("Choose one shopping budget")
        if self.shopping_budget_usd is not None and choices and "Custom amount" not in choices:
            raise ValueError("Use Custom amount with shopping_budget_usd")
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
            if not self.start_date or not 0 <= (self.end_date - self.start_date).days <= 60:
                raise ValueError("Checkout must be within 60 nights of check-in")
            if self.days and self.days != (self.end_date - self.start_date).days + 1:
                raise ValueError("days does not agree with start_date/end_date")
        for group, sections in self.selections.items():
            if group not in filter_options():
                raise ValueError(f"Unknown filter group: {group}")
            for section, labels in sections.items():
                if group == "ACTIVITY_TIMES" and section in {"Earliest start", "Latest start"}:
                    # The account time picker accepts any local minute, not just shortcuts.
                    # Both bounds have already been validated by start_bound above.
                    continue
                if section not in filter_options()[group] or set(labels) - set(
                    filter_options()[group][section]
                ):
                    raise ValueError(f"Unknown section or option in {group}/{section}")
        return self

    @property
    def purchase_allowance(self):
        if self.shopping_budget_usd is not None:
            return round(self.shopping_budget_usd, 2)
        for label in self.labels("SHOPPING", "Purchase budget"):
            if label.startswith("Under $"):
                return float(label.split("$")[1]) - 0.01
        return 0

    def start_bound(self, section, default):
        choices = self.labels("ACTIVITY_TIMES", section)
        if not choices:
            return default
        if len(choices) != 1 or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", choices[0]):
            raise ValueError(f"Use one HH:MM value for {section}")
        hour, minute = choices[0].split(":")
        return int(hour) * 60 + int(minute)

    def labels(self, group, section=None):
        sections = self.selections.get(group, {})
        if group == "SEARCH_RULES" and section in {"Must have", "Preferred", "Exclude"}:
            extra = self.labels("MUST_HAVES_EXCLUSIONS", section)
            if section == "Preferred" and extra:
                extra = ["Markets", "Culture", "Morning activities"]
            return sections.get(section, []) + extra
        if section:
            return sections.get(section, [])
        return [label for labels in sections.values() for label in labels]

    def overrides(self):
        values = {}
        if self.countries or self.continents:
            values.update(
                countries=self.countries
                or [c for c, r in gazetteer()[1].items() if r["continentcode"] in self.continents],
                destination=self.city,
                us_states=[],
            )
        if self.city or self.cities:
            values["destination"] = self.city
        if self.adults or self.children or (self.party and normalize(self.party) == "solo"):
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
        if transport:
            # The first choice is the primary outbound/return method, not a sum of alternatives.
            values["mode"] = {
                "Flight": "fly",
                "Drive": "drive",
                "Cruise": "cruise",
                "Train": "train",
                "Ferry": "ferry",
                "Bus or coach": "bus",
                "Multimodal": "multimodal",
            }[transport[0]]
        return values
