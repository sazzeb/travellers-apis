import secrets

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text

from travel.core.dependencies import DatabaseSession
from .email_delivery import send_proof
from .sessions import digest, session_status
from .schemas import AuthIntent, Email, EmailCode, Password, Profile, Proof, Signup
from .sessions import AuthenticatedTraveler, create_challenge, consume_challenge, create_account, issue_session, rate_limited, throttle

def no_cache(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/v1/auth", tags=["Traveler accounts"], dependencies=[Depends(no_cache)])
hasher = PasswordHasher()
dummy_hash = hasher.hash(secrets.token_urlsafe())

def email_proof(db, email, purpose, **details):
    address = str(email).lower()
    throttle(db, "mail:" + address, 5)
    challenge_id = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(100_000_000):08d}"
    token = create_challenge(db, purpose, {"email": address, **details}, token=f"{challenge_id}:{code}")
    send_proof(address, code, purpose, challenge_id)
    expires_at = db.scalar(text("""UPDATE traveler_challenge
        SET expires_at = clock_timestamp() + interval '10 minutes'
        WHERE digest = :digest RETURNING expires_at"""), {"digest": digest(token)})
    db.commit()
    verify_path = "/email/verify" if purpose == "email" else "/password/verify"
    return {"status": "check_email", "challenge_id": challenge_id, "expires_at": expires_at,
            "verify_path": router.prefix + verify_path}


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
    return email_proof(db, body.email, "signup", name=body.display_name,
                       password=hasher.hash(body.password.get_secret_value()))

@router.post("/email/verify", dependencies=rate_limited)
def verify_email(body: EmailCode | Proof, db: DatabaseSession):
    payload = verify_email_proof(db, "email", body)
    intent = payload.get("intent", "auto")
    uid = None if intent == "signin" else create_account(db, payload)
    if not uid:
        if intent == "signup":
            raise HTTPException(409, "Account already exists; please sign in")
        uid = db.scalar(text("SELECT id FROM traveler WHERE email=:email"), {"email": payload["email"]})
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
    row = db.execute(text("SELECT id,password_hash FROM traveler WHERE email=:email"),
                     {"email": email}).first()
    try:
        hasher.verify(row.password_hash if row and row.password_hash else dummy_hash, body.password.get_secret_value())
    except VerifyMismatchError:
        raise HTTPException(401, "Invalid credentials") from None
    if not row or not row.password_hash:
        raise HTTPException(401, "Invalid credentials")
    return issue_session(db, row.id)


@router.get("/me")
def me(user: AuthenticatedTraveler, db: DatabaseSession):
    linked = db.scalar(text("SELECT EXISTS (SELECT 1 FROM traveler_identity WHERE traveler_id=:uid AND provider='google')"), {"uid": user["id"]})
    return {"google_linked": linked, **{k: user[k] for k in ("id", "email", "display_name")}}


@router.patch("/me")
def profile(body: Profile, user: AuthenticatedTraveler, db: DatabaseSession):
    db.execute(text("UPDATE traveler SET display_name=:name WHERE id=:id"),
               {"name": body.display_name, "id": user["id"]})
    db.commit()
    return {**me(user, db), "display_name": body.display_name}


@router.post("/logout", status_code=204)
def logout(user: AuthenticatedTraveler, db: DatabaseSession):
    db.execute(text("DELETE FROM traveler_session WHERE digest=:key"), {"key": user["digest"]})
    db.commit()


@router.post("/logout-all", status_code=204)
def logout_all(user: AuthenticatedTraveler, db: DatabaseSession):
    db.execute(text("DELETE FROM traveler_session WHERE traveler_id=:uid"), {"uid": user["id"]})
    db.commit()


@router.get("/session/status")
def status(user: dict = Depends(session_status)):
    return user
