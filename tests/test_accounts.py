"""Set TRAVEL_TEST_ACCOUNTS=1 against a migrated PostgreSQL database to run."""

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from travel.core.settings import settings
from travel.db import engine, session
from travel.identity import accounts, social
from travel.main import app


@pytest.fixture
def account_client(monkeypatch):
    if os.getenv("TRAVEL_TEST_ACCOUNTS") != "1":
        pytest.skip("requires a migrated PostgreSQL database")
    messages = {}
    monkeypatch.setattr(
        accounts,
        "send_proof",
        lambda address, token, purpose, challenge_id: messages.update({address: token}),
    )
    with engine.connect() as connection:
        transaction = connection.begin()

        def scoped():
            with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
                yield db

        app.dependency_overrides[session] = scoped
        try:
            yield TestClient(app), messages
        finally:
            app.dependency_overrides.pop(session)
            transaction.rollback()


def test_profile_requires_authentication():
    client = TestClient(app)
    assert client.get("/api/v1/auth/profile").status_code == 401
    assert (
        client.patch("/api/v1/auth/profile", json={"display_name": "Traveler"}).status_code == 401
    )


def test_private_support_conversation(account_client):
    from travel.support import Reply, append_reply

    client, mailbox = account_client
    path = "/api/v1/trips/support"

    def signin():
        address = f"{uuid4().hex}@example.org"
        start = client.post("/api/v1/auth/email/start", json={"email": address}).json()
        proof = {"challenge_id": start["challenge_id"], "code": mailbox[address]}
        login = client.post(start["verify_path"], json=proof).json()
        return {"Authorization": "Bearer " + login["access_token"]}

    owner, other = signin(), signin()
    request_id = str(uuid4())
    data = dict(
        topic="payments",
        subject="  Wallet balance  ",
        body="My deposit is pending.",
        message_id=request_id,
    )
    assert client.get(path).status_code == 401
    assert client.post(path, json=data).status_code == 401
    for invalid in (
        {"body": " "},
        {"body": "x" * 2001},
        {"author": "support"},
        {"topic": "unknown"},
    ):
        response = client.post(path, headers=owner, json=data | invalid)
        assert response.status_code == 422 and data["body"] not in response.text
    first = client.post(path, headers=owner, json=data).json()
    assert first["status"] == "open" and first["subject"] == "Wallet balance"
    assert client.post(path, headers=owner, json=data).json() == first
    assert client.post(path, headers=other, json=data).status_code == 409
    assert client.get(path, headers=other).json()["requests"] == []
    reply = dict(request_id=request_id, body="I checked again.", message_id=str(uuid4()))
    assert client.post(path + "/reply", headers=other, json=reply).status_code == 404
    close = {"request_id": request_id}
    assert client.post(path + "/resolve", headers=other, json=close).status_code == 404
    uid = client.get("/api/v1/auth/profile", headers=owner).json()["id"]
    for db in app.dependency_overrides[session]():
        append_reply(
            db,
            Reply(request_id=request_id, body="Check the order status.", message_id=uuid4()),
            owner=uid,
            author="support",
        )
    response = client.get(path, headers=owner)
    assert "no-store" in response.headers["cache-control"]
    (answered,) = response.json()["requests"]
    assert answered["status"] == "answered" and answered["messages"][-1]["author"] == "support"
    for _ in range(2):
        result = client.post(path + "/reply", headers=owner, json=reply).json()
        assert result["status"] == "open" and len(result["messages"]) == 3
    assert client.post(path + "/resolve", headers=owner, json=close).json()["status"] == "resolved"
    assert (
        client.post(
            path + "/reply", headers=owner, json=reply | {"message_id": str(uuid4())}
        ).status_code
        == 409
    )

    # Seed older conversations without tripping the per-account submission limit.
    from sqlalchemy import text

    for db in app.dependency_overrides[session]():
        db.execute(
            text("""INSERT INTO support_request(id,traveler_id,topic,subject,messages,created_at)
            SELECT gen_random_uuid(),traveler_id,topic,subject,messages,created_at - n * interval '1 day'
            FROM support_request CROSS JOIN generate_series(1, 11) AS n WHERE id=:id"""),
            {"id": request_id},
        )
        db.commit()
    page = client.get(path, headers=owner).json()
    assert len(page["requests"]) == 10 and page["requests"][0]["id"] == request_id
    assert page["next"] == page["requests"][-1]["id"]
    older = client.get(path, headers=owner, params={"before": page["next"]}).json()
    assert older["next"] is None and len(older["requests"]) == 2
    assert len({row["id"] for row in page["requests"] + older["requests"]}) == 12
    assert client.get(path, headers=other, params={"before": page["next"]}).json()["requests"] == []


