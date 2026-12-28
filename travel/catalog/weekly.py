from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from geonamescache import GeonamesCache
from sqlalchemy import text

COUNTRIES = GeonamesCache().get_countries()
CURRENCIES = {
    code: row["currencycode"] for code, row in COUNTRIES.items() if row.get("currencycode")
}


ZONE = ZoneInfo("America/Chicago")
PREPARE = time(23, 30)
DAY = timedelta(days=1)
WEEK = 7 * DAY


def sunday(day: date):
    return day - (day.weekday() + 1) % 7 * DAY


def midnight(day: date):
    return datetime.combine(day, time.min, ZONE)


def target_days(now: datetime):
    today = now.date()
    end = sunday(today) + WEEK
    if today.weekday() == 5 and now.time() >= PREPARE:
        return [end + i * DAY for i in range(7)] + [today]
    return [today + i * DAY for i in range((end - today).days)]


def next_check(now: datetime):
    if now.weekday() == 5 and now.time() < PREPARE:
        return datetime.combine(now.date(), PREPARE, ZONE)
    return midnight(now.date() + DAY)


def ensure_week(db, week):
    db.execute(
        text("""
        INSERT INTO homepage_week(week_start) VALUES (:week)
        ON CONFLICT (week_start) DO NOTHING
    """),
        {"week": week},
    )


def purge_due(db, today, week=None):
    return db.scalars(
        text("""
        DELETE FROM homepage_week WHERE delete_on <= :today
        AND (CAST(:week AS date) IS NULL OR week_start=:week)
        RETURNING week_start
    """),
        {"today": today, "week": week},
    ).all()


@contextmanager
def refresh_lock(engine, key):
    """Coordinate workers across hosts without holding a transaction during photo downloads."""
    with engine.connect() as db:
        params = {"key": key}
        if not db.scalar(text("SELECT pg_try_advisory_lock(:key)"), params):
            yield None
            return
        try:
            yield db
        finally:
            # Session locks must not follow a pooled connection to its next borrower.
            try:
                db.rollback()
                db.execute(text("SELECT pg_advisory_unlock(:key)"), params)
            except Exception:
                db.invalidate()
                raise
