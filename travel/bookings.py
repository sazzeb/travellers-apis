"""Authenticated USD orders. A redirect alone never credits a wallet or books a trip."""
import json
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from travel import booking_provider as provider
from travel.core.dependencies import DatabaseSession
from travel.core.settings import settings
from travel.identity.sessions import AuthenticatedTraveler, throttle

router = APIRouter(prefix="/api/v1/trips/bookings", tags=["Bookings"])


class Quote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["booking", "fund", "card"]
    trip: str | None = Field(None, min_length=1, max_length=300)
    zone: str = Field("UTC", max_length=100)
    items: list[provider.RequestedItem] = Field(default_factory=list, max_length=100)
    amount: int | None = Field(None, ge=100, le=500_000, strict=True)


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID


class Checkout(Order):
    method: Literal["wallet", "stripe", "card", "apple", "google", "saved"]


class Refresh(Order):
    cancel: bool = False


def context(user):
    if not provider.available():
        raise HTTPException(503, "Checkout unavailable")
    return {"uid": user["id"], "env": settings.booking_mode}


def account(db, params):
    db.execute(text("""INSERT INTO booking_account(owner_id,environment)
        VALUES (:uid,:env) ON CONFLICT DO NOTHING"""), params)
    return db.scalar(text("""SELECT customer FROM booking_account
        WHERE owner_id=:uid AND environment=:env FOR UPDATE"""), params)


def balance(db, params):
    # Pending wallet fulfillment reserves credit until the supplier decides.
    return db.scalar(text("""SELECT COALESCE(sum(CASE
        WHEN kind='fund' AND status='confirmed' THEN amount-reversed_cents
        WHEN method='wallet' AND status IN ('processing','confirmed') THEN -amount
        ELSE 0 END),0) FROM booking_order WHERE owner_id=:uid AND environment=:env"""), params)


def public(row):
    return {key: row[key] for key in ("id", "kind", "trip", "items", "amount", "status",
                                      "method", "reference", "created", "expires", "reversed_cents")}


def load(db, params):
    row = db.execute(text("""SELECT * FROM booking_order WHERE id=:id AND owner_id=:uid
        AND environment=:env FOR UPDATE"""), params).mappings().first()
    if not row:
        raise HTTPException(404, "Unknown order")
    return row


def finish(db, params, status, reference=None):
    row = db.execute(text("""UPDATE booking_order SET status=:status,reference=:reference
        WHERE id=:id RETURNING *"""), params | {"status": status, "reference": reference}).mappings().one()
    db.commit()
    return public(row)


@router.get("")
def history(user: AuthenticatedTraveler, db: DatabaseSession):
    if not provider.available():
        return {"mode": "off", "balance": 0, "orders": []}
    params = context(user)
    orders = db.execute(text("""SELECT * FROM booking_order WHERE owner_id=:uid AND environment=:env
        AND status NOT IN ('quoted','cancelled') ORDER BY created DESC"""), params).mappings()
    return {"mode": params["env"], "balance": balance(db, params), "orders": [public(o) for o in orders]}


def occurrence(item):
    return item["kind"], item["place"], item["day"], item["start"], item["until"]


