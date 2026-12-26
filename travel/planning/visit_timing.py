"""Shared local-time, opening-hour and transit rules for visits and meals."""

import re
from dataclasses import dataclass
from math import ceil

from travel.search.geography import KM_PER_MILE, distance

DURATIONS = {"eat": 60, "drink": 40, "buy": 135, "see": 95, "do": 105, "event": 120}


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
            r"(?:[ ,]+\d{1,2}:\d{2}\s*[-–]\s*\d{1,2}:\d{2})*)",
            hours,
        ):
            a = weekdays.index(match[1])
            b = weekdays.index(match[2] or match[1])
            if (day.weekday() - a) % 7 > (b - a) % 7:
                continue
            intervals = []
            for left, right in re.findall(
                r"(\d{1,2}:\d{2})\s*[-–]\s*(\d{1,2}:\d{2})", match[3]
            ):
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
    return minutes, round(km / KM_PER_MILE, 1)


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


@dataclass(frozen=True)
class VisitTiming:
    walking: bool | str
    strict_hours: bool
    buffer: int

    @classmethod
    def from_preferences(cls, prefs, rules, pace):
        transport = set(prefs.builder.labels("TRANSPORTATION", "Getting around"))
        walking = "Walk" in transport
        if walking and transport & {
            "Taxi",
            "Rideshare",
            "Rental car",
            "Private transfer",
        }:
            walking = "mixed"
        strict = bool(
            rules & {"Hide unknown hours", "Open during my window"}
            or "open during my window" in prefs.required
            or "hide unknown hours" in prefs.selected.get("SEARCH_RULES", set())
        )
        relaxed = rules & {"30-min buffer", "Avoid back-to-back"} or "Relaxed" in pace
        return cls(walking, strict, 30 if relaxed else 10)


@dataclass(frozen=True)
class VisitDuration:
    bands: frozenset[str]
    recreation: frozenset[str]

    @classmethod
    def from_preferences(cls, builder, rules):
        bands = rules & {"Under 1 hour", "1–2 hours", "Half day", "Full day"}
        recreation = builder.labels("ACTIVITIES_RECREATION", "Typical duration")
        return cls(frozenset(bands), frozenset(recreation))

    @property
    def short(self):
        return self.bands == {"Under 1 hour"}

    @property
    def one_to_two_hours(self):
        return self.bands == {"1–2 hours"}

    def minutes(self, place, label: str) -> int | None:
        """Flexible stops can shrink to fit a preference; timed events cannot."""
        duration = 300 if label == "Beach day" else DURATIONS[place.kind]
        if not self.bands and place.kind == "do" and label == "Activity":
            if self.recreation == {"Under 1 hour"}:
                duration = 50
            elif self.recreation == {"Half day"}:
                duration = 240
            elif self.recreation == {"Full day"}:
                duration = 480
        if self.short and place.kind != "event":
            duration = min(50 if place.kind == "eat" else 40, duration)
        if place.event_end and place.event_start:
            duration = ceil((place.event_end - place.event_start).total_seconds() / 60)
            if duration <= 0 or (self.one_to_two_hours and not 60 <= duration <= 120):
                return None
        elif self.one_to_two_hours:
            duration = min(120, max(60, duration))
        return None if self.short and duration >= 60 else duration
