import os
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from travel import booking_provider, invitations
from travel.core.database import engine, session
from travel.identity.sessions import current
from travel.main import app

URL = "/api/v1/trips/invitations"
INVITE = dict(
    name="Taylor",
    email="guest@example.org",
    destination="Houston",
    trip="hotel",
    start="2099-01-01",
    end="2099-01-04",
    permissions=["suggest"],
    stay="Hotel Zaza",
    itinerary=[dict(date="2099-01-02", stops=[dict(name="Museum", info="11:00")])],
)


def test_validation(monkeypatch):
    client = TestClient(app)
    assert client.post(URL, json=INVITE).status_code == 401
    assert client.get(URL).status_code == 401
    monkeypatch.setitem(app.dependency_overrides, session, lambda: None)
    monkeypatch.setitem(
        app.dependency_overrides, current, lambda: {"id": "a", "email": "host@example.org"}
    )
    for invalid in [
        dict(email="bad"),
        dict(name=" "),
        dict(destination="Test\nBcc: test"),
        dict(end="2098-01-01"),
        dict(sender="someone@example.org"),
        dict(permissions=["admin"]),
        dict(permissions=["manage"]),
        dict(email="HOST@example.org"),
    ]:
        result = client.post(URL, json=INVITE | invalid)
        assert result.status_code == 422 and "guest@example.org" not in result.text


@pytest.fixture
def group(monkeypatch):
    if os.getenv("TRAVEL_TEST_ACCOUNTS") != "1":
        pytest.skip("requires PostgreSQL")
    monkeypatch.setattr(invitations.settings, "smtp_from", "travel@example.org")
    monkeypatch.setattr(invitations.settings, "booking_mode", "test")
    monkeypatch.setattr(booking_provider, "available", lambda: True)
    messages = []
    monkeypatch.setattr(invitations, "send_message", messages.append)
    with engine.connect() as conn:
        tx = conn.begin()
        users = [dict(id=uuid4(), email=f"{uuid4()}@example.org") for _ in range(3)]
        conn.execute(text("INSERT INTO traveler(id,email) VALUES (:id,:email)"), users)

        def scoped():
            with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, session, scoped)

        def login(i):
            monkeypatch.setitem(app.dependency_overrides, current, lambda: users[i])

        login(0)
        try:
            yield TestClient(app), login, users, messages, conn
        finally:
            tx.rollback()


def test_trip_invitations(group, monkeypatch):
    client, login, users, messages, _ = group
    data = INVITE | {"email": users[1]["email"]}
    assert client.post(URL, json=data).status_code == 204
    assert client.post(URL, json=data).status_code == 409
    (message,) = messages
    assert message["To"] == data["email"]
    assert message["Reply-To"] == users[0]["email"]
    assert "Hi Taylor" in message.get_content()
    assert "Houston (2099-01-01 to 2099-01-04)" in message.get_content()
    assert "/account/friends" in message.get_content()
    assert "Museum" not in message.get_content()

    def unavailable(message):
        raise HTTPException(503, "Email unavailable")

    monkeypatch.setattr(invitations, "send_message", unavailable)
    assert client.post(URL, json=data | {"trip": "other"}).status_code == 503
    assert len(client.get(URL).json()["invitations"]) == 1
    login(1)
    (pending,) = client.get(URL).json()["invitations"]
    assert pending["status"] == "pending" and "stay" not in pending
    assert (
        client.post(URL + "/decision", json=dict(id=pending["id"], action="reject")).status_code
        == 204
    )
    login(0)
    assert client.get(URL).json()["invitations"][0]["status"] == "rejected"


def test_permissions_and_wallet_isolation(group):
    client, login, users, _, conn = group
    assert client.post(URL + "/defaults", json={"permissions": ["stay"]}).status_code == 204
    assert client.get(URL).json()["defaults"] == ["stay"]
    assert client.post(URL, json=INVITE | {"email": users[1]["email"]}).status_code == 204
    invite = client.get(URL).json()["invitations"][0]["id"]

    def decision(action, **fields):
        return client.post(
            URL + "/decision", json=dict(id=invite, action=action, **fields)
        ).status_code

    def post(kind, **fields):
        return client.post(
            URL + "/contribute", json=dict(id=invite, entry=dict(kind=kind, **fields))
        ).status_code

    def view():
        return client.get(URL).json()["invitations"][0]

    login(2)
    assert client.get(URL).json()["invitations"] == []
    assert decision("accept") == 404
    login(1)
    assert client.get(URL).json()["defaults"] == []
    assert decision("accept") == 204
    assert decision("approve") == 403
    assert post("suggest", title="Park") == 403
    login(0)
    assert view()["status"] == "accepted"
    assert decision("approve") == 204
    login(1)
    assert "itinerary" not in view() and "total" not in view() and "stay" not in view()
    assert post("suggest", title="Park") == 204
    assert post("search", title="Hotel") == 403
    assert post("save", title="Hotel") == 403
    assert post("activity", title="Tour") == 403
    assert post("fund", amount=500, request_id=str(uuid4())) == 403
    access = {"permissions": sorted(invitations.ALL)}
    assert decision("edit", access=access) == 403
    login(0)
    assert view()["posts"][0]["title"] == "Park"
    assert decision("edit", access=access) == 204
    login(1)
    assert view()["itinerary"] == INVITE["itinerary"]
    assert view()["stay"] == INVITE["stay"]
    assert post("activity", title="Tour", day="2099-01-09", at="12:00") == 422
    assert post("activity", title="Tour", day="2099-01-02", at="12:00") == 204
    assert post("search", title="Hotel") == 204
    assert post("save", title="Hotel") == 204
    assert post("fund", amount=500, request_id=str(uuid4())) == 409
    wallet = "/api/v1/trips/bookings"
    for user in users[:2]:
        conn.execute(text("INSERT INTO booking_account VALUES (:id,'test',NULL)"), user)
        conn.execute(
            text("""INSERT INTO booking_order
            (id,owner_id,environment,kind,items,amount,status,expires)
            VALUES (:order,:id,'test','fund','[]',1000,'confirmed',now())"""),
            user | {"order": uuid4()},
        )
    request = str(uuid4())
    assert post("fund", amount=600, request_id=request) == 204
    assert post("fund", amount=600, request_id=request) == 204
    assert post("fund", amount=100, request_id=request) == 409
    assert client.get(wallet).json()["balance"] == 400
    assert post("fund", amount=500, request_id=str(uuid4())) == 409
    login(0)
    assert client.get(wallet).json()["balance"] == 1000
    assert view()["total"] == 600
    allocation = str(uuid4())
    assert post("fund", amount=100, request_id=allocation) == 204
    assert decision("edit", access={"permissions": ["fund"]}) == 204
    login(1)
    assert "total" not in view() and view()["posts"] == []
    assert post("release", allocation=allocation) == 403
    login(0)
    assert decision("edit", access=access) == 204
    login(1)
    assert post("release", allocation=allocation) == 204
    login(0)
    assert client.get(wallet).json()["balance"] == 1000
    assert decision("revoke") == 204
    login(1)
    assert client.get(wallet).json()["balance"] == 1000
    assert "posts" not in view()
    assert post("suggest", title="Park") == 403