@router.post("/quote")
def quote(body: Quote, user: AuthenticatedTraveler, db: DatabaseSession):
    params = context(user) | {"id": uuid4(), "kind": body.kind, "trip": body.trip}
    throttle(db, "booking:" + str(user["id"]), 60)
    hold, items, amount = None, [], body.amount or 0
    if body.kind == "booking":
        if not body.items or not body.trip or body.amount is not None:
            raise HTTPException(422)
        try:
            now = datetime.now(ZoneInfo(body.zone))
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(422) from None
        for item in body.items:
            stay = item.kind == "stay"
            if (item.day < now.date() or (item.day == now.date() and item.start
                    and len(item.start) == 5 and item.start <= now.strftime("%H:%M"))):
                raise HTTPException(409, "Past item")
            if (stay and (item.place != body.trip or not item.until or item.until <= item.day
                          or not item.rooms or item.start)) or (not stay and (item.rooms or item.until or item.room)):
                raise HTTPException(422)
        if len({occurrence(i.model_dump()) for i in body.items}) != len(body.items):
            raise HTTPException(409, "Duplicate item")
        hold, items = provider.hold(params["id"], body.items)
        amount = sum(i["cents"] for i in items)
        if not 50 <= amount <= 99_999_999:
            raise HTTPException(422)
    elif body.items or body.trip or (body.kind == "fund") != bool(amount):
        raise HTTPException(422)
    account(db, params)
    row = db.execute(text("""INSERT INTO booking_order
        (id,owner_id,environment,kind,trip,items,amount,hold,status,expires)
        VALUES (:id,:uid,:env,:kind,:trip,CAST(:items AS jsonb),:amount,:hold,'quoted',
                now()+interval '5 minutes') RETURNING *"""),
        params | {"items": json.dumps(items), "amount": amount, "hold": hold}).mappings().one()
    result = public(row) | {"mode": params["env"], "balance": balance(db, params)}
    db.commit()
    return result


def fulfill(db, params):
    # The processing state is durable before contacting a supplier. Any ambiguous
    # failure can be retried with the same order ID without another charge.
    order = load(db, params)
    if order["status"] not in ("processing", "refund_pending"):
        return public(order)
    if order["kind"] == "fund" and order["method"] == "stripe":
        sync_deposit(db, order)
    if order["kind"] != "booking":
        return finish(db, params, "confirmed")
    if order["status"] == "processing":
        email = db.scalar(text("SELECT email FROM traveler WHERE id=:uid"), params)
        ref = provider.reserve(order, email)
        if ref:
            return finish(db, params, "confirmed", ref)
        if order["method"] == "wallet":
            return finish(db, params, "failed")
        finish(db, params, "refund_pending")
        order = load(db, params)
        if order["status"] != "refund_pending":
            return public(order)
    refund = (provider.stripe("refunds/" + order["reference"]) if order["reference"] else
              provider.stripe("refunds", {"payment_intent": order["payment_id"]},
                              "refund-" + str(order["id"])))
    if refund.get("status") != "succeeded":
        finish(db, params, "refund_pending", refund["id"])
        raise HTTPException(503, "Refund pending")
    return finish(db, params, "refunded", refund["id"])


@router.post("/checkout")
def checkout(body: Checkout, user: AuthenticatedTraveler, db: DatabaseSession):
    params = context(user) | {"id": body.id, "method": body.method}
    customer = account(db, params)
    order = load(db, params)
    if order["status"] != "quoted":
        if order["method"] != body.method:
            raise HTTPException(409)
        if order["status"] == "checkout":
            session = provider.stripe("checkout/sessions/" + order["session_id"])
            if session.get("status") == "open":
                return public(order) | {"url": session["url"]}
            return reconcile(db, params)
        return fulfill(db, params)
    if order["expires"] <= datetime.now(timezone.utc):
        raise HTTPException(409, "Quote expired")
    if order["kind"] == "booking":
        previous = db.scalars(text("""SELECT items FROM booking_order WHERE owner_id=:uid
            AND environment=:env AND kind='booking' AND status IN ('checkout','processing','confirmed')"""), params)
        selected = {occurrence(i) for i in order["items"]}
        if any(occurrence(i) in selected for items in previous for i in items):
            raise HTTPException(409, "Already booked or pending")
    if body.method == "wallet":
        if order["kind"] != "booking" or balance(db, params) < order["amount"]:
            raise HTTPException(409, "Insufficient funds")
    elif params["env"] == "demo":
        if body.method == "stripe" or (order["kind"] == "card" and body.method != "card"):
            raise HTTPException(422)
        if body.method == "saved" and not db.scalar(text("""SELECT 1 FROM booking_order
                WHERE owner_id=:uid AND environment=:env AND kind='card' AND status='confirmed'"""), params):
            raise HTTPException(409)
    else:
        if body.method != "stripe":
            raise HTTPException(422)
        if not customer:
            customer = provider.stripe("customers", {"email": user["email"]},
                                       f"customer-{params['uid']}")["id"]
            db.execute(text("""UPDATE booking_account SET customer=:customer
                WHERE owner_id=:uid AND environment=:env"""), params | {"customer": customer})
        session = provider.hosted(order, customer)
        db.execute(text("""UPDATE booking_order SET session_id=:sid,status='checkout',
            method='stripe' WHERE id=:id"""), params | {"sid": session["id"]})
        db.commit()
        return public(load(db, params)) | {"url": session["url"]}
    db.execute(text("UPDATE booking_order SET method=:method,status='processing' WHERE id=:id"), params)
    db.commit()
    return fulfill(db, params)


