"""Public API contract: unknown values remain nullable rather than becoming zero."""

from datetime import date

from pydantic import BaseModel, Field

from .flights import FlightOffer
from .intent import Constraints


class RouteEstimate(BaseModel):
    travelers: int
    from_: str = Field(alias="from")
    to: str
    mode: str
    group_round_trip_usd: float | None
    origin_airport: str | None = None
    destination_airport: str | None = None
    flight_status: str | None = None
    outbound_date: date | None = None
    return_date: date | None = None
    flight_search_url: str | None = None
    flight_offer: FlightOffer | None = None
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
    transport_extras_usd: float
    rooms: int
    lodging_type: str
    nightly_allowance_per_unit: float
    lodging: float
    subtotal_excluding_transport: float
    meals: float
    activities: float
    event_tickets_usd: float = 0
    shopping_allowance_usd: float = 0
    reserve_usd: float = 0
    total: float | None
    per_person: float | None
    budget_scope: str
    compared_amount: float | None
    budget_status: str
    budget_limit_usd: float | None = None
    remaining_usd: float | None = None
    known_minimum_usd: float | None = None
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
    availability_url: str | None = None
    ticket_availability: str = "unknown"
    inventory: dict | None = None
    category: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None
    photos: list[str] = Field(default_factory=list)
    price_ranges: list[dict] = Field(default_factory=list)
    seat_map: str | None = None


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
