"""Wallet balances and order locks shared by bookings, eSIMs and trip contributions."""

from fastapi import HTTPException
from sqlalchemy import text

from travel import booking_provider as provider
from travel.core.settings import settings


def checkout_context(user):
    if not provider.available():
        raise HTTPException(503, "Checkout unavailable")
    return {"uid": user["id"], "env": settings.booking_mode}


def lock_account(db, params):
    db.execute(
        text("""INSERT INTO booking_account(owner_id,environment)
        VALUES (:uid,:env) ON CONFLICT DO NOTHING"""),
        params,
    )
    return db.scalar(
        text("""SELECT customer FROM booking_account
        WHERE owner_id=:uid AND environment=:env FOR UPDATE"""),
        params,
    )


# Use the same ledger rules for checkout and the budget. Pending deposits
# contribute nothing; pending wallet bookings reserve funds until fulfilled.
WALLET_CREDIT_SQL = (
    "CASE WHEN kind='fund' AND status='confirmed' THEN amount-reversed_cents ELSE 0 END"
)
WALLET_DEBIT_SQL = (
    "CASE WHEN method='wallet' AND status IN ('processing','confirmed') THEN amount ELSE 0 END"
)
ALLOCATED_FUNDS_SQL = """(SELECT COALESCE(sum(amount),0) FROM trip_allocation
    WHERE owner_id=:uid AND environment=:env AND released IS NULL)"""


def available_balance(db, params):
    return db.scalar(
        text(f"""SELECT COALESCE(sum(({WALLET_CREDIT_SQL})-({WALLET_DEBIT_SQL})),0) - {ALLOCATED_FUNDS_SQL}
        FROM booking_order WHERE owner_id=:uid AND environment=:env"""),
        params,
    )


def order_summary(row):
    return {
        key: row[key]
        for key in (
            "id",
            "kind",
            "trip",
            "items",
            "amount",
            "status",
            "method",
            "reference",
            "created",
            "expires",
            "reversed_cents",
        )
    }


def lock_order(db, params):
    row = (
        db.execute(
            text("""SELECT * FROM booking_order WHERE id=:id AND owner_id=:uid
        AND environment=:env FOR UPDATE"""),
            params,
        )
        .mappings()
        .first()
    )
    if not row:
        raise HTTPException(404, "Unknown order")
    return row


def finalize_order(db, params, status, reference=None):
    row = (
        db.execute(
            text("""UPDATE booking_order SET status=:status,reference=:reference
        WHERE id=:id RETURNING *"""),
            params | {"status": status, "reference": reference},
        )
        .mappings()
        .one()
    )
    db.commit()
    return order_summary(row)
