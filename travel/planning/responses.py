from datetime import date
from pydantic import BaseModel
from travel.search.responses import Outing, SearchResult, TripIdea
from .builder import Builder
from .places import Place


class Transfer(BaseModel):
    from_id: str
    depart: str
    travel_minutes: int
    estimated_miles: float


class Visit(Transfer):
    start: str
    end: str
    leave: str
    label: str
    place: Place
    hours_status: str
    end_time_estimated: bool
    needs_confirmation: list[str]


class Return(Transfer):
    arrive: str


class HotelBreak(Return):
    rest_until: str


class Day(Outing):
    date: date | None
    stops: list[Visit]
    hotel_breaks: list[HotelBreak]
    return_to_stay: Return | None
    checkin: str | None
    checkout: str | None
    status: str


class StayIdea(TripIdea):
    accommodation: Place
    lodging_price_basis: str
    itinerary: list[Day]
    preference_review: dict[str, list[str]]
    event_data_status: str


class DetailedResult(SearchResult):
    builder: Builder
    recommendations: list[StayIdea]
