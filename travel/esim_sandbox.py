"""Local test lines only. No carrier transactions or install credentials."""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text


def preview(plan, *, voice, sms):
    # Never mutate the cached provider catalogue or imply these are carrier benefits.
    allowances = list(plan["allowances"])
    included = {a["type"] for a in allowances}
    if voice and "VOICE" not in included:
        allowances.append(dict(type="VOICE", unit="MINS", amount=60, simulated=True))
    if sms and "SMS" not in included:
        allowances.append(dict(type="SMS", unit="SMS", amount=100, simulated=True))
    return plan | dict(allowances=allowances, test=True)


def cents(plan):
    price = plan["price"]
    if price["currency"] != "USD":
        raise HTTPException(409, "Test checkout requires a USD catalogue")
    return int(Decimal(str(price["amount"])) * 100)


def refresh(snapshot):
    now = datetime.now(timezone.utc)
    for bundle in snapshot["bundles"]:
        if datetime.fromisoformat(bundle["ends"]) <= now:
            bundle["state"] = "expired"
        elif datetime.fromisoformat(bundle["starts"]) <= now:
            bundle["state"] = "active"
    return snapshot


def provision(db, order):
    # The caller holds the order lock and commits the profile and receipt together.
    if (
        order["environment"] != "test"
        or order["kind"] != "esim"
        or order["status"] != "processing"
        or not (
            order["method"] == "wallet" or (order["method"] == "stripe" and order["payment_id"])
        )
    ):
        raise HTTPException(409)
    item = (
        db.execute(text("SELECT profile,plan FROM esim_purchase WHERE id=:id"), {"id": order["id"]})
        .mappings()
        .one()
    )
    plan = item["plan"]
    if not plan.get("test") or cents(plan) != order["amount"]:
        raise HTTPException(409)
    params = dict(uid=order["owner_id"], id=order["id"], profile=item["profile"] or uuid4())
    if item["profile"]:
        snapshot = db.scalar(
            text("""SELECT snapshot FROM esim_profile WHERE id=:profile
            AND owner_id=:uid AND environment='test' FOR UPDATE"""),
            params,
        )
        if not snapshot:
            raise HTTPException(404)
    else:
        snapshot = dict(state="active", installation="Test line", bundles=[])
        db.execute(
            text("""INSERT INTO esim_profile(id,owner_id,iccid,environment)
            VALUES (:profile,:uid,:identifier,'test')"""),
            params | {"identifier": "test-" + str(params["profile"])},
        )
        db.execute(text("UPDATE esim_purchase SET profile=:profile WHERE id=:id"), params)
    now = datetime.now(timezone.utc)
    start = max(
        [now]
        + [
            datetime.fromisoformat(b["ends"])
            for b in snapshot["bundles"]
            if b["code"] == plan["code"]
        ]
    )
    meters = []
    for a in plan["allowances"]:
        amount = None if a.get("unlimited") else a.get("amount")
        meters.append(
            dict(
                type=a["type"],
                unit=a["unit"],
                unlimited=bool(a.get("unlimited")),
                service=a.get("service"),
                initialAmount=amount,
                remainingAmount=amount,
                simulated=True,
            )
        )
    snapshot["bundles"].append(
        dict(
            code=plan["code"],
            order=str(order["id"]),
            state="queued",
            starts=start.isoformat(),
            ends=(start + timedelta(days=plan["days"])).isoformat(),
            meters=meters,
        )
    )
    db.execute(
        text("""UPDATE esim_profile SET snapshot=CAST(:data AS jsonb),synced=now()
        WHERE id=:profile AND owner_id=:uid AND environment='test'"""),
        params | {"data": json.dumps(refresh(snapshot))},
    )
    return "TEST-ESIM-" + str(order["id"])[:12]
