"""Itinerary times are local civil times. Every leg starts where the prior visit ended."""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import timedelta
from math import ceil
import re
from urllib.parse import urlsplit

from travel.search.geography import distance, normalize
from .preferences import EVENT_TYPES, GROUPS, canonical
from .experience import VisitBudget, category, themes, visit_price

DURATIONS = {"eat": 60, "drink": 40, "buy": 135, "see": 95, "do": 105, "event": 120}
OUTINGS = {"see", "do", "buy", "event"}
DINING = {"eat", "drink"}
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
    value = re.sub(r"([ap])\.m\.?$", r"\1m", (value or "").strip(), flags=re.I)
    match = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*", value or "", re.I)
    if not match:
        return None
    h, m = int(match[1]), int(match[2] or 0)
    if m >= 60 or h > 23 or (match[3] and not 1 <= h <= 12):
        return None
    if match[3]:
        h = h % 12 + (12 if match[3].lower() == "pm" else 0)
    return h * 60 + m


def checkin_start(value):
    # A guide may give a check-in range (e.g. 11:00–24:00).
    return parse_clock(re.split(r"\s*[-–—]\s*", value or "", maxsplit=1)[0])


@dataclass
class Progress:
    budget: VisitBudget
    used: set = field(default_factory=set)
    names: set = field(default_factory=set)
    themes: set = field(default_factory=set)
    covered: set = field(default_factory=set)
    groups: set = field(default_factory=set)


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
    if hours.endswith(" daily"):
        hours = "daily " + hours.removesuffix(" daily")
    rule = re.fullmatch(r"daily[:, ]+(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})", hours)
    if rule:
        a, b = (parse_clock(t) for t in rule.groups())
        if a is not None and b is not None and b != a:
            closing = b if b > a else 1440 + b
            return [(a, closing), (a + 1440, closing + 1440)]
    if day and hours:
        # Guide listings often group split lunch and dinner hours by weekday.
        weekdays = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        labels = "|".join(weekdays)
        for match in re.finditer(
            rf"\b({labels})(?:\s*[-–]\s*({labels}))?\s+"
            r"(closed|\d{1,2}:\d{2}\s*[-–]\s*\d{1,2}:\d{2}"
            r"(?:[ ,]+\d{1,2}:\d{2}\s*[-–]\s*\d{1,2}:\d{2})*)", hours
        ):
            a = weekdays.index(match[1])
            b = weekdays.index(match[2] or match[1])
            if (day.weekday() - a) % 7 > (b - a) % 7:
                continue
            intervals = []
            for left, right in re.findall(r"(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})", match[3]):
                start, end = parse_clock(left), parse_clock(right)
                if start is None or end is None or start == end:
                    return None
                intervals.append((start, end if end > start else end + 1440))
            return intervals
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
    if walking == "mixed":
        walking = km <= 0.8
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
    # Adjacent selected periods are continuous. A 16:30 show can run
    # through 17:00 if afternoon and evening were both selected.
    merged = []
    for start, end in sorted(result or [(360, 1560)]):
        if trip.mornings_only:
            end = min(end, 720)
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


@dataclass
class Slot:
    start: int
    latest: int
    kinds: set
    event: object = None
    label: str = "Activity"


MENU_DIETS = {
    "VeganDiet": {"vegan", "vegetarian"},
    "VegetarianDiet": {"vegetarian"},
    "GlutenFreeDiet": {"gluten free"},
    "HalalDiet": {"halal"},
    "KosherDiet": {"kosher"},
}


def menu_matches(items, required):
    """One named dish must meet the entire request. Never pool separate dishes."""
    for item in items:
        if not (item.get("name") or item.get("item")):
            continue
        labels = item.get("suitableForDiet")
        tags = set()
        for label in labels if isinstance(labels, list) else [labels]:
            if isinstance(label, str):
                tags.update(MENU_DIETS.get(label.rsplit("/", 1)[-1], ()))
        if required <= tags:
            return True
    return False


