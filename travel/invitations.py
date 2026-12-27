"""Only approved, authenticated guests may contribute to an owner's shared trip."""

import json
from email.message import EmailMessage
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from sqlalchemy import text

from travel.booking import ledger
from travel.core.dependencies import DatabaseSession
from travel.core.settings import settings
from travel.identity.email_delivery import send_message
from travel.identity.sessions import AuthenticatedTraveler, throttle
from travel.sharing.access import (
    VISIBLE_INVITATIONS_SQL,
    invitation_identity,
    lock_invitation,
)
from travel.sharing.schemas import (
    ALL,
    Access,
    Contribution,
    Decision,
    Deposit,
    Invitation,
    Release,
)
from travel.sharing.transitions import invitation_transition

router = APIRouter(prefix="/api/v1/trips/invitations", tags=["Trip invitations"])


@router.post("", status_code=204)
def invite(body: Invitation, user: AuthenticatedTraveler, db: DatabaseSession):
    email = body.email.lower()
    if email == user["email"].lower() or (body.start and body.end and body.end < body.start):
        raise HTTPException(422)
    throttle(db, "trip-invite-user:" + str(user["id"]), 10)
    throttle(db, "trip-invite-email:" + email, 3)
    key = json.dumps([body.trip, body.start, body.end], default=str)
    space = db.scalar(
        text("""INSERT INTO trip_space(id,owner_id,trip_key) VALUES (:id,:uid,:key)
        ON CONFLICT(owner_id,trip_key) DO UPDATE SET trip_key=excluded.trip_key RETURNING id"""),
        {"id": uuid4(), "uid": user["id"], "key": key},
    )
    summary = body.model_dump(mode="json", exclude={"email", "permissions", "trip"})
    # Retain a private snapshot for later permission changes; inbox filters it per viewer.
    inserted = db.scalar(
        text("""INSERT INTO trip_invite(id,space,email,permissions,summary)
        VALUES (:id,:space,:email,:permissions,CAST(:summary AS jsonb))
        ON CONFLICT DO NOTHING RETURNING id"""),
        {
            "id": uuid4(),
            "space": space,
            "email": email,
            "permissions": sorted(body.permissions),
            "summary": json.dumps(summary),
        },
    )
    if not inserted:
        raise HTTPException(409, "Already invited")
    dates = " to ".join(dict.fromkeys(d.isoformat() for d in (body.start, body.end) if d))
    when = f" ({dates})" if dates else ""
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = email
    message["Reply-To"] = user["email"]
    message["Subject"] = "You're invited to a trip with TravelWise"
    link = str(settings.booking_app_url).rstrip("/") + "/account/friends"
    message.set_content(
        f"Hi {body.name},\n\n{user['email']} invited you to join a trip to {body.destination}{when}.\n\n"
        f"Sign in with {email} to review your permissions and accept or reject the invitation: {link}\n\n"
        "Access begins after the organizer approves your acceptance.\n\nTravelWise"
    )
    send_message(message)
    db.commit()


@router.post("/defaults", status_code=204)
def defaults(body: Access, user: AuthenticatedTraveler, db: DatabaseSession):
    db.execute(
        text("""INSERT INTO trip_defaults VALUES (:uid,:permissions)
        ON CONFLICT(owner_id) DO UPDATE SET permissions=excluded.permissions"""),
        {"uid": user["id"], "permissions": sorted(body.permissions)},
    )
    db.commit()


