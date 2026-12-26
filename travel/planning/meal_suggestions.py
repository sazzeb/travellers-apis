"""Optional meal suggestions for a finalized itinerary."""

import re

from travel.search.geography import distance, normalize

from .experience import VisitBudget, visit_price
from .places import DINING
from .visit_selection import eligible_places
from .visit_slots import daily_slots
from .visit_timing import (
    VisitTiming,
    clock,
    leg,
    opening_intervals,
    parse_clock,
    visit_start,
)


def suggest_meals(plan, places, trip, prefs):
    """Fit optional meals around the final route without moving or charging any stops."""
    contacts = []
    ask = (
        "Ask provider" in prefs.builder.labels("ACCESSIBILITY", "Evidence")
        and "Show as needs review" in prefs.builder.labels("SEARCH_RULES")
        and not prefs.strict
    )
    dining, scores, _, tags = eligible_places(
        [p for p in places if p.kind in DINING],
        trip,
        prefs,
        contacts=contacts if ask else None,
    )
    days = plan["itinerary"]
    stay = plan["accommodation"]
    contacts.sort(
        key=lambda row: (
            -row[2][0],
            -row[2][1],
            not row[0].menu,
            distance(row[0].lat, row[0].lon, stay.lat, stay.lon),
        )
    )
    diets = prefs.builder.labels("FOOD_DRINK", "Dietary needs")
    rules = set(prefs.builder.labels("ACTIVITY_TIMES"))
    weekdays = prefs.builder.labels("ACTIVITY_TIMES", "Days of week")
    timing = VisitTiming.from_preferences(
        prefs, rules, prefs.builder.labels("TRIP_STYLE")
    )
    walking, strict, buffer = timing.walking, timing.strict_hours, timing.buffer
    cap = prefs.builder.max_leg_miles
    prices = {p.id: visit_price(p, trip.travelers) for p in dining}
    budget = VisitBudget(plan["costs"], trip)
    chosen = set()
    for d in days:
        for s in d["stops"]:
            if s["place"].kind in DINING:
                chosen.add(normalize(s["place"].name))
                budget.charge(s["place"], s["estimated_party_price_usd"])
    # Each period has its own start range, independent of attraction start times.
    periods = [
        ("Breakfast", 420, 600, 40),
        ("Lunch", 720, 900, 50),
        ("Dinner", 1080, 1260, 60),
    ]
    first = next((i for i, d in enumerate(days) if d.get("arrival")), 0)
    for i, d in enumerate(days):
        date = d["date"]
        if i < first or (date and weekdays and date.strftime("%A") not in weekdays):
            continue
        if not daily_slots([], date, prefs, set(), rules):
            continue
        ready = (parse_clock(d["arrival"]) + 60) if d.get("arrival") else 360
        if i and (back := days[i - 1].get("return_to_stay")) and "(+" in back["arrive"]:
            ready = max(ready, parse_clock(back["arrive"].split()[0]) + 480)
        deadline = parse_clock(d.get("checkout")) if d.get("checkout") else 1440
        if trip.mornings_only:
            deadline = min(deadline, 720)
        visits = list(d["stops"])
        if d.get("arrival_suggestion"):
            visits.append(d["arrival_suggestion"])
        used_today = {normalize(s["place"].name) for s in visits}
        present = {s["label"] for s in visits if s["place"].kind in DINING}
        if any(
            s["label"] == "After check-in" and s["place"].kind == "eat" for s in visits
        ):
            present.add("Dinner")
        for label, earliest, latest, duration in periods:
            if label in present or earliest >= deadline or latest < ready:
                continue
            if label == "Breakfast" and "Brunch" in present:
                continue
            best = None
            for p in dining:
                name = normalize(p.name)
                if name in used_today or not budget.fits(p, prices[p.id]):
                    continue
                if p.kind == "drink" and (
                    label != "Breakfast" or "coffee" not in tags[p.id]
                ):
                    continue
                hours = opening_intervals(p, date)
                if hours == [] or (hours is None and strict):
                    continue
                previous, available = stay, ready
                for following in [*visits, None]:
                    next_place = following["place"] if following else stay
                    until = (
                        parse_clock(following["start"].split()[0])
                        if following
                        else deadline
                    )
                    inbound, miles_in = leg(previous, p, walking)
                    outbound, miles_out = leg(p, next_place, walking)
                    start = visit_start(
                        available + inbound,
                        duration,
                        latest,
                        [(earliest, until - outbound - buffer)],
                        hours,
                    )
                    if start is not None and (
                        not cap or max(miles_in, miles_out) <= cap
                    ):
                        breakfast = label == "Breakfast" and bool(
                            tags[p.id] & {"coffee", "breakfast", "bakery", "cafe"}
                            or re.search(
                                r"café|cafe|bakery|coffee|boulangerie", p.name, re.I
                            )
                        )
                        rank = (
                            name not in chosen,
                            hours is not None,
                            breakfast,
                            scores[p.id],
                            bool(p.menu or p.booking_url or p.website),
                            -inbound - outbound,
                        )
                        if best is None or rank > best[0]:
                            best = rank, p, start, hours is not None
                        break
                    if not following:
                        break
                    previous = next_place
                    available = parse_clock(following["leave"].split()[0])
                    if available > latest or "(+" in following["leave"]:
                        break
            if best:
                _, p, start, known = best
                idea = {
                    "label": label,
                    "place": p,
                    "start": clock(start),
                    "end": clock(start + duration),
                    "estimated_party_price_usd": prices[p.id],
                    "hours_status": "listed" if known else "confirm_with_venue",
                }
                d.setdefault("meal_suggestions", []).append(idea)
                visits.append({**idea, "leave": clock(start + duration + buffer)})
                visits.sort(key=lambda s: s["start"])
                used_today.add(normalize(p.name))
                chosen.add(normalize(p.name))
            elif min(latest + duration, deadline) - max(earliest, ready) >= duration:
                d.setdefault("meal_searches", []).append(label)
                # A contact is not a recommendation or a scheduled meal. Keep
                # it separate from matches, outing counts, prices and routing.
                for venue, link, _, venue_tags in contacts:
                    name = normalize(venue.name)
                    if name in used_today or (
                        venue.kind == "drink"
                        and (label != "Breakfast" or "coffee" not in venue_tags)
                    ):
                        continue
                    if cap and leg(stay, venue, walking)[1] > cap:
                        continue
                    hours = opening_intervals(venue, date)
                    if (strict and hours is None) or visit_start(
                        max(earliest, ready),
                        duration,
                        latest,
                        [(earliest, deadline)],
                        hours,
                    ) is None:
                        continue
                    d.setdefault("meal_contacts", {})[label] = {
                        "name": venue.name,
                        "url": link,
                        "check": diets,
                    }
                    used_today.add(name)
                    break
