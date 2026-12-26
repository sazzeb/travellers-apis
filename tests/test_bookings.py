"""No provider traffic or permanent data. Run against migrated local PostgreSQL."""
import hmac
import json
import os
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from travel import booking_provider as provider
from travel.core.database import engine, session
from travel.core.settings import settings
from travel.identity.sessions import current
from travel.main import app

BASE = "/api/v1/trips/bookings"
HOTEL = dict(kind="stay", place="hotel", name="Houston Hotel", rooms=1, guests=2, cents=14325,
             day="2099-01-01", until="2099-01-04")
SHOW = dict(kind="event", place="show", name="Theatre", guests=2, cents=3000,
            day="2099-01-02", start="11:25")
PLAN = dict(kind="booking", trip="hotel", items=[HOTEL, SHOW], zone="America/Chicago")


def test_closed_and_authenticated(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr(settings, "booking_mode", "off")
    assert client.get(BASE).status_code == 401
    assert client.post(BASE + "/webhook", json={}).status_code == 400
    monkeypatch.setattr(settings, "booking_mode", "live")
    monkeypatch.setattr(settings, "stripe_secret_key", SecretStr("sk_test_dummy"))
    assert not provider.available()


@pytest.fixture
def account(monkeypatch):
    if os.getenv("TRAVEL_TEST_ACCOUNTS") != "1":
        pytest.skip("requires PostgreSQL")
    monkeypatch.setattr(settings, "booking_mode", "demo")
    monkeypatch.setattr(settings, "stripe_secret_key", SecretStr("sk_test_dummy"))
    monkeypatch.setattr(settings, "stripe_webhook_secret", SecretStr("whsec_dummy"))
    user = {"id": uuid4(), "email": "booking-" + str(uuid4()) + "@example.org"}
    with engine.connect() as conn:
        tx = conn.begin()
        conn.execute(text("INSERT INTO traveler(id,email) VALUES (:id,:email)"), user)

        def scoped():
            with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                yield db
        monkeypatch.setitem(app.dependency_overrides, session, scoped)
        monkeypatch.setitem(app.dependency_overrides, current, lambda: user)
        try:
            yield TestClient(app), user, conn
        finally:
            tx.rollback()


def post(client, path, data):
    response = client.post(BASE + "/" + path, json=data)
    assert response.status_code == 200, response.text
    return response.json()


def pay(client, body, method):
    quote = post(client, "quote", body)
    return post(client, "checkout", dict(id=quote["id"], method=method))


@pytest.mark.parametrize("method", ["card", "apple", "google", "saved"])
def test_checkout_and_funded_wallet(account, method):
    client, user, conn = account
    if method == "saved":
        assert pay(client, {"kind": "card"}, "card")["status"] == "confirmed"
    credit = pay(client, {"kind": "fund", "amount": 20000}, method)
    post(client, "checkout", dict(id=credit["id"], method=method))
    assert client.get(BASE).json()["balance"] == 20000
    order = pay(client, PLAN, "wallet")
    assert order["amount"] == 17325 and order["reference"].startswith("SIM-")
    assert len(order["items"]) == 2
    post(client, "checkout", dict(id=order["id"], method="wallet"))
    assert client.get(BASE).json()["balance"] == 2675
    duplicate = post(client, "quote", PLAN | {"items": [SHOW]})
    assert client.post(BASE + "/checkout", json=dict(id=duplicate["id"], method=method)).status_code == 409
    activity = PLAN | {"items": [SHOW | dict(kind="activity", place="museum")]}
    other = post(client, "quote", activity)
    assert client.post(BASE + "/checkout", json=dict(id=other["id"], method="wallet")).status_code == 409
    assert pay(client, activity, method)["amount"] == 3000
    assert client.get(BASE).json()["balance"] == 2675
    user["id"] = uuid4()
    conn.execute(text("INSERT INTO traveler(id,email) VALUES (:id,:email)"),
                 {"id": user["id"], "email": f"{user['id']}@example.org"})
    assert not client.get(BASE).json()["orders"]
    assert client.post(BASE + "/refresh", json={"id": order["id"]}).status_code == 404


def test_invalid_prices_and_expiry(account):
    client, _, conn = account
    for bad in [dict(kind="fund", amount=-1), dict(kind="card", amount=500),
                PLAN | {"items": [SHOW | {"cents": 0}]}, PLAN | {"amount": 1_000}]:
        assert client.post(BASE + "/quote", json=bad).status_code == 422
    for items in [[SHOW, SHOW], [SHOW | {"day": "2020-01-01"}]]:
        assert client.post(BASE + "/quote", json=PLAN | {"items": items}).status_code == 409
    q = post(client, "quote", PLAN)
    conn.execute(text("UPDATE booking_order SET expires=now()-interval '1 min' WHERE id=:id"), {"id": q["id"]})
    assert client.post(BASE + "/checkout", json=dict(id=q["id"], method="apple")).status_code == 409


@pytest.fixture
def processor(account, monkeypatch):
    monkeypatch.setattr(settings, "booking_mode", "test")
    sessions = {}
    calls = []

    def fake(path, data=None, key=None):
        calls.append((path, data, key))
        if path == "customers":
            return {"id": "cus_one"}
        if path == "checkout/sessions":
            sid = "cs_test_" + str(len(sessions))
            sessions[sid] = {"id": sid, "url": "https://checkout.stripe.com/test", "customer": data["customer"],
                "client_reference_id": data["client_reference_id"], "mode": data["mode"], "status": "open",
                "livemode": settings.booking_mode == "live"}
            return sessions[sid]
        if path == "refunds":
            return {"id": "re_one", "status": "succeeded"}
        if path.startswith("payment_intents/pi_1?"):
            return {"latest_charge": {"id": "ch_1", "paid": True, "payment_intent": "pi_1",
                    "amount_captured": 25000, "currency": "usd", "disputed": False,
                    "amount_refunded": sessions["cs_test_0"].get("reversed", 0)}}
        item = sessions[path.split("/")[2]]
        if path.endswith("/expire"):
            item["status"] = "expired"
        return item
    monkeypatch.setattr(provider, "stripe", fake)
    return sessions, calls


def test_signed_checkout_and_cancel(account, processor):
    client, _, _ = account
    sessions, calls = processor
    invoice = pay(client, dict(kind="fund", amount=25000), "stripe")
    assert invoice["status"] == "checkout"
    assert calls[-1][1]["line_items[0][price_data][unit_amount]"] == 25000
    assert calls[-1][1]["payment_method_types[0]"] == "card"
    params = dict(id=invoice["id"])
    assert post(client, "refresh", params)["status"] == "checkout"
    session_data = sessions["cs_test_0"]
    session_data.update(status="complete", amount_total=1, payment_status="paid", payment_intent="pi_1", currency="usd")
    assert client.post(BASE + "/refresh", json=params).status_code == 409
    assert client.get(BASE).json()["balance"] == 0
    session_data["amount_total"] = 25000
    event = json.dumps({"type": "checkout.session.completed", "data": {"object": {"id": "cs_test_0"}}}).encode()
    for age, status in [(400, 400), (0, 200), (0, 200)]:
        stamp = str(int(time.time()) - age)
        digest = hmac.digest(b"whsec_dummy", stamp.encode() + b"." + event, "sha256").hex()
        headers = {"stripe-signature": f"t={stamp},v1={digest}"}
        assert client.post(BASE + "/webhook", content=event, headers=headers).status_code == status
        assert client.post(BASE + "/webhook", content=event+b" ", headers=headers).status_code == 400
    assert client.get(BASE).json()["balance"] == 25000
    sessions["cs_test_0"]["reversed"] = 5000
    reversal = json.dumps({"type": "charge.refunded", "data": {"object": {"payment_intent": "pi_1"}}}).encode()
    digest = hmac.digest(b"whsec_dummy", stamp.encode() + b"." + reversal, "sha256").hex()
    for _ in range(2):
        assert client.post(BASE + "/webhook", content=reversal,
                           headers={"stripe-signature": f"t={stamp},v1={digest}"}).status_code == 200
        assert client.get(BASE).json()["balance"] == 20000
    order = pay(client, PLAN, "stripe")
    assert post(client, "refresh", {"id": order["id"], "cancel": True})["status"] == "cancelled"
    assert pay(client, PLAN, "wallet")["status"] == "confirmed"
    card = pay(client, {"kind": "card"}, "stripe")
    assert calls[-1][1]["mode"] == "setup"
    sessions["cs_test_2"].update(status="complete", setup_intent="seti_one")
    assert post(client, "refresh", {"id": card["id"]})["status"] == "confirmed"


def test_supplier_reprices_and_refunds(account, processor, monkeypatch):
    client, _, _ = account
    sessions, calls = processor
    monkeypatch.setattr(settings, "booking_mode", "live")
    monkeypatch.setattr(settings, "stripe_secret_key", SecretStr("sk_live_dummy"))
    monkeypatch.setattr(settings, "booking_app_url", AnyHttpUrl("https://example.org"))
    monkeypatch.setattr(settings, "booking_supplier_url", AnyHttpUrl("https://supplier.example.org"))
    monkeypatch.setattr(settings, "booking_supplier_token", SecretStr("dummy"))

    def supplier(op, oid, body):
        if op == "hold":
            assert all("cents" not in i and "name" not in i for i in body["items"])
            return dict(hold="h1", currency="usd", expires=datetime.now(timezone.utc)+timedelta(hours=1),
                        items=[HOTEL, SHOW])
        assert body["hold"] == "h1"
        return {"status": "rejected"}
    monkeypatch.setattr(provider, "supplier", supplier)
    order = pay(client, PLAN | {"items": [HOTEL | {"cents": 1}, SHOW]}, "stripe")
    assert order["amount"] == 17325
    sessions["cs_test_0"].update(status="complete", amount_total=17325, payment_status="paid",
                                 payment_intent="pi_1", currency="usd")
    for _ in range(2):
        assert post(client, "refresh", {"id": order["id"]})["status"] == "refunded"
    assert len([c for c in calls if c[0] == "refunds"]) == 1


def test_wallet_timeout_retry_and_release(account, monkeypatch):
    from fastapi import HTTPException

    client, _, _ = account
    pay(client, {"kind": "fund", "amount": 20000}, "card")
    invoice = post(client, "quote", PLAN)
    attempts = []

    def reserve(order, email):
        attempts.append(order["id"])
        if len(attempts) == 1:
            raise HTTPException(503, "Uncertain supplier result")
        return None

    monkeypatch.setattr(provider, "reserve", reserve)
    response = client.post(BASE + "/checkout", json={"id": invoice["id"], "method": "wallet"})
    assert response.status_code == 503
    assert client.get(BASE).json()["balance"] == 2675
    assert post(client, "refresh", {"id": invoice["id"]})["status"] == "failed"
    assert attempts[0] == attempts[1]
    assert client.get(BASE).json()["balance"] == 20000


def test_supplier_confirmation_and_no_cross_mode_credit(account, processor, monkeypatch):
    client, _, _ = account
    sessions, _ = processor
    monkeypatch.setattr(settings, "booking_mode", "demo")
    pay(client, {"kind": "fund", "amount": 20000}, "apple")
    monkeypatch.setattr(settings, "booking_mode", "live")
    monkeypatch.setattr(settings, "stripe_secret_key", SecretStr("sk_live_dummy"))
    monkeypatch.setattr(settings, "booking_app_url", AnyHttpUrl("https://example.org"))
    monkeypatch.setattr(settings, "booking_supplier_url", AnyHttpUrl("https://supplier.example.org"))
    monkeypatch.setattr(settings, "booking_supplier_token", SecretStr("dummy"))
    assert client.get(BASE).json()["balance"] == 0
    confirmations = []

    def supplier(op, oid, body):
        if op == "hold":
            return dict(hold="h2", currency="usd", expires=datetime.now(timezone.utc)+timedelta(hours=1),
                        items=[SHOW])
        confirmations.append(oid)
        return {"status": "confirmed", "reference": "Ticket-123"}

    monkeypatch.setattr(provider, "supplier", supplier)
    plan = PLAN | {"items": [SHOW | {"cents": None}]}
    order = post(client, "quote", plan)
    assert order["amount"] == 3000
    assert client.post(BASE + "/checkout", json={"id": order["id"], "method": "apple"}).status_code == 422
    post(client, "checkout", {"id": order["id"], "method": "stripe"})
    assert not confirmations
    sessions["cs_test_0"].update(status="complete", amount_total=3000, payment_status="paid",
                                 payment_intent="pi_show", currency="usd")
    for _ in range(2):
        result = post(client, "refresh", {"id": order["id"]})
        assert result["status"] == "confirmed" and result["reference"] == "Ticket-123"
    assert len(confirmations) == 1
