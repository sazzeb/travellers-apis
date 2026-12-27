"""Apply the same traveler visibility rules to reads and locked updates."""

from fastapi import HTTPException
from sqlalchemy import text

# After acceptance, membership stays bound to that account, not a reusable email address.
VISIBLE_INVITATIONS_SQL = """FROM trip_invite i JOIN trip_space s ON s.id=i.space JOIN traveler t ON t.id=s.owner_id
    WHERE (s.owner_id=:uid OR i.guest=:uid OR (i.guest IS NULL AND i.email=:email))"""


def invitation_identity(user):
    return {"uid": user["id"], "email": user["email"].lower()}


def lock_invitation(db, user, invitation):
    row = (
        db.execute(
            text(
                "SELECT i.*, s.owner_id=:uid AS owner "
                + VISIBLE_INVITATIONS_SQL
                + " AND i.id=:id FOR UPDATE OF s,i"
            ),
            invitation_identity(user) | {"id": invitation},
        )
        .mappings()
        .first()
    )
    if not row:
        raise HTTPException(404)
    return row