def test_traveler_lifecycle(account_client):
    client, mailbox = account_client
    prefix = "/api/v1/auth"
    address = f"{uuid4().hex}@example.org"
    credentials = {"email": address, "password": "long sample password"}
    start = client.post(prefix + "/password/signup", json={**credentials, "display_name": "Ada"})
    assert start.status_code == 202
    assert len(mailbox[address]) == 8 and mailbox[address].isascii() and mailbox[address].isdigit()
    assert client.post(prefix + "/password/login", json=credentials).status_code == 401
    proof = {"challenge_id": start.json()["challenge_id"], "code": mailbox[address]}
    assert client.post(prefix + "/password/verify", json=proof).status_code == 200
    assert client.post(prefix + "/password/verify", json=proof).status_code == 401
    login = client.post(prefix + "/password/login", json=credentials)
    assert (
        client.post(prefix + "/email/start?intent=signup", json={"email": address}).status_code
        == 409
    )
    assert (
        client.post(
            prefix + "/password/signup", json={**credentials, "display_name": "Ada"}
        ).status_code
        == 409
    )
    otp = client.post(prefix + "/email/start?intent=signin", json={"email": address}).json()
    assert (
        client.post(
            otp["verify_path"], json={"challenge_id": otp["challenge_id"], "code": mailbox[address]}
        ).status_code
        == 200
    )
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    assert client.get(prefix + "/profile", headers=headers).json()["email"] == address
    assert client.post(prefix + "/passkeys/register/start", headers=headers).status_code == 403
    assert client.post(prefix + "/passkeys/confirmation", headers=headers).status_code == 409
    for path in ("register", "enable"):
        wrong = client.post(
            prefix + f"/passkeys/{path}/start", headers=headers, json={"password": "incorrect"}
        )
        assert wrong.status_code == 400 and "publicKey" not in wrong.json()
    setup = client.post(
        prefix + "/passkeys/register/start",
        headers=headers,
        json={"password": credentials["password"]},
    )
    assert setup.json()["publicKey"]["rp"]["id"]
    assert client.post(prefix + "/passkeys/register/start").status_code == 401
    assert client.post(prefix + "/logout", headers=headers).status_code == 204
    assert client.get(prefix + "/profile", headers=headers).status_code == 401
    address = f"{uuid4().hex}@example.org"
    start = client.post(prefix + "/email/start", json={"email": address})
    assert start.status_code == 202
    login = client.post(
        prefix + "/email/verify",
        json={"challenge_id": start.json()["challenge_id"], "code": mailbox[address]},
    )
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    result = client.patch(prefix + "/profile", headers=headers, json={"display_name": "Traveler"})
    assert result.json()["display_name"] == "Traveler"
    assert client.get(prefix + "/profile", headers=headers).json()["display_name"] == "Traveler"


