"""Summarize and order feasible itineraries without further provider lookups."""

from urllib.parse import urlencode

from .places import DINING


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
        "scheduled_activities": sum(p.kind not in DINING for p in visits),
        "scheduled_events": sum(p.kind == "event" for p in visits),
        "event_requested": prefs.wants_events,
        "missing_stay_fields": missing,
        "lodging_quote_matched": quoted,
        "map_url": "https://www.google.com/maps/search/?"
        + urlencode({"api": 1, "query": f"{stay.lat},{stay.lon}"}),
        # A search is not a property reservation link or a guarantee of availability.
        "stay_search_url": "https://www.google.com/travel/hotels?"
        + urlencode({"q": f"{stay.name}, {stay.city}, {stay.country}"}),
    }


def exact_match(plan, nights):
    """Require evidence from the final itinerary, not just nearby candidates."""
    fit, costs = plan["fit"], plan["costs"]
    days = plan["itinerary"]
    return (
        not plan["unconfirmed_preferences"]
        and not plan["preference_review"]
        and not fit["unmatched_interests"]
        and not fit["missing_stay_fields"]
        and (not nights or fit["lodging_quote_matched"])
        and (not fit["event_requested"] or fit["scheduled_events"] > 0)
        and costs["total"] is not None
        and (
            costs["budget_limit_usd"] is None or costs["budget_status"] == "within_estimated_budget"
        )
        and len(days) == nights + 1
        and all(day["stops"] for day in days)
    )


def reviewable(plan, nights, *, stay_only=False):
    stay = plan["accommodation"]
    return (
        bool(stay.name.strip() and stay.city.strip() and stay.source)
        and (stay_only or plan["fit"]["scheduled_stops"] > 0)
        and len(plan["itinerary"]) == nights + 1
        and not plan["costs"]["over_by"]
        and plan["costs"]["budget_status"] != "over_estimated_budget"
    )


def plan_rank(plan):
    fit, costs = plan["fit"], plan["costs"]
    return (
        costs["budget_status"] == "within_estimated_budget",
        costs["budget_status"] != "over_estimated_budget",
        -(costs["over_by"] or 0),
        fit["event_requested"] and fit["scheduled_events"] > 0,
        len(plan["experience"]["matched_filters"]),
        len(fit["matched_interests"]),
        fit["lodging_quote_matched"],
        -len(fit["missing_stay_fields"]),
        bool(plan["accommodation"].photos),
        sum(
            len(values)
            for sections in plan["experience"]["matched_filters"].values()
            for values in sections.values()
        ),
        -len(plan["unconfirmed_preferences"]),
        plan["experience"]["score"],
        -(
            costs["compared_amount"]
            if costs["compared_amount"] is not None
            else costs["known_minimum_usd"]
        ),
    )
