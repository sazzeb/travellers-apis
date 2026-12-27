"""Lock one due reminder and apply delivery retry and expiry rules."""

import logging
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import text

log = logging.getLogger(__name__)


def deliver_next_reminder(db, *, send_sms, send_email):
    # Each API process can poll safely: hold only the selected job until handoff.
    job = (
        db.execute(
            text("""SELECT r.*, t.email, t.reminder_phone FROM activity_reminder r
        JOIN traveler t ON t.id=r.traveler_id WHERE retry_at <= now()
        ORDER BY retry_at,r.id LIMIT 1 FOR UPDATE OF r SKIP LOCKED""")
        )
        .mappings()
        .first()
    )
    if not job:
        return False
    params = {"id": job["id"]}
    # Don't flood a traveler with stale countdowns after downtime.
    if (datetime.now(timezone.utc) - job["due_at"]).total_seconds() < 300:
        try:
            if job["channel"] == "sms":
                send_sms(job["reminder_phone"], job["body"])
            else:
                send_email(job["email"], job["subject"], job["body"])
        except (HTTPException, ValueError):
            log.warning("Activity reminder %s failed (%s)", job["id"], job["channel"])
            if job["attempts"] < 2:
                db.execute(
                    text("""UPDATE activity_reminder SET attempts=attempts+1,
                    retry_at=clock_timestamp()+interval '30 seconds' WHERE id=:id"""),
                    params,
                )
                return True
    db.execute(text("DELETE FROM activity_reminder WHERE id=:id"), params)
    return True