def reconcile(db, params, cancel=False):
    customer = account(db, params)
    order = load(db, params)
    if order["status"] != "checkout":
        return fulfill(db, params)
    path = "checkout/sessions/" + order["session_id"]
    session = provider.stripe(path)
    if (session.get("id") != order["session_id"] or session.get("customer") != customer
            or session.get("client_reference_id") != str(order["id"])
            or session.get("livemode") != (params["env"] == "live")):
        raise HTTPException(409, "Payment mismatch")
    if cancel and session["status"] == "open":
        session = provider.stripe(path + "/expire", {}, "cancel-" + str(order["id"]))
    if session["status"] == "expired":
        return finish(db, params, "cancelled")
    if session["status"] != "complete":
        return public(order)
    if order["kind"] == "card":
        if session["mode"] != "setup" or not session.get("setup_intent"):
            raise HTTPException(409)
        return finish(db, params, "confirmed")
    if (session["mode"] != "payment" or session.get("payment_status") != "paid"
            or not session.get("payment_intent") or session.get("currency") != "usd"
            or session.get("amount_total") != order["amount"]):
        raise HTTPException(409, "Payment mismatch")
    db.execute(text("""UPDATE booking_order SET payment_id=:pid,status='processing'
        WHERE id=:id"""), params | {"pid": session["payment_intent"]})
    db.commit()
    return fulfill(db, params)


@router.post("/refresh")
def refresh(body: Refresh, user: AuthenticatedTraveler, db: DatabaseSession):
    params = context(user) | {"id": body.id}
    throttle(db, "payment-refresh:" + str(user["id"]), 60)
    return reconcile(db, params, body.cancel)


@router.post("/webhook")
async def webhook(request: Request, db: DatabaseSession):
    payload = await request.body()
    if not provider.available() or not provider.signed(payload, request.headers.get("stripe-signature", "")):
        raise HTTPException(400, "Invalid signature")
    return await run_in_threadpool(handle_event, db, json.loads(payload))


def sync_deposit(db, order):
    reversed_cents = provider.reversed_funds(order["payment_id"], order["amount"])
    db.execute(text("UPDATE booking_order SET reversed_cents=:amount WHERE id=:id"),
               {"id": order["id"], "amount": reversed_cents})


def handle_event(db, event):
    if event["type"] in ("checkout.session.completed", "checkout.session.expired"):
        sid = event["data"]["object"]["id"]
        row = db.execute(text("""SELECT id,owner_id AS uid,environment AS env FROM booking_order
            WHERE session_id=:sid AND environment=:env"""),
            {"sid": sid, "env": settings.booking_mode}).mappings().first()
        if row:
            reconcile(db, dict(row))
    elif event["type"] == "charge.refunded" or event["type"].startswith("charge.dispute."):
        payment = event["data"]["object"].get("payment_intent")
        row = db.execute(text("""SELECT id,owner_id AS uid,environment AS env FROM booking_order
            WHERE kind='fund' AND payment_id=:pid AND environment=:env"""),
            {"pid": payment, "env": settings.booking_mode}).mappings().first()
        if row:
            params = dict(row)
            account(db, params)
            sync_deposit(db, load(db, params))
            db.commit()
    return {"received": True}
