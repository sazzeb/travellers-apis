import asyncio
from datetime import date, datetime
from hashlib import sha256
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text

from travel.catalog import stay_store, weekly_events, weekly_interests
from travel.catalog import weekly_scheduler as jobs
from travel.catalog.weekly import DAY, WEEK, ZONE, ensure_week, midnight


def fill(db, week):
    ensure_week(db, week)

    def row(key, day):
        photo = key.encode()
        return dict(
            id=key, day=day.isoformat(), name=key, country=key, photo=sha256(photo).hexdigest()
        ), photo

    stay_store.save_batch(db, week, [row(f"stay{i}", week) for i in range(32)])
    for offset in range(7):
        day = week + offset * DAY
        weekly_events.save_day(db, day, [row(f"event{day}-{i}", day) for i in range(10)])
        for i in range(50):
            item, photo = row(f"item{day}-{i}", day)
            weekly_interests.save(db, week, day, i, {**item, "category": "shopping"}, photo)


@pytest.mark.parametrize("week,hours", [(date(2027, 3, 14), 167), (date(2027, 11, 7), 169)])
def test_dst_handoff(weekly_db, week, hours):
    with weekly_db.begin() as db:
        fill(db, week)
        expires = stay_store.batch_at(db, week)["expires"]
        assert expires - midnight(week).timestamp() == hours * 3600
        assert expires == midnight(week + WEEK).timestamp()
    assert jobs.pending(midnight(week)) == set()
    assert jobs.pending(midnight(week + WEEK)) == set(jobs.JOBS)


def test_catch_up_and_storage_checkpoints(weekly_db):
    week = date(2026, 12, 27)
    with weekly_db.begin() as db:
        fill(db, week)
    assert not jobs.pending(datetime(2027, 1, 2, 23, 29, 59, tzinfo=ZONE))
    assert jobs.pending(datetime(2027, 1, 2, 23, 30, tzinfo=ZONE)) == set(jobs.JOBS)
    assert jobs.pending(datetime(2027, 1, 4, 4, 22, tzinfo=ZONE)) == set(jobs.JOBS)
    with weekly_db.begin() as db:
        fill(db, week + WEEK)
        db.execute(
            text("DELETE FROM weekly_interest WHERE display_day=:day AND position=7"),
            {"day": week + WEEK + DAY},
        )
    assert jobs.pending(midnight(week + WEEK)) == {"interests"}
    assert not jobs.pending(midnight(week + WEEK + 2 * DAY))
    assert not jobs.pending(midnight(week + WEEK + 5 * DAY))
    with weekly_db.begin() as db:
        assert jobs.counts(db, week, week) == {"stays": 32, "events": 70, "interests": 350}
    jobs.pending(midnight(week + 2 * WEEK))
    with weekly_db.begin() as db:
        assert jobs.counts(db, week, week) == dict.fromkeys(jobs.JOBS, 0)
        assert jobs.counts(db, week + WEEK, week + WEEK)["stays"] == 32


def test_status_and_scoped_cleanup(weekly_db, monkeypatch):
    app = FastAPI()
    app.include_router(jobs.router)
    client = TestClient(app)
    monkeypatch.setattr(jobs.settings, "weekly_cleanup_token", SecretStr("test-only"))
    headers = {"Authorization": "Bearer test-only"}
    old = date(2020, 1, 5)
    with weekly_db.begin() as db:
        fill(db, old)
        fill(db, old + WEEK)
        ensure_week(db, date(2090, 1, 1))
    url = f"/api/v1/homepage-weeks/{old}"
    status = client.get(url).json()
    assert status["counts"] == {"events": 70, "interests": 350, "stays": 32}
    assert status["cleanup"] == {"method": "DELETE", "url": url}
    assert status["deleteAt"].startswith("2020-01-19T00:00:00")
    assert client.delete(url).status_code == 403
    assert client.delete("/api/v1/homepage-weeks/2090-01-01", headers=headers).status_code == 409
    assert client.delete(url, headers=headers).status_code == 204
    assert client.get(url).status_code == 404
    with weekly_db.begin() as db:
        assert jobs.counts(db, old, old) == dict.fromkeys(jobs.JOBS, 0)
        assert jobs.counts(db, old + WEEK, old + WEEK) == status["counts"]


def test_retry_after_database_and_worker_failures(monkeypatch):
    async def scenario():
        stop = asyncio.Event()
        checks = Mock(side_effect=[OSError("outage"), set(jobs.JOBS), {"events"}, set()])
        calls = []

        async def run(name):
            calls.append(name)
            if name == "events":
                if calls.count(name) == 1:
                    raise RuntimeError("provider failure")
                stop.set()

        monkeypatch.setattr(jobs, "pending", checks)
        monkeypatch.setattr(jobs, "execute", run)
        monkeypatch.setattr(jobs, "RETRY", 0.01)
        await asyncio.wait_for(jobs.maintain_homepage(stop), 2)
        assert sorted(calls) == ["events", "events", "interests", "stays"]

    asyncio.run(scenario())


def test_watchdog_stops_stalled_feed(monkeypatch):
    process = Mock(returncode=None)
    process.wait = AsyncMock(side_effect=[TimeoutError(), -9])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(TimeoutError):
        asyncio.run(jobs.execute("events"))
    process.kill.assert_called_once()
