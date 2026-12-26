"""Itinerary times are local civil times. Every leg starts where the prior visit ended."""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import timedelta

from travel.search.geography import normalize

from .experience import VisitBudget, category, visit_price
from .meal_suggestions import suggest_meals as suggest_meals
from .places import DINING, OUTINGS
from .preferences import GROUPS
from .visit_selection import eligible_places
from .visit_slots import Slot, daily_slots
from .visit_timing import (
    VisitDuration,
    VisitTiming,
    checkin_start,
    clock,
    leg,
    opening_intervals,
    parse_clock,
    time_windows,
    visit_start,
)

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


@dataclass
class Progress:
    budget: VisitBudget
    used: set = field(default_factory=set)
    names: set = field(default_factory=set)
    themes: set = field(default_factory=set)
    covered: set = field(default_factory=set)
    groups: set = field(default_factory=set)


def ticket_reserve(tickets, prices, progress, day, last_day, start, deadline):
    """Protect one affordable ticket per outstanding event type, in cents."""
    if not day:
        return 0
    hold = 0
    reserves = {}
    for event in tickets:
        when = event.event_start
        if not day <= when.date() <= last_day:
            continue
        minute = when.hour * 60 + when.minute
        if when.date() == day and not start <= minute < deadline:
            continue
        group = event.event_category or "event"
        if group in progress.themes or event.id in progress.used:
            continue
        cents = round(prices[event.id] * 100)
        reserves[group] = min(cents, reserves.get(group, cents))
    for cents in sorted(reserves.values()):
        if hold + cents <= progress.budget.remaining:
            hold += cents
    return hold


def itinerary(stay, places, trip, prefs, first_date, costs):
    windows = time_windows(prefs, trip)
    time_rules = set(prefs.builder.labels("ACTIVITY_TIMES"))
    weekdays = prefs.builder.labels("ACTIVITY_TIMES", "Days of week")
    earliest = prefs.builder.start_bound("Earliest start", 0)
    latest = prefs.builder.start_bound("Latest start", 1560)
    durations = VisitDuration.from_preferences(prefs.builder, time_rules)
    pace = set(prefs.builder.labels("TRIP_STYLE", "Pace"))
    timing = VisitTiming.from_preferences(prefs, time_rules, pace)
    walking, strict_hours, extra_buffer = timing.walking, timing.strict_hours, timing.buffer
    last_day = first_date + timedelta(days=trip.nights) if first_date else None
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
                hold = ticket_reserve(tickets, prices, trial, day, last_day, slot.start, deadline)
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
                duration = durations.minutes(p, slot.label)
                if duration is None:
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
                     and "Under 1 hour" not in time_rules and not durations.one_to_two_hours)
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
            if durations.short and not trip.mornings_only and 660 <= latest <= 720:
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
