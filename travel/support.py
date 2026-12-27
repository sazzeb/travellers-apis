"""Traveler support. Only the server-side inbox can write a staff reply."""

import json
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlalchemy import text

from travel.core.dependencies import DatabaseSession
from travel.helpdesk.conversations import TICKET_COLUMNS, message_entry
from travel.helpdesk.conversations import append_reply as append_reply
from travel.helpdesk.schemas import NewRequest, Reply, Resolve
from travel.identity.sessions import AuthenticatedTraveler, throttle

router = APIRouter(prefix="/api/v1/trips/support", tags=["Support"])


@router.get("")
def requests(user: AuthenticatedTraveler, db: DatabaseSession, before: UUID | None = None):
    cursor = (
        ""
        if before is None
        else """AND (created_at,id) < (
        SELECT created_at,id FROM support_request WHERE traveler_id=:owner AND id=:before)"""
    )
    rows = (
        db.execute(
            text(f"""SELECT {TICKET_COLUMNS} FROM support_request
        WHERE traveler_id=:owner {cursor} ORDER BY created_at DESC,id DESC LIMIT 11"""),
            {"owner": user["id"], "before": before},
        )
        .mappings()
        .all()
    )
    return {"requests": rows[:10], "next": rows[9]["id"] if len(rows) > 10 else None}


@router.post("")
def create(body: NewRequest, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "support:create:" + str(user["id"]), 10)
    params = dict(
        owner=user["id"],
        id=body.message_id,
        topic=body.topic,
        subject=body.subject,
        messages=json.dumps([message_entry(body, "traveler")]),
    )
    # A retry after a lost response uses the same ID, not a second ticket.
    db.execute(
        text("""INSERT INTO support_request(id,traveler_id,topic,subject,messages)
        VALUES (:id,:owner,:topic,:subject,CAST(:messages AS jsonb)) ON CONFLICT DO NOTHING"""),
        params,
    )
    row = (
        db.execute(
            text(f"""SELECT {TICKET_COLUMNS} FROM support_request
        WHERE id=:id AND traveler_id=:owner"""),
            params,
        )
        .mappings()
        .first()
    )
    if not row or (row.topic, row.subject, row.messages[0]["body"]) != (
        body.topic,
        body.subject,
        body.body,
    ):
        raise HTTPException(409, "Request ID already used")
    db.commit()
    return row


@router.post("/reply")
def reply(body: Reply, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "support:reply:" + str(user["id"]), 30)
    return append_reply(db, body, owner=user["id"], author="traveler")


@router.post("/resolve")
def resolve(body: Resolve, user: AuthenticatedTraveler, db: DatabaseSession):
    result = (
        db.execute(
            text(f"""UPDATE support_request SET status='resolved',
        updated_at=CASE WHEN status='resolved' THEN updated_at ELSE clock_timestamp() END
        WHERE id=:id AND traveler_id=:owner RETURNING {TICKET_COLUMNS}"""),
            {"id": body.request_id, "owner": user["id"]},
        )
        .mappings()
        .first()
    )
    if not result:
        raise HTTPException(404, "Request not found")
    db.commit()
    return result
