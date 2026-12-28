import json
from datetime import date, datetime
from hashlib import sha256
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from travel.catalog import event_selection as selection
from travel.catalog import weekly_events as feed
from travel.catalog.event_store import discovery_record
from travel.catalog.international_events import parse_calendar
from travel.catalog.weekly import next_check

SUNDAY = date(2026, 12, 27)


def test_offline_feed_preserves_source_ticket_prices_for_homepage():
    raw = {
        "eventId": "dated",
        "eventName": "Jazz festival",
        "eventStartLocalDate": SUNDAY.isoformat(),
        "eventStatus": "onsale",
        "venue": {"venueCity": "Chicago", "venueCountryCode": "US"},
        "primaryEventUrl": "https://tickets.example/show",
        "currencyCode": "USD",
        "ticketMinPrice": "25.50",
        "ticketMaxPrice": 70,
    }
    assert "priceRanges" not in discovery_record(raw, "now")
    row = discovery_record(raw, "now", include_prices=True)
    assert selection.candidate(row, SUNDAY)["priceRanges"] == [
        {"currency": "USD", "min": "25.50", "max": 70}
    ]


def at(offset, hour=0, minute=0):
    return datetime(2026, 12, 27, hour, minute, tzinfo=feed.ZONE) + offset * feed.DAY


def item(number):
    return {
        "id": str(number),
        "name": f"Culture Festival {number}",
        "url": f"https://tickets.example/{number}",
        "dates": {"start": {"localDate": SUNDAY.isoformat()}, "status": {"code": "onsale"}},
        "_embedded": {
            "venues": [{"city": {"name": f"City {number}"}, "country": {"countryCode": "US"}}]
        },
        "priceRanges": [{"min": 10, "max": 35, "currency": "USD"}],
    }


def test_selection_filters_bad_dates_status_and_unconfirmed_prices():
    row = item(1)
    assert selection.candidate(row, SUNDAY)["type"] == "Festival"
    assert selection.candidate(row, SUNDAY + feed.DAY) is None
    row["priceRanges"] = [{"min": 0, "max": 0}]
    assert not selection.candidate(row, SUNDAY)["priceRanges"]
    row["dates"]["start"]["dateTBA"] = True
    assert selection.candidate(row, SUNDAY) is None
    row["dates"]["start"]["dateTBA"] = False
    for status in ("cancelled", "offsale", "postponed"):
        row["dates"]["status"]["code"] = status
        assert selection.candidate(row, SUNDAY) is None


def test_selection_replaces_rejected_and_duplicate_items_across_sources():
    def check(event):
        if event["id"] == "3":
            return None
        return {**event, "photo": event["id"]}, b"image"

    rows = [item(i) for i in range(13)]
    for row, code in zip(
        rows,
        ["GB", "ES", "IT", "FR", "US", "IN", "JP", "AU", "CA", "MX", "NG", "DE", "AR"],
        strict=True,
    ):
        row["_embedded"]["venues"][0]["country"]["countryCode"] = code
    previous = [{"id": "1", "photo": "2", "name": "old"}]
    result = selection.select_day(
        SUNDAY, previous, feeds=lambda _: [rows[:6], rows[5:]], check=check
    )
    assert {e["id"] for e, _ in result} == {str(i) for i in range(13)} - {"1", "2", "3"}
    with pytest.raises(RuntimeError, match="incomplete"):
        selection.select_day(SUNDAY, previous, feeds=lambda _: [rows[:-1]], check=check)


def test_country_balance_combines_sources_before_filling_slots():
    domestic = [item(i) for i in range(50)]
    foreign = []
    for i, code in enumerate(["DE", "IN", "JP", "AU", "CA", "AR", "ZA", "ES", "NG"], 50):
        row = item(i)
        row["_embedded"]["venues"][0]["country"]["countryCode"] = code
        foreign.append(row)

    def check(event):
        return {**event, "photo": event["id"]}, b"verified"

    chosen = selection.select_day(SUNDAY, [], feeds=lambda _: [domestic, foreign], check=check)
    assert len({e["country"] for e, _ in chosen}) == 10
    with pytest.raises(RuntimeError, match="incomplete"):
        selection.select_day(SUNDAY, [], feeds=lambda _: [domestic], check=check)


