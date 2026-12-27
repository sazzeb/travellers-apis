"""Add uncharged activity ideas only after the scheduled route is complete."""

from travel.search.geography import normalize

from .visit_timing import (
    clock,
    leg,
    opening_intervals,
)


def add_arrival_suggestion(
    days, arrival_index, arrival_options, stay, progress, prices, place_reviews
):
    budget, used, used_names = progress.budget, progress.used, progress.names
    # Outside the chosen start window, offer a distinct idea for opt-in only.
    # It must neither displace an in-window venue nor spend the trip budget.
    for _, place, start, end, leave, travel, miles, known in sorted(
        arrival_options, key=lambda x: x[0], reverse=True
    ):
        if (
            place.id in used
            or normalize(place.name).strip() in used_names
            or not budget.fits(place, prices[place.id])
        ):
            continue
        days[arrival_index]["arrival_suggestion"] = {
            "label": "After check-in",
            "place": place,
            "start": clock(start),
            "end": clock(end),
            "leave": clock(leave),
            "from_id": stay.id,
            "depart": clock(start - travel),
            "travel_minutes": travel,
            "estimated_miles": miles,
            "estimated_party_price_usd": prices[place.id],
            "hours_status": "listed" if known else "confirm_with_venue",
            "end_time_estimated": True,
            "needs_confirmation": place_reviews[place.id],
        }
        break


def add_optional_activities(
    days, gaps, allowed, stay, progress, prices, timing, interval_rules, max_leg_miles
):
    budget, used, used_names = progress.budget, progress.used, progress.names

    # A narrow start window or checkout can make two timed visits impossible.
    # Offer unused inventory separately, never as a scheduled visit or charge.
    for index, missing, early in gaps:
        itinerary_day = days[index]
        for place in allowed:
            if place.kind not in {"see", "do", "buy"} or (early and place.kind == "buy"):
                continue
            name = normalize(place.name).strip()
            if place.id in used or name in used_names or not budget.fits(place, prices[place.id]):
                continue
            hours = opening_intervals(place, itinerary_day["date"])
            if hours == [] or (
                hours is None
                and (
                    timing.strict_hours
                    or (
                        place.kind == "buy"
                        and interval_rules & {"Open on trip dates", "Open during my hours"}
                    )
                )
            ):
                continue
            if max_leg_miles and leg(stay, place, timing.walking)[1] > max_leg_miles:
                continue
            itinerary_day["activity_ideas"].append(
                {"place": place, "estimated_party_price_usd": prices[place.id]}
            )
            used.add(place.id)
            used_names.add(name)
            if len(itinerary_day["activity_ideas"]) == missing:
                break
        if len(itinerary_day["activity_ideas"]) < missing:
            itinerary_day["status"] = "Fewer than two distinct activities available for this day."
