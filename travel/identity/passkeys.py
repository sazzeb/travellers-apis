"""Device verification: only an authenticated first step can start a sign-in assertion."""

import json
import secrets
from typing import Literal
from uuid import UUID

from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorAttachment,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from travel.core.dependencies import DatabaseSession
from travel.core.settings import settings

from .accounts import email_proof, hasher, verify_email_proof
from .schemas import EmailCode
from .sessions import (
    AuthenticatedTraveler,
    consume_challenge,
    create_challenge,
    digest,
    rate_limited,
    revoke_device_logins,
    throttle,
    verified_session,
)

router = APIRouter(prefix="/passkeys", dependencies=rate_limited)
Management = Literal["enable", "disable", "renew"]


class Ticket(BaseModel):
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class Ceremony(Ticket):
    credential: dict


class Recovery(Ticket):
    code: str = Field(max_length=64)


class SetupConfirmation(BaseModel):
    password: SecretStr | None = Field(None, min_length=1, max_length=256)
    email_code: EmailCode | None = None


@router.post("/confirmation", status_code=202)
def send_setup_code(user: AuthenticatedTraveler, db: DatabaseSession):
    if db.scalar(
        text("SELECT password_hash IS NOT NULL FROM traveler WHERE id=:uid"), {"uid": user["id"]}
    ):
        raise HTTPException(409, "Confirm your password instead")
    return email_proof(
        db, user["email"], "device-setup", uid=str(user["id"]), session=bytes(user["digest"]).hex()
    )


def confirm_setup(db, user, body):
    if not body or not (body.password or body.email_code):
        raise HTTPException(403, "Confirm account ownership")
    throttle(db, "device-setup:" + str(user["id"]), 8)
    if body.email_code:
        proof = verify_email_proof(db, "device-setup", body.email_code)
        if proof["uid"] != str(user["id"]) or proof["session"] != bytes(user["digest"]).hex():
            raise HTTPException(403, "Account mismatch")
    stored = db.scalar(
        text("SELECT password_hash FROM traveler WHERE id=:uid FOR UPDATE"), {"uid": user["id"]}
    )
    if not stored and body.email_code:
        return
    if not stored or not body.password:
        raise HTTPException(403, "Confirm account ownership")
    try:
        hasher.verify(stored, body.password.get_secret_value())
    except VerifyMismatchError:
        raise HTTPException(400, "Incorrect password") from None


def credentials(db, uid):
    rows = db.scalars(
        text("SELECT credential_id FROM traveler_passkey WHERE traveler_id=:uid"), {"uid": uid}
    )
    return [PublicKeyCredentialDescriptor(id=bytes(row)) for row in rows]


def assertion_options(db, uid, challenge=None):
    allowed = credentials(db, uid)
    if not allowed:
        raise HTTPException(409, "Register a device first")
    return generate_authentication_options(
        rp_id=settings.passkey_rp_id,
        allow_credentials=allowed,
        challenge=challenge,
        user_verification=UserVerificationRequirement.REQUIRED,
    )


def begin(db, options, purpose, user):
    token = create_challenge(
        db,
        purpose,
        {
            "challenge": bytes_to_base64url(options.challenge),
            "uid": str(user["id"]),
            "session": bytes(user["digest"]).hex(),
            "confirmed": True,
        },
    )
    db.commit()
    return {"token": token, "publicKey": json.loads(options_to_json(options))}


def management_proof(db, user, purpose, token):
    pending = consume_challenge(db, purpose, token)
    if (
        not pending.get("confirmed")
        or pending["uid"] != str(user["id"])
        or pending["session"] != bytes(user["digest"]).hex()
    ):
        raise HTTPException(403, "Account mismatch")
    return pending


def set_recovery(db, user):
    code = secrets.token_hex(16).upper()
    params = {"uid": user["id"], "hash": digest(code), "session": user["digest"]}
    db.execute(text("UPDATE traveler SET device_recovery_hash=:hash WHERE id=:uid"), params)
    db.execute(
        text("DELETE FROM traveler_session WHERE traveler_id=:uid AND digest<>:session"), params
    )
    revoke_device_logins(db, user["id"])
    db.commit()
    return {
        "status": "enabled",
        "recovery_code": "-".join(code[i : i + 4] for i in range(0, 32, 4)),
    }


def remove_devices(db, uid):
    params = {"uid": uid}
    db.execute(text("UPDATE traveler SET device_recovery_hash=NULL WHERE id=:uid"), params)
    db.execute(text("DELETE FROM traveler_passkey WHERE traveler_id=:uid"), params)
    revoke_device_logins(db, uid)


