"""Authenticated USD orders. A redirect alone never credits a wallet or books a trip."""

import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from travel import booking_provider as provider
from travel.booking.fulfillment import (
    fulfill_order,
    handle_stripe_event,
    reconcile_checkout,
)
from travel.booking.ledger import (
    ALLOCATED_FUNDS_SQL,
    WALLET_CREDIT_SQL,
    WALLET_DEBIT_SQL,
    available_balance,
    checkout_context,
    lock_account,
    lock_order,
    order_summary,
)
from travel.booking.quotes import occurrence_key, prepare_quote
from travel.booking.schemas import Checkout, Quote, Refresh
from travel.core.dependencies import DatabaseSession
from travel.identity.sessions import AuthenticatedTraveler, throttle

router = APIRouter(prefix="/api/v1/trips/bookings", tags=["Bookings"])


@router.get("")
def history(user: AuthenticatedTraveler, db: DatabaseSession):
    if not provider.available():
        return {"mode": "off", "balance": 0, "funded": 0, "reserved": 0, "orders": []}
    params = checkout_context(user)
    # One snapshot so a webhook cannot put the same deposit in both the cart and the budget.
    orders = (
        db.execute(
            text(f"""SELECT *, {WALLET_CREDIT_SQL} AS credit, {WALLET_DEBIT_SQL} AS debit, {ALLOCATED_FUNDS_SQL} AS allocated
        FROM booking_order WHERE owner_id=:uid AND environment=:env
        AND (status NOT IN ('quoted','cancelled')
             OR (kind='fund' AND status='quoted' AND expires>now()))
        ORDER BY created DESC"""),
            params,
        )
        .mappings()
        .all()
    )
    funded = sum(o["credit"] for o in orders)
    allocated = orders[0]["allocated"] if orders else 0
    return {
        "mode": params["env"],
        "funded": funded,
        "balance": funded - sum(o["debit"] for o in orders) - allocated,
        "allocated": allocated,
        "reserved": allocated + sum(o["debit"] for o in orders if o["status"] == "processing"),
        "orders": [order_summary(o) for o in orders],
    }


@router.post("/quote")
def quote(body: Quote, user: AuthenticatedTraveler, db: DatabaseSession):
    params = checkout_context(user) | {"id": uuid4(), "kind": body.kind, "trip": body.trip}
    throttle(db, "booking:" + str(user["id"]), 60)
    hold, items, amount = prepare_quote(body, params["id"])
    lock_account(db, params)
    row = (
        db.execute(
            text("""INSERT INTO booking_order
        (id,owner_id,environment,kind,trip,items,amount,hold,status,expires)
        VALUES (:id,:uid,:env,:kind,:trip,CAST(:items AS jsonb),:amount,:hold,'quoted',
                now()+interval '5 minutes') RETURNING *"""),
            params | {"items": json.dumps(items), "amount": amount, "hold": hold},
        )
        .mappings()
        .one()
    )
    result = order_summary(row) | {"mode": params["env"], "balance": available_balance(db, params)}
    db.commit()
    return result


@router.post("/checkout")
def checkout(body: Checkout, user: AuthenticatedTraveler, db: DatabaseSession):
    params = checkout_context(user) | {"id": body.id, "method": body.method}
    customer = lock_account(db, params)
    order = lock_order(db, params)
    if order["kind"] == "esim" and (params["env"] != "test" or body.method != "stripe"):
        raise HTTPException(409, "Use the eSIM purchase endpoint")
    if order["status"] != "quoted":
        if order["method"] != body.method:
            raise HTTPException(409)
        if order["status"] == "checkout":
            session = provider.stripe("checkout/sessions/" + order["session_id"])
            if session.get("status") == "open":
                return order_summary(order) | {"url": session["url"]}
            return reconcile_checkout(db, params)
        return fulfill_order(db, params)
    if order["expires"] <= datetime.now(timezone.utc):
        raise HTTPException(409, "Quote expired")
    if order["kind"] == "booking":
        previous = db.scalars(
            text("""SELECT items FROM booking_order WHERE owner_id=:uid
            AND environment=:env AND kind='booking' AND status IN ('checkout','processing','confirmed')"""),
            params,
        )
        selected = {occurrence_key(i) for i in order["items"]}
        if any(occurrence_key(i) in selected for items in previous for i in items):
            raise HTTPException(409, "Already booked or pending")
    if body.method == "wallet":
        if order["kind"] != "booking" or available_balance(db, params) < order["amount"]:
            raise HTTPException(409, "Insufficient funds")
    else:
        if not customer:
            customer = provider.stripe(
                "customers", {"email": user["email"]}, f"customer-{params['uid']}"
            )["id"]
            db.execute(
                text("""UPDATE booking_account SET customer=:customer
                WHERE owner_id=:uid AND environment=:env"""),
                params | {"customer": customer},
            )
        session = provider.hosted(order, customer)
        if session.get("livemode") != (params["env"] == "live") or not session.get("url"):
            raise HTTPException(503, "Checkout session unavailable")
        db.execute(
            text("""UPDATE booking_order SET session_id=:sid,status='checkout',
            method='stripe' WHERE id=:id"""),
            params | {"sid": session["id"]},
        )
        db.commit()
        return order_summary(lock_order(db, params)) | {"url": session["url"]}
    db.execute(
        text("UPDATE booking_order SET method=:method,status='processing' WHERE id=:id"), params
    )
    db.commit()
    return fulfill_order(db, params)


@router.post("/refresh")
def refresh(body: Refresh, user: AuthenticatedTraveler, db: DatabaseSession):
    params = checkout_context(user) | {"id": body.id}
    throttle(db, "payment-refresh:" + str(user["id"]), 60)
    return reconcile_checkout(db, params, body.cancel)


@router.post("/webhook")
async def webhook(request: Request, db: DatabaseSession):
    payload = await request.body()
    if not provider.available() or not provider.signed(
        payload, request.headers.get("stripe-signature", "")
    ):
        raise HTTPException(400, "Invalid signature")
    return await run_in_threadpool(handle_stripe_event, db, json.loads(payload))
