"""Itinerary times are local civil times. Every leg starts where the prior visit ended."""

from dataclasses import dataclass
from datetime import timedelta
from math import ceil
import re

from travel.search.geography import distance, normalize
from .preferences import EVENT_TYPES, GROUPS, canonical
from .experience import VisitBudget, category, themes, visit_price

DURATIONS = {"eat": 60, "drink": 40, "buy": 135, "see": 95, "do": 105, "event": 120}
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


def clock(minutes):
    return f"{(minutes // 60) % 24:02}:{minutes % 60:02}" + (
        f" (+{minutes // 1440}d)" if minutes >= 1440 else ""
    )


def parse_clock(value):
    match = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*", value or "", re.I)
    if not match:
        return None
    h, m = int(match[1]), int(match[2] or 0)
    if m >= 60 or h > 23 or (match[3] and not 1 <= h <= 12):
        return None
    if match[3]:
        h = h % 12 + (12 if match[3].lower() == "pm" else 0)
    return h * 60 + m


def opening_intervals(place, day):
    if place.event_start:
        return [(0, 2880)]
    if place.opening_windows is not None and day:
        today = list(place.opening_windows.get(day.isoweekday(), []))
        following = place.opening_windows.get(day.isoweekday() % 7 + 1, [])
        for a, b in following:
            if a == 0 and today and today[-1][1] == 1440:
                today[-1] = (today[-1][0], 1440 + b)
            else:
                today.append((1440 + a, 1440 + b))
        return today
    hours = (place.hours or "").lower().strip()
    if hours in {"24 hours", "24/7", "open 24 hours"}:
        return [(0, 2880)]
    rule = re.fullmatch(r"daily[:, ]+(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})", hours)
    if rule:
        a, b = (parse_clock(t) for t in rule.groups())
        if a is not None and b is not None and b != a:
            closing = b if b > a else 1440 + b
            return [(a, closing), (a + 1440, closing + 1440)]
    return None


def visit_start(ready, duration, latest, windows, hours):
    """Intersect the user's local time windows with actual opening intervals."""
    possible = []
    for a, b in windows:
        for opens, closes in hours if hours is not None else [(0, 2880)]:
            start = max(ready, a, opens)
            if start <= latest and start + duration <= min(b, closes):
                possible.append(start)
    return min(possible, default=None)


def leg(previous, venue, walking):
    km = distance(previous.lat, previous.lon, venue.lat, venue.lon) * 1.3
    minutes = ceil(km / (4 if walking else 24) * 60) + (2 if walking else 6)
    return minutes, round(km / 1.609344, 1)


def time_windows(prefs, trip):
    selected = prefs.builder.labels("ACTIVITY_TIMES", "Suggested windows")
    result = []
    for label in selected:
        match = re.search(r"(\d\d)–(\d\d)", label)
        if match:
            a, b = map(int, match.groups())
            result.append((a * 60, (b + 24 if b < a else b) * 60))
    if prefs.builder.activity_window_minutes:
        result = [prefs.builder.activity_window_minutes]
    if trip.mornings_only:
        return (
            [(a, min(b, 720)) for a, b in result if a < 720] if result else [(360, 720)]
        )
    return result or [(360, 1560)]


@dataclass
class Slot:
    start: int
    latest: int
    kinds: set
    event: object = None
    label: str = "Activity"