def test_calendar_uses_actual_venue_and_exact_local_start():
    event = {
        "event_id": "123",
        "eventname": "Arts &amp; Music Festival",
        "event_url": "https://allevents.in/sydney/show/123",
        "venue": {"country": "Australia", "city": "Sydney"},
        "start_time_display": "Sun Dec 27 2026 at 08:00 pm",
        "categories": ["music"],
        "tickets": {"ticket_currency": "AUD", "min_ticket_price": 19, "max_ticket_price": 60},
    }
    rows = [
        event,
        {**event, "venue": {}},
        {**event, "label": "Cancelled"},
        {**event, "start_time_display": "Mon Dec 28 2026"},
    ]
    page = "_this.events_data = []; _this.events_data = " + json.dumps(rows) + ";"
    [row] = parse_calendar(page, SUNDAY)
    parsed = selection.candidate(row, SUNDAY)
    assert parsed["name"] == "Arts & Music Festival"
    assert (parsed["country"], parsed["time"]) == ("AU", "20:00:00")
    assert parsed["priceRanges"] == [{"min": 19, "max": 60, "currency": "AUD"}]
    assert parse_calendar(page, SUNDAY + 2 * feed.DAY) == []


def test_rebalance_preserves_published_rows_on_failed_replacement(postgres, monkeypatch):
    monkeypatch.setattr(feed, "select_day", day_rows)
    assert feed.refresh(at(6))
    before = feed.pool_at(at(6))

    def invalid(day, prior):
        rows = day_rows(day, prior)
        rows[1] = rows[0]
        return rows

    monkeypatch.setattr(feed, "select_day", invalid)
    assert not feed.refresh(at(6), rebalance=True)
    assert feed.pool_at(at(6)) == before


def test_saturday_schedule_and_rollover():
    assert next_check(at(6, 23, 29)) == at(6, 23, 30)
    assert feed.target_days(at(6, 23, 29)) == [SUNDAY + 6 * feed.DAY]
    assert feed.target_days(at(6, 23, 30))[:7] == feed.target_days(at(7))
    assert next_check(at(6, 23, 30)) == at(7)
    assert feed.target_days(at(8)) == [at(i).date() for i in range(8, 14)]


@pytest.mark.parametrize("month,day,hours", [(3, 14, 23), (11, 7, 25)])
def test_dst_days_end_at_local_midnight(month, day, hours):
    now = datetime(2027, month, day, tzinfo=feed.ZONE)
    assert next_check(now).timestamp() - now.timestamp() == hours * 3600


@pytest.fixture
def postgres(weekly_db):
    return weekly_db


def day_rows(day, prior):
    result = []
    for i in range(10):
        key = f"{day}:{i}"
        photo = key.encode()
        result.append(
            ({"id": key, "day": day.isoformat(), "photo": sha256(photo).hexdigest()}, photo)
        )
    return result


def test_postgres_schedule_visibility_and_retention(postgres, monkeypatch):
    selector = Mock(side_effect=day_rows)
    monkeypatch.setattr(feed, "select_day", selector)
    assert feed.refresh(at(0))
    assert feed.refresh(at(0, 13))
    assert selector.call_count == 7
    for offset in range(7):
        pool = feed.pool_at(at(offset))
        assert len(pool["events"]) == 70 - 10 * offset
        assert pool["expires"] == at(offset + 1).timestamp()
        assert all(
            at(offset).date().isoformat() <= e["day"] <= at(6).date().isoformat()
            for e in pool["events"]
        )
    assert feed.refresh(at(6, 23, 29))
    assert selector.call_count == 7
    assert feed.refresh(at(6, 23, 30))
    assert selector.call_count == 14
    assert feed.pool_at(at(6, 23, 59)) == pool
    assert len(feed.pool_at(at(7))["events"]) == 70
    assert feed.refresh(at(13, 23, 30))
    with postgres.connect() as db:
        assert db.scalar(text("SELECT count(webp) FROM weekly_event")) == 210
    assert feed.refresh(at(14))
    with postgres.connect() as db:
        assert db.scalar(text("SELECT count(webp) FROM weekly_event")) == 140
        assert db.scalar(text("SELECT min(week_start) FROM weekly_event")) == at(7).date()


def test_incomplete_day_is_atomic_and_retried_alone(postgres, monkeypatch):
    def build(day, prior):
        rows = day_rows(day, prior)
        if day == at(6).date():
            rows[-1] = rows[0]
        return rows

    monkeypatch.setattr(feed, "select_day", build)
    assert not feed.refresh(at(5))
    assert len(feed.pool_at(at(5))["events"]) == 10
    assert not feed.pool_at(at(6))["events"]
    retry = Mock(side_effect=day_rows)
    monkeypatch.setattr(feed, "select_day", retry)
    assert feed.refresh(at(5))
    assert retry.call_count == 1
    assert len(feed.pool_at(at(5))["events"]) == 20