@pytest.mark.parametrize(
    "provider,issuer",
    [("google", "https://accounts.google.com"), ("apple", "https://appleid.apple.com")],
)
def test_social_login(account_client, monkeypatch, provider, issuer):
    from time import time
    from types import SimpleNamespace

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    client, _ = account_client
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(settings, provider + "_client_ids", ["travel-test"])
    keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda token: SimpleNamespace(key=private_key.public_key())
    )
    monkeypatch.setattr(social, "key_client", lambda url: keys)
    prefix = "/api/v1/auth/social/" + provider
    challenge = client.post(prefix + "/start").json()
    claims = {
        "iss": issuer,
        "aud": "travel-test",
        "sub": uuid4().hex,
        "iat": int(time()),
        "exp": int(time()) + 90,
        "nonce": challenge["provider_nonce"],
        "email": f"{uuid4().hex}@example.org",
        "email_verified": True,
    }
    proof = {
        "nonce": challenge["nonce"],
        "id_token": jwt.encode(claims, private_key, algorithm="RS256"),
    }
    assert client.post(prefix + "/verify", json=proof).status_code == 200
    assert client.post(prefix + "/verify", json=proof).status_code == 401
    password = {
        "email": f"{uuid4().hex}@example.org",
        "password": "long sample password",
        "display_name": "Ada",
    }
    client, mailbox = account_client
    start = client.post("/api/v1/auth/password/signup", json=password).json()
    assert (
        client.post(
            start["verify_path"],
            json={"challenge_id": start["challenge_id"], "code": mailbox[password["email"]]},
        ).status_code
        == 200
    )
    claims.update(email=password["email"], sub=uuid4().hex)
    for intent, expected in [("signup", 409), ("signin", 409), ("auto", 409)]:
        challenge = client.post(prefix + "/start", params={"intent": intent}).json()
        claims["nonce"] = challenge["provider_nonce"]
        proof = {
            "nonce": challenge["nonce"],
            "id_token": jwt.encode(claims, private_key, algorithm="RS256"),
        }
        assert client.post(prefix + "/verify", json=proof).status_code == expected
    login = client.post("/api/v1/auth/password/login", json=password).json()
    headers = {"Authorization": "Bearer " + login["access_token"]}
    for action in ("link", "verify"):
        challenge = client.post(prefix + "/start").json()
        claims["nonce"] = challenge["provider_nonce"]
        proof = {
            "nonce": challenge["nonce"],
            "id_token": jwt.encode(claims, private_key, algorithm="RS256"),
        }
        assert (
            client.post(
                prefix + "/" + action, json=proof, headers=headers if action == "link" else {}
            ).status_code
            == 200
        )
    assert client.get("/api/v1/auth/profile", headers=headers).json()[provider + "_linked"]
    assert client.post(prefix + "/unlink", headers=headers).status_code == 204
    assert not client.get("/api/v1/auth/profile", headers=headers).json()[provider + "_linked"]


def test_both_logins_return_the_same_email_account(account_client, monkeypatch):
    client, mailbox = account_client
    email = f"{uuid4().hex}@example.org"
    auth = "/api/v1/auth"
    start = client.post(auth + "/email/start?intent=signup", json={"email": email}).json()
    session = client.post(
        start["verify_path"], json={"challenge_id": start["challenge_id"], "code": mailbox[email]}
    ).json()
    headers = {"Authorization": "Bearer " + session["access_token"]}
    original = client.get(auth + "/profile", headers=headers).json()
    proof = {"nonce": "test", "id_token": "test"}
    for provider in ("google", "apple"):
        path = auth + "/social/" + provider
        claims = dict(sub=uuid4().hex, email="other@example.org", email_verified=True)
        monkeypatch.setattr(social, "provider_claims", lambda *_: (claims, "signin"))
        assert client.post(path + "/link", json=proof, headers=headers).status_code == 403
        claims.update(email=email, email_verified=False)
        assert client.post(path + "/link", json=proof, headers=headers).status_code == 403
        claims.update(email_verified=True)
        assert client.post(path + "/link", json=proof, headers=headers).status_code == 200
        login = client.post(path + "/verify", json=proof).json()
        linked = client.get(
            auth + "/profile", headers={"Authorization": "Bearer " + login["access_token"]}
        ).json()
        assert linked["id"] == original["id"] and linked["email"] == email
        claims.update(sub=uuid4().hex)
        assert client.post(path + "/link", json=proof, headers=headers).status_code == 409
    profile = client.get(auth + "/profile", headers=headers).json()
    assert profile["google_linked"] and profile["apple_linked"]


