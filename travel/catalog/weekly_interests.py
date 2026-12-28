"""Prepare and serve the homepage's Sunday-to-Saturday Discover inventory."""

import json
import logging
from collections import defaultdict
from datetime import datetime

from fastapi import APIRouter, Path, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from travel.core.database import engine

from .event_selection import select_day
from .interest_selection import PER_DAY, QUOTAS, Exclusions, select_places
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

router = APIRouter(prefix="/api/v1/weekly-interests", tags=["catalog"])
logger = logging.getLogger(__name__)
REFRESH_KEY = 0x494E544552455354


def slots(days, occupied):
    result = defaultdict(list)
    for day in days:
        start = 0
        for category, count in QUOTAS.items():
            for position in range(start, start + count):
                if (day, position) not in occupied:
                    result[category].append((day, position))
            start += count
    return result


def save(db, week, day, position, item, image):
    if item["category"] == "event" and item["day"] != day.isoformat():
        raise ValueError("Event belongs to a different day")
    db.execute(
        text("""
        INSERT INTO weekly_interest(week_start,display_day,position,listing,webp)
        VALUES (:week,:day,:position,CAST(:listing AS jsonb),:webp)
    """),
        dict(week=week, day=day, position=position, listing=json.dumps(item), webp=image),
    )


def add_events(db, week, missing, excluded, prior):
    by_day = defaultdict(list)
    for day, position in missing:
        by_day[day].append(position)
    for day, positions in by_day.items():
        with db.begin():
            rows = db.execute(
                text("""
                SELECT listing,webp FROM weekly_event WHERE event_day=:day ORDER BY position
            """),
                {"day": day},
            ).all()
        if len(rows) != QUOTAS["event"]:
            continue
        chosen = []
        for event, image in rows:
            if not excluded.contains(event) and len(chosen) < len(positions):
                chosen.append((event, image))
                excluded.add(event)
        if len(chosen) < len(positions):
            try:
                alternatives = select_day(
                    day, prior + [e for e, _ in chosen], count=len(positions) - len(chosen)
                )
            except RuntimeError:
                logger.warning("Missing verified Discover events for %s", day)
                continue
            for event, image in alternatives:
                if not excluded.contains(event):
                    chosen.append((event, image))
                    excluded.add(event)
        if len(chosen) != len(positions):
            continue
        with db.begin():
            for position, (event, image) in zip(positions, chosen, strict=True):
                save(db, week, day, position, {**event, "category": "event"}, image)
                prior.append(event)


def refresh(now=None):
    with refresh_lock(engine, REFRESH_KEY) as db:
        if db is None:
            return False
        now = now or datetime.now(ZONE)
        days = target_days(now)[:7]
        week = sunday(days[0])
        purge_due(db, now.date())
        ensure_week(db, week)
        rows = db.execute(
            text("""
            SELECT display_day,position,listing FROM weekly_interest WHERE week_start BETWEEN :previous AND :week
        """),
            {"previous": week - 7 * DAY, "week": week},
        ).all()
        db.commit()
        available = slots(days, {(day, position) for day, position, _ in rows})
        if not available:
            return True
        excluded = Exclusions(item for _, _, item in rows)
        event_slots = available.pop("event", [])
        if event_slots:
            prior = [item for _, _, item in rows]
            add_events(db, week, event_slots, excluded, prior)
        needs = {key: len(items) for key, items in available.items()}
        if needs:
            logger.info("Discover inventory needed: %s", needs)
            for item, image in select_places(needs, excluded):
                category = item["category"]
                day, position = available[category].pop(0)
                with db.begin():
                    save(db, week, day, position, item, image)
                if len(available[category]) % 10 == 0:
                    logger.info("Discover %s remaining: %s", category, len(available[category]))
        total = db.scalar(
            text(
                "SELECT count(*) FROM weekly_interest WHERE week_start=:week AND display_day>=:first"
            ),
            {"week": week, "first": days[0]},
        )
        logger.info("Discover %s: %d listings", week, total)
        return total == len(days) * PER_DAY


def pool_at(now):
    today = now.date()
    week = sunday(today)
    with engine.connect() as db:
        items = db.scalars(
            text("""
            SELECT listing FROM weekly_interest
            WHERE week_start=:week AND display_day>=:today
            AND display_day IN (SELECT display_day FROM weekly_interest WHERE week_start=:week
                                  GROUP BY display_day HAVING count(*)=:size)
            ORDER BY display_day,position
        """),
            {"week": week, "today": today, "size": PER_DAY},
        ).all()
    expires = int(midnight(today + DAY).timestamp())
    if len(items) < (week + 7 * DAY - today).days * PER_DAY:
        expires = min(expires, int(now.timestamp()) + 90)
    return {
        "items": items,
        "today": today.isoformat(),
        "expires": expires,
        "currencies": CURRENCIES,
    }


@router.get("")
def weekly_interests(response: Response):
    response.headers["Cache-Control"] = "no-store"
    pool = pool_at(datetime.now(ZONE))
    if not pool["items"]:
        return JSONResponse(
            {"status": "preparing"},
            status_code=202,
            headers={"Cache-Control": "no-store", "Retry-After": "10"},
        )
    return pool


@router.get("/{photo}")
def interest_photo(photo: str = Path(pattern="^[a-f0-9]{64}$")):
    today = datetime.now(ZONE).date()
    with engine.connect() as db:
        image = db.scalar(
            text("""
            SELECT webp FROM weekly_interest WHERE photo=:photo AND week_start=:week AND display_day>=:today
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
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not refresh():
        raise SystemExit("Discover inventory is incomplete or another worker is active")
