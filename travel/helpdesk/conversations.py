"""Conversation storage shared by travelers and the private operator inbox."""

import json
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import text

from travel.helpdesk.schemas import Reply

TICKET_COLUMNS = "id, topic, subject, status, messages, created_at, updated_at"


def message_entry(message, author):
    return dict(
        id=str(message.message_id),
        author=author,
        body=message.body,
        sent_at=datetime.now(UTC).isoformat(),
    )


def append_reply(db, reply: Reply, *, owner, author: Literal["traveler", "support"]):
    params = {"id": reply.request_id, "owner": owner}
    row = (
        db.execute(
            text(f"""SELECT {TICKET_COLUMNS} FROM support_request
        WHERE id=:id AND traveler_id=:owner FOR UPDATE"""),
            params,
        )
        .mappings()
        .first()
    )
    if not row:
        raise HTTPException(404, "Request not found")
    for message in row.messages:
        if message["id"] == str(reply.message_id):
            if message["author"] != author or message["body"] != reply.body:
                raise HTTPException(409, "Message ID already used")
            return row
    if row.status == "resolved":
        raise HTTPException(409, "Request already resolved")
    params.update(
        message=json.dumps([message_entry(reply, author)]),
        status="answered" if author == "support" else "open",
    )
    result = (
        db.execute(
            text(f"""UPDATE support_request SET status=:status,
        messages=messages || CAST(:message AS jsonb), updated_at=clock_timestamp()
        WHERE id=:id AND traveler_id=:owner RETURNING {TICKET_COLUMNS}"""),
            params,
        )
        .mappings()
        .one()
    )
    db.commit()
    return result