def test_device_second_factor(account_client):
    import base64
    import hashlib
    import json

    import cbor2
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    client, mailbox = account_client
    prefix = "/api/v1/auth"
    address = f"{uuid4().hex}@example.org"
    start = client.post(prefix + "/email/start", json={"email": address})
    token = client.post(
        prefix + "/email/verify",
        json={"challenge_id": start.json()["challenge_id"], "code": mailbox[address]},
    ).json()["access_token"]
    headers = {"Authorization": "Bearer " + token}
    setup = client.post(prefix + "/passkeys/confirmation", headers=headers).json()
    confirmation = {"email_code": {"challenge_id": setup["challenge_id"], "code": mailbox[address]}}
    assert client.post(prefix + "/email/verify", json=confirmation["email_code"]).status_code == 401
    begin = client.post(
        prefix + "/passkeys/register/start", headers=headers, json=confirmation
    ).json()
    assert (
        client.post(
            prefix + "/passkeys/register/start", headers=headers, json=confirmation
        ).status_code
        == 401
    )
    origin = settings.passkey_origins[0]
    rp_hash = hashlib.sha256(begin["publicKey"]["rp"]["id"].encode()).digest()
    private = ec.generate_private_key(ec.SECP256R1())
    point = private.public_key().public_numbers()
    cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32), -3: point.y.to_bytes(32)})
    credential_id = uuid4().bytes

    def encode(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    def client_data(kind, start):
        return json.dumps(
            {"type": kind, "challenge": start["publicKey"]["challenge"], "origin": origin}
        ).encode()

    auth_data = (
        rp_hash
        + bytes([0x45])
        + bytes(4 + 16)
        + len(credential_id).to_bytes(2)
        + credential_id
        + cose
    )
    attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
    credential = {"id": encode(credential_id), "rawId": encode(credential_id), "type": "public-key"}
    response = {
        "attestationObject": encode(attestation),
        "clientDataJSON": encode(client_data("webauthn.create", begin)),
    }
    assert begin["publicKey"]["authenticatorSelection"]["authenticatorAttachment"] == "platform"
    enrollment = client.post(
        prefix + "/passkeys/register/finish",
        headers=headers,
        json={"token": begin["token"], "credential": {**credential, "response": response}},
    ).json()
    assert enrollment["status"] == "enabled"
    assert client.post(prefix + "/passkeys/login/start").status_code == 422

    def primary():
        first = client.post(prefix + "/email/start", json={"email": address}).json()
        result = client.post(
            prefix + "/email/verify",
            json={"challenge_id": first["challenge_id"], "code": mailbox[address]},
        ).json()
        assert result["status"] == "verification_required" and "access_token" not in result
        return result["verification_token"]

    ticket = primary()
    begin = client.post(prefix + "/passkeys/login/start", json={"token": ticket}).json()
    assert begin["publicKey"]["allowCredentials"][0]["id"] == credential["id"]
    assert begin["publicKey"]["userVerification"] == "required"
    data = client_data("webauthn.get", begin)
    auth_data = rp_hash + bytes([5]) + (1).to_bytes(4)
    signature = private.sign(auth_data + hashlib.sha256(data).digest(), ec.ECDSA(hashes.SHA256()))
    response = {
        "authenticatorData": encode(auth_data),
        "clientDataJSON": encode(data),
        "signature": encode(signature),
    }
    proof = {"token": ticket, "credential": {**credential, "response": response}}
    another = primary()
    assert (
        client.post(prefix + "/passkeys/login/finish", json=proof | {"token": another}).status_code
        == 401
    )
    assert client.post(prefix + "/passkeys/login/finish", json=proof).json()["access_token"]
    assert client.post(prefix + "/passkeys/login/finish", json=proof).status_code == 401
    recovery = {"token": another, "code": enrollment["recovery_code"]}
    assert (
        client.post(prefix + "/passkeys/recover", json=recovery | {"code": "invalid"}).status_code
        == 400
    )
    assert client.post(prefix + "/passkeys/recover", json=recovery).json()["access_token"]
    assert client.post(prefix + "/passkeys/recover", json=recovery).status_code == 401
    assert client.get(prefix + "/profile", headers=headers).status_code == 401


@pytest.mark.parametrize("seconds_remaining,expected", [(480, 200), (1, 200), (0, 401), (-1, 401)])
def test_email_code_deadline(account_client, seconds_remaining, expected):
    from datetime import datetime, timezone

    from sqlalchemy import text

    from travel.identity.sessions import digest

    client, mailbox = account_client
    address = f"{uuid4().hex}@example.org"
    start = client.post("/api/v1/auth/email/start", json={"email": address}).json()
    remaining = datetime.fromisoformat(start["expires_at"]) - datetime.now(timezone.utc)
    assert 595 < remaining.total_seconds() <= 601
    proof = {"challenge_id": start["challenge_id"], "code": mailbox[address]}
    assert client.post("/api/v1/auth/password/verify", json=proof).status_code == 401
    from contextlib import contextmanager

    with contextmanager(app.dependency_overrides[session])() as db:
        db.execute(
            text("""UPDATE traveler_challenge SET expires_at =
            clock_timestamp() + :seconds * interval '1 second' WHERE digest=:digest"""),
            {
                "seconds": seconds_remaining,
                "digest": digest(f"{proof['challenge_id']}:{proof['code']}"),
            },
        )
        db.commit()
    assert client.post(start["verify_path"], json=proof).status_code == expected


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "search/options"),
        ("GET", "search/locations?country=US"),
        ("POST", "search"),
        ("POST", "search/rooms"),
        ("POST", "search/activities"),
        ("POST", "overview"),
    ],
)
def test_planning_requires_traveler(method, path):
    response = TestClient(app).request(method, "/api/v1/trips/" + path)
    assert response.status_code == 401
    assert "no-store" in response.headers["cache-control"]


