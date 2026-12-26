"""Build candidate time slots before route and budget constraints are applied."""

from dataclasses import dataclass

from .places import DINING


@dataclass
class Slot:
    start: int
    latest: int
    kinds: set[str] | frozenset[str]
    event: object = None
    label: str = "Activity"


def daily_slots(
    allowed, day, prefs, pace, time_rules, beach_day=False, mornings_only=False
):
    slots = (
        [Slot(390, 470, {"do"}, label="Exercise")] if "exercise" in prefs.themes else []
    )
    slots += [
        Slot(510, 610, DINING, label="Breakfast"),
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
        ] + [s for s in slots if s.event and s.start < 720]
    slots.sort(key=lambda s: (s.start, s.event is None))
    if day and (
        (time_rules & {"Weekdays", "Weekends"} == {"Weekdays"} and day.weekday() >= 5)
        or (time_rules & {"Weekdays", "Weekends"} == {"Weekends"} and day.weekday() < 5)
    ):
        slots = []
    return slots
