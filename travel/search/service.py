"""Retrieve evidence, estimate comparable budgets, rank, then enrich only the shortlist."""

import re
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError

from travel.identity.sessions import current
from travel.planning import service as detailed_planning
from travel.planning.activity_prices import activity_updates
from travel.planning.hotel_sites import cached_room_updates
from travel.planning.locations import destination_locations
from travel.planning.nearby import nearby, replace
from travel.planning.preferences import start_date

from .budget import estimate
from .catalog import Base, catalog
from .enrichment import events_for, trip_origin_cities, typical_weather
from .flights import attach_round_trips
from .geography import distance, find_city, normalize
from .intent import SearchRequest, interpret
from .release_signals import cell, signals_for
from .responses import SearchResult

router = APIRouter(prefix="/api/v1/trips", tags=["Trip planning"], dependencies=[Depends(current)])


@dataclass
class Match:
    base: Base
    evidence: dict
    budget: dict
    event: dict | None
    signals: dict
    sort_key: tuple


def shortlist(trip, bases, fares, prices, events, event_country, local_signals, limit):
    origins = trip_origin_cities(trip)
    countries = set(trip.countries)
    if not countries and origins and not trip.destination:
        countries = {o.country for o in origins}
    center = find_city(trip.destination) if trip.destination else None
    results = []
    for base in bases:
        city = base.city
        if countries and city.country not in countries:
            continue
        if trip.us_states and (city.country != "US" or city.state not in trip.us_states):
            continue
        if trip.destination:
            if center:
                if distance(center.latitude, center.longitude, base.latitude, base.longitude) > 50:
                    continue
            elif normalize(trip.destination) not in normalize(base.name):
                continue
        if any(
            distance(o.latitude, o.longitude, base.latitude, base.longitude) < 5 for o in origins
        ):
            continue
        if trip.mode == "fly" and base.kind == "park":
            continue
        costs, hours, rank = estimate(base, trip, fares, prices.get(city.country, 1))
        if trip.drive_hours and (hours is None or hours > trip.drive_hours):
            continue
        evidence = base.evidence.copy()
        event = (
            events.get((normalize(city.name), city.state if city.country == "US" else ""))
            if city.country == event_country and base.kind == "city"
            else None
        )
        if event:
            evidence["music"] = f"{event['name']} at {event['venue']}"
        if any(tag in evidence for tag in trip.excluded_interests):
            continue
        reasons = {tag: evidence[tag] for tag in trip.interests if tag in evidence}
        local = local_signals.get(cell(base), {})
        # Verified interests first. An unpriced or over-budget trip never earns an affordability bonus.
        score = (
            len(reasons),
            costs["budget_status"] == "within_estimated_budget",
            rank is not None,
            rank if rank is not None else 0,
            bool(base.outings),
            -(hours or 0),
            sum(local.get(k, 0) for k in ("wikidata", "foursquare", "overture", "openstreetmap")),
            len(set(base.outings)),
            base.key,
        )
        results.append(Match(base, reasons, costs, event, local, score))
    results.sort(key=lambda r: r.sort_key, reverse=True)
    return results[:limit]


def sheltered_outing(base):
    return next(
        (p for p in base.outings if re.search("museum|visitor cent|interpretive cent", p, re.I)),
        None,
    )


def plan_outings(base, trip):
    if not trip.mornings_only:
        return []
    places = list(dict.fromkeys(base.outings))
    if {"short_walks", "step_free"}.intersection(trip.interests):
        places = [
            p
            for p in places
            if re.search("picnic|overlook|cent(?:er|re)|museum|garden|playground", p, re.I)
            and not re.search("trail|hike|climb|steps", p, re.I)
        ]
    suggestions = [f"Visit {p}" for p in places]
    suggestions.extend(
        [
            f"Take a seated sketching or photo break in {base.name}",
            f"Plan a short scenic drive near {base.name}",
            "Choose a picnic spot with parking and seating",
        ]
    )
    return [
        {
            "day": n + 1,
            "morning": suggestions[n % len(suggestions)],
            "afternoon": "Open for rest or naps",
        }
        for n in range(trip.nights)
    ]


