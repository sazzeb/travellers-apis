"""Validate invitation state transitions before writing access or releasing funds."""

from fastapi import HTTPException

from travel.sharing.schemas import (
    Decision,
)


def invitation_transition(row, body: Decision, traveler_id):
    owner, status = row["owner"], row["status"]
    params = {"id": body.id, "guest": row["guest"], "space": row["space"]}
    rights = row["permissions"]
    if not owner and status == "pending" and body.action in ("accept", "reject"):
        status = "accepted" if body.action == "accept" else "rejected"
        params["guest"] = traveler_id
    elif owner and status == "accepted" and body.action in ("approve", "reject"):
        status = "approved" if body.action == "approve" else "rejected"
    elif (
        status in ("pending", "accepted", "approved")
        and body.action == "revoke"
        and (owner or row["guest"])
    ):
        status = "revoked"
    elif (
        owner
        and status in ("pending", "accepted", "approved")
        and body.action == "edit"
        and body.access
    ):
        rights = sorted(body.access.permissions)
    else:
        raise HTTPException(403)
    return status, rights, params