def test_invalid_signup_does_not_echo_secrets():
    response = TestClient(app).post("/api/v1/auth/password/signup", json={"password": "shortvalue"})
    assert response.status_code == 422
    assert "shortvalue" not in response.text


def test_session_deadlines_and_logout_all(account_client):
    from sqlalchemy import text

    from travel.identity.sessions import digest

    client, mailbox = account_client

    def login(address):
        start = client.post("/api/v1/auth/email/start", json={"email": address}).json()
        proof = {"challenge_id": start["challenge_id"], "code": mailbox[address]}
        token = client.post(start["verify_path"], json=proof).json()["access_token"]
        return {"Authorization": "Bearer " + token}

    email = f"{uuid4().hex}@example.org"
    first, second = login(email), login(email)
    other = login(f"{uuid4().hex}@example.org")
    for field in ("last_seen_at", "expires_at"):
        stale = login(email)
        db_session = app.dependency_overrides[session]()
        db = next(db_session)
        db.execute(
            text(
                f"UPDATE traveler_session SET {field}=now()-interval '31 minutes' WHERE digest=:key"
            ),
            {"key": digest(stale["Authorization"].split()[1])},
        )
        db.commit()
        db_session.close()
        assert client.get("/api/v1/auth/profile", headers=stale).status_code == 401
        assert client.get("/api/v1/trips/search/options", headers=stale).status_code == 401
    assert client.get("/api/v1/trips/search/options", headers=first).status_code == 200
    assert client.post("/api/v1/auth/logout-all", headers=second).status_code == 204
    for expired in (first, second):
        assert client.get("/api/v1/auth/profile", headers=expired).status_code == 401
    assert client.get("/api/v1/auth/profile", headers=other).status_code == 200