def eligible_places(places, trip, prefs, *, contacts=None):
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
        if ("verified access only" in prefs.selected.get("SEARCH_RULES", set())
                or "Verified details only" in prefs.builder.labels("ACCESSIBILITY")) and access - tags:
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
        if p.kind in DINING and dietary - tags and menu_matches(p.menu_items, dietary):
            tags.update(dietary)
        relevant = access | (dietary if p.kind in DINING else set())
        unverified = relevant - tags
        if prefs.strict and unverified:
            continue
        if dietary and p.kind in {"eat", "drink"} and not dietary.issubset(tags):
            # A menu description is not sufficient evidence of dietary suitability.
            if contacts is not None:
                for link in (p.menu, p.website):
                    if not link:
                        continue
                    try:
                        parsed = urlsplit(link)
                        if parsed.scheme in {"https", "http"} and parsed.hostname and parsed.username is None:
                            # Guide text can prioritize an enquiry, never qualify a meal.
                            hints = sum(1 for term in dietary - tags if term in text)
                            contacts.append((p, link, (len(dietary & tags), hints), tags))
                            break
                    except ValueError:
                        continue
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
        Slot(1200, 1320, {"see", "do", "buy"}),
        Slot(1200, 1320, {"drink"}, label="Drinks"),
    ]
    if beach_day:
        slots.insert(0, Slot(600, 720, {"see", "do"}, label="Beach day"))
    if "Under 1 hour" in time_rules:
        slots.append(Slot(660, 755, {"see", "do", "buy"}))
    if "Relaxed" in pace:
        slots = [s for s in slots if s.start != 1200]
    if "Packed" in pace:
        slots.append(Slot(985, 1060, {"see", "buy", "do"}))
    if day:
        for p in allowed:
            if p.event_start and p.event_start.date() == day:
                minute = p.event_start.hour * 60 + p.event_start.minute
                slots.append(Slot(minute, minute, {"event"}, p, "Event"))
    if mornings_only:
        slots = [
            Slot(465, 630, {"see", "do", "buy"}),
            Slot(555, 675, {"see", "do", "buy"}),
            Slot(630, 690, {"eat"}, label="Brunch"),
        ] + [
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
    windows = time_windows(prefs, trip)
    time_rules = set(prefs.builder.labels("ACTIVITY_TIMES"))
    weekdays = prefs.builder.labels("ACTIVITY_TIMES", "Days of week")
    earliest = prefs.builder.start_bound("Earliest start", 0)
    latest = prefs.builder.start_bound("Latest start", 1560)
    duration_bands = time_rules & {"Under 1 hour", "1–2 hours", "Half day", "Full day"}
    under_one_hour = duration_bands == {"Under 1 hour"}
    one_to_two_hours = duration_bands == {"1–2 hours"}
    recreation_duration = set(prefs.builder.labels("ACTIVITIES_RECREATION", "Typical duration"))
    pace = set(prefs.builder.labels("TRIP_STYLE", "Pace"))
    transport = set(prefs.builder.labels("TRANSPORTATION", "Getting around"))
    walking = "Walk" in transport
    if walking and transport & {"Taxi", "Rideshare", "Rental car", "Private transfer"}:
        walking = "mixed"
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
    progress = Progress(budget)
    interval_rules = set(prefs.builder.labels("SHOPPING", "Visit preferences"))
    days = []
    arrival_options = []
    # Meals and dated shows cannot supply a future day's flexible outing quota.
    flexible_names = {
        normalize(p.name).strip()
        for p in allowed if p.kind in OUTINGS and not p.event_start and p.opening_windows != {}
    }
    dining_names = {
        normalize(p.name).strip() for p in allowed if p.kind in DINING and p.opening_windows != {}
    }

    def schedule(slots, current, trial, *, recovery=False):
        budget = trial.budget
        used, used_names, used_themes = trial.used, trial.names, trial.themes
        covered, covered_groups = trial.covered, trial.groups
        count = 0
        meals = 0
        daily_themes = set()
        visits, breaks, previous = [], [], stay
        for slot in slots:
            dining = slot.kinds <= DINING
            if late_arrival and visits:
                break
            if not dining and count >= limit:
                continue
            if dining and (meals >= meal_limit or (recovery and count < 2)):
                continue
            if count == limit - 1 and not dining and not slot.event and not late_arrival and any(
                later.event and later.event.id not in used and later.start > slot.start
                and earliest <= later.start <= latest and later.start < deadline
                and (later.event.event_category or "event") not in used_themes
                for later in slots
            ):
                continue
            optional = slot.label == "After check-in" and latest < current
            if current > slot.latest or slot.start >= deadline:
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
                if early_arrival and p.kind == "buy":
                    continue
                new = matches[p.id] - covered
                new_groups = {g for g, _, _ in new} - covered_groups
                outstanding = {option.id: (category(option), round(prices[option.id] * 100))
                               for g, option in pending.items() if g not in new_groups}
                preserves = budget.preserves_choices(p, prices[p.id], hold, outstanding.values())
                priority = (len(new_groups), preserves, len(new), place_scores[p.id])
                if not recovery and best and not prefs.priorities and place_scores[p.id] < best[0][3]:
                    break
                if not recovery and best and priority < best[0][:4]:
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
                seen = used_themes if p.kind == "event" else daily_themes
                if p.id in used or name in used_names or (once & seen and (not recovery or slot.event)):
                    continue
                if slot.label == "Exercise" and "exercise" not in tags:
                    continue
                if (
                    slot.label in {"Breakfast", "Brunch"}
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
                if under_one_hour and p.kind != "event":
                    # Short flexible visits can fit three starts in a morning,
                    # including a relaxed buffer. Never shorten a timed event.
                    duration = min(50 if p.kind == "eat" else 40, duration)
                if p.event_end and p.event_start:
                    duration = ceil((p.event_end - p.event_start).total_seconds() / 60)
                    if duration <= 0 or (one_to_two_hours and not 60 <= duration <= 120):
                        continue
                elif one_to_two_hours:
                    duration = min(120, max(60, duration))
                # Fixed events must fit the window without shortening the event.
                if under_one_hour and duration >= 60:
                    continue
                travel, miles = leg(previous, p, walking)
                if (
                    prefs.builder.max_leg_miles
                    and max(miles, leg(p, stay, walking)[1])
                    > prefs.builder.max_leg_miles
                ):
                    continue
                ready = max(slot.start, current + travel, earliest)
                hours = opening_intervals(p, day)
                start = visit_start(ready, duration, slot.latest if optional else min(slot.latest, latest), windows, hours)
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
                if not slot.event and not late_arrival and any(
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
                    -int(travel / 15),
                    bool(prices[p.id] is not None or p.published_price or p.menu_items),
                    bool(p.website or p.booking_url or p.menu),
                    (p.rating_out_of_five if p.rating_out_of_five is not None else 2.5) - travel / 30,
                    -(prices[p.id] if prices[p.id] is not None else float("inf")),
                    p.id,
                )
                if recovery and not dining and not slot.event:
                    # Finish promptly to leave room for the second distinct outing.
                    score = (-leave, *score)
                if optional:
                    arrival_options.append(((p.kind in OUTINGS, known, *score), p, start, end, leave, travel, miles, known))
                    continue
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
            daily_themes.update(once)
            count += int(p.kind in OUTINGS)
            meals += int(p.kind in DINING)
        return count, visits, breaks, previous, current, trial

    flights = [r["flight_offer"].outbound.arrival_local for r in costs["routes"] if r.get("flight_offer")]
    landing = max(flights, default=None)
    arrival_index = max(0, (landing.date() - first_date).days) if landing and first_date else 0
    checkin = checkin_start(stay.checkin)
    arrival_time = landing.hour * 60 + landing.minute if landing else (checkin if checkin is not None else 960)
    wake_after = 0
    gaps = []
    for index in range(trip.nights + 1):
        day = first_date + timedelta(days=index) if first_date else None
        arrival = index == arrival_index and trip.nights > 0
        departure = index == trip.nights and trip.nights > 0
        checkout = parse_clock(stay.checkout)
        current = max(
            wake_after,
            arrival_time + 60 if arrival else 6 * 60,
        )
        checkout_time = checkout if checkout is not None else 11 * 60
        deadline = checkout_time if departure else 26 * 60
        if trip.mornings_only:
            deadline = min(deadline, 720)
        beach_day = (trip.beach_day and not (arrival or departure) and "beach" not in progress.themes
                     and "Under 1 hour" not in time_rules and not one_to_two_hours)
        slots = daily_slots(allowed, day, prefs, pace, time_rules, beach_day, trip.mornings_only)
        if index < arrival_index or (weekdays and day and day.strftime("%A") not in weekdays):
            slots = []
        early_arrival = arrival and 360 <= arrival_time <= 840
        late_arrival = arrival and 960 <= arrival_time <= 1140
        minimum = 2 if slots and (early_arrival or not arrival) else 0
        if early_arrival and slots and not trip.mornings_only:
            # A 14:00 arrival still has two outings available around dinner.
            slots.append(Slot(990, 1130, {"see", "do"}))
            slots.append(Slot(1200, 1320, {"see", "do"}))
            slots.sort(key=lambda s: (s.start, s.event is None))
        remaining = len(flexible_names - progress.names)
        future_days = trip.nights - index
        if late_arrival and slots and not trip.mornings_only:
            # A fixed event can't be saved for tomorrow. Otherwise prefer dinner
            # if using another outing would leave a later day short.
            choices = [{"see", "do"}, DINING]
            if remaining <= 2 * future_days:
                choices.reverse()
            slots = [s for s in slots if s.event] + [
                Slot(current, 1320, kinds, label="After check-in") for kinds in choices
            ]
        # With sparse inventory, leave at least one outing and meal for each
        # remaining full day instead of exhausting everything on day two.
        future_full = max(0, future_days - 1)
        meal_limit = max(1, len(dining_names - progress.names) - future_full)
        available = min(max(2, remaining - 2 * future_days), max(1, remaining - future_full))
        limit = min(4, available + sum(s.event is not None for s in slots))
        if early_arrival or departure:
            limit = 2
        if late_arrival:
            limit = 1
        # Try the ordinary meal-friendly layout first. If a meal, slot template
        # or category preference squeezed out an outing, retry from the same
        # budget and route. Never commit the losing attempt's costs or venues.
        plan = schedule(slots, current, deepcopy(progress))
        if plan[0] < minimum and remaining:
            retry = [s for s in slots if s.event or s.kinds <= DINING or s.label == "Beach day"]
            for _ in range(2):
                retry.append(Slot(max(current, earliest), min(1320, latest), {"see", "do", "buy"}))
            # When breakfast displaced a second morning visit, offer a meal
            # after both outings if the time and return constraints allow it.
            if under_one_hour and not trip.mornings_only and 660 <= latest <= 720:
                if latest >= 690:
                    retry.append(Slot(690, latest, {"eat"}, label="Lunch"))
                else:
                    retry.append(Slot(660, latest, DINING, label="Brunch"))
            retry.sort(key=lambda s: (s.start, s.event is None))
            alternative = schedule(retry, current, deepcopy(progress), recovery=True)
            preserves_events = not prefs.wants_events or (
                sum(v["place"].kind == "event" for v in alternative[1])
                >= sum(v["place"].kind == "event" for v in plan[1])
            )
            if alternative[0] > plan[0] and plan[-1].groups <= alternative[-1].groups and preserves_events:
                plan = alternative
        count, visits, breaks, previous, current, progress = plan
        if count < minimum:
            gaps.append((index, minimum - count, early_arrival))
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
                "arrival": clock(arrival_time) if arrival else None,
                "checkin": clock(checkin if checkin is not None else 960)
                if arrival
                else None,
                "checkout": clock(checkout_time) if departure else None,
                "stops": visits,
                "activity_count": count,
                "activity_ideas": [],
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
    budget, used, used_names = progress.budget, progress.used, progress.names

    # A narrow start window or checkout can make two timed visits impossible.
    # Offer unused inventory separately, never as a scheduled visit or charge.
    for index, missing, early in gaps:
        d = days[index]
        for p in allowed:
            if p.kind not in {"see", "do", "buy"} or (early and p.kind == "buy"):
                continue
            name = normalize(p.name).strip()
            if p.id in used or name in used_names or not budget.fits(p, prices[p.id]):
                continue
            hours = opening_intervals(p, d["date"])
            if hours == [] or (hours is None and (strict_hours or (
                p.kind == "buy" and interval_rules & {"Open on trip dates", "Open during my hours"}
            ))):
                continue
            if prefs.builder.max_leg_miles and leg(stay, p, walking)[1] > prefs.builder.max_leg_miles:
                continue
            d["activity_ideas"].append({"place": p, "estimated_party_price_usd": prices[p.id]})
            used.add(p.id)
            used_names.add(name)
            if len(d["activity_ideas"]) == missing:
                break
        if len(d["activity_ideas"]) < missing:
            d["status"] = "Fewer than two distinct activities available for this day."

    # Outside the chosen start window, offer a distinct idea for opt-in only.
    # It must neither displace an in-window venue nor spend the trip budget.
    for _, p, start, end, leave, travel, miles, known in sorted(arrival_options, key=lambda x: x[0], reverse=True):
        if p.id in used or normalize(p.name).strip() in used_names or not budget.fits(p, prices[p.id]):
            continue
        days[arrival_index]["arrival_suggestion"] = {
            "label": "After check-in", "place": p, "start": clock(start),
            "end": clock(end), "leave": clock(leave), "from_id": stay.id,
            "depart": clock(start - travel), "travel_minutes": travel,
            "estimated_miles": miles, "estimated_party_price_usd": prices[p.id],
            "hours_status": "listed" if known else "confirm_with_venue",
            "end_time_estimated": True, "needs_confirmation": place_reviews[p.id],
        }
        break
    return days


def suggest_meals(plan, places, trip, prefs):
    """Fit optional meals around the final route without moving or charging any stops."""
    contacts = []
    ask = (
        "Ask provider" in prefs.builder.labels("ACCESSIBILITY", "Evidence")
        and "Show as needs review" in prefs.builder.labels("SEARCH_RULES")
        and not prefs.strict
    )
    dining, scores, _, tags = eligible_places(
        [p for p in places if p.kind in DINING], trip, prefs,
        contacts=contacts if ask else None,
    )
    days = plan["itinerary"]
    stay = plan["accommodation"]
    contacts.sort(key=lambda row: (-row[2][0], -row[2][1], not row[0].menu,
                                   distance(row[0].lat, row[0].lon, stay.lat, stay.lon)))
    diets = prefs.builder.labels("FOOD_DRINK", "Dietary needs")
    rules = set(prefs.builder.labels("ACTIVITY_TIMES"))
    weekdays = prefs.builder.labels("ACTIVITY_TIMES", "Days of week")
    strict = bool(rules & {"Hide unknown hours", "Open during my window"}
                  or "open during my window" in prefs.required
                  or "hide unknown hours" in prefs.selected.get("SEARCH_RULES", set()))
    transport = set(prefs.builder.labels("TRANSPORTATION", "Getting around"))
    walking = "Walk" in transport
    if walking and transport & {"Taxi", "Rideshare", "Rental car", "Private transfer"}:
        walking = "mixed"
    buffer = 30 if rules & {"30-min buffer", "Avoid back-to-back"} or "Relaxed" in prefs.builder.labels("TRIP_STYLE") else 10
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
    periods = [("Breakfast", 420, 600, 40), ("Lunch", 720, 900, 50), ("Dinner", 1080, 1260, 60)]
    first = next((i for i, d in enumerate(days) if d.get("arrival")), 0)
    for i, d in enumerate(days):
        date = d["date"]
        if i < first or (date and weekdays and date.strftime("%A") not in weekdays):
            continue
        if not daily_slots([], date, prefs, set(), rules):
            continue
        ready = (parse_clock(d["arrival"]) + 60) if d.get("arrival") else 360
        if i and (back := days[i-1].get("return_to_stay")) and "(+" in back["arrive"]:
            ready = max(ready, parse_clock(back["arrive"].split()[0]) + 480)
        deadline = parse_clock(d.get("checkout")) if d.get("checkout") else 1440
        if trip.mornings_only:
            deadline = min(deadline, 720)
        visits = list(d["stops"])
        if d.get("arrival_suggestion"):
            visits.append(d["arrival_suggestion"])
        used_today = {normalize(s["place"].name) for s in visits}
        present = {s["label"] for s in visits if s["place"].kind in DINING}
        if any(s["label"] == "After check-in" and s["place"].kind == "eat" for s in visits):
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
                if p.kind == "drink" and (label != "Breakfast" or "coffee" not in tags[p.id]):
                    continue
                hours = opening_intervals(p, date)
                if hours == [] or (hours is None and strict):
                    continue
                previous, available = stay, ready
                for following in [*visits, None]:
                    next_place = following["place"] if following else stay
                    until = parse_clock(following["start"].split()[0]) if following else deadline
                    inbound, miles_in = leg(previous, p, walking)
                    outbound, miles_out = leg(p, next_place, walking)
                    start = visit_start(available + inbound, duration, latest,
                                        [(earliest, until - outbound - buffer)], hours)
                    if start is not None and (not cap or max(miles_in, miles_out) <= cap):
                        breakfast = label == "Breakfast" and bool(
                            tags[p.id] & {"coffee", "breakfast", "bakery", "cafe"}
                            or re.search(r"café|cafe|bakery|coffee|boulangerie", p.name, re.I))
                        rank = (name not in chosen, hours is not None, breakfast, scores[p.id],
                                bool(p.menu or p.booking_url or p.website), -inbound - outbound)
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
                idea = {"label": label, "place": p, "start": clock(start), "end": clock(start + duration),
                        "estimated_party_price_usd": prices[p.id],
                        "hours_status": "listed" if known else "confirm_with_venue"}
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
                    if name in used_today or (venue.kind == "drink" and (
                        label != "Breakfast" or "coffee" not in venue_tags
                    )):
                        continue
                    if cap and leg(stay, venue, walking)[1] > cap:
                        continue
                    hours = opening_intervals(venue, date)
                    if (strict and hours is None) or visit_start(
                        max(earliest, ready), duration, latest, [(earliest, deadline)], hours
                    ) is None:
                        continue
                    d.setdefault("meal_contacts", {})[label] = {
                        "name": venue.name, "url": link, "check": diets,
                    }
                    used_today.add(name)
                    break
