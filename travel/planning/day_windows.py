"""Derive local arrival times and recovery slots without changing the trip budget."""

from .places import DINING
from .visit_slots import Slot
from .visit_timing import (
    checkin_start,
)


def arrival_window(stay, costs, first_date):
    flights = [
        r["flight_offer"].outbound.arrival_local for r in costs["routes"] if r.get("flight_offer")
    ]
    landing = max(flights, default=None)
    arrival_index = max(0, (landing.date() - first_date).days) if landing and first_date else 0
    checkin = checkin_start(stay.checkin)
    arrival_time = (
        landing.hour * 60 + landing.minute if landing else (checkin if checkin is not None else 960)
    )
    return arrival_index, arrival_time, checkin


def recovery_slots(slots, current, earliest, latest, *, allow_lunch):
    retry = [s for s in slots if s.event or s.kinds <= DINING or s.label == "Beach day"]
    for _ in range(2):
        retry.append(Slot(max(current, earliest), min(1320, latest), {"see", "do", "buy"}))
    # When breakfast displaced a second morning visit, offer a meal
    # after both outings if the time and return constraints allow it.
    if allow_lunch and 660 <= latest <= 720:
        if latest >= 690:
            retry.append(Slot(690, latest, {"eat"}, label="Lunch"))
        else:
            retry.append(Slot(660, latest, DINING, label="Brunch"))
    retry.sort(key=lambda s: (s.start, s.event is None))
    return retry
