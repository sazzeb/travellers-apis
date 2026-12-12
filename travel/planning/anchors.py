"""Select unique accommodation anchors before constructing any day plan."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

from travel.search.budget import estimate
from travel.search.catalog import Base
from travel.search.geography import City, distance, find_city, normalize
from travel.search.intent import state_names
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
    currency = (
        r"(?:USD\s*|US\$\s*|\$\s*)" if stay.country == "US" else r"(?:USD\s*|US\$\s*)"
    )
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
    regions = {normalize(v) for v in stay.regions}
    states = {state_names().get(region, region.upper()) for region in regions}
    if trip.us_states and (
        stay.country != "US" or not states.intersection(trip.us_states)
    ):
        return False
    selected_regions = {normalize(v) for v in prefs.builder.regions}
    if selected_regions and not (regions | {s.lower() for s in states}).intersection(
        selected_regions
    ):
        return False
    if trip.destination:
        name, _, qualifier = trip.destination.partition(",")
        if normalize(name) != normalize(stay.city.split(" (")[0]):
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
            (
                state_names()[normalize(r)]
                for r in stay.regions
                if normalize(r) in state_names()
            ),
            "",
        )
        city = City(label, stay.country, state, stay.lat, stay.lon)
    return Base(stay.id, stay.city, city, stay.lat, stay.lon)


def compare(stay, trip, prefs, first, fares, prices, local_themes):
    base = as_base(stay)
    if not trip.destination and any(
        distance(o.latitude, o.longitude, stay.lat, stay.lon) < 5
        for o in (find_city(g.city) for g in trip.origins)
    ):
        return None
    matched, unknown = {}, set()
    actual = {canonical(a) for a in stay.amenities}
    description = normalize(stay.description or "")
    for amenity, pattern in {
        "pool": r"swimming pool|outdoor pool|indoor pool",
        "pet friendly": r"pet.friendly|pets welcome",
        "accessible room": r"wheelchair.accessible rooms?|step.free rooms?",
    }.items():
        if (
            amenity in prefs.facilities
            and re.search(pattern, description)
            and not re.search(
                r"\b(?:not|no|without)\b.{0,30}(?:" + pattern + ")", description
            )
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
    costs, hours, rank = estimate(
        base, pricing_trip, fares, prices.get(stay.country, 1)
    )
    if trip.drive_hours and (hours is None or hours > trip.drive_hours):
        return None
    if "within total trip budget" in prefs.required:
        if costs["over_by"]:
            return None
        # The rest of the trip still uses allowances, even with a lodging quote.
        unknown.add("verified total trip price")
    if "open during my window" in prefs.required and not stay.opening_windows:
        unknown.add("open during my window")
    if prefs.strict and unknown:
        return None
    near = local_themes.get(stay.id, set())
    fit = len(prefs.themes & near)
    score = (
        -len(unknown),
        costs["budget_status"] != "over_estimated_budget",
        not trip.hotel_cap_usd
        or costs["nightly_allowance_per_unit"] <= trip.hotel_cap_usd,
        fit,
        len(matched),
        costs["budget_status"] == "within_estimated_budget",
        -(costs["over_by"] or 0),
        use_quote,
        stay.rating_out_of_five or 0,
        rank if rank is not None else -100,
        bool(stay.description),
        bool(stay.website),
        len(near),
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
        # Prefer the least represented country, then city, then the best remaining fit.
        winner = min(
            pool,
            key=lambda a: (
                countries[a.stay.country],
                cities[(a.stay.country, a.stay.city)],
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
            and distance(s.lat, s.lon, a.stay.lat, a.stay.lon) >= miles * 1.609344
        ]
    return chosen
