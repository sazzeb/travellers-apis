"""Independent, restart-safe homepage supervisor and week-scoped retention."""

import asyncio
import logging
import secrets
import sys
from datetime import date, datetime
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Response
from sqlalchemy import text

from travel.core.database import engine
from travel.core.settings import settings

from .event_selection import DAILY_COUNT
from .interest_selection import PER_DAY
from .stay_store import POOL_SIZE
from .weekly import WEEK, ZONE, midnight, next_check, purge_due, sunday, target_days

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/homepage-weeks", tags=["catalog"])
RETRY = 60
TIMEOUT = 20 * 60
JOBS = {
    "stays": ("weekly_stays", POOL_SIZE),
    "events": ("weekly_events", DAILY_COUNT),
    "interests": ("weekly_interests", PER_DAY),
}


def counts(db, week, first):
    row = db.execute(
        text("""
        SELECT
          (SELECT count(*) FROM weekly_stay WHERE week_start=:week) AS stays,
          (SELECT count(*) FROM weekly_event WHERE week_start=:week AND event_day>=:first) AS events,
          (SELECT count(*) FROM weekly_interest WHERE week_start=:week AND display_day>=:first) AS interests
    """),
        {"week": week, "first": first},
    ).one()
    return dict(row._mapping)


def pending(now):
    # Committed rows are the durable checkpoints, not a process-local "ran" flag.
    first = target_days(now)[0]
    week = sunday(first)
    remaining = (week + WEEK - first).days
    with engine.begin() as db:
        removed = purge_due(db, now.date())
        if removed:
            logger.info("Removed expired homepage weeks and photos: %s", removed)
        totals = counts(db, week, first)
    return {
        name
        for name, (_, size) in JOBS.items()
        if totals[name] != size * (1 if name == "stays" else remaining)
    }


async def execute(name):
    module = JOBS[name][0]
    logger.info("Starting homepage job: %s", name)
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "travel.catalog." + module, cwd=Path(__file__).resolve().parents[2]
    )
    try:
        code = await asyncio.wait_for(process.wait(), timeout=TIMEOUT)
        if code:
            logger.warning("Homepage %s exited %s; will recheck stored rows", name, code)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def maintain_homepage(stop: asyncio.Event):
    running = {}
    last_check = None
    try:
        while not stop.is_set():
            now = datetime.now(ZONE)
            try:
                for name, task in list(running.items()):
                    if task.done():
                        del running[name]
                        if error := task.exception():
                            logger.error("Homepage %s failed: %r", name, error)
                missing = await asyncio.to_thread(pending, now)
                checkpoint = (target_days(now)[0], missing)
                if checkpoint != last_check:
                    logger.info(
                        "Homepage checked from %s; outstanding: %s", checkpoint[0], sorted(missing)
                    )
                    last_check = checkpoint
                for name in missing - running.keys():
                    running[name] = asyncio.create_task(execute(name))
            except Exception:
                logger.exception("Homepage check failed; retrying")
            # Bound the sleep even if the server sleeps through the scheduled time.
            delay = next_check(now).timestamp() - datetime.now(ZONE).timestamp()
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(0, min(RETRY, delay)))
            except TimeoutError:
                pass
    finally:
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)


@router.get("/{week}")
def week_status(week: date, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with engine.connect() as db:
        row = db.execute(
            text("""
            SELECT ends_on,delete_on FROM homepage_week WHERE week_start=:week
        """),
            {"week": week},
        ).first()
        if not row:
            raise HTTPException(404, "Week not found")
        return {
            "starts": midnight(week),
            "ends": midnight(row.ends_on),
            "deleteAt": midnight(row.delete_on),
            "counts": counts(db, week, week),
            "cleanup": {"method": "DELETE", "url": f"{router.prefix}/{week}"},
        }


@router.delete("/{week}", status_code=204)
def delete_expired_week(week: date, authorization: str = Header(default="")):
    token = settings.weekly_cleanup_token
    if (
        not token
        or not token.get_secret_value()
        or not secrets.compare_digest(
            authorization.encode(), ("Bearer " + token.get_secret_value()).encode()
        )
    ):
        raise HTTPException(403, "Maintenance authorization required")
    today = datetime.now(ZONE).date()
    if sunday(week) != week or week + 2 * WEEK > today:
        raise HTTPException(409, "Only expired Sunday batches can be removed")
    with engine.begin() as db:
        purge_due(db, today, week)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(maintain_homepage(asyncio.Event()))
