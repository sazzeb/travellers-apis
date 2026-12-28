"""Build the upcoming Sunday–Saturday selection at 23:30 Chicago time each Saturday."""

import json
import logging
from datetime import date, datetime

from fastapi import APIRouter, Path, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from travel.core.database import engine

from .event_selection import DAILY_COUNT, select_day
from .weekly import (
    CURRENCIES,
    DAY,
    ZONE,
    ensure_week,
    midnight,
    purge_due,
    refresh_lock,
    sunday,
    target_days,
)

REFRESH_KEY = 0x5745454B45564E54
router = APIRouter(prefix="/api/v1/weekly-events", tags=["catalog"])
logger = logging.getLogger(__name__)


def save_day(db, day, selected):
    if len(selected) != DAILY_COUNT or any(e["day"] != day.isoformat() for e, _ in selected):
        raise ValueError("Incomplete or mismatched event day")
    db.execute(
        text("""
        INSERT INTO weekly_event(week_start, event_day, position, listing, webp)
        VALUES (:week, :day, :position, CAST(:listing AS jsonb), :webp)
    """),
        [
            dict(week=sunday(day), day=day, position=i, listing=json.dumps(event), webp=image)
            for i, (event, image) in enumerate(selected)
        ],
    )


def refresh(now=None, *, rebalance=False):
    with refresh_lock(engine, REFRESH_KEY) as db:
        if db is None:
            return False
        now = now or datetime.now(ZONE)
        days = target_days(now)
        purge_due(db, now.date())
        for week_start in {sunday(day) for day in days}:
            ensure_week(db, week_start)
        rows = db.execute(
            text("""
            SELECT week_start, event_day, listing FROM weekly_event WHERE week_start >= :week
        """),
            {"week": sunday(now.date())},
        ).all()
        db.commit()
        prior = {}
        for row in rows:
            prior.setdefault(row.week_start, []).append(row.listing)
        complete = True
        for day in days:
            week = prior.setdefault(sunday(day), [])
            current = [event for event in week if event["day"] == day.isoformat()]
            countries = {e.get("country") for e in current}
            if len(current) == DAILY_COUNT and (not rebalance or len(countries) >= 8):
                continue
            other_days = [event for event in week if event["day"] != day.isoformat()]
            try:
                selected = select_day(day, other_days)
                if current and len({event.get("country") for event, _ in selected}) < len(
                    countries
                ):
                    raise ValueError("Replacement would reduce country coverage")
                with db.begin():
                    if current:
                        db.execute(
                            text("DELETE FROM weekly_event WHERE event_day=:day"), {"day": day}
                        )
                    save_day(db, day, selected)
                week[:] = other_days + [event for event, _ in selected]
                logger.info("Published %s: %s", day, [e.get("country") for e, _ in selected])
            except Exception:
                logger.exception("Could not prepare events for %s", day)
                complete = False
        return complete


def pool_at(now):
    today = now.date()
    with engine.connect() as db:
        events = db.scalars(
            text("""
            SELECT listing FROM weekly_event
            WHERE week_start = :week AND event_day >= :today AND event_day IN (SELECT event_day FROM weekly_event WHERE week_start=:week GROUP BY event_day HAVING count(*)=:count)
            ORDER BY event_day, position
        """),
            {"week": sunday(today), "today": today, "count": DAILY_COUNT},
        ).all()
    return {
        "events": events,
        "today": today.isoformat(),
        "expires": int(midnight(today + DAY).timestamp()),
        "currencies": CURRENCIES,
    }


@router.get("")
def weekly_events(response: Response):
    response.headers["Cache-Control"] = "no-store"
    pool = pool_at(datetime.now(ZONE))
    if not pool["events"]:
        return JSONResponse(
            {"status": "preparing"},
            status_code=202,
            headers={"Cache-Control": "no-store", "Retry-After": "10"},
        )
    # A restart during the week can finish one date before the rest. Refresh the
    # visible selection promptly as the remaining verified days become available.
    today = date.fromisoformat(pool["today"])
    if len(pool["events"]) < (sunday(today) + 7 * DAY - today).days * DAILY_COUNT:
        pool["expires"] = min(pool["expires"], int(datetime.now(ZONE).timestamp()) + 60)
    return pool


@router.get("/{photo}")
def event_photo(photo: str = Path(pattern="^[a-f0-9]{64}$")):
    today = datetime.now(ZONE).date()
    with engine.connect() as db:
        image = db.scalar(
            text("""
            SELECT webp FROM weekly_event WHERE photo=:photo AND week_start=:week
            AND event_day >= :today
        """),
            {"photo": photo, "week": sunday(today), "today": today},
        )
    return Response(
        image,
        media_type="image/webp",
        status_code=200 if image else 404,
        headers={"Cache-Control": "no-store"},
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--rebalance", action="store_true")
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not refresh(rebalance=parser.parse_args().rebalance):
        raise SystemExit("Event selection incomplete or another worker is refreshing")
