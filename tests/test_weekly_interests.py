from collections import Counter
from datetime import datetime
from hashlib import sha256
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from travel.catalog import weekly_interests as feed
from travel.catalog.interest_selection import QUOTAS, Exclusions, category_for, select_places
from travel.catalog.weekly import ensure_week, sunday
from travel.catalog.weekly_events import save_day


def at(offset, hour=0, minute=0):
    return datetime(2026, 12, 27, hour, minute, tzinfo=feed.ZONE) + offset * feed.DAY


def record(category, key):
    data = key.encode()
    return {
        "category": category,
        "id": key,
        "name": f"Name {key}",
        "photo": sha256(data).hexdigest(),
        "country": "GB",
    }, data


@pytest.mark.parametrize(
    "kind,name,description,expected",
    [
        ("stay", "Blue House", "", "stay"),
        ("see", "Old Town Museum", "", "heritage"),
        ("see", "Public park", "Boating", ""),
        ("eat", "Rio", "Seafood restaurant", "restaurant"),
        ("buy", "Market Hall", "Includes a supermarket", "shopping"),
        ("buy", "K-Market Teuva", "", "supermarket"),
        ("buy", "Main Street", "Services: supermarket", ""),
        ("buy", "Corner Store", "Large supermarket", "supermarket"),
    ],
)
def test_categories(kind, name, description, expected):
    assert (category_for(dict(kind=kind, name=name, description=description)) or "") == expected


def test_duplicates_are_rejected_even_when_source_changes():
    first, _ = record("shopping", "one")
    other, _ = record("shopping", "two")
    excluded = Exclusions([first])
    assert excluded.contains({**other, "id": first["id"]})
    assert excluded.contains({**other, "name": "  NAME   One "})
    assert excluded.contains({**other, "photo": first["photo"]})
    assert not excluded.contains(other)

    def records(*_):
        for key in ["one", "two", "three", "four"]:
            yield "shopping", record("shopping", key)[0]

    def check(category, row):
        if row["id"] == "three":
            return None
        return row, row["id"].encode()

    assert {
        r["id"] for r, _ in select_places({"shopping": 2}, excluded, records=records, check=check)
    } == {"two", "four"}


@pytest.fixture
def postgres(weekly_db, monkeypatch):
    monkeypatch.setattr(feed, "select_places", fake_places)
    return weekly_db


def fake_places(needs, excluded):
    for category, count in needs.items():
        # Search the same source from the beginning again every week.
        for i in range(200):
            row, image = record(category, f"{category}-{i}")
            if not excluded.contains(row):
                excluded.add(row)
                yield row, image
                count -= 1
                if count == 0:
                    break


def calendar(engine, offsets):
    with engine.begin() as db:
        for offset in offsets:
            day = at(offset).date()
            rows = []
            for i in range(10):
                event, image = record("event", f"{day}-{i}")
                rows.append(({**event, "day": day.isoformat()}, image))
            ensure_week(db, sunday(day))
            save_day(db, day, rows)


def test_rotation_and_visibility(postgres, monkeypatch):
    calendar(postgres, range(14))
    assert feed.refresh(at(0))
    selector = Mock(side_effect=fake_places)
    monkeypatch.setattr(feed, "select_places", selector)
    initial = feed.pool_at(at(0))["items"]
    for i in range(7):
        assert feed.refresh(at(i))
        pool = feed.pool_at(at(i))
        assert pool["items"] == initial[i * 50 :]
        assert len(pool["items"]) == 350 - i * 50
        assert pool["expires"] == at(i + 1).timestamp()
        daily = pool["items"][:50]
        assert Counter(item["category"] for item in daily) == QUOTAS
        assert {item["day"] for item in daily if item["category"] == "event"} == {
            at(i).date().isoformat()
        }
    assert feed.refresh(at(6, 23, 29))
    selector.assert_not_called()
    assert feed.refresh(at(6, 23, 30))
    selector.assert_called_once()
    assert feed.pool_at(at(6, 23, 59)) == pool
    upcoming = feed.pool_at(at(7))["items"]
    assert len(upcoming) == 350
    for key in ("id", "name", "photo"):
        assert len({r[key] for r in initial + upcoming}) == 700
    calendar(postgres, range(14, 21))
    assert feed.refresh(at(14))
    with postgres.connect() as db:
        assert db.scalar(text("SELECT count(webp) FROM weekly_interest")) == 700
        assert db.scalar(text("SELECT min(week_start) FROM weekly_interest")) == at(7).date()


def test_incomplete_days_and_missing_slots(postgres, monkeypatch):
    calendar(postgres, [5])
    assert not feed.refresh(at(5))
    assert len(feed.pool_at(at(5))["items"]) == 50
    assert not feed.pool_at(at(6))["items"]
    with postgres.begin() as db:
        db.execute(
            text("DELETE FROM weekly_interest WHERE position IN (2,45) AND display_day=:day"),
            {"day": at(5).date()},
        )
    assert not feed.pool_at(at(5))["items"]
    calendar(postgres, [6])
    selector = Mock(side_effect=fake_places)
    monkeypatch.setattr(feed, "select_places", selector)
    assert feed.refresh(at(5))
    assert selector.call_args.args[0] == {"stay": 1}
    assert len(feed.pool_at(at(5))["items"]) == 100


def test_repeated_calendar_entry_replaced_without_changing_events(postgres, monkeypatch):
    calendar(postgres, [6, 13])
    assert feed.refresh(at(6))
    with postgres.begin() as db:
        db.execute(
            text(
                "UPDATE weekly_event SET listing=jsonb_set(listing,'{name}',to_jsonb(CAST(:name AS text))) WHERE event_day=:day AND position=0"
            ),
            {"day": at(13).date(), "name": f"Name {at(6).date()}-0"},
        )
    replacement, image = record("event", "new")
    replacement["day"] = at(13).date().isoformat()
    selector = Mock(return_value=[(replacement, image)])
    monkeypatch.setattr(feed, "select_day", selector)
    assert feed.refresh(at(13))
    assert selector.call_args.kwargs == {"count": 1}
    assert replacement in feed.pool_at(at(13))["items"]
    with postgres.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM weekly_event WHERE listing->>'id'='new'")) == 0
