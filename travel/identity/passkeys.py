import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from webauthn import (generate_authentication_options, generate_registration_options, options_to_json,
                      verify_authentication_response, verify_registration_response)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, ResidentKeyRequirement,
                                     UserVerificationRequirement, PublicKeyCredentialDescriptor)

from travel.core.dependencies import DatabaseSession
from .sessions import AuthenticatedTraveler, create_challenge, consume_challenge, issue_session, rate_limited
from travel.core.settings import settings

router = APIRouter(prefix="/passkeys", dependencies=rate_limited)


class Ceremony(BaseModel):
    token: str = Field(max_length=128)
    credential: dict


def begin(db, options, purpose, **context):
    token = create_challenge(db, purpose, {"challenge": bytes_to_base64url(options.challenge), **context})
    db.commit()
    return {"token": token, "publicKey": json.loads(options_to_json(options))}


@router.post("/register/start")
def enroll(user: AuthenticatedTraveler, db: DatabaseSession):
    if not user["recent_login"]:
        raise HTTPException(403, "Sign in again to register a passkey")
    credentials = db.scalars(text("SELECT credential_id FROM traveler_passkey WHERE traveler_id=:uid"),
                             {"uid": user["id"]})
    options = generate_registration_options(rp_id=settings.passkey_rp_id, rp_name="Travel Wise",
        user_id=user["id"].bytes, user_name=user["email"],
        exclude_credentials=[PublicKeyCredentialDescriptor(id=bytes(c)) for c in credentials],
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED))
    return begin(db, options, "passkey-register", uid=str(user["id"]), session=bytes(user["digest"]).hex())


@router.post("/register/finish")
def enrolled(body: Ceremony, user: AuthenticatedTraveler, db: DatabaseSession):
    pending = consume_challenge(db, "passkey-register", body.token)
    if not user["recent_login"] or pending["uid"] != str(user["id"]) or pending.get("session") != bytes(user["digest"]).hex():
        raise HTTPException(403, "Account mismatch")
    try:
        key = verify_registration_response(credential=body.credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]), expected_origin=settings.passkey_origins,
            expected_rp_id=settings.passkey_rp_id, require_user_verification=True)
    except (WebAuthnException, ValueError, TypeError, KeyError):
        raise HTTPException(400, "Invalid passkey registration") from None
    try:
        db.execute(text("INSERT INTO traveler_passkey VALUES (:id,:uid,:key,:counter)"),
                   {"id": key.credential_id,"uid": user["id"],"key":key.credential_public_key,"counter":key.sign_count})
        db.commit()
    except IntegrityError:
        raise HTTPException(409, "Passkey already registered") from None
    return {"status": "registered"}


@router.post("/login/start")
def login(db: DatabaseSession):
    options = generate_authentication_options(rp_id=settings.passkey_rp_id,
        user_verification=UserVerificationRequirement.REQUIRED)
    return begin(db, options, "passkey-login")


@router.post("/login/finish")
def authenticated(body: Ceremony, db: DatabaseSession):
    pending = consume_challenge(db, "passkey-login", body.token)
    try:
        cred_id = base64url_to_bytes(body.credential["rawId"])
        key = db.execute(text("SELECT * FROM traveler_passkey WHERE credential_id=:id FOR UPDATE"),
                         {"id": cred_id}).mappings().first()
        if not key:
            raise HTTPException(401, "Unknown passkey")
        assertion = verify_authentication_response(credential=body.credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]), expected_origin=settings.passkey_origins,
            expected_rp_id=settings.passkey_rp_id, credential_public_key=bytes(key["public_key"]),
            credential_current_sign_count=key["counter"], require_user_verification=True)
        handle = body.credential["response"].get("userHandle")
        if handle and base64url_to_bytes(handle) != key["traveler_id"].bytes:
            raise HTTPException(401, "Account mismatch")
    except (WebAuthnException, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(401, "Invalid passkey assertion") from None
    db.execute(text("UPDATE traveler_passkey SET counter=:counter WHERE credential_id=:id"),
               {"counter":assertion.new_sign_count,"id":cred_id})
    return issue_session(db, key["traveler_id"])
