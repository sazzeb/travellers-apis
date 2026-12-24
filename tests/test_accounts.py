"""Set TRAVEL_TEST_ACCOUNTS=1 against a migrated PostgreSQL database to run."""
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from travel.identity import accounts, social
from travel.core.settings import settings
from travel.db import engine, session
from travel.main import app


@pytest.fixture
def account_client(monkeypatch):
    if os.getenv("TRAVEL_TEST_ACCOUNTS") != "1":
        pytest.skip("requires a migrated PostgreSQL database")
    messages = {}
    monkeypatch.setattr(accounts, "send_proof", lambda address, token, purpose, challenge_id: messages.update({address: token}))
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
    assert client.post(prefix + "/email/start?intent=signup", json={"email": address}).status_code == 409
    assert client.post(prefix + "/password/signup", json={**credentials, "display_name": "Ada"}).status_code == 409
    otp = client.post(prefix + "/email/start?intent=signin", json={"email": address}).json()
    assert client.post(otp["verify_path"], json={"challenge_id": otp["challenge_id"], "code": mailbox[address]}).status_code == 200
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    assert client.get(prefix + "/me", headers=headers).json()["email"] == address
    assert client.post(prefix + "/passkeys/register/start", headers=headers).json()["publicKey"]["rp"]["id"]
    assert client.post(prefix + "/passkeys/register/start").status_code == 401
    assert client.post(prefix + "/logout", headers=headers).status_code == 204
    assert client.get(prefix + "/me", headers=headers).status_code == 401
    address = f"{uuid4().hex}@example.org"
    start = client.post(prefix + "/email/start", json={"email": address})
    assert start.status_code == 202
    login = client.post(prefix + "/email/verify", json={"challenge_id": start.json()["challenge_id"], "code": mailbox[address]})
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    result = client.patch(prefix + "/me", headers=headers, json={"display_name": "Traveler"})
    assert result.json()["display_name"] == "Traveler"


@pytest.mark.parametrize("provider,issuer", [
    ("google", "https://accounts.google.com"), ("apple", "https://appleid.apple.com")])
def test_social_login(account_client, monkeypatch, provider, issuer):
    from types import SimpleNamespace
    from time import time

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    client, _ = account_client
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(settings, provider + "_client_ids", ["travel-test"])
    keys = SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=private_key.public_key()))
    monkeypatch.setattr(social, "key_client", lambda url: keys)
    prefix = "/api/v1/auth/social/" + provider
    challenge = client.post(prefix + "/start").json()
    claims = {"iss": issuer, "aud": "travel-test", "sub": uuid4().hex, "iat": int(time()),
              "exp": int(time()) + 90, "nonce": challenge["provider_nonce"],
              "email": f"{uuid4().hex}@example.org", "email_verified": True}
    proof = {"nonce": challenge["nonce"], "id_token": jwt.encode(claims, private_key, algorithm="RS256")}
    assert client.post(prefix + "/verify", json=proof).status_code == 200
    assert client.post(prefix + "/verify", json=proof).status_code == 401
    password = {"email": f"{uuid4().hex}@example.org", "password": "long sample password", "display_name": "Ada"}
    client, mailbox = account_client
    start = client.post("/api/v1/auth/password/signup", json=password).json()
    assert client.post(start["verify_path"], json={"challenge_id": start["challenge_id"], "code": mailbox[password["email"]]}).status_code == 200
    claims.update(email=password["email"], sub=uuid4().hex)
    for intent, expected in [("signup", 409), ("signin", 409), ("auto", 409)]:
        challenge = client.post(prefix + "/start", params={"intent": intent}).json()
        claims["nonce"] = challenge["provider_nonce"]
        proof = {"nonce": challenge["nonce"], "id_token": jwt.encode(claims, private_key, algorithm="RS256")}
        assert client.post(prefix + "/verify", json=proof).status_code == expected
    login = client.post("/api/v1/auth/password/login", json=password).json()
    headers = {"Authorization": "Bearer " + login["access_token"]}
    for action in ("link", "verify"):
        challenge = client.post(prefix + "/start").json()
        claims["nonce"] = challenge["provider_nonce"]
        proof = {"nonce": challenge["nonce"], "id_token": jwt.encode(claims, private_key, algorithm="RS256")}
        assert client.post(prefix + "/" + action, json=proof, headers=headers if action == "link" else {}).status_code == 200


