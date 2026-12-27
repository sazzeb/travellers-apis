"""Reconcile hosted payments, reservations and refunds against durable order state."""

from fastapi import HTTPException
from sqlalchemy import text

from travel import booking_provider as provider
from travel import esim_sandbox
from travel.booking.ledger import (
    available_balance,
    finalize_order,
    lock_account,
    lock_order,
    order_summary,
)
from travel.core.settings import settings


def fulfill_order(db, params):
    # The processing state is durable before contacting a supplier. Any ambiguous
    # failure can be retried with the same order ID without another charge.
    order = lock_order(db, params)
    if order["kind"] == "esim":
        if order["environment"] == "test" and order["status"] == "processing":
            return finalize_order(db, params, "confirmed", esim_sandbox.provision(db, order))
        return order_summary(order)
    if order["status"] not in ("processing", "refund_pending"):
        return order_summary(order)
    if order["kind"] == "fund":
        return finalize_order(db, params, "confirmed", sync_deposit_reversals(db, order))
    if order["status"] == "processing":
        email = db.scalar(text("SELECT email FROM traveler WHERE id=:uid"), params)
        ref = provider.reserve(order, email)
        if ref:
            return finalize_order(db, params, "confirmed", ref)
        if order["method"] == "wallet":
            return finalize_order(db, params, "failed")
        finalize_order(db, params, "refund_pending")
        order = lock_order(db, params)
        if order["status"] != "refund_pending":
            return order_summary(order)
    refund = (
        provider.stripe("refunds/" + order["reference"])
        if order["reference"]
        else provider.stripe(
            "refunds", {"payment_intent": order["payment_id"]}, "refund-" + str(order["id"])
        )
    )
    if refund.get("status") != "succeeded":
        finalize_order(db, params, "refund_pending", refund["id"])
        raise HTTPException(503, "Refund pending")
    return finalize_order(db, params, "refunded", refund["id"])


def reconcile_checkout(db, params, cancel=False):
    customer = lock_account(db, params)
    order = lock_order(db, params)
    if cancel and order["kind"] == "fund" and order["status"] == "quoted":
        return finalize_order(db, params, "cancelled")
    if order["status"] != "checkout":
        return fulfill_order(db, params)
    path = "checkout/sessions/" + order["session_id"]
    session = provider.stripe(path)
    if (
        session.get("id") != order["session_id"]
        or session.get("customer") != customer
        or session.get("client_reference_id") != str(order["id"])
        or session.get("livemode") != (params["env"] == "live")
    ):
        raise HTTPException(409, "Payment mismatch")
    if cancel and session["status"] == "open":
        session = provider.stripe(path + "/expire", {}, "cancel-" + str(order["id"]))
    if session["status"] == "expired":
        return finalize_order(db, params, "cancelled")
    if session["status"] != "complete":
        return order_summary(order)
    if order["kind"] == "card":
        if session["mode"] != "setup" or not session.get("setup_intent"):
            raise HTTPException(409)
        return finalize_order(db, params, "confirmed")
    if (
        session["mode"] != "payment"
        or session.get("payment_status") != "paid"
        or not session.get("payment_intent")
        or session.get("currency") != "usd"
        or session.get("amount_total") != order["amount"]
    ):
        raise HTTPException(409, "Payment mismatch")
    if order["kind"] in ("booking", "esim"):
        charge = provider.captured_charge(session["payment_intent"], order["amount"])
        if order["kind"] == "esim" and (
            params["env"] != "test" or charge.get("disputed") or charge.get("amount_refunded")
        ):
            raise HTTPException(409)
    db.execute(
        text("""UPDATE booking_order SET payment_id=:pid,status='processing'
        WHERE id=:id"""),
        params | {"pid": session["payment_intent"]},
    )
    if order["kind"] != "esim":
        db.commit()
    return fulfill_order(db, params)


def sync_deposit_reversals(db, order):
    charge = provider.captured_charge(order["payment_id"], order["amount"])
    reversed_cents = provider.reversed_funds(charge, order["amount"])
    db.execute(
        text("UPDATE booking_order SET reversed_cents=:amount WHERE id=:id"),
        {"id": order["id"], "amount": reversed_cents},
    )
    return provider.payment_label(charge)


def handle_stripe_event(db, event):
    if event["type"] in ("checkout.session.completed", "checkout.session.expired"):
        sid = event["data"]["object"]["id"]
        row = (
            db.execute(
                text("""SELECT id,owner_id AS uid,environment AS env FROM booking_order
            WHERE session_id=:sid AND environment=:env"""),
                {"sid": sid, "env": settings.booking_mode},
            )
            .mappings()
            .first()
        )
        if row:
            reconcile_checkout(db, dict(row))
    elif event["type"] == "charge.refunded" or event["type"].startswith("charge.dispute."):
        payment = event["data"]["object"].get("payment_intent")
        row = (
            db.execute(
                text("""SELECT id,owner_id AS uid,environment AS env FROM booking_order
            WHERE kind='fund' AND payment_id=:pid AND environment=:env"""),
                {"pid": payment, "env": settings.booking_mode},
            )
            .mappings()
            .first()
        )
        if row:
            params = dict(row)
            lock_account(db, params)
            sync_deposit_reversals(db, lock_order(db, params))
            # Reversed deposits cannot continue backing shared reservations.
            if available_balance(db, params) < 0:
                db.execute(
                    text("""UPDATE trip_allocation SET released=now()
                    WHERE owner_id=:uid AND environment=:env AND released IS NULL"""),
                    params,
                )
            db.commit()
    return {"received": True}
