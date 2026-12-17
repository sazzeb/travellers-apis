"""Summarize and order feasible itineraries without further provider lookups."""

from urllib.parse import urlencode

def trip_fit(stay, visits, prefs, quoted, evidence):
    requested = prefs.themes - prefs.excluded
    matched = requested.intersection(evidence)
    missing = []
    for key, available in {
        "rating_out_of_five": stay.rating_out_of_five is not None,
        "booking_url": stay.booking_url,
        "multiple_photos": len(set(stay.photos)) >= 2,
        "description": stay.description,
        "amenities": stay.amenities,
        "room_types": stay.room_types,
        "reviews": stay.reviews,
    }.items():
        if not available:
            missing.append(key)
    return {
        "requested_interests": sorted(requested),
        "matched_interests": sorted(matched),
        "unmatched_interests": sorted(requested - matched),
        "scheduled_stops": len(visits),
        "scheduled_events": sum(p.kind == "event" for p in visits),
        "event_requested": prefs.wants_events,
        "missing_stay_fields": missing,
        "lodging_quote_matched": quoted,
        "map_url": "https://www.google.com/maps/search/?" + urlencode(
            {"api": 1, "query": f"{stay.lat},{stay.lon}"}),
        # A search is not a property reservation link or a guarantee of availability.
        "stay_search_url": "https://www.google.com/travel/hotels?" + urlencode(
            {"q": f"{stay.name}, {stay.city}, {stay.country}"}),
    }


def plan_rank(plan):
    fit, costs = plan["fit"], plan["costs"]
    return (
        costs["budget_status"] == "within_estimated_budget",
        costs["budget_status"] != "over_estimated_budget",
        -(costs["over_by"] or 0),
        fit["event_requested"] and fit["scheduled_events"] > 0,
        len(plan["experience"]["matched_filters"]),
        len(fit["matched_interests"]),
        sum(len(values) for sections in plan["experience"]["matched_filters"].values()
            for values in sections.values()),
        -len(plan["unconfirmed_preferences"]),
        plan["experience"]["score"],
        -(costs["compared_amount"] if costs["compared_amount"] is not None else costs["known_minimum_usd"]),
    )
