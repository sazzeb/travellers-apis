import hashlib
import json
import secrets
from datetime import timedelta
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import text

from travel.core.dependencies import DatabaseSession

from .editor_access import bearer


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def throttle(db, bucket, maximum):
    db.execute(text("DELETE FROM traveler_limit WHERE expires_at <= now()"))
    hits = db.scalar(
        text("""INSERT INTO traveler_limit VALUES (:key,1,now()+interval '10 minutes')
        ON CONFLICT(bucket) DO UPDATE SET hits=traveler_limit.hits+1 RETURNING hits"""),
        {"key": digest(bucket).hex()},
    )
    db.commit()
    if hits > maximum:
        raise HTTPException(429, "Too many attempts; try again later")


def client_limit(request: Request, db: DatabaseSession):
    throttle(db, "ip:" + (request.client.host if request.client else "unknown"), 120)


rate_limited = [Depends(client_limit)]


def create_challenge(db, purpose, payload, *, token=None):
    if token is None:
        token = secrets.token_urlsafe(32)
    db.execute(text("DELETE FROM traveler_challenge WHERE expires_at <= now()"))
    db.execute(
        text("""INSERT INTO traveler_challenge VALUES
        (:digest,:purpose,CAST(:payload AS jsonb),now()+interval '10 minutes')"""),
        {"digest": digest(token), "purpose": purpose, "payload": json.dumps(payload)},
    )
    return token


def consume_challenge(db, purpose, token):
    payload = db.scalar(
        text("""DELETE FROM traveler_challenge
        WHERE digest=:digest AND purpose=:purpose AND expires_at>clock_timestamp() RETURNING payload"""),
        {"digest": digest(token), "purpose": purpose},
    )
    if payload is None:
        raise HTTPException(401, "Invalid or expired challenge")
    return payload


SESSION_LIFETIME = timedelta(hours=24)
IDLE_LIMIT = timedelta(minutes=30)
RECENT_LOGIN = timedelta(minutes=10)


def issue_session(db, user_id):
    # Every primary sign-in method goes through this gate, including social callbacks.
    enabled = db.scalar(
        text("SELECT device_recovery_hash IS NOT NULL FROM traveler WHERE id=:uid FOR UPDATE"),
        {"uid": user_id},
    )
    if enabled:
        token = create_challenge(
            db, "device-login", {"uid": str(user_id), "challenge": secrets.token_urlsafe(32)}
        )
        db.execute(
            text(
                "UPDATE traveler_challenge SET expires_at=now()+interval '5 minutes' WHERE digest=:key"
            ),
            {"key": digest(token)},
        )
        db.commit()
        return {"status": "verification_required", "verification_token": token}
    return verified_session(db, user_id)


def revoke_device_logins(db, uid):
    db.execute(
        text(
            "DELETE FROM traveler_challenge WHERE purpose='device-login' AND payload->>'uid'=:uid"
        ),
        {"uid": str(uid)},
    )


def verified_session(db, user_id):
    token = secrets.token_urlsafe(48)
    db.execute(
        text("DELETE FROM traveler_session WHERE expires_at<=now() OR last_seen_at<=now()-:idle"),
        {"idle": IDLE_LIMIT},
    )
    db.execute(
        text("""INSERT INTO traveler_session (digest, traveler_id, expires_at) VALUES
        (:key,:uid,now()+:lifetime)"""),
        {"key": digest(token), "uid": user_id, "lifetime": SESSION_LIFETIME},
    )
    db.commit()
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": int(SESSION_LIFETIME.total_seconds()),
    }


BearerCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def session_required() -> HTTPException:
    return HTTPException(401, "Traveler session required", headers={"WWW-Authenticate": "Bearer"})


def require_session_key(credentials: HTTPAuthorizationCredentials | None) -> bytes:
    if not credentials or len(credentials.credentials) != 64:
        raise session_required()
    return digest(credentials.credentials)


def current(db: DatabaseSession, credentials: BearerCredentials):
    session_key = require_session_key(credentials)
    # Check both deadlines atomically. Commit before a long-running search so it
    # cannot hold the session row lock and block logout or other requests.
    user = (
        db.execute(
            text("""UPDATE traveler_session AS s SET last_seen_at=clock_timestamp()
        FROM traveler AS t WHERE s.traveler_id=t.id AND s.digest=:key
        AND s.expires_at>clock_timestamp()
        AND s.last_seen_at>clock_timestamp() - :idle
        RETURNING t.id,t.email,t.display_name,s.digest,
        (s.expires_at > clock_timestamp() + :fresh_window) AS recent_login"""),
            {
                "key": session_key,
                "idle": IDLE_LIMIT,
                "fresh_window": SESSION_LIFETIME - RECENT_LOGIN,
            },
        )
        .mappings()
        .first()
    )
    if not user:
        raise session_required()
    db.commit()
    return user


AuthenticatedTraveler = Annotated[dict, Depends(current)]


def create_account(db, payload):
    return db.scalar(
        text("""INSERT INTO traveler (id,email,display_name,password_hash)
        VALUES (:id,:email,:name,:password) ON CONFLICT(email) DO NOTHING RETURNING id"""),
        {
            "id": uuid4(),
            "email": payload["email"],
            "name": payload.get("name"),
            "password": payload.get("password"),
        },
    )


def session_status(db: DatabaseSession, credentials: BearerCredentials):
    """A background tab check must not keep an idle session alive."""
    session_key = require_session_key(credentials)
    user = (
        db.execute(
            text("""SELECT t.id,t.email,t.display_name FROM traveler t
        JOIN traveler_session s ON s.traveler_id=t.id WHERE s.digest=:key
        AND s.expires_at>clock_timestamp()
        AND s.last_seen_at>clock_timestamp() - :idle"""),
            {"key": session_key, "idle": IDLE_LIMIT},
        )
        .mappings()
        .first()
    )
    if user:
        return dict(user)
    raise session_required()
