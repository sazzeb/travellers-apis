import secrets
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text

from travel.core.dependencies import DatabaseSession
from travel.core.settings import settings
from travel.identity.profile_photo import clean_photo

from .email_delivery import send_proof
from .schemas import (
    AuthIntent,
    DisplayTheme,
    Email,
    EmailCode,
    Password,
    PasswordChange,
    Profile,
    Proof,
    Signup,
)
from .sessions import (
    AuthenticatedTraveler,
    consume_challenge,
    create_account,
    create_challenge,
    digest,
    issue_session,
    rate_limited,
    revoke_device_logins,
    session_status,
    throttle,
)


def no_cache(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/v1/auth", tags=["Traveler accounts"], dependencies=[Depends(no_cache)]
)
hasher = PasswordHasher()
dummy_hash = hasher.hash(secrets.token_urlsafe())


def email_proof(db, email, purpose, **details):
    address = str(email).lower()
    throttle(db, "mail:" + address, 5)
    challenge_id = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(100_000_000):08d}"
    token = create_challenge(
        db, purpose, {"email": address, **details}, token=f"{challenge_id}:{code}"
    )
    send_proof(address, code, purpose, challenge_id)
    expires_at = db.scalar(
        text("""UPDATE traveler_challenge
        SET expires_at = clock_timestamp() + interval '10 minutes'
        WHERE digest = :digest RETURNING expires_at"""),
        {"digest": digest(token)},
    )
    db.commit()
    if purpose == "device-setup":
        return {"challenge_id": challenge_id}
    verify_path = "/email/verify" if purpose == "email" else "/password/verify"
    return {
        "status": "check_email",
        "challenge_id": challenge_id,
        "expires_at": expires_at,
        "verify_path": router.prefix + verify_path,
    }


def verify_email_proof(db, purpose, proof):
    if isinstance(proof, EmailCode):
        throttle(db, "verify:" + proof.challenge_id, 5)
        return consume_challenge(db, purpose, f"{proof.challenge_id}:{proof.code}")
    # Honor unexpired tokens sent before the switch. Never accept composite proofs here.
    if len(proof.token) != 43 or ":" in proof.token:
        raise HTTPException(401, "Invalid or expired challenge")
    return consume_challenge(db, purpose, proof.token)


@router.post("/email/start", status_code=202, dependencies=rate_limited)
def start_email(body: Email, db: DatabaseSession, intent: AuthIntent = "auto"):
    if intent == "signup":
        reject_existing_email(db, body.email)
    return email_proof(db, body.email, "email", intent=intent)


def reject_existing_email(db, email):
    if db.scalar(text("SELECT id FROM traveler WHERE email=:email"), {"email": str(email).lower()}):
        raise HTTPException(409, "Account already exists; please sign in")


@router.post("/password/signup", status_code=202, dependencies=rate_limited)
def signup(body: Signup, db: DatabaseSession):
    reject_existing_email(db, body.email)
    return email_proof(
        db,
        body.email,
        "signup",
        name=body.display_name,
        password=hasher.hash(body.password.get_secret_value()),
    )


@router.post("/email/verify", dependencies=rate_limited)
def verify_email(body: EmailCode | Proof, db: DatabaseSession):
    payload = verify_email_proof(db, "email", body)
    intent = payload.get("intent", "auto")
    uid = None if intent == "signin" else create_account(db, payload)
    if not uid:
        if intent == "signup":
            raise HTTPException(409, "Account already exists; please sign in")
        uid = db.scalar(
            text("SELECT id FROM traveler WHERE email=:email"), {"email": payload["email"]}
        )
        if not uid:
            raise HTTPException(401, "No account found; please sign up")
    return issue_session(db, uid)


@router.post("/password/verify", dependencies=rate_limited)
def verify_signup(body: EmailCode | Proof, db: DatabaseSession):
    payload = verify_email_proof(db, "signup", body)
    uid = create_account(db, payload)
    db.commit()
    if not uid:
        raise HTTPException(409, "Account exists; sign in with email")
    return {"status": "verified"}


@router.post("/password/login", dependencies=rate_limited)
def password_login(body: Password, db: DatabaseSession):
    email = str(body.email).lower()
    throttle(db, "login:" + email, 12)
    row = db.execute(
        text("SELECT id,password_hash FROM traveler WHERE email=:email FOR UPDATE"),
        {"email": email},
    ).first()
    try:
        hasher.verify(
            row.password_hash if row and row.password_hash else dummy_hash,
            body.password.get_secret_value(),
        )
    except VerifyMismatchError:
        raise HTTPException(401, "Invalid credentials") from None
    if not row or not row.password_hash:
        raise HTTPException(401, "Invalid credentials")
    return issue_session(db, row.id)