def eligible_places(places, trip, prefs):
    motion_rules = prefs.selected.get("ACCESSIBILITY", set()) | prefs.selected.get(
        "PRACTICAL_NEEDS", set()
    )
    family = bool(
        trip.child_ages
        or prefs.builder.children
        or motion_rules & {"children", "infants"}
        or (prefs.builder.party or "").lower() == "family"
    )
    dietary = {
        canonical(v) for v in prefs.builder.labels("FOOD_DRINK", "Dietary needs")
    }
    access = {
        canonical(v)
        for v in prefs.builder.labels("ACCESSIBILITY", "Movement & facilities")
    } - {"accessible room"}
    access.update(
        canonical(v)
        for v in prefs.builder.labels("ACCESSIBILITY", "Sensory & communication")
    )
    place_scores = {}
    place_reviews = {}
    place_themes = {}
    allowed = []
    for p in places:
        tags = themes(p)
        if "step free entrance" in prefs.required and "step free entrance" not in tags:
            continue
        if "verified access only" in prefs.selected.get("SEARCH_RULES", set()) and access - tags:
            continue
        if p.kind == "see" and "free entry" in prefs.selected.get("CULTURE_HISTORY", set()) and "free entry" not in tags:
            continue
        text = normalize(" ".join([p.name, p.description or "", *p.tags]))
        if prefs.excluded & tags or (
            family
            and (
                re.search(r"strip club|adults.only|nightclub|gentlemen.s club", text)
                or (p.details.get("ageRestrictions") or {}).get("legalAgeEnforced")
            )
        ):
            continue
        if (
            "short_walks" in trip.interests
            or motion_rules & {"low walking distance", "wheelchair accessible route"}
            or "strenuous activities" in prefs.excluded
        ) and re.search("strenuous|challenging hike|rock climbing", text):
            continue
        if p.kind == "event":
            event_themes = prefs.themes & EVENT_TYPES
            if event_themes and not tags.intersection(event_themes):
                continue
            if not p.event_start:
                continue
            hour = p.event_start.hour
            windows = prefs.selected.get("EVENTS_NIGHTLIFE", set())
            if windows & {"matinee", "evening", "late night"} and not (
                ("matinee" in windows and 12 <= hour < 17)
                or ("evening" in windows and 17 <= hour < 22)
                or ("late night" in windows and (hour >= 22 or hour < 4))
            ):
                continue
            if "free admission" in windows and visit_price(p, 1) != 0:
                continue
            if "ticketed" in windows and "ticketed" not in tags:
                continue
        relevant = access | (dietary if p.kind in {"eat", "drink"} else set())
        unverified = relevant - tags
        if prefs.strict and unverified:
            continue
        if dietary and p.kind in {"eat", "drink"} and not dietary.issubset(tags):
            # A menu description is not sufficient evidence of dietary suitability.
            continue
        place_reviews[p.id] = sorted(unverified)
        group_match = any(GROUPS.get(g) == p.kind for g in prefs.selected)
        place_scores[p.id] = (
            3 * len(prefs.interests_at(p, tags))
            + 2 * len(prefs.matches(p, tags))
            + sum(t in text for t in prefs.themes)
            + int(group_match)
        )
        place_themes[p.id] = tags
        allowed.append(p)
    allowed.sort(key=lambda p: (place_scores[p.id], p.rating_out_of_five
                                if p.rating_out_of_five is not None else 2.5), reverse=True)
    return allowed, place_scores, place_reviews, place_themes


def daily_slots(allowed, day, prefs, pace, time_rules, beach_day=False, mornings_only=False):
    slots = (
        [Slot(390, 470, {"do"}, label="Exercise")] if "exercise" in prefs.themes else []
    )
    slots += [
        Slot(510, 610, {"eat", "drink"}, label="Breakfast"),
        Slot(600, 750, {"see", "do", "buy"}),
        Slot(765, 880, {"eat"}, label="Lunch"),
        Slot(870, 1020, {"buy", "do", "see"}),
        Slot(1080, 1220, {"eat"}, label="Dinner"),
        Slot(1200, 1320, {"drink", "see", "do"}),
    ]
    if beach_day:
        slots.insert(0, Slot(600, 720, {"see", "do"}, label="Beach day"))
    if "Relaxed" in pace:
        slots = [s for s in slots if s.start not in (870, 1200)]
    if "Packed" in pace:
        slots.append(Slot(985, 1060, {"see", "buy", "do"}))
    if day:
        for p in allowed:
            if p.event_start and p.event_start.date() == day:
                minute = p.event_start.hour * 60 + p.event_start.minute
                slots.append(Slot(minute, minute, {"event"}, p, "Event"))
    if mornings_only:
        # Reserve the one available outing before an optional meal. A breakfast
        # must not displace the outing or delay the return for afternoon rest.
        slots = [Slot(495, 630, {"see", "do", "buy"}), Slot(630, 690, {"eat"}, label="Brunch")] + [
            s for s in slots if s.event and s.start < 720
        ]
    slots.sort(key=lambda s: (s.start, s.event is None))
    if day and (
        (time_rules & {"Weekdays", "Weekends"} == {"Weekdays"} and day.weekday() >= 5)
        or (time_rules & {"Weekdays", "Weekends"} == {"Weekends"} and day.weekday() < 5)
    ):
        slots = []
    return slots


