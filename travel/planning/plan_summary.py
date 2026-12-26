"""Turn an optimized schedule into traveler-facing evidence and disclosures."""

from .experience import optimize, score_experience, themes
from .fit import trip_fit
from .hotel_rooms import with_room_options
from .places import OUTINGS
from .preferences import GROUPS, canonical
from .scheduler import itinerary
from .stay_details import guide_room_notes


def render_plan(
    anchor, places, trip, prefs, first, weather, local, event_status, days=None
):
    s = anchor.stay
    if days is None:
        days = itinerary(s, places, trip, prefs, first, anchor.costs)
    visits = [v["place"] for d in days for v in d["stops"]]
    evidence = dict(anchor.matched)
    for day in days:
        for stop in day["stops"]:
            place = stop["place"]
            if (
                place.kind in OUTINGS
                and "morning" in prefs.themes
                and stop["start"] < "12:00"
            ):
                evidence.setdefault("morning", place.name)
            if "culture" in prefs.themes and themes(place) & {
                "museums",
                "gallery",
                "unesco",
                "monuments",
                "architecture",
            }:
                evidence.setdefault("culture", place.name)
    costs, chosen = optimize(anchor, days, trip, prefs)
    flags = []
    extras = {item["place_id"]: item.get("tags", set()) for item in chosen}
    matched = {}
    for place in [s, *visits]:
        tags = themes(place) | extras.get(place.id, set())
        if place is s:
            tags.update(anchor.matched)
        else:
            for tag in prefs.interests_at(place, tags):
                evidence.setdefault(tag, place.name)
        for group, section, tag in sorted(prefs.matches(place, tags)):
            values = matched.setdefault(group, {}).setdefault(section, [])
            if tag not in values:
                values.append(tag)
    missing = (prefs.themes - set(evidence)) | anchor.unknown
    fit = trip_fit(
        s, visits, prefs, anchor.price_basis == "dated supplier quote", evidence
    )
    experience = score_experience(anchor, days, trip, prefs, fit, costs, chosen)
    experience["matched_filters"] = matched
    if costs.get("shopping_allowance_usd"):
        flags.append(
            "Shopping allowance is for party purchases, not a verified merchandise price."
        )
    if experience["upgrades"]:
        flags.append(
            "Selected upgrades are incremental estimates, not included in any base supplier quote."
        )
    if experience["unpriced_stops"]:
        flags.append("Some stops lack individual prices. Confirm costs before booking.")
    if anchor.price_basis != "dated supplier quote":
        flags.append(
            f"Lodging cost basis: {anchor.price_basis}. Room availability, fees and bookability are not verified."
        )
    if (
        trip.hotel_cap_usd
        and anchor.costs["nightly_allowance_per_unit"] > trip.hotel_cap_usd
    ):
        flags.append(
            f"Estimated nightly lodging exceeds the USD {trip.hotel_cap_usd:g} cap."
        )
    if anchor.unknown:
        flags.append("Needs review: " + ", ".join(sorted(anchor.unknown)))
    if costs["over_by"]:
        flags.append(
            f"Estimate exceeds the spendable budget by USD {costs['over_by']}."
        )
    if not first:
        flags.append(
            "Dates are flexible. Fixed-date events and weekday opening hours need exact dates."
        )
    indoor = next(
        (
            p
            for p in places
            if p.kind == "see"
            and "museums" in themes(p)
            and not prefs.excluded.intersection(themes(p))
        ),
        None,
    )
    reviewed = {}
    applied = set(evidence)
    transport = prefs.builder.labels("TRANSPORTATION", "Getting to the destination")
    if (
        transport
        and costs["routes"]
        and trip.mode == prefs.builder.overrides()["mode"]
        and all(
            route["mode"] == trip.mode and route["group_round_trip_usd"] is not None
            for route in costs["routes"]
        )
    ):
        applied.add(canonical(transport[0]))
    if "stay_type" in evidence:
        applied.add(evidence["stay_type"])
    for group, section in (
        ("TRIP_STYLE", "Pace"),
        ("ACTIVITY_TIMES", "Suggested windows"),
        ("ACTIVITY_TIMES", "Availability rules"),
        ("ACTIVITY_TIMES", "Earliest start"),
        ("ACTIVITY_TIMES", "Latest start"),
        ("BUDGET_CURRENCY", "Apply to"),
        ("BUDGET_CURRENCY", "Currency"),
        ("SEARCH_RULES", "If a field is missing"),
    ):
        applied.update(canonical(v) for v in prefs.builder.labels(group, section))
    if first:
        applied.update(
            canonical(v) for v in prefs.builder.labels("ACTIVITY_TIMES", "Days of week")
        )
    if {"markets", "culture", "morning"} <= evidence.keys():
        applied.add("markets, culture and morning activities")
    if costs["budget_status"] == "within_estimated_budget":
        applied.update({"within total trip budget", "hard cap"})
    for group, labels in prefs.selected.items():
        confirmed = {
            tag
            for values in experience["matched_filters"].get(group, {}).values()
            for tag in values
        }
        if group == "SHOPPING":
            confirmed.update(
                canonical(v)
                for v in prefs.builder.labels(group, "Purchase budget")
                if v != "Custom amount" or prefs.builder.shopping_budget_usd is not None
            )
        scoped = {tag for g, _, tag in prefs.priorities if g == group}
        unresolved = sorted(
            labels - confirmed - (applied - scoped if group in GROUPS else applied)
        )
        if unresolved:
            reviewed[group] = unresolved
    event = next((p for p in visits if p.kind == "event"), None)
    if prefs.wants_events and not event:
        flags.append(
            "No matching event was scheduled. Check dates, time windows and event availability."
        )
    if event:
        flags.append(
            "Ticket estimates use supplied USD prices or range ceilings. Unknown tickets and fees may cost extra."
        )
    return {
        "fit": fit,
        "experience": experience,
        "id": s.id,
        "destination": s.city,
        "latitude": s.lat,
        "longitude": s.lon,
        "country": s.country,
        "accommodation": with_room_options(guide_room_notes(s)),
        "lodging_price_basis": anchor.price_basis,
        "itinerary": days,
        "costs": costs,
        "weather": weather,
        "why_it_fits": evidence,
        "unconfirmed_preferences": sorted(missing),
        "flags": flags,
        "sources": list(dict.fromkeys(p.source for p in [s, *visits])),
        "local_data": local,
        "event": {
            "name": event.name,
            "venue": event.details.get("venue") or event.city,
            "url": event.booking_url,
            "availability_url": event.details.get("availability_url"),
            "date": event.event_start.date().isoformat(),
            "starts_at": event.event_start.isoformat(),
            "ends_at": event.event_end.isoformat() if event.event_end else None,
            "category": event.event_category,
            "photos": event.photos,
            "seat_map": event.seat_map,
            "price_ranges": event.details.get("priceRanges") or [],
        }
        if event and event.event_start
        else None,
        "group_activity_idea": next(
            (v.name for v in visits if v.kind in {"see", "do", "event", "buy"}),
            "No suitable group outing confirmed",
        ),
        "rainy_day_idea": (indoor.name if indoor else "No verified indoor alternative")
        if trip.rainy_day
        else None,
        "preference_review": reviewed,
        "event_data_status": event_status,
    }