@router.post("/password/change", status_code=204)
def change_password(body: PasswordChange, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "password-change:" + str(user["id"]), 6)
    params = {"uid": user["id"], "key": user["digest"]}
    stored = db.scalar(text("SELECT password_hash FROM traveler WHERE id=:uid FOR UPDATE"), params)
    new = body.new_password.get_secret_value()
    if not new.strip():
        raise HTTPException(422, "Choose a non-blank password")
    if stored:
        current = body.current_password.get_secret_value() if body.current_password else ""
        try:
            hasher.verify(stored, current)
        except VerifyMismatchError:
            raise HTTPException(400, "Incorrect current password") from None
        if current == new:
            raise HTTPException(409, "Choose a different password")
    elif not user["recent_login"]:
        raise HTTPException(403, "Sign in again to set a password")
    db.execute(
        text("UPDATE traveler SET password_hash=:password WHERE id=:uid"),
        params | {"password": hasher.hash(new)},
    )
    db.execute(text("DELETE FROM traveler_session WHERE traveler_id=:uid AND digest<>:key"), params)
    db.execute(
        text("""DELETE FROM traveler_challenge WHERE payload->>'uid'=:uid
        AND purpose IN ('device-setup', 'passkey-register', 'device-enable')"""),
        {"uid": str(user["id"])},
    )
    revoke_device_logins(db, user["id"])
    db.commit()


@router.get("/profile")
def get_profile(user: AuthenticatedTraveler, db: DatabaseSession):
    return (
        db.execute(
            text("""SELECT id, email, display_name, contact_phone AS phone, photo_id, dark_theme,
        password_hash IS NOT NULL AS has_password, device_recovery_hash IS NOT NULL AS device_verification,
        CAST(:google AS boolean) AS google_available,
        CAST(:apple AS boolean) AS apple_available,
        EXISTS (SELECT 1 FROM traveler_identity WHERE traveler_id=:uid AND provider='google') AS google_linked,
        EXISTS (SELECT 1 FROM traveler_identity WHERE traveler_id=:uid AND provider='apple') AS apple_linked,
        EXISTS (SELECT 1 FROM traveler_passkey WHERE traveler_id=:uid) AS has_passkey
        FROM traveler WHERE id=:uid"""),
            {
                "uid": user["id"],
                "google": bool(settings.google_client_ids),
                "apple": bool(settings.apple_client_ids),
            },
        )
        .mappings()
        .one()
    )


@router.patch("/profile/theme", status_code=204)
def update_theme(body: DisplayTheme, user: AuthenticatedTraveler, db: DatabaseSession):
    db.execute(
        text("UPDATE traveler SET dark_theme=:dark WHERE id=:uid"),
        {"dark": body.dark, "uid": user["id"]},
    )
    db.commit()


@router.get("/profile/photo/{photo_id}")
def profile_photo(photo_id: UUID, user: AuthenticatedTraveler, db: DatabaseSession):
    photo = db.scalar(
        text("SELECT photo FROM traveler WHERE id=:uid AND photo_id=:photo"),
        {"uid": user["id"], "photo": photo_id},
    )
    if not photo:
        raise HTTPException(404)
    return Response(
        bytes(photo),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.patch("/profile")
def update_profile(body: Profile, user: AuthenticatedTraveler, db: DatabaseSession):
    photo = clean_photo(body.photo) if body.photo else None
    db.execute(
        text("""UPDATE traveler SET display_name=:name,
        contact_phone=CASE WHEN :edit_phone THEN :phone ELSE contact_phone END,
        photo=CASE WHEN :edit_photo THEN :photo ELSE photo END,
        photo_id=CASE WHEN :edit_photo THEN :photo_id ELSE photo_id END
        WHERE id=:id"""),
        {
            "name": body.display_name,
            "id": user["id"],
            "phone": body.phone,
            "edit_phone": "phone" in body.model_fields_set,
            "edit_photo": "photo" in body.model_fields_set,
            "photo": photo,
            "photo_id": uuid4() if photo else None,
        },
    )
    db.commit()
    return get_profile(user, db)


@router.post("/logout", status_code=204)
def logout(user: AuthenticatedTraveler, db: DatabaseSession):
    db.execute(text("DELETE FROM traveler_session WHERE digest=:key"), {"key": user["digest"]})
    db.commit()


@router.post("/logout-all", status_code=204)
def logout_all(user: AuthenticatedTraveler, db: DatabaseSession):
    revoke_device_logins(db, user["id"])
    db.execute(text("DELETE FROM traveler_session WHERE traveler_id=:uid"), {"uid": user["id"]})
    db.commit()


@router.get("/session/status")
def status(user: dict = Depends(session_status)):
    return user
