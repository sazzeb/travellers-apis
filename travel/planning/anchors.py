"""Select unique accommodation anchors before constructing any day plan."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from travel.search.airports import departure_city
from travel.search.budget import estimate, update_totals
from travel.search.catalog import Base
from travel.search.geography import KM_PER_MILE, City, distance, find_city, normalize
from travel.search.intent import state_names

from .locations import city_label, matches_region
from .places import Place
from .preferences import canonical


@dataclass
class Anchor:
    stay: Place
    base: Base
    costs: dict
    matched: dict
    unknown: set
    score: tuple
    price_basis: str


def published_room_rate(stay):
    """Use explicitly USD, per-night hotel prices only. Do not parse a deposit, a per-person rate or a 'from' offer."""
    if stay.stay_type not in {"hotel", "boutique hotel"}:
        return None
    currency = r"(?:USD\s*|US\$\s*|\$\s*)" if stay.country == "US" else r"(?:USD\s*|US\$\s*)"
    amount = r"(\d{1,5}(?:\.\d{1,2})?)"
    pattern = (
        currency
        + amount
        + r"(?:\s*[-–]\s*(?:"
        + currency
        + r")?"
        + amount
        + r")?\s*(?:/\s*night|per night)"
    )
    match = re.fullmatch(pattern, (stay.published_price or "").strip(), re.I)
    if match:
        # Budget at the upper end of a published range, not its promotional floor.
        rate = float(match[2] or match[1])
        if rate > 0:
            return rate
    return None


def in_scope(stay, trip, prefs):
    if prefs.builder.destination_choices:
        city = normalize(city_label(stay.city))
        return any(
            place.code == stay.country
            and (not place.city or normalize(place.city) == city)
            and (not place.region or matches_region(stay, [place.region]))
            for place in prefs.builder.destination_choices
        )
    if prefs.builder.cities and normalize(city_label(stay.city)) not in prefs.builder.city_names:
        return False
    regions = {normalize(v) for v in stay.regions}
    states = {state_names().get(region, region.upper()) for region in regions}
    if trip.us_states and (stay.country != "US" or not states.intersection(trip.us_states)):
        return False
    if prefs.builder.regions and not matches_region(stay, prefs.builder.regions):
        return False
    if trip.destination:
        name, _, qualifier = trip.destination.partition(",")
        city = stay.city.split(" (")[0]
        labels = {normalize(city), normalize(city.split("/")[0])}
        if normalize(trip.destination) in labels:
            return True
        if normalize(name) not in labels:
            return False
        qualifier = qualifier.strip().upper()
        if qualifier and qualifier != stay.country and qualifier not in states:
            return False
    return True


def as_base(stay):
    label = stay.city.split(" (")[0]
    city = find_city(f"{label}, {stay.country}")
    if not city or distance(city.latitude, city.longitude, stay.lat, stay.lon) > 100:
        state = next(
            (state_names()[normalize(r)] for r in stay.regions if normalize(r) in state_names()),
            "",
        )
        city = City(label, stay.country, state, stay.lat, stay.lon)
    return Base(stay.id, stay.city, city, stay.lat, stay.lon)


def compare(
    stay,
    trip,
    prefs,
    first,
    fares,
    prices,
    local_themes,
    defer_transport_budget=False,
    *,
    defer_rating=False,
    rejected=None,
):
    base = as_base(stay)
    if (
        not trip.destination
        and not prefs.builder.cities
        and not prefs.builder.destination_choices
        and any(
            distance(o.latitude, o.longitude, stay.lat, stay.lon) < 5
            for o in (departure_city(g.city) for g in trip.origins)
        )
    ):
        return None
    matched, unknown = {}, set()
    actual = {canonical(a) for a in stay.amenities}
    if "step free entrance" in prefs.required and "step free entrance" not in actual:
        if rejected is not None:
            rejected["step_free"] += 1
        return None
    description = normalize(stay.description or "")
    for amenity, pattern in {
        "pool": r"swimming pool|outdoor pool|indoor pool",
        "pet friendly": r"pet.friendly|pets welcome",
        "accessible room": r"wheelchair.accessible rooms?|step.free rooms?",
    }.items():
        if (
            amenity in prefs.facilities
            and re.search(pattern, description)
            and not re.search(r"\b(?:not|no|without)\b.{0,30}(?:" + pattern + ")", description)
        ):
            matched[amenity] = "Mentioned in the guide; confirm with the property"
    if prefs.excluded & (actual | {canonical(t) for t in stay.tags}):
        return None
    if prefs.stay_types:
        if not stay.stay_type:
            unknown.add("Stay type")
        elif canonical(stay.stay_type) not in prefs.stay_types and not (
            "hotel" in prefs.stay_types and stay.stay_type == "boutique hotel"
        ):
            return None
        else:
            matched["stay_type"] = stay.stay_type
    if prefs.rating is not None:
        if stay.rating_out_of_five is None:
            unknown.add("rating")
        elif stay.rating_out_of_five < prefs.rating:
            return None
        else:
            matched["rating"] = str(stay.rating_out_of_five)
    required_amenities = (prefs.required | prefs.facilities) - {
        "rating",
        "within total trip budget",
        "open during my window",
        "include fees",
    }
    for amenity in required_amenities:
        if amenity in actual:
            matched[amenity] = "Supplier-listed lodging amenity"
        else:
            unknown.add(amenity)
    if (
        "verified access only" in prefs.selected.get("SEARCH_RULES", set())
        or "Verified details only" in prefs.builder.labels("ACCESSIBILITY")
    ) and (unknown & prefs.selected.get("ACCESSIBILITY", set())):
        return None

    quote = stay.quote
    units = trip.rooms or (1 if trip.shared_stay else (trip.travelers + 1) // 2)
    use_quote = bool(
        quote
        and first
        and quote.checkin == first
        and quote.checkout == first + timedelta(days=trip.nights)
        and quote.expires_at > datetime.now(timezone.utc)
        and quote.guests == trip.travelers
        and quote.rooms == units
        and trip.nights
    )
    pricing_trip = trip
    basis = "allowance"
    field = "shared_unit_nightly_usd" if trip.shared_stay else "room_nightly_usd"
    if use_quote:
        rate = quote.total_usd_including_fees / (trip.nights * units)
        if trip.hotel_cap_usd and rate > trip.hotel_cap_usd:
            return None
        pricing_trip = trip.model_copy(update={field: rate})
        basis = "dated supplier quote"
        matched["lodging_price"] = "Dated supplier quote for this party and room count"
    else:
        published = published_room_rate(stay)
        if published and not trip.shared_stay and field not in trip.model_fields_set:
            pricing_trip = trip.model_copy(update={field: published})
            basis = "published guide estimate"
        if trip.hotel_cap_usd or "include fees" in prefs.required:
            unknown.add("dated lodging price")
    costs, hours, rank = estimate(base, pricing_trip, fares, prices.get(stay.country, 1))
    if prefs.builder.purchase_allowance:
        costs["shopping_allowance_usd"] = prefs.builder.purchase_allowance
        costs["subtotal_excluding_transport"] = round(
            costs["subtotal_excluding_transport"] + prefs.builder.purchase_allowance, 2
        )
        update_totals(costs, trip)
    if trip.drive_hours and (hours is None or hours > trip.drive_hours):
        return None
    if "within total trip budget" in prefs.required:
        if costs["over_by"] and not defer_transport_budget:
            if rejected is not None:
                rejected["budget"] += 1
            return None
        # The rest of the trip still uses allowances, even with a lodging quote.
        unknown.add("verified total trip price")
    if "open during my window" in prefs.required and not stay.opening_windows:
        unknown.add("open during my window")
    if prefs.strict and unknown and not (defer_rating and unknown == {"rating"}):
        return None
    if (
        prefs.builder.require_complete_stay
        and not defer_rating
        and not (
            stay.rating_out_of_five is not None
            and (use_quote or stay.booking_url)
            and len(set(stay.photos)) >= 2
        )
    ):
        return None
    near = local_themes.get(stay.id, set())
    fit = len(prefs.discovery_tags & near)
    priority = (
        costs["budget_status"] != "over_estimated_budget",
        costs["budget_status"] == "within_estimated_budget",
        not trip.hotel_cap_usd or costs["nightly_allowance_per_unit"] <= trip.hotel_cap_usd,
        -len(unknown),
        fit,
    )
    # Surface documented stays for review, without overriding the budget or
    # displacing a stronger match on required amenities.
    if prefs.builder.include_alternatives:
        quality = sum(
            (
                bool(stay.photos),
                bool(stay.description),
                bool(stay.address),
                bool(stay.website or stay.booking_url),
                bool(stay.room_types),
                bool(stay.reviews),
                stay.rating_out_of_five is not None,
                use_quote,
            )
        )
        priority = (*priority[:-1], fit + min(2, quality / 3), quality)
    score = (
        priority,
        len(matched),
        -(costs["over_by"] or 0),
        use_quote,
        sum(
            (
                bool(use_quote or stay.booking_url),
                stay.rating_out_of_five is not None,
                len(set(stay.photos)) >= 2,
            )
        ),
        stay.rating_out_of_five or 0,
        bool(stay.photos),
        rank if rank is not None else -100,
        bool(stay.description),
        bool(stay.website),
        len(near),
        -costs["known_minimum_usd"],
        stay.id,
    )
    if quote and not use_quote:
        stay = stay.model_copy(update={"quote": None})
    elif use_quote:
        stay = stay.model_copy(update={"booking_url": quote.booking_url})
    return Anchor(stay, base, costs, matched, unknown, score, basis)


def diversified(candidates, limit, miles):
    pool = sorted(candidates, key=lambda a: a.score, reverse=True)
    chosen, countries, cities = [], Counter(), Counter()
    while pool and len(chosen) < limit:
        # Diversity breaks ties after budget, lodging requirements and local interest fit.
        winner = max(
            pool,
            key=lambda a: (
                a.score[0],
                -countries[a.stay.country],
                -cities[(a.stay.country, a.stay.city)],
            ),
        )
        chosen.append(winner)
        s = winner.stay
        countries[s.country] += 1
        cities[s.country, s.city] += 1
        pool = [
            a
            for a in pool
            if a.stay.id != s.id
            and distance(s.lat, s.lon, a.stay.lat, a.stay.lon) >= miles * KM_PER_MILE
        ]
    return chosen