def test_passive_session_check_does_not_extend_idle_timeout(account_client):
    from contextlib import contextmanager

    from sqlalchemy import text

    from travel.identity.sessions import digest

    client, mailbox = account_client
    address = f"{uuid4().hex}@example.org"
    challenge = client.post("/api/v1/auth/email/start", json={"email": address}).json()
    token = client.post(
        challenge["verify_path"],
        json={"challenge_id": challenge["challenge_id"], "code": mailbox[address]},
    ).json()["access_token"]
    headers = {"Authorization": "Bearer " + token}
    with contextmanager(app.dependency_overrides[session])() as db:
        before = db.scalar(
            text("""UPDATE traveler_session SET last_seen_at=now()-interval '26 minutes',
            expires_at=now()+interval '23 hours' WHERE digest=:key RETURNING last_seen_at"""),
            {"key": digest(token)},
        )
        db.commit()
    result = client.get("/api/v1/auth/session/status", headers=headers)
    assert result.status_code == 200
    assert set(result.json()) == {"id", "email", "display_name"}
    with contextmanager(app.dependency_overrides[session])() as db:
        assert (
            db.scalar(
                text("SELECT last_seen_at FROM traveler_session WHERE digest=:key"),
                {"key": digest(token)},
            )
            == before
        )
    assert client.post("/api/v1/auth/passkeys/register/start", headers=headers).status_code == 403
    challenge = client.post("/api/v1/auth/passkeys/confirmation", headers=headers).json()
    proof = {"email_code": {"challenge_id": challenge["challenge_id"], "code": mailbox[address]}}
    assert (
        client.post("/api/v1/auth/passkeys/register/start", headers=headers, json=proof).status_code
        == 200
    )


def test_setup_accepts_current_password_on_older_session(account_client):
    from contextlib import contextmanager

    from sqlalchemy import text

    from travel.identity.sessions import digest

    client, mailbox = account_client
    auth = "/api/v1/auth"
    email = f"{uuid4().hex}@example.org"
    start = client.post(auth + "/email/start", json={"email": email}).json()
    token = client.post(
        start["verify_path"], json={"challenge_id": start["challenge_id"], "code": mailbox[email]}
    ).json()["access_token"]
    headers = {"Authorization": "Bearer " + token}
    password = "my current test password"
    assert (
        client.post(
            auth + "/password/change", headers=headers, json={"new_password": password}
        ).status_code
        == 204
    )
    with contextmanager(app.dependency_overrides[session])() as db:
        db.execute(
            text(
                "UPDATE traveler_session SET expires_at=now()+interval '20 hours' WHERE digest=:key"
            ),
            {"key": digest(token)},
        )
        db.commit()
    path = auth + "/passkeys/register/start"
    assert client.post(path, headers=headers, json={}).status_code == 403
    assert client.post(path, headers=headers, json={"password": "incorrect"}).status_code == 400
    result = client.post(path, headers=headers, json={"password": password})
    assert result.json()["publicKey"]["challenge"] and password not in result.text


