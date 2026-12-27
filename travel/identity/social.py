from typing import Literal

import jwt
from fastapi import APIRouter, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from travel.core.dependencies import DatabaseSession
from travel.core.settings import settings

from .editor_access import key_client
from .schemas import AuthIntent, ProviderProof
from .sessions import (
    AuthenticatedTraveler,
    consume_challenge,
    create_account,
    create_challenge,
    digest,
    issue_session,
    rate_limited,
)

router = APIRouter()
Provider = Literal["google", "apple"]


@router.post("/social/{provider}/start", dependencies=rate_limited)
def social_start(provider: Provider, db: DatabaseSession, intent: AuthIntent = "auto"):
    if not getattr(settings, f"{provider}_client_ids"):
        raise HTTPException(503, f"{provider} sign-in not configured")
    nonce = create_challenge(db, provider, {"intent": intent})
    db.commit()
    return {"nonce": nonce, "provider_nonce": digest(nonce).hex()}


def provider_claims(provider: Provider, body: ProviderProof, db: DatabaseSession):
    audience = getattr(settings, f"{provider}_client_ids")
    if not audience:
        raise HTTPException(503, "Provider not configured")
    issuer, keys = (
        ("https://appleid.apple.com", "https://appleid.apple.com/auth/keys")
        if provider == "apple"
        else ("https://accounts.google.com", "https://www.googleapis.com/oauth2/v3/certs")
    )
    challenge = consume_challenge(db, provider, body.nonce)
    try:
        key = key_client(keys).get_signing_key_from_jwt(body.id_token)
        claims = jwt.decode(
            body.id_token,
            key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "sub", "iat", "nonce"]},
        )
    except jwt.exceptions.PyJWKClientConnectionError:
        raise HTTPException(503, "Provider unavailable") from None
    except jwt.PyJWTError:
        raise HTTPException(401, "Invalid identity token") from None
    if claims["nonce"] != digest(body.nonce).hex():
        raise HTTPException(401, "Nonce mismatch")
    return claims, challenge.get("intent", "auto")


@router.post("/social/{provider}/verify", dependencies=rate_limited)
def social_verify(provider: Provider, body: ProviderProof, db: DatabaseSession):
    claims, intent = provider_claims(provider, body, db)
    identity = {"provider": provider, "sub": claims["sub"]}
    uid = db.scalar(
        text("SELECT traveler_id FROM traveler_identity WHERE provider=:provider AND subject=:sub"),
        identity,
    )
    if uid and intent == "signup":
        raise HTTPException(409, "Account already exists; please sign in")
    if not uid:
        if claims.get("email_verified") not in (True, "true") or not claims.get("email"):
            raise HTTPException(403, "Verified provider email required")
        email = claims["email"].lower()
        uid = None if intent == "signin" else create_account(db, {"email": email})
        if not uid:
            # A matching address is not permission to attach a new login method.
            raise HTTPException(409, "Sign in with your existing method and link the provider")
        owner = db.scalar(
            text("""INSERT INTO traveler_identity VALUES (:provider,:sub,:uid)
            ON CONFLICT(provider,subject) DO NOTHING RETURNING traveler_id"""),
            {**identity, "uid": uid},
        )
        if not owner:
            owner = db.scalar(
                text(
                    "SELECT traveler_id FROM traveler_identity WHERE provider=:provider AND subject=:sub"
                ),
                identity,
            )
            if owner != uid or intent == "signup":
                raise HTTPException(409, "Account already exists; please sign in")
    return issue_session(db, uid)


@router.post("/social/{provider}/link", dependencies=rate_limited)
def social_link(
    provider: Provider, body: ProviderProof, user: AuthenticatedTraveler, db: DatabaseSession
):
    if not user["recent_login"]:
        raise HTTPException(403, "Sign in again to link an account")
    claims, _ = provider_claims(provider, body, db)
    if (
        claims.get("email_verified") not in (True, "true")
        or str(claims.get("email", "")).lower() != user["email"]
    ):
        raise HTTPException(403, "Use the verified email address of this account")
    # Serialize link and unlink so a second identity cannot silently share the same provider row.
    db.execute(text("SELECT id FROM traveler WHERE id=:uid FOR UPDATE"), {"uid": user["id"]})
    if db.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM traveler_identity WHERE traveler_id=:uid AND provider=:p)"
        ),
        {"uid": user["id"], "p": provider},
    ):
        raise HTTPException(409, "Provider already linked")
    try:
        db.execute(
            text("INSERT INTO traveler_identity VALUES (:p,:s,:u)"),
            {"p": provider, "s": claims["sub"], "u": user["id"]},
        )
        db.commit()
    except IntegrityError:
        raise HTTPException(409, "Identity already linked") from None
    return {"status": "linked"}


@router.post("/social/{provider}/unlink", status_code=204, dependencies=rate_limited)
def social_unlink(provider: Provider, user: AuthenticatedTraveler, db: DatabaseSession):
    if not user["recent_login"]:
        raise HTTPException(403, "Sign in again to disconnect an account")
    # Keep an independent credential even if email delivery is unavailable.
    params = {"uid": user["id"], "provider": provider}
    # Device verification is a second factor, not a replacement primary login.
    can_sign_in = db.scalar(
        text("""SELECT password_hash IS NOT NULL OR
        EXISTS (SELECT 1 FROM traveler_identity WHERE traveler_id=:uid AND provider<>:provider)
        FROM traveler WHERE id=:uid FOR UPDATE"""),
        params,
    )
    if not can_sign_in:
        raise HTTPException(409, "Set a password or link another sign-in provider first")
    db.execute(
        text("DELETE FROM traveler_identity WHERE traveler_id=:uid AND provider=:provider"), params
    )
    db.commit()