def itinerary(stay, places, trip, prefs, first_date, costs):
    used, used_names, used_themes = set(), set(), set()
    windows = time_windows(prefs, trip)
    time_rules = set(prefs.builder.labels("ACTIVITY_TIMES"))
    weekdays = prefs.builder.labels("ACTIVITY_TIMES", "Days of week")
    earliest = prefs.builder.start_bound("Earliest start", 0)
    latest = prefs.builder.start_bound("Latest start", 1560)
    duration_bands = time_rules & {"Under 1 hour", "1–2 hours", "Half day", "Full day"}
    one_to_two_hours = duration_bands == {"1–2 hours"}
    recreation_duration = set(prefs.builder.labels("ACTIVITIES_RECREATION", "Typical duration"))
    pace = set(prefs.builder.labels("TRIP_STYLE", "Pace"))
    walking = "Walk" in prefs.builder.labels("TRANSPORTATION", "Getting around")
    extra_buffer = (
        30
        if time_rules & {"30-min buffer", "Avoid back-to-back"} or "Relaxed" in pace
        else 10
    )
    strict_hours = bool(
        set(prefs.builder.labels("ACTIVITY_TIMES"))
        & {"Hide unknown hours", "Open during my window"}
        or "open during my window" in prefs.required
        or "hide unknown hours" in prefs.selected.get("SEARCH_RULES", set())
    )
    allowed, place_scores, place_reviews, place_themes = eligible_places(
        places, trip, prefs
    )
    budget = VisitBudget(costs, trip)
    prices = {p.id: visit_price(p, trip.travelers) for p in allowed}
    allowed = [p for p in allowed if budget.fits(p, prices[p.id])]
    # Give a first match in each requested category priority over repeating one.
    matches = {p.id: prefs.matches(p, place_themes[p.id]) for p in allowed}
    cheapest = {}
    for p in allowed:
        if p.kind == "event" or prices[p.id] is None:
            continue
        for group, _, _ in matches[p.id]:
            if group in GROUPS and (group not in cheapest or prices[p.id] < prices[cheapest[group].id]):
                cheapest[group] = p
    tickets = [p for p in allowed if p.kind == "event" and prices[p.id] is not None
               and (not weekdays or p.event_start.strftime("%A") in weekdays)
               and earliest <= p.event_start.hour * 60 + p.event_start.minute <= latest]
    covered = set()
    covered_groups = set()
    interval_rules = set(prefs.builder.labels("SHOPPING", "Visit preferences"))
    days = []
    wake_after = 0
    for index in range(trip.nights + 1):
        day = first_date + timedelta(days=index) if first_date else None
        arrival = index == 0 and trip.nights > 0
        departure = index == trip.nights and trip.nights > 0
        checkin = parse_clock(stay.checkin)
        checkout = parse_clock(stay.checkout)
        current = max(
            wake_after,
            ((checkin if checkin is not None else 16 * 60) + 60) if arrival else 6 * 60,
        )
        checkout_time = checkout if checkout is not None else 11 * 60
        deadline = checkout_time if departure else 26 * 60
        if trip.mornings_only:
            deadline = min(deadline, 720)
        beach_day = (trip.beach_day and not (arrival or departure) and "beach" not in used_themes
                     and "Under 1 hour" not in time_rules and not one_to_two_hours)
        slots = daily_slots(allowed, day, prefs, pace, time_rules, beach_day, trip.mornings_only)
        if weekdays and day and day.strftime("%A") not in weekdays:
            slots = []
        visits, breaks, previous = [], [], stay
        for slot in slots:
            if current > slot.latest or slot.start >= deadline:
                continue
            if trip.mornings_only and slot.label != "Brunch" and any(v["label"] != "Brunch" for v in visits):
                continue
            candidates = (
                [slot.event]
                if slot.event
                else [p for p in allowed if p.kind in slot.kinds and not p.event_start]
            )
            best = None
            # Do not let a flexible stop consume the last funds for a requested show.
            hold = 0
            if prefs.wants_events and not slot.event and budget.remaining is not None:
                # Protect one affordable ticket per outstanding event type across days.
                reserves = {}
                for event in tickets:
                    when = event.event_start
                    if not day or not day <= when.date() <= first_date + timedelta(days=trip.nights):
                        continue
                    minute = when.hour * 60 + when.minute
                    if when.date() == day and not slot.start <= minute < deadline:
                        continue
                    group = event.event_category or "event"
                    if group in used_themes or event.id in used:
                        continue
                    cents = round(prices[event.id] * 100)
                    reserves[group] = min(cents, reserves.get(group, cents))
                for cents in sorted(reserves.values()):
                    if hold + cents <= budget.remaining:
                        hold += cents
            pending = {g: option for g, option in cheapest.items()
                       if g not in covered_groups and option.id not in used}
            for p in candidates:
                new = matches[p.id] - covered
                new_groups = {g for g, _, _ in new} - covered_groups
                outstanding = {option.id: (category(option), round(prices[option.id] * 100))
                               for g, option in pending.items() if g not in new_groups}
                preserves = budget.preserves_choices(p, prices[p.id], hold, outstanding.values())
                priority = (len(new_groups), preserves, len(new), place_scores[p.id])
                if best and not prefs.priorities and place_scores[p.id] < best[0][3]:
                    break
                if best and priority < best[0][:4]:
                    continue
                if not budget.fits(p, prices[p.id], hold):
                    continue
                name = normalize(p.name).strip()
                tags = place_themes[p.id]
                if slot.label == "Beach day" and "beach" not in tags:
                    continue
                if trip.beach_day and "beach" in tags and p.kind in {"see", "do"} and slot.label != "Beach day":
                    continue
                once = (
                    tags & CATEGORIES
                    if p.kind not in {"buy", "eat", "drink"}
                    else set()
                )
                if p.kind == "event":
                    once.add(p.event_category or "event")
                if p.id in used or name in used_names or once & used_themes:
                    continue
                if slot.label == "Exercise" and "exercise" not in tags:
                    continue
                if (
                    slot.label == "Breakfast"
                    and p.kind == "drink"
                    and "coffee" not in tags
                ):
                    continue
                duration = 300 if slot.label == "Beach day" else DURATIONS[p.kind]
                if not duration_bands and p.kind == "do" and slot.label == "Activity":
                    if recreation_duration == {"Under 1 hour"}:
                        duration = 50
                    elif recreation_duration == {"Half day"}:
                        duration = 240
                    elif recreation_duration == {"Full day"}:
                        duration = 480
                if "Under 1 hour" in time_rules and p.kind not in {"event", "eat"}:
                    duration = min(50, duration)
                if p.event_end and p.event_start:
                    duration = ceil((p.event_end - p.event_start).total_seconds() / 60)
                    if duration <= 0 or (one_to_two_hours and not 60 <= duration <= 120):
                        continue
                elif one_to_two_hours:
                    duration = min(120, max(60, duration))
                travel, miles = leg(previous, p, walking)
                if (
                    prefs.builder.max_leg_miles
                    and max(miles, leg(p, stay, walking)[1])
                    > prefs.builder.max_leg_miles
                ):
                    continue
                ready = max(slot.start, current + travel, earliest)
                hours = opening_intervals(p, day)
                start = visit_start(ready, duration, min(slot.latest, latest), windows, hours)
                if start is None:
                    continue
                end = start + duration
                leave = end + (30 if slot.event else extra_buffer)
                if leave + leg(p, stay, walking)[0] > deadline:
                    continue
                known = hours is not None
                needs_open = strict_hours or (
                    p.kind == "buy"
                    and interval_rules & {"Open on trip dates", "Open during my hours"}
                )
                if needs_open and not known:
                    continue
                # Leave enough time for the next relevant fixed-start event.
                if not slot.event and any(
                    s.event
                    and budget.fits(s.event, prices[s.event.id])
                    and s.start >= start
                    and s.event.id not in used
                    and not place_themes[s.event.id].intersection(used_themes)
                    and current + leg(previous, s.event, walking)[0] <= s.start
                    and leave + leg(p, s.event, walking)[0] > s.start
                    for s in slots
                    if s.start < leave + 180
                ):
                    continue
                score = (
                    *priority,
                    -len(place_reviews[p.id]),
                    known is True,
                    (p.rating_out_of_five if p.rating_out_of_five is not None else 2.5) - travel / 30,
                    -(prices[p.id] if prices[p.id] is not None else float("inf")),
                    p.id,
                )
                if best is None or score > best[0]:
                    best = (score, p, once, start, end, leave, travel, miles, known)
            if not best:
                continue
            _, p, once, start, end, leave, travel, miles, known = best
            budget.charge(p, prices[p.id])
            covered.update(matches[p.id])
            covered_groups.update(g for g, _, _ in matches[p.id])
            if visits:
                back, back_miles = leg(previous, stay, walking)
                onward, onward_miles = leg(stay, p, walking)
                back_at = current + back
                if start - onward - back_at >= 90:
                    breaks.append(
                        {
                            "from_id": previous.id,
                            "depart": clock(current),
                            "arrive": clock(back_at),
                            "travel_minutes": back,
                            "estimated_miles": back_miles,
                            "rest_until": clock(start - onward),
                        }
                    )
                    previous, travel, miles = stay, onward, onward_miles
            visits.append(
                {
                    "label": slot.label,
                    "estimated_party_price_usd": prices[p.id],
                    "from_id": previous.id,
                    "depart": clock(start - travel),
                    "travel_minutes": travel,
                    "estimated_miles": miles,
                    "start": clock(start),
                    "end": clock(end),
                    "leave": clock(leave),
                    "hours_status": "listed" if known else "confirm_with_venue",
                    "end_time_estimated": not bool(p.event_end),
                    "needs_confirmation": place_reviews[p.id],
                    "place": p,
                }
            )
            previous, current = p, leave
            used.add(p.id)
            used_names.add(normalize(p.name).strip())
            used_themes.update(once)
        back, miles = leg(previous, stay, walking) if visits else (0, 0)
        wake_after = max(0, current + back + 480 - 1440) if visits else 0
        days.append(
            {
                "day": index + 1,
                "date": day,
                "morning": next(
                    (v["place"].name for v in visits if v["start"] < "12:00"), "Open"
                ),
                "afternoon": "Open for rest or naps"
                if trip.mornings_only
                else "See timed stops or use free time",
                "checkin": clock(checkin if checkin is not None else 960)
                if arrival
                else None,
                "checkout": clock(checkout_time) if departure else None,
                "stops": visits,
                "hotel_breaks": breaks,
                "return_to_stay": {
                    "from_id": previous.id,
                    "depart": clock(current),
                    "arrive": clock(current + back),
                    "travel_minutes": back,
                    "estimated_miles": miles,
                }
                if visits
                else None,
                "status": "planned"
                if visits
                else "free time; no suitable distinct stop in this window",
            }
        )
    return days
