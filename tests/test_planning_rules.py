from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from travel.planning.hotel_rooms import merge_room
from travel.planning.scheduler import Progress, ticket_reserve
from travel.planning.visit_timing import VisitDuration, VisitTiming


def test_room_conflicts_stay_unpriced_without_mutating_sources():
    original = {"name": "Suite", "rate": {"currency": "USD", "amount": 100}}
    other = {"name": "Suite", "rate": {"currency": "USD", "amount": 110}}
    combined = merge_room(original, other)
    assert "rate" not in merge_room(combined, original)
    assert original["rate"]["amount"] == 100
    assert other["rate"]["amount"] == 110


@pytest.mark.parametrize("duration, expected", [(0, None), (59, 59), (60, None)])
def test_short_visits_never_truncate_a_fixed_event(duration, expected):
    start = datetime(2027, 1, 12, 9)
    event = SimpleNamespace(
        kind="event", event_start=start, event_end=start + timedelta(minutes=duration)
    )
    policy = VisitDuration(frozenset({"Under 1 hour"}), frozenset())
    assert policy.minutes(event, "Event") == expected


def test_walking_and_strict_hours_can_be_combined_with_relaxed_pace():
    prefs = SimpleNamespace(
        builder=SimpleNamespace(labels=lambda *args: ["Walk", "Taxi"]),
        required=set(),
        selected={"SEARCH_RULES": {"hide unknown hours"}},
    )
    policy = VisitTiming.from_preferences(prefs, set(), {"Relaxed"})
    assert policy == VisitTiming("mixed", True, 30)


def test_reserve_covers_only_one_future_ticket_per_unvisited_category():
    start = datetime(2027, 1, 12, 9)
    tickets = [
        SimpleNamespace(
            id=index,
            event_category=category,
            event_start=start + timedelta(hours=offset),
        )
        for index, (category, offset) in enumerate(
            [
                ("music", -1),
                ("music", 1),
                ("music", 2),
                ("comedy", 25),
                ("festival", 26),
            ]
        )
    ]
    progress = Progress(SimpleNamespace(remaining=4000), themes={"festival"})
    prices = {0: 1, 1: 23, 2: 15, 3: 20, 4: 5}
    assert (
        ticket_reserve(
            tickets,
            prices,
            progress,
            start.date(),
            start.date() + timedelta(days=1),
            540,
            1200,
        )
        == 3500
    )
