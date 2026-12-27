"""Eligibility and tie-breaking for an individual itinerary slot."""

from typing import NamedTuple

from travel.search.geography import normalize

from .places import Place
from .visit_slots import Slot

CATEGORIES = {
    "comedy",
    "festival",
    "music",
    "museums",
    "gallery",
    "kayaking",
    "hiking",
    "beach",
    "spa",
    "exercise",
}


class VisitPriority(NamedTuple):
    new_groups: int
    preserves_budget: bool
    new_matches: int
    preference_score: float


class RankedVisit(NamedTuple):
    score: tuple
    priority: VisitPriority
    place: Place
    themes: set[str]
    start: int
    end: int
    leave: int
    travel_minutes: int
    miles: float
    hours_known: bool


def eligible_themes(place: Place, slot: Slot, tags, *, beach_day, progress, daily_themes, recovery):
    """Return themes consumed by a stop, or None if the stop would violate the slot rules."""
    name = normalize(place.name).strip()
    if slot.label == "Beach day" and "beach" not in tags:
        return None
    if beach_day and "beach" in tags and place.kind in {"see", "do"} and slot.label != "Beach day":
        return None
    unique_themes = tags & CATEGORIES if place.kind not in {"buy", "eat", "drink"} else set()
    if place.kind == "event":
        unique_themes.add(place.event_category or "event")
    seen = progress.themes if place.kind == "event" else daily_themes
    if (
        place.id in progress.used
        or name in progress.names
        or (unique_themes & seen and (not recovery or slot.event))
    ):
        return None
    if slot.label == "Exercise" and "exercise" not in tags:
        return None
    if slot.label in {"Breakfast", "Brunch"} and place.kind == "drink" and "coffee" not in tags:
        return None
    return unique_themes


def rank_visit(
    priority: VisitPriority, place: Place, *, reviews, hours_known, travel_minutes, price
):
    """Tie-break comparable matches by evidence, travel time, rating, price, and stable ID."""
    return (
        *priority,
        -len(reviews),
        hours_known,
        -int(travel_minutes / 15),
        bool(price is not None or place.published_price or place.menu_items),
        bool(place.website or place.booking_url or place.menu),
        (place.rating_out_of_five if place.rating_out_of_five is not None else 2.5)
        - travel_minutes / 30,
        -(price if price is not None else float("inf")),
        place.id,
    )
