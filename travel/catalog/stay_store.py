"""Weekly listings and photos share one retention boundary in the primary database."""

import json
from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.engine import Connection

from travel.core.database import engine

from .weekly import WEEK, ZONE, midnight, refresh_lock, sunday

POOL_SIZE = 32
REFRESH_KEY = 0x5745454B53544159  # WEEKSTAY


def refresh_connection():
    return refresh_lock(engine, REFRESH_KEY)


def save_batch(db: Connection, week: date, selected):
    if len(selected) != POOL_SIZE:
        raise ValueError("Incomplete accommodation batch")
    db.execute(text("DELETE FROM weekly_stay WHERE week_start=:week"), {"week": week})
    db.execute(
        text("""
            INSERT INTO weekly_stay (week_start, position, listing, webp)
            VALUES (:week, :position, CAST(:listing AS jsonb), :webp)
        """),
        [
            dict(week=week, position=i, listing=json.dumps(stay), webp=image)
            for i, (stay, image) in enumerate(selected)
        ],
    )


def batch_at(db: Connection, week: date):
    rows = db.scalars(
        text("SELECT listing FROM weekly_stay WHERE week_start=:week ORDER BY position"),
        {"week": week},
    ).all()
    if len(rows) != POOL_SIZE:
        return None
    return {"expires": int(midnight(week + WEEK).timestamp()), "stays": rows}


def photo_at(photo: str, now: int):
    with engine.connect() as db:
        return db.scalar(
            text("SELECT webp FROM weekly_stay WHERE photo=:photo AND week_start=:week"),
            {"photo": photo, "week": sunday(datetime.fromtimestamp(now, ZONE).date())},
        )
