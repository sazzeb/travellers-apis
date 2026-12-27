from datetime import date

from pydantic import BaseModel, Field

from travel.search.responses import Outing, SearchResult, TripIdea

from .builder import Builder
from .places import Place


class Transfer(BaseModel):
    from_id: str
    depart: str
    travel_minutes: int
    estimated_miles: float


class PriceTag(BaseModel):
    label: str
    basis: str
    source: str | None = None


class Visit(Transfer):
    start: str
    end: str
    leave: str
    label: str
    place: Place
    hours_status: str
    end_time_estimated: bool
    needs_confirmation: list[str]
    estimated_party_price_usd: float | None = None
    price_tag: PriceTag | None = None
    activity_lookup: str | None = None


class Return(Transfer):
    arrive: str


class HotelBreak(Return):
    rest_until: str


class ActivityIdea(BaseModel):
    place: Place
    estimated_party_price_usd: float | None = None
    price_tag: PriceTag | None = None
    activity_lookup: str | None = None


class MealIdea(ActivityIdea):
    label: str
    start: str
    end: str
    hours_status: str


class MealContact(BaseModel):
    name: str
    url: str
    check: list[str]


class Day(Outing):
    date: date | None
    stops: list[Visit]
    activity_count: int = Field(ge=0, le=4)
    activity_ideas: list[ActivityIdea] = Field(default_factory=list)
    meal_suggestions: list[MealIdea] = Field(default_factory=list)
    meal_searches: list[str] = Field(default_factory=list)
    meal_contacts: dict[str, MealContact] = Field(default_factory=dict)
    arrival: str | None = None
    arrival_suggestion: Visit | None = None
    hotel_breaks: list[HotelBreak]
    return_to_stay: Return | None
    checkin: str | None
    checkout: str | None
    status: str


class TripFit(BaseModel):
    requested_interests: list[str]
    matched_interests: list[str]
    unmatched_interests: list[str]
    scheduled_stops: int
    scheduled_activities: int
    scheduled_events: int
    event_requested: bool
    missing_stay_fields: list[str]
    lodging_quote_matched: bool
    map_url: str
    stay_search_url: str


class SelectedUpgrade(BaseModel):
    place_id: str
    name: str
    category: str
    extra_usd: float
    benefit: int


class Experience(BaseModel):
    score: float
    components: dict[str, float]
    upgrades: list[SelectedUpgrade]
    unpriced_stops: int
    upgrade_targets_usd: dict[str, float]
    spending_usd: dict[str, float | None]
    matched_filters: dict[str, dict[str, list[str]]]


class StayIdea(TripIdea):
    experience: Experience
    fit: TripFit
    accommodation: Place
    lodging_price_basis: str
    itinerary: list[Day]
    preference_review: dict[str, list[str]]
    event_data_status: str


class DetailedResult(SearchResult):
    no_match_reason: str | None = None
    builder: Builder
    recommendations: list[StayIdea]
    alternatives: list[StayIdea] = Field(default_factory=list)