def describe(match, trip, weather):
    base = match.base
    unknown = sorted(set(trip.interests) - match.evidence.keys())
    flags = []
    if "step_free" in trip.interests or "pool" in trip.interests:
        flags.append(
            "Hotel inventory unavailable: confirm step-free access and requested amenities with the property."
        )
    if "short_walks" in trip.interests:
        flags.append(
            "Confirm route length, seating and accessible entrances before choosing outings."
        )
    if trip.hotel_cap_usd:
        flags.append(f"No verified hotel rate under ${trip.hotel_cap_usd:g}/night.")
    if match.budget["over_by"]:
        flags.append(
            f"Estimated costs exceed the stated budget by USD {match.budget['over_by']:,.0f}."
        )
    if not match.evidence and trip.interests:
        flags.append("Geographic alternative only; none of the requested interests is confirmed.")
    outing = (match.event or {}).get("name") or next(iter(match.evidence.values()), None)
    if trip.travelers > 1 and {"music", "hiking", "kayaking"}.intersection(match.evidence):
        outing = f"Meet for a group picnic in {base.name} before the evening's plans."
    indoors = sheltered_outing(base)
    rainy = (
        f"Visit {indoors}; verify hours and step-free entry."
        if indoors
        else (
            "Look for an indoor visitor center or museum; a suitable accessible venue has not been verified."
        )
    )
    return {
        "id": base.key,
        "destination": base.name,
        "country": base.city.country,
        "latitude": base.latitude,
        "longitude": base.longitude,
        "why_it_fits": match.evidence,
        "unconfirmed_preferences": unknown,
        "flags": flags,
        "costs": match.budget,
        "weather": weather,
        "event": match.event,
        "group_activity_idea": outing or f"Plan a shared picnic near {base.name}",
        "itinerary": plan_outings(base, trip),
        "rainy_day_idea": rainy if trip.rainy_day else None,
        "sources": list(dict.fromkeys(base.sources)),
        "local_data": match.signals,
    }


@router.post("/overview", response_model=SearchResult, response_model_exclude_unset=True)
def search(request: SearchRequest):
    try:
        trip, limit = interpret(request)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(422, str(exc)) from None
    bases, fares, year, prices, price_year = catalog()
    if not bases:
        raise HTTPException(503, "No candidate catalog has been prepared")
    events, status = events_for(trip, request.live_data)
    local_signals, release_status = signals_for(bases, trip)
    ranked = shortlist(trip, bases, fares, prices, events, status, local_signals, limit)
    attach_round_trips(
        [(r.base, r.budget) for r in ranked], request, trip, start_date(request, trip)
    )
    weather = typical_weather([r.base for r in ranked], trip.month) if request.live_data else {}
    notes = [
        "USD planning allowances are not quotes. Room rates, meal and activity costs come from the interpreted constraints.",
        "Shared stay assumes one whole rental; otherwise two people per room. Confirm occupancy, taxes, fees and availability. Meals and activities cover nights plus one day.",
    ]
    if prices:
        notes.append(
            f"Default lodging, meal and activity allowances are scaled by the {price_year} World Bank GDP price-level index relative to the US, not tourist prices. Explicit overrides are unscaled."
        )
    if trip.mode == "drive":
        notes.append(
            "Drive estimates use straight-line distance × 1.3 at 80 km/h; check a road route. Fuel assumes USD 0.15/km and up to five people per vehicle."
        )
    if trip.origins and not trip.countries and not trip.destination:
        notes.append("Without a destination region, searches start in the departure countries.")
    if request.live_data and trip.month and len(weather) < len(ranked):
        notes.append(
            "Historical weather unavailable for one or more destinations; missing values are not forecasts."
        )
    if len(ranked) < limit:
        notes.append("Fewer distinct candidates met the geographic limits than requested.")
    return {
        "interpreted": trip.model_dump(),
        "requested_limit": limit,
        "notes": notes,
        "offline_release": release_status,
        "model": {
            "fare_reference_year": year,
            "ranking": "preference evidence, budget fit, then domestic LambdaMART affordability",
            "fare_ranges": "LightGBM P10/P50/P90 of historical one-way market averages, doubled; not individual ticket prices",
        },
        "ticketmaster_sample": status,
        "recommendations": [describe(r, trip, weather.get(r.base.key)) for r in ranked],
    }


router.add_api_route("/search/options", detailed_planning.options, methods=["GET"])
router.add_api_route("/search/locations", destination_locations, methods=["GET"])
router.add_api_route("/search/activities", activity_updates, methods=["POST"])
router.add_api_route("/search/rooms", cached_room_updates, methods=["POST"])
router.add_api_route("/search/nearby", nearby, methods=["POST"])
router.add_api_route("/search/nearby/replace", replace, methods=["POST"])
router.add_api_route("/search", detailed_planning.search, methods=["POST"])
