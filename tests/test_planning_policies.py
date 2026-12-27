from types import SimpleNamespace

import pytest

from travel.planning.result_selection import filter_by_budget
from travel.planning.slot_rules import VisitPriority, eligible_themes, rank_visit
from travel.planning.visit_slots import Slot


def candidate(amount, over_by, status):
    return SimpleNamespace(
        costs={"compared_amount": amount, "over_by": over_by, "budget_status": status}
    )


@pytest.mark.parametrize("allow_review", [False, True])
def test_strict_budget_rejects_overruns_even_when_review_is_enabled(allow_review):
    affordable = candidate(95, 0, "within_estimated_budget")
    unpriced = candidate(None, 0, "unknown")
    overrun = candidate(105, 5, "over_budget")
    selected, rejected = filter_by_budget(
        [overrun, affordable, unpriced],
        strict_budget=True,
        allow_review=allow_review,
        live_limit=None,
    )
    assert selected == ([affordable, unpriced] if allow_review else [affordable])
    assert rejected == [overrun]


def test_recovery_can_repeat_a_theme_but_never_a_venue():
    place = SimpleNamespace(id="gallery", name="City Gallery", kind="see")
    slot = Slot(600, 720, {"see"})
    progress = SimpleNamespace(used=set(), names=set(), themes=set())

    def check(recovery):
        return eligible_themes(
            place,
            slot,
            {"gallery"},
            beach_day=False,
            progress=progress,
            daily_themes={"gallery"},
            recovery=recovery,
        )

    assert check(False) is None
    assert check(True) == {"gallery"}
    progress.used.add(place.id)
    assert check(True) is None


def test_ranking_prioritizes_new_preferences_then_known_hours_and_shorter_travel():
    place = SimpleNamespace(
        id="museum", website=None, booking_url=None, menu=None, rating_out_of_five=4.5
    )

    def score(new_groups, known, travel):
        return rank_visit(
            VisitPriority(new_groups, True, 1, 5),
            place,
            reviews=[],
            hours_known=known,
            travel_minutes=travel,
            price=0,
        )

    assert score(1, False, 30) > score(0, True, 5)
    assert score(1, True, 30) > score(1, False, 5)
    assert score(1, True, 5) > score(1, True, 30)
