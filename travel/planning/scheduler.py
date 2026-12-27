"""Itinerary times are local civil times. Every leg starts where the prior visit ended."""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import timedelta
from typing import NamedTuple

from travel.planning.day_windows import arrival_window, recovery_slots
from travel.planning.optional_visits import (
    add_arrival_suggestion,
    add_optional_activities,
)
from travel.search.geography import normalize

from .experience import VisitBudget, category, visit_price
from .meal_suggestions import suggest_meals as suggest_meals
from .places import DINING, OUTINGS, Place
from .preferences import GROUPS
from .slot_rules import RankedVisit, VisitPriority, eligible_themes, rank_visit
from .visit_selection import eligible_places
from .visit_slots import Slot, daily_slots
from .visit_timing import (
    VisitDuration,
    VisitTiming,
    clock,
    leg,
    opening_intervals,
    parse_clock,
    time_windows,
    visit_start,
)


@dataclass
class Progress:
    budget: VisitBudget
    used: set = field(default_factory=set)
    names: set = field(default_factory=set)
    themes: set = field(default_factory=set)
    covered: set = field(default_factory=set)
    groups: set = field(default_factory=set)


class DaySchedule(NamedTuple):
    outing_count: int
    stops: list[dict]
    hotel_breaks: list[dict]
    last_place: Place
    finish_minute: int
    progress: Progress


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
    allowed, place_scores, place_reviews, place_themes = eligible_places(places, trip, prefs)
    budget = VisitBudget(costs, trip)
    prices = {place.id: visit_price(place, trip.travelers) for place in allowed}
    allowed = [place for place in allowed if budget.fits(place, prices[place.id])]
    # Give a first match in each requested category priority over repeating one.
    matches = {place.id: prefs.matches(place, place_themes[place.id]) for place in allowed}
    cheapest = {}
    for place in allowed:
        if place.kind == "event" or prices[place.id] is None:
            continue
        for group, _, _ in matches[place.id]:
            if group in GROUPS and (
                group not in cheapest or prices[place.id] < prices[cheapest[group].id]
            ):
                cheapest[group] = place
    tickets = [
        place
        for place in allowed
        if place.kind == "event"
        and prices[place.id] is not None
        and (not weekdays or place.event_start.strftime("%A") in weekdays)
        and earliest <= place.event_start.hour * 60 + place.event_start.minute <= latest
    ]
    progress = Progress(budget)
    interval_rules = set(prefs.builder.labels("SHOPPING", "Visit preferences"))
    days = []
    arrival_options = []
    # Meals and dated shows cannot supply a future day's flexible outing quota.
    flexible_names = {
        normalize(place.name).strip()
        for place in allowed
        if place.kind in OUTINGS and not place.event_start and place.opening_windows != {}
    }
    dining_names = {
        normalize(place.name).strip()
        for place in allowed
        if place.kind in DINING and place.opening_windows != {}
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
            if (
                count == limit - 1
                and not dining
                and not slot.event
                and not late_arrival
                and any(
                    later.event
                    and later.event.id not in used
                    and later.start > slot.start
                    and earliest <= later.start <= latest
                    and later.start < deadline
                    and (later.event.event_category or "event") not in used_themes
                    for later in slots
                )
            ):
                continue
            optional = slot.label == "After check-in" and latest < current
            if current > slot.latest or slot.start >= deadline:
                continue
            candidates = (
                [slot.event]
                if slot.event
                else [
                    place for place in allowed if place.kind in slot.kinds and not place.event_start
                ]
            )
            best = None
            # Do not let a flexible stop consume the last funds for a requested show.
            hold = 0
            if prefs.wants_events and not slot.event and budget.remaining is not None:
                hold = ticket_reserve(tickets, prices, trial, day, last_day, slot.start, deadline)
            pending = {
                group_name: option
                for group_name, option in cheapest.items()
                if group_name not in covered_groups and option.id not in used
            }
            for place in candidates:
                if early_arrival and place.kind == "buy":
                    continue
                new_matches = matches[place.id] - covered
                new_groups = {group_name for group_name, _, _ in new_matches} - covered_groups
                outstanding = {
                    option.id: (category(option), round(prices[option.id] * 100))
                    for group_name, option in pending.items()
                    if group_name not in new_groups
                }
                preserves = budget.preserves_choices(
                    place, prices[place.id], hold, outstanding.values()
                )
                priority = VisitPriority(
                    len(new_groups), preserves, len(new_matches), place_scores[place.id]
                )
                if (
                    not recovery
                    and best
                    and not prefs.priorities
                    and place_scores[place.id] < best.priority.preference_score
                ):
                    break
                if not recovery and best and priority < best.priority:
                    continue
                if not budget.fits(place, prices[place.id], hold):
                    continue
                unique_themes = eligible_themes(
                    place,
                    slot,
                    place_themes[place.id],
                    beach_day=trip.beach_day,
                    progress=trial,
                    daily_themes=daily_themes,
                    recovery=recovery,
                )
                if unique_themes is None:
                    continue
                duration = durations.minutes(place, slot.label)
                if duration is None:
                    continue
                travel, miles = leg(previous, place, walking)
                if (
                    prefs.builder.max_leg_miles
                    and max(miles, leg(place, stay, walking)[1]) > prefs.builder.max_leg_miles
                ):
                    continue
                ready = max(slot.start, current + travel, earliest)
                hours = opening_intervals(place, day)
                start = visit_start(
                    ready,
                    duration,
                    slot.latest if optional else min(slot.latest, latest),
                    windows,
                    hours,
                )
                if start is None:
                    continue
                end = start + duration
                leave = end + (30 if slot.event else extra_buffer)
                if leave + leg(place, stay, walking)[0] > deadline:
                    continue
                known = hours is not None
                needs_open = strict_hours or (
                    place.kind == "buy"
                    and interval_rules & {"Open on trip dates", "Open during my hours"}
                )
                if needs_open and not known:
                    continue
                # Leave enough time for the next relevant fixed-start event.
                if (
                    not slot.event
                    and not late_arrival
                    and any(
                        time_slot.event
                        and budget.fits(time_slot.event, prices[time_slot.event.id])
                        and time_slot.start >= start
                        and time_slot.event.id not in used
                        and not place_themes[time_slot.event.id].intersection(used_themes)
                        and current + leg(previous, time_slot.event, walking)[0] <= time_slot.start
                        and leave + leg(place, time_slot.event, walking)[0] > time_slot.start
                        for time_slot in slots
                        if time_slot.start < leave + 180
                    )
                ):
                    continue
                score = rank_visit(
                    priority,
                    place,
                    reviews=place_reviews[place.id],
                    hours_known=known,
                    travel_minutes=travel,
                    price=prices[place.id],
                )
                if recovery and not dining and not slot.event:
                    # Finish promptly to leave room for the second distinct outing.
                    score = (-leave, *score)
                if optional:
                    arrival_options.append(
                        (
                            (place.kind in OUTINGS, known, *score),
                            place,
                            start,
                            end,
                            leave,
                            travel,
                            miles,
                            known,
                        )
                    )
                    continue
                if best is None or score > best.score:
                    best = RankedVisit(
                        score,
                        priority,
                        place,
                        unique_themes,
                        start,
                        end,
                        leave,
                        travel,
                        miles,
                        known,
                    )
            if not best:
                continue
            place, unique_themes = best.place, best.themes
            start, end, leave = best.start, best.end, best.leave
            travel, miles, known = best.travel_minutes, best.miles, best.hours_known
            budget.charge(place, prices[place.id])
            covered.update(matches[place.id])
            covered_groups.update(group_name for group_name, _, _ in matches[place.id])
            if visits:
                back, back_miles = leg(previous, stay, walking)
                onward, onward_miles = leg(stay, place, walking)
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
                    "estimated_party_price_usd": prices[place.id],
                    "from_id": previous.id,
                    "depart": clock(start - travel),
                    "travel_minutes": travel,
                    "estimated_miles": miles,
                    "start": clock(start),
                    "end": clock(end),
                    "leave": clock(leave),
                    "hours_status": "listed" if known else "confirm_with_venue",
                    "end_time_estimated": not bool(place.event_end),
                    "needs_confirmation": place_reviews[place.id],
                    "place": place,
                }
            )
            previous, current = place, leave
            used.add(place.id)
            used_names.add(normalize(place.name).strip())
            used_themes.update(unique_themes)
            daily_themes.update(unique_themes)
            count += int(place.kind in OUTINGS)
            meals += int(place.kind in DINING)
        return DaySchedule(count, visits, breaks, previous, current, trial)

    arrival_index, arrival_time, checkin = arrival_window(stay, costs, first_date)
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
        beach_day = (
            trip.beach_day
            and not (arrival or departure)
            and "beach" not in progress.themes
            and "Under 1 hour" not in time_rules
            and not durations.one_to_two_hours
        )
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
            slots.sort(key=lambda time_slot: (time_slot.start, time_slot.event is None))
        remaining = len(flexible_names - progress.names)
        future_days = trip.nights - index
        if late_arrival and slots and not trip.mornings_only:
            # A fixed event can't be saved for tomorrow. Otherwise prefer dinner
            # if using another outing would leave a later day short.
            choices = [{"see", "do"}, DINING]
            if remaining <= 2 * future_days:
                choices.reverse()
            slots = [time_slot for time_slot in slots if time_slot.event] + [
                Slot(current, 1320, kinds, label="After check-in") for kinds in choices
            ]
        # With sparse inventory, leave at least one outing and meal for each
        # remaining full day instead of exhausting everything on day two.
        future_full = max(0, future_days - 1)
        meal_limit = max(1, len(dining_names - progress.names) - future_full)
        available = min(max(2, remaining - 2 * future_days), max(1, remaining - future_full))
        limit = min(4, available + sum(time_slot.event is not None for time_slot in slots))
        if early_arrival or departure:
            limit = 2
        if late_arrival:
            limit = 1
        # Try the ordinary meal-friendly layout first. If a meal, slot template
        # or category preference squeezed out an outing, retry from the same
        # budget and route. Never commit the losing attempt's costs or venues.
        plan = schedule(slots, current, deepcopy(progress))
        if plan.outing_count < minimum and remaining:
            retry = recovery_slots(
                slots,
                current,
                earliest,
                latest,
                allow_lunch=durations.short and not trip.mornings_only,
            )
            alternative = schedule(retry, current, deepcopy(progress), recovery=True)
            preserves_events = not prefs.wants_events or (
                sum(visit["place"].kind == "event" for visit in alternative.stops)
                >= sum(visit["place"].kind == "event" for visit in plan.stops)
            )
            if (
                alternative.outing_count > plan.outing_count
                and plan.progress.groups <= alternative.progress.groups
                and preserves_events
            ):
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
                    (visit["place"].name for visit in visits if visit["start"] < "12:00"), "Open"
                ),
                "afternoon": "Open for rest or naps"
                if trip.mornings_only
                else "See timed stops or use free time",
                "arrival": clock(arrival_time) if arrival else None,
                "checkin": clock(checkin if checkin is not None else 960) if arrival else None,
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
    add_optional_activities(
        days,
        gaps,
        allowed,
        stay,
        progress,
        prices,
        timing,
        interval_rules,
        prefs.builder.max_leg_miles,
    )
    add_arrival_suggestion(
        days, arrival_index, arrival_options, stay, progress, prices, place_reviews
    )
    return days