def test_discoverable_passkey(account_client):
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
    token = client.post(prefix + "/email/verify", json={"challenge_id": start.json()["challenge_id"], "code": mailbox[address]}).json()["access_token"]
    headers = {"Authorization": "Bearer " + token}
    begin = client.post(prefix + "/passkeys/register/start", headers=headers).json()
    origin = settings.passkey_origins[0]
    rp_hash = hashlib.sha256(begin["publicKey"]["rp"]["id"].encode()).digest()
    private = ec.generate_private_key(ec.SECP256R1())
    point = private.public_key().public_numbers()
    cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32), -3: point.y.to_bytes(32)})
    credential_id = uuid4().bytes

    def encode(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    def client_data(kind, start):
        return json.dumps({"type": kind, "challenge": start["publicKey"]["challenge"], "origin": origin}).encode()

    auth_data = rp_hash + bytes([0x45]) + bytes(4 + 16) + len(credential_id).to_bytes(2) + credential_id + cose
    attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
    credential = {"id": encode(credential_id), "rawId": encode(credential_id), "type": "public-key"}
    response = {"attestationObject": encode(attestation), "clientDataJSON": encode(client_data("webauthn.create", begin))}
    assert client.post(prefix + "/passkeys/register/finish", headers=headers,
                       json={"token": begin["token"], "credential": {**credential, "response": response}}).status_code == 200
    begin = client.post(prefix + "/passkeys/login/start").json()
    data = client_data("webauthn.get", begin)
    auth_data = rp_hash + bytes([5]) + (1).to_bytes(4)
    signature = private.sign(auth_data + hashlib.sha256(data).digest(), ec.ECDSA(hashes.SHA256()))
    response = {"authenticatorData": encode(auth_data), "clientDataJSON": encode(data), "signature": encode(signature)}
    proof = {"token": begin["token"], "credential": {**credential, "response": response}}
    assert client.post(prefix + "/passkeys/login/finish", json=proof).json()["access_token"]
    assert client.post(prefix + "/passkeys/login/finish", json=proof).status_code == 401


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
        db.execute(text("""UPDATE traveler_challenge SET expires_at =
            clock_timestamp() + :seconds * interval '1 second' WHERE digest=:digest"""),
            {"seconds": seconds_remaining, "digest": digest(f"{proof['challenge_id']}:{proof['code']}")})
        db.commit()
    assert client.post(start["verify_path"], json=proof).status_code == expected


@pytest.mark.parametrize("method,path", [
    ("GET", "search/options"), ("GET", "search/locations?country=US"),
    ("POST", "search"), ("POST", "search/rooms"), ("POST", "search/activities"),
    ("POST", "overview"),
])
def test_planning_requires_traveler(method, path):
    response = TestClient(app).request(method, "/api/v1/trips/" + path)
    assert response.status_code == 401
    assert "no-store" in response.headers["cache-control"]


def test_invalid_signup_does_not_echo_secrets():
    response = TestClient(app).post("/api/v1/auth/password/signup",
                                    json={"password": "shortvalue"})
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
        db.execute(text(f"UPDATE traveler_session SET {field}=now()-interval '31 minutes' WHERE digest=:key"),
                   {"key": digest(stale["Authorization"].split()[1])})
        db.commit()
        db_session.close()
        assert client.get("/api/v1/auth/me", headers=stale).status_code == 401
        assert client.get("/api/v1/trips/search/options", headers=stale).status_code == 401
    assert client.get("/api/v1/trips/search/options", headers=first).status_code == 200
    assert client.post("/api/v1/auth/logout-all", headers=second).status_code == 204
    for expired in (first, second):
        assert client.get("/api/v1/auth/me", headers=expired).status_code == 401
    assert client.get("/api/v1/auth/me", headers=other).status_code == 200


def test_passive_session_check_does_not_extend_idle_timeout(account_client):
    from contextlib import contextmanager
    from sqlalchemy import text
    from travel.identity.sessions import digest

    client, mailbox = account_client
    address = f"{uuid4().hex}@example.org"
    challenge = client.post("/api/v1/auth/email/start", json={"email": address}).json()
    token = client.post(challenge["verify_path"], json={
        "challenge_id": challenge["challenge_id"], "code": mailbox[address]
    }).json()["access_token"]
    headers = {"Authorization": "Bearer " + token}
    with contextmanager(app.dependency_overrides[session])() as db:
        before = db.scalar(text("""UPDATE traveler_session SET last_seen_at=now()-interval '26 minutes',
            expires_at=now()+interval '23 hours' WHERE digest=:key RETURNING last_seen_at"""),
                           {"key": digest(token)})
        db.commit()
    result = client.get("/api/v1/auth/session/status", headers=headers)
    assert result.status_code == 200
    assert set(result.json()) == {"id", "email", "display_name"}
    with contextmanager(app.dependency_overrides[session])() as db:
        assert db.scalar(text("SELECT last_seen_at FROM traveler_session WHERE digest=:key"),
                         {"key": digest(token)}) == before
    assert client.post("/api/v1/auth/passkeys/register/start", headers=headers).status_code == 403
