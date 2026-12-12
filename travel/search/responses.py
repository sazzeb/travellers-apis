"""Public API contract: unknown values remain nullable rather than becoming zero."""
from pydantic import BaseModel, Field
from .intent import Constraints


class RouteEstimate(BaseModel):
    travelers: int
    from_: str = Field(alias="from")
    estimated_hours_one_way: float | None = None
    estimated_round_trip_fuel_usd: int | None = None
    basis: str | None = None
    low_usd: int | None = None
    high_usd: int | None = None
    round_trip_per_person_usd: float | None = None


class CostEstimate(BaseModel):
    currency: str
    local_allowance_factor: float
    routes: list[RouteEstimate]
    transport: float | None
    rooms: int
    lodging_type: str
    nightly_allowance_per_unit: float
    lodging: float
    subtotal_excluding_transport: float
    meals: int
    activities: int
    total: float | None
    per_person: float | None
    budget_scope: str
    compared_amount: float | None
    budget_status: str
    max_affordable_nightly_per_unit: float | None
    over_by: float | None


class WeatherSummary(BaseModel):
    years: list[int]
    mean_daily_low_c: float
    mean_daily_high_c: float
    source: str


class Outing(BaseModel):
    day: int
    morning: str
    afternoon: str


class Event(BaseModel):
    name: str
    venue: str
    url: str | None
    date: str | None


class TripIdea(BaseModel):
    id: str
    destination: str
    country: str
    latitude: float
    longitude: float
    why_it_fits: dict[str, str]
    unconfirmed_preferences: list[str]
    flags: list[str]
    costs: CostEstimate
    weather: WeatherSummary | None
    event: Event | None
    group_activity_idea: str
    itinerary: list[Outing]
    rainy_day_idea: str | None
    sources: list[str]
    local_data: dict[str, int | float]


class RankingInfo(BaseModel):
    fare_reference_year: int | None
    ranking: str
    fare_ranges: str


class SearchResult(BaseModel):
    interpreted: Constraints
    requested_limit: int
    notes: list[str]
    model: RankingInfo
    ticketmaster_sample: str
    offline_release: str
    recommendations: list[TripIdea]
