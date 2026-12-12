import hashlib
import json
import secrets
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
    hits = db.scalar(text("""INSERT INTO traveler_limit VALUES (:key,1,now()+interval '10 minutes')
        ON CONFLICT(bucket) DO UPDATE SET hits=traveler_limit.hits+1 RETURNING hits"""),
        {"key": digest(bucket).hex()})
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
    db.execute(text("""INSERT INTO traveler_challenge VALUES
        (:digest,:purpose,CAST(:payload AS jsonb),now()+interval '10 minutes')"""),
        {"digest": digest(token), "purpose": purpose, "payload": json.dumps(payload)})
    return token


def consume_challenge(db, purpose, token):
    payload = db.scalar(text("""DELETE FROM traveler_challenge
        WHERE digest=:digest AND purpose=:purpose AND expires_at>clock_timestamp() RETURNING payload"""),
        {"digest": digest(token), "purpose": purpose})
    if payload is None:
        raise HTTPException(401, "Invalid or expired challenge")
    return payload


def issue_session(db, user_id):
    token = secrets.token_urlsafe(48)
    db.execute(text("DELETE FROM traveler_session WHERE expires_at<=now()"))
    db.execute(text("""INSERT INTO traveler_session VALUES
        (:key,:uid,now()+interval '24 hours')"""), {"key": digest(token), "uid": user_id})
    db.commit()
    return {"access_token": token, "token_type": "bearer", "expires_in": 86400}


def current(db: DatabaseSession, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    key = digest(credentials.credentials) if credentials else b""
    user = db.execute(text("""SELECT t.id,t.email,t.display_name,s.digest FROM traveler t
        JOIN traveler_session s ON s.traveler_id=t.id WHERE s.digest=:key AND s.expires_at>now()"""),
        {"key": key}).mappings().first()
    if not user:
        raise HTTPException(401, "Traveler session required", headers={"WWW-Authenticate": "Bearer"})
    return user


AuthenticatedTraveler = Annotated[dict, Depends(current)]

def create_account(db, payload):
    return db.scalar(text("""INSERT INTO traveler (id,email,display_name,password_hash)
        VALUES (:id,:email,:name,:password) ON CONFLICT(email) DO NOTHING RETURNING id"""),
        {"id": uuid4(), "email": payload["email"], "name": payload.get("name"),
         "password": payload.get("password")})
