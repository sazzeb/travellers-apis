"""Authenticated activity alerts. The database, not a browser tab, owns pending jobs."""
import asyncio
import logging
import secrets
from datetime import datetime, timezone
from email.message import EmailMessage

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from travel.core.database import engine
from travel.core.dependencies import DatabaseSession
from travel.core.settings import settings
from travel.identity.email_delivery import send_message
from travel.identity.sessions import AuthenticatedTraveler, consume_challenge, create_challenge, throttle
from travel.reminder_plan import Plan, TripKey, deliveries

router = APIRouter(prefix="/api/v1/trips/reminders", tags=["Activity reminders"])
log = logging.getLogger(__name__)


def channels():
    return {"email": bool(settings.smtp_host and settings.smtp_from),
            "sms": bool(settings.twilio_account_sid and settings.twilio_auth_token
                        and settings.twilio_from)}


def send_sms(phone, body):
    if not channels()["sms"] or not phone:
        raise HTTPException(503, "SMS unavailable")
    sid = settings.twilio_account_sid
    try:
        response = httpx.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
            auth=(sid, settings.twilio_auth_token.get_secret_value()),
            data={"From": settings.twilio_from, "To": phone, "Body": body}, timeout=8,
        )
        response.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(503, "SMS unavailable") from None


def send_email(address, subject, body):
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = address
    message["Subject"] = subject
    message.set_content(body)
    send_message(message)


class Phone(BaseModel):
    phone: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$")


class Verification(BaseModel):
    challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    code: str = Field(pattern=r"^[0-9]{6}$")


@router.post("/phone")
def phone_start(body: Phone, user: AuthenticatedTraveler, db: DatabaseSession):
    uid = str(user["id"])
    throttle(db, "sms-user:" + uid, 3)
    throttle(db, "sms-phone:" + body.phone, 3)
    challenge = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(1_000_000):06d}"
    create_challenge(db, "reminder-phone", {"phone": body.phone},
                     token=f"{uid}:{challenge}:{code}")
    send_sms(body.phone, f"TravelWise: {code} is your phone verification code. Expires in 10 minutes.")
    db.commit()
    return {"challenge": challenge}


@router.post("/verify")
def phone_verify(body: Verification, user: AuthenticatedTraveler, db: DatabaseSession):
    uid = user["id"]
    throttle(db, "sms-check:" + body.challenge, 5)
    try:
        proof = consume_challenge(db, "reminder-phone", f"{uid}:{body.challenge}:{body.code}")
    except HTTPException as exc:
        # 401 is reserved for lost sessions; a mistyped code must not sign the traveler out.
        if exc.status_code != 401:
            raise
        raise HTTPException(400, "Invalid or expired verification code") from None
    params = {"uid": uid, "phone": proof["phone"]}
    # Changing numbers must not redirect previously scheduled travel details.
    if db.scalar(text("""UPDATE traveler SET reminder_phone=:phone WHERE id=:uid
                       AND reminder_phone IS DISTINCT FROM :phone RETURNING id"""), params):
        db.execute(text("DELETE FROM activity_reminder WHERE traveler_id=:uid AND channel='sms'"), params)
    db.commit()
    return status(user, db)


@router.get("")
def status(user: AuthenticatedTraveler, db: DatabaseSession):
    params = {"uid": user["id"]}
    last4 = db.scalar(text("SELECT right(reminder_phone,4) FROM traveler WHERE id=:uid"), params)
    trips = db.execute(text("""SELECT trip_id, title, min(due_at) AS next_at,
        bool_or(channel='email') AS email, bool_or(channel='sms') AS sms
        FROM activity_reminder WHERE traveler_id=:uid GROUP BY trip_id,title ORDER BY next_at"""),
        params).mappings().all()
    return {"available": channels(), "last4": last4, "trips": [dict(row) for row in trips]}


@router.post("")
def schedule(body: Plan, user: AuthenticatedTraveler, db: DatabaseSession):
    uid = user["id"]
    throttle(db, f"reminders:{uid}", 30)
    enabled = channels()
    if not (body.email or body.sms) or (body.email and not enabled["email"]) or (
            body.sms and not enabled["sms"]):
        raise HTTPException(409, "Choose available delivery channels")
    params = {"uid": uid, "trip": body.trip_id, "title": body.title}
    phone = db.scalar(text("SELECT reminder_phone FROM traveler WHERE id=:uid FOR UPDATE"), params)
    if body.sms and not phone:
        raise HTTPException(409, "Verify phone first")
    jobs = deliveries(body, datetime.now(timezone.utc))
    if not jobs:
        raise HTTPException(422, "No future reminders")
    db.execute(text("DELETE FROM activity_reminder WHERE traveler_id=:uid AND trip_id=:trip"), params)
    db.execute(text("""INSERT INTO activity_reminder
        (traveler_id,trip_id,title,channel,subject,body,due_at,retry_at)
        VALUES (:uid,:trip,:title,:channel,:subject,:body,:due,:due)"""),
        [params | job for job in jobs])
    db.commit()
    return status(user, db)


@router.post("/cancel")
def cancel(body: TripKey, user: AuthenticatedTraveler, db: DatabaseSession):
    db.execute(text("DELETE FROM activity_reminder WHERE traveler_id=:uid AND trip_id=:trip"),
               {"uid": user["id"], "trip": body.trip_id})
    db.commit()
    return status(user, db)


def deliver_one(db):
    # Each API process can poll safely: hold only the selected job until handoff.
    job = db.execute(text("""SELECT r.*, t.email, t.reminder_phone FROM activity_reminder r
        JOIN traveler t ON t.id=r.traveler_id WHERE retry_at <= now()
        ORDER BY retry_at,r.id LIMIT 1 FOR UPDATE OF r SKIP LOCKED""")).mappings().first()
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
                db.execute(text("""UPDATE activity_reminder SET attempts=attempts+1,
                    retry_at=clock_timestamp()+interval '30 seconds' WHERE id=:id"""), params)
                return True
    db.execute(text("DELETE FROM activity_reminder WHERE id=:id"), params)
    return True


def poll():
    with engine.begin() as db:
        return deliver_one(db)


async def dispatch(stop: asyncio.Event):
    while not stop.is_set():
        try:
            if await asyncio.to_thread(poll):
                continue
            delay = 5
        except Exception as exc:
            log.error("Activity notification worker unavailable: %s", type(exc).__name__)
            delay = 30
        try:
            await asyncio.wait_for(stop.wait(), delay)
        except TimeoutError:
            pass
