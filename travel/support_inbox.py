"""Private operator inbox: python -m travel.support_inbox [REQUEST_ID] [--reply]."""

import argparse
import json
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from travel.core.database import engine
from travel.helpdesk.conversations import append_reply
from travel.helpdesk.schemas import Reply


def main():
    parser = argparse.ArgumentParser(description="List open requests or read a conversation by ID.")
    parser.add_argument("request_id", type=UUID, nargs="?")
    parser.add_argument("--reply", action="store_true", help="Prompt for an in-app support reply.")
    args = parser.parse_args()
    with Session(engine) as db:
        if not args.request_id:
            if args.reply:
                parser.error("Select a request ID before replying.")
            for row in db.execute(
                text("""SELECT id,topic,subject,updated_at FROM support_request
                    WHERE status='open' ORDER BY updated_at""")
            ).mappings():
                print(json.dumps(dict(row), default=str))
            return
        row = (
            db.execute(
                text("""SELECT traveler_id,subject,status,messages FROM support_request
            WHERE id=:id"""),
                {"id": args.request_id},
            )
            .mappings()
            .first()
        )
        if not row:
            parser.error("Request not found.")
        print(row.status, json.dumps(row.subject))
        for item in row.messages:
            print(item["sent_at"], item["author"], json.dumps(item["body"]))
        db.rollback()
        if args.reply and row.status != "resolved":
            try:
                message = Reply(
                    request_id=args.request_id,
                    message_id=uuid4(),
                    body=input("Reply to traveler (Enter to send): "),
                )
                append_reply(db, message, owner=row.traveler_id, author="support")
            except ValidationError:
                parser.error("Enter a reply between 1 and 2,000 characters.")
            except HTTPException as exc:
                parser.error(exc.detail)
            print("Reply posted.")


if __name__ == "__main__":
    main()