def test_theme_is_private_and_persists_across_sessions(account_client):
    client, mailbox = account_client
    prefix = "/api/v1/auth"
    profile = prefix + "/profile"
    theme = profile + "/theme"

    def signin(address):
        start = client.post(prefix + "/email/start", json={"email": address}).json()
        proof = {"challenge_id": start["challenge_id"], "code": mailbox[address]}
        login = client.post(start["verify_path"], json=proof).json()
        return {"Authorization": "Bearer " + login["access_token"]}

    address = f"{uuid4().hex}@example.org"
    user = signin(address)
    assert client.patch(theme, json={"dark": True}).status_code == 401
    assert client.patch(theme, headers=user, json={"dark": "false"}).status_code == 422
    assert client.patch(theme, headers=user, json={"dark": True}).status_code == 204
    second = signin(address)
    assert client.get(profile, headers=second).json()["dark_theme"] is True
    other = signin(f"{uuid4().hex}@example.org")
    assert client.get(profile, headers=other).json()["dark_theme"] is None
    assert client.patch(theme, headers=second, json={"dark": False}).status_code == 204
    assert client.get(profile, headers=user).json()["dark_theme"] is False


def test_private_contact_photo_and_password_changes(account_client):
    import base64
    from io import BytesIO

    from PIL import Image

    client, mailbox = account_client
    prefix = "/api/v1/auth"
    email = f"{uuid4().hex}@example.org"

    def signin(address):
        start = client.post(prefix + "/email/start", json={"email": address}).json()
        proof = {"challenge_id": start["challenge_id"], "code": mailbox[address]}
        login = client.post(start["verify_path"], json=proof).json()
        return {"Authorization": "Bearer " + login["access_token"]}

    user = signin(email)
    second = signin(email)
    other = signin(f"{uuid4().hex}@example.org")
    profile = prefix + "/profile"
    change = prefix + "/password/change"
    initial = client.get(profile, headers=user).json()
    assert not initial["has_password"] and not initial["photo_id"]
    assert client.post(change, json={"new_password": "never stored here"}).status_code == 401
    assert client.post(prefix + "/social/google/unlink", headers=user).status_code == 409
    image = BytesIO()
    Image.new("RGB", (400, 250), "red").save(image, format="JPEG", comment=b"private location")
    details = dict(
        display_name="  Test User ",
        phone="+1 (202) 555-0123",
        photo=base64.b64encode(image.getvalue()).decode(),
    )
    assert client.patch(profile, headers=user, json=details | {"phone": "+123"}).status_code == 422
    assert (
        client.patch(profile, headers=user, json=details | {"photo": "not-a-photo"}).status_code
        == 400
    )
    result = client.patch(profile, headers=user, json=details).json()
    assert result["display_name"] == "Test User" and result["phone"] == "+12025550123"
    photo = profile + "/photo/" + result["photo_id"]
    assert client.get(photo, headers=other).status_code == 404
    assert client.get(photo).status_code == 401
    private = client.get(photo, headers=user)
    assert "no-store" in private.headers["cache-control"]
    assert b"private location" not in private.content
    assert Image.open(BytesIO(private.content)).size == (320, 320)
    revised = client.patch(profile, headers=user, json={"display_name": "New"}).json()
    assert revised["phone"] == result["phone"] and revised["photo_id"] == result["photo_id"]
    clear = client.patch(
        profile, headers=user, json=dict(display_name="New", phone=None, photo=None)
    ).json()
    assert clear["phone"] is None and clear["photo_id"] is None
    assert client.get(photo, headers=user).status_code == 404
    first = "first sample password"
    new = "replacement password"
    assert client.post(change, headers=user, json=dict(new_password=first)).status_code == 204
    assert client.get(profile, headers=second).status_code == 401
    assert client.get(profile, headers=user).json()["has_password"]
    assert client.post(change, headers=user, json=dict(new_password=new)).status_code == 400
    assert (
        client.post(
            change, headers=user, json=dict(current_password="wrong", new_password=new)
        ).status_code
        == 400
    )
    assert (
        client.post(
            change, headers=user, json=dict(current_password=first, new_password=first)
        ).status_code
        == 409
    )
    assert (
        client.post(
            change, headers=user, json=dict(current_password=first, new_password=new)
        ).status_code
        == 204
    )
    for password, status in ((first, 401), (new, 200)):
        assert (
            client.post(
                prefix + "/password/login", json=dict(email=email, password=password)
            ).status_code
            == status
        )