@router.get("")
def inbox(user: AuthenticatedTraveler, db: DatabaseSession):
    params = invitation_identity(user)
    default = db.scalar(text("SELECT permissions FROM trip_defaults WHERE owner_id=:uid"), params)
    rows = (
        db.execute(
            text(
                """SELECT i.*,t.email AS host,s.owner_id=:uid AS owner """
                + VISIBLE_INVITATIONS_SQL
                + " ORDER BY i.created DESC"
            ),
            params,
        )
        .mappings()
        .all()
    )
    spaces = list({r["space"] for r in rows if r["status"] == "approved"})
    posts, funds = {}, {}
    if spaces:
        for row in db.execute(
            text("""SELECT space,kind,details FROM trip_post
                WHERE space=ANY(:spaces) ORDER BY created DESC"""),
            {"spaces": spaces},
        ).mappings():
            posts.setdefault(row["space"], []).append({"kind": row["kind"], **row["details"]})
        for row in db.execute(
            text("""SELECT space,id,amount,owner_id=:uid AS mine FROM trip_allocation
                WHERE space=ANY(:spaces) AND environment=:env AND released IS NULL"""),
            params | {"spaces": spaces, "env": settings.booking_mode},
        ).mappings():
            funds.setdefault(row["space"], []).append(dict(row))
    items = []
    for r in rows:
        item = {k: r[k] for k in ("id", "space", "owner", "permissions", "status")}
        item["contact"] = r["email"] if r["owner"] else r["host"]
        summary = r["summary"]
        item.update({k: summary[k] for k in ("destination", "start", "end")})
        if r["status"] == "approved":
            allowed = ALL if r["owner"] else set(r["permissions"])
            for field in ("stay", "itinerary"):
                if field in allowed:
                    item[field] = summary.get(field)
            visibility = {
                "activity": "itinerary",
                "save": "saved",
                "search": "search",
                "suggest": "suggest",
            }
            item["posts"] = [
                p for p in posts.get(r["space"], []) if visibility[p["kind"]] in allowed
            ]
            allocations = funds.get(r["space"], [])
            if "balances" in allowed:
                item["total"] = sum(a["amount"] for a in allocations)
            item["funds"] = [a for a in allocations if a["mine"] or "manage" in allowed]
        items.append(item)
    return {
        "defaults": default if default is not None else [],
        "invitations": items,
        "mode": settings.booking_mode,
    }


@router.post("/decision", status_code=204)
def decide(body: Decision, user: AuthenticatedTraveler, db: DatabaseSession):
    row = lock_invitation(db, user, body.id)
    status, rights, params = invitation_transition(row, body, user["id"])
    if row["status"] == "approved" and (status == "revoked" or "fund" not in rights):
        db.execute(
            text("""UPDATE trip_allocation SET released=now() WHERE space=:space
            AND owner_id=:guest AND released IS NULL"""),
            params,
        )
    db.execute(
        text("""UPDATE trip_invite SET status=:status, guest=:guest, permissions=:rights
        WHERE id=:id"""),
        params | {"status": status, "rights": rights},
    )
    if status == "revoked":
        db.execute(
            text("""UPDATE trip_allocation SET released=now() WHERE space=:space
            AND released IS NULL AND NOT EXISTS (SELECT 1 FROM trip_invite
                WHERE space=:space AND status='approved')"""),
            params,
        )
    db.commit()


@router.post("/contribute", status_code=204)
def contribute(body: Contribution, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "trip-post:" + str(user["id"]), 60)
    row = lock_invitation(db, user, body.id)
    entry = body.entry
    allowed = ALL if row["owner"] else row["permissions"]
    if row["status"] != "approved" or (entry.kind != "release" and entry.kind not in allowed):
        raise HTTPException(403)
    params = {"uid": user["id"], "space": row["space"], "env": settings.booking_mode}
    if isinstance(entry, Deposit):
        ledger.checkout_context(user)
        ledger.lock_account(db, params)
        params.update(id=entry.request_id, amount=entry.amount)
        prior = db.scalar(
            text("""SELECT id FROM trip_allocation WHERE id=:id AND space=:space
            AND owner_id=:uid AND environment=:env AND amount=:amount AND released IS NULL"""),
            params,
        )
        if prior:
            return
        if ledger.available_balance(db, params) < entry.amount:
            raise HTTPException(409, "Insufficient available funds")
        inserted = db.scalar(
            text("""INSERT INTO trip_allocation(id,space,owner_id,environment,amount)
            VALUES (:id,:space,:uid,:env,:amount) ON CONFLICT DO NOTHING RETURNING id"""),
            params,
        )
        if not inserted:
            raise HTTPException(409)
    elif isinstance(entry, Release):
        released = db.scalar(
            text("""UPDATE trip_allocation SET released=now()
            WHERE id=:id AND space=:space AND environment=:env AND released IS NULL
            AND (owner_id=:uid OR :manager) RETURNING id"""),
            params | {"id": entry.allocation, "manager": "manage" in allowed},
        )
        if not released:
            raise HTTPException(403)
    else:
        if entry.kind == "activity":
            start, end = row["summary"]["start"], row["summary"]["end"]
            if (
                not entry.day
                or not entry.at
                or (start and entry.day.isoformat() < start)
                or (end and entry.day.isoformat() > end)
            ):
                raise HTTPException(422)
        details = entry.model_dump(mode="json", exclude={"kind"}, exclude_none=True)
        db.execute(
            text(
                """INSERT INTO trip_post VALUES (:id,:space,:uid,:kind,CAST(:details AS jsonb),now())"""
            ),
            params | {"id": uuid4(), "kind": entry.kind, "details": json.dumps(details)},
        )
    db.commit()