@router.post("/register/start")
def enroll(user: AuthenticatedTraveler, db: DatabaseSession, body: SetupConfirmation | None = None):
    confirm_setup(db, user, body)
    options = generate_registration_options(
        rp_id=settings.passkey_rp_id,
        rp_name="TravelWise",
        user_id=user["id"].bytes,
        user_name=user["email"],
        exclude_credentials=credentials(db, user["id"]),
        authenticator_selection=AuthenticatorSelectionCriteria(
            authenticator_attachment=AuthenticatorAttachment.PLATFORM,
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    return begin(db, options, "passkey-register", user)


@router.post("/register/finish")
def enrolled(body: Ceremony, user: AuthenticatedTraveler, db: DatabaseSession):
    pending = management_proof(db, user, "passkey-register", body.token)
    try:
        key = verify_registration_response(
            credential=body.credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_origin=settings.passkey_origins,
            expected_rp_id=settings.passkey_rp_id,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError, KeyError):
        raise HTTPException(400, "Invalid passkey registration") from None
    try:
        db.execute(
            text("INSERT INTO traveler_passkey VALUES (:id,:uid,:key,:counter)"),
            {
                "id": key.credential_id,
                "uid": user["id"],
                "key": key.credential_public_key,
                "counter": key.sign_count,
            },
        )
        return set_recovery(db, user)
    except IntegrityError:
        raise HTTPException(409, "Passkey already registered") from None


def verify_device(db, pending, credential):
    uid = UUID(pending["uid"])
    try:
        cred_id = base64url_to_bytes(credential["rawId"])
        key = (
            db.execute(
                text("""SELECT * FROM traveler_passkey
            WHERE credential_id=:id AND traveler_id=:uid FOR UPDATE"""),
                {"id": cred_id, "uid": uid},
            )
            .mappings()
            .first()
        )
        if not key:
            raise HTTPException(401, "Unknown passkey")
        assertion = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_origin=settings.passkey_origins,
            expected_rp_id=settings.passkey_rp_id,
            credential_public_key=bytes(key["public_key"]),
            credential_current_sign_count=key["counter"],
            require_user_verification=True,
        )
        handle = credential["response"].get("userHandle")
        if handle and base64url_to_bytes(handle) != uid.bytes:
            raise HTTPException(401, "Account mismatch")
    except (WebAuthnException, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(401, "Invalid passkey assertion") from None
    db.execute(
        text("UPDATE traveler_passkey SET counter=:counter WHERE credential_id=:id"),
        {"counter": assertion.new_sign_count, "id": cred_id},
    )
    return uid


@router.post("/login/start")
def login(body: Ticket, db: DatabaseSession):
    # A cancelled native prompt can be retried within the same five-minute window.
    pending = db.scalar(
        text("""SELECT payload FROM traveler_challenge WHERE digest=:key
        AND purpose='device-login' AND expires_at>clock_timestamp()"""),
        {"key": digest(body.token)},
    )
    if not pending:
        raise HTTPException(401)
    options = assertion_options(db, UUID(pending["uid"]), base64url_to_bytes(pending["challenge"]))
    return {"publicKey": json.loads(options_to_json(options))}


@router.post("/login/finish")
def authenticated(body: Ceremony, db: DatabaseSession):
    pending = consume_challenge(db, "device-login", body.token)
    return verified_session(db, verify_device(db, pending, body.credential))


@router.post("/recover")
def recover(body: Recovery, db: DatabaseSession):
    throttle(db, "device-recover:" + body.token, 5)
    pending = consume_challenge(db, "device-login", body.token)
    uid = UUID(pending["uid"])
    stored = db.scalar(
        text("SELECT device_recovery_hash FROM traveler WHERE id=:uid FOR UPDATE"), {"uid": uid}
    )
    code = body.code.strip().replace("-", "").upper()
    if not stored or not secrets.compare_digest(bytes(stored), digest(code)):
        raise HTTPException(400, "Invalid recovery code")
    remove_devices(db, uid)
    db.execute(text("DELETE FROM traveler_session WHERE traveler_id=:uid"), {"uid": uid})
    return verified_session(db, uid)


@router.post("/{operation}/start")
def manage_start(
    operation: Management,
    user: AuthenticatedTraveler,
    db: DatabaseSession,
    body: SetupConfirmation | None = None,
):
    if operation == "enable":
        confirm_setup(db, user, body)
    return begin(db, assertion_options(db, user["id"]), "device-" + operation, user)


@router.post("/{operation}/finish")
def manage_finish(
    operation: Management, body: Ceremony, user: AuthenticatedTraveler, db: DatabaseSession
):
    pending = management_proof(db, user, "device-" + operation, body.token)
    uid = verify_device(db, pending, body.credential)
    if operation == "disable":
        remove_devices(db, uid)
        db.commit()
        return {"status": "disabled"}
    return set_recovery(db, user)
