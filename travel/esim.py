"""Account-owned eSIMs. A trip is a coverage filter, never the profile owner."""

import json
import re
from datetime import datetime, timezone
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from sqlalchemy import text

from travel import booking_provider, esim_sandbox
from travel import esim_go as go
from travel.booking import ledger
from travel.booking.fulfillment import fulfill_order
from travel.connectivity.catalogue import (
    eligible_plan,
    match_plans,
    profile_environment,
)
from travel.connectivity.geography import COUNTRIES
from travel.connectivity.schemas import Choice, Coverage, Media, Route, Switch, Target
from travel.core.dependencies import DatabaseSession
from travel.core.settings import settings
from travel.identity.sessions import AuthenticatedTraveler, throttle

router = APIRouter(prefix="/api/v1/trips/esim", tags=["eSIM"])


def sales_enabled():
    return bool(
        settings.esim_go_api_key
        and booking_provider.available()
        and (
            settings.booking_mode == "test"
            or (settings.booking_mode == "live" and settings.esim_go_sales_enabled)
        )
    )


def load_owned_profile(db, user, profile, *, lock=False):
    query = "SELECT * FROM esim_profile WHERE owner_id=:uid AND id=:id AND environment=:env"
    row = (
        db.execute(
            text(query + (" FOR UPDATE" if lock else "")),
            {"uid": user["id"], "id": profile, "env": profile_environment()},
        )
        .mappings()
        .first()
    )
    if not row:
        raise HTTPException(404)
    return row


@router.get("")
def overview(user: AuthenticatedTraveler, db: DatabaseSession):
    params = {"uid": user["id"], "env": profile_environment()}
    profiles = (
        db.execute(
            text("""SELECT id,right(iccid,4) AS suffix,snapshot,synced,audio_mb,video_mb,
        readings_at FROM esim_profile WHERE owner_id=:uid AND environment=:env ORDER BY created DESC"""),
            params,
        )
        .mappings()
        .all()
    )
    purchases = (
        db.execute(
            text("""SELECT b.id,b.amount,b.status,b.created,b.method,e.profile,e.plan,
        e.carrier_ref IS NOT NULL AS traceable FROM esim_purchase e JOIN booking_order b USING(id)
        WHERE b.owner_id=:uid AND b.environment=:env AND b.status!='quoted' ORDER BY b.created DESC"""),
            params,
        )
        .mappings()
        .all()
    )
    testing = params["env"] == "test"
    if testing:
        for profile in profiles:
            esim_sandbox.refresh(profile["snapshot"])
    return dict(
        countries=COUNTRIES,
        test=testing,
        profiles=[dict(p) for p in profiles],
        orders=[dict(p) for p in purchases],
        connected=bool(settings.esim_go_api_key),
        sales=sales_enabled(),
    )


@router.post("/plans")
def plans(body: Route, user: AuthenticatedTraveler, db: DatabaseSession, fallback: bool = False):
    throttle(db, "esim-plans:" + str(user["id"]), 60)
    return match_plans(body, go.catalogue().values(), fallback=fallback)


@router.post("/coverage")
def networks(body: Coverage, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "esim-coverage:" + str(user["id"]), 90)
    return go.coverage(body.code)


@router.post("/quote")
def review(body: Choice, user: AuthenticatedTraveler, db: DatabaseSession):
    if not sales_enabled():
        raise HTTPException(503)
    if body.test != (profile_environment() == "test"):
        raise HTTPException(409)
    throttle(db, "esim-quote:" + str(user["id"]), 20)
    plan = go.catalogue().get(body.code)
    if not plan or not body.countries.issubset(plan["countries"]):
        raise HTTPException(409)
    plan = eligible_plan(plan, body)
    if not plan or not plan["price"]:
        raise HTTPException(409)
    sim = load_owned_profile(db, user, body.profile) if body.profile else None
    amount = (
        esim_sandbox.cents(plan)
        if body.test
        else go.validate(body.code, sim["iccid"] if sim else None)
    )
    params = ledger.checkout_context(user) | {
        "id": uuid4(),
        "amount": amount,
        "profile": body.profile,
        "plan": json.dumps(plan),
    }
    ledger.lock_account(db, params)
    expires = db.scalar(
        text("""INSERT INTO booking_order
        (id,owner_id,environment,kind,items,amount,status,expires)
        VALUES (:id,:uid,:env,'esim','[]',:amount,'quoted',now()+interval '5 minutes')
        RETURNING expires"""),
        params,
    )
    db.execute(
        text("""INSERT INTO esim_purchase(id,profile,plan) VALUES
        (:id,:profile,CAST(:plan AS jsonb))"""),
        params,
    )
    balance = ledger.available_balance(db, params)
    db.commit()
    return dict(id=params["id"], amount=amount, balance=balance, expires=expires)


def settle_purchase(db, params, purchase, response):
    # Never activate a different line on a top-up, or expose a carrier response to the browser.
    ref = response.get("orderReference")
    if not isinstance(ref, str) or not ref or len(ref) > 200:
        return {"status": "processing"}
    if purchase["carrier_ref"] and ref != purchase["carrier_ref"]:
        raise HTTPException(409)
    db.execute(
        text("UPDATE esim_purchase SET carrier_ref=:ref WHERE id=:id"), params | {"ref": ref}
    )
    if response.get("status") in ("failed", "rejected") and response.get("assigned") is False:
        return ledger.finalize_order(db, params, "failed")
    if response.get("status") != "completed" or response.get("assigned") is not True:
        db.commit()
        return {"status": "processing"}
    try:
        total = go.price(response, purchase["plan"]["code"])
    except HTTPException:
        total = None
    lines = response.get("order")
    line = lines[0] if total and isinstance(lines, list) else {}
    codes = line.get("iccids") or [e.get("iccid") for e in line.get("esims", [])]
    if (
        total != purchase["amount"]
        or not isinstance(codes, list)
        or len(codes) != 1
        or not isinstance(codes[0], str)
        or not re.fullmatch(r"[0-9]{18,22}", codes[0])
        or (purchase["iccid"] and codes[0] != purchase["iccid"])
    ):
        db.commit()
        return {"status": "processing"}
    if not purchase["profile"]:
        profile = db.scalar(
            text("""INSERT INTO esim_profile(id,owner_id,iccid)
            VALUES (:profile,:uid,:iccid) ON CONFLICT DO NOTHING RETURNING id"""),
            params | {"profile": uuid4(), "iccid": codes[0]},
        )
        if not profile:
            db.commit()
            return {"status": "processing"}
        db.execute(
            text("UPDATE esim_purchase SET profile=:profile WHERE id=:id"),
            params | {"profile": profile},
        )
    return ledger.finalize_order(db, params, "confirmed")


@router.post("/purchase")
def purchase(body: Target, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "esim-buy:" + str(user["id"]), 30)
    params = {"uid": user["id"], "id": body.id, "env": profile_environment()}
    ledger.lock_account(db, params)
    order = ledger.lock_order(db, params)
    if order["kind"] != "esim":
        raise HTTPException(404)
    if order["status"] in ("failed", "confirmed"):
        return ledger.order_summary(order)
    if params["env"] == "test":
        if (
            not sales_enabled()
            or order["status"] != "quoted"
            or order["expires"] <= datetime.now(timezone.utc)
        ):
            raise HTTPException(409)
        if ledger.available_balance(db, params) < order["amount"]:
            raise HTTPException(402)
        db.execute(
            text("UPDATE booking_order SET status='processing',method='wallet' WHERE id=:id"),
            params,
        )
        return fulfill_order(db, params)
    item = (
        db.execute(
            text("""SELECT e.*,p.iccid,b.amount FROM esim_purchase e
        JOIN booking_order b USING(id) LEFT JOIN esim_profile p ON p.id=e.profile AND p.owner_id=:uid AND p.environment=:env
        WHERE e.id=:id"""),
            params,
        )
        .mappings()
        .one()
    )
    if order["status"] == "processing":
        if not item["carrier_ref"]:
            return {"status": "processing"}
        response = go.request("orders/" + quote(item["carrier_ref"], safe=""))
        return settle_purchase(db, params, item, response)
    if (
        not sales_enabled()
        or order["status"] != "quoted"
        or order["expires"] <= datetime.now(timezone.utc)
    ):
        raise HTTPException(409)
    if item["profile"] and not item["iccid"]:
        raise HTTPException(404)
    if db.scalar(
        text("""SELECT EXISTS(SELECT 1 FROM booking_order WHERE owner_id=:uid
            AND environment=:env AND kind='esim' AND status='processing')"""),
        params,
    ):
        raise HTTPException(409, "Resolve pending order first")
    if ledger.available_balance(db, params) < order["amount"]:
        raise HTTPException(402)
    code = item["plan"]["code"]
    if go.validate(code, item["iccid"]) != order["amount"] or order["expires"] <= datetime.now(
        timezone.utc
    ):
        raise HTTPException(409)
    # Serialize wallet spend, then commit the reservation BEFORE the non-idempotent carrier call.
    db.execute(
        text("UPDATE booking_order SET status='processing',method='wallet' WHERE id=:id"), params
    )
    db.commit()
    try:
        response = go.order(code, item["iccid"], purchase=True)
    except go.CarrierRejectedError:
        return ledger.finalize_order(db, params, "failed")
    except HTTPException:
        # Unknown delivery: never automatically resubmit or release an unverified charge.
        return {"status": "processing"}
    return settle_purchase(db, params, item, response)


@router.post("/sync")
def sync(body: Target, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "esim-sync:" + str(user["id"]), 30)
    profile = load_owned_profile(db, user, body.id, lock=True)
    snapshot = (
        esim_sandbox.refresh(profile["snapshot"])
        if profile["environment"] == "test"
        else go.snapshot(profile["iccid"])
    )
    db.execute(
        text("""UPDATE esim_profile SET snapshot=CAST(:data AS jsonb),synced=now()
        WHERE id=:id"""),
        {"id": body.id, "data": json.dumps(snapshot)},
    )
    db.commit()
    return snapshot


@router.post("/service", status_code=204)
def service(body: Switch, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "esim-toggle:" + str(user["id"]), 15)
    profile = load_owned_profile(db, user, body.id, lock=True)
    if profile["environment"] == "test":
        db.execute(
            text("""UPDATE esim_profile SET synced=now(),
            snapshot=jsonb_set(snapshot,'{state}',to_jsonb(CAST(:state AS text))) WHERE id=:id"""),
            {"id": body.id, "state": "suspended" if body.suspend else "active"},
        )
    else:
        go.request("esims/" + profile["iccid"] + "/suspend", body={"suspend": body.suspend})
        db.execute(text("UPDATE esim_profile SET synced=NULL WHERE id=:id"), {"id": body.id})
    db.commit()


@router.post("/install")
def install(body: Target, user: AuthenticatedTraveler, db: DatabaseSession):
    throttle(db, "esim-install:" + str(user["id"]), 10)
    profile = load_owned_profile(db, user, body.id)
    if profile["environment"] == "test":
        raise HTTPException(409, "Test profiles cannot be installed on a device")
    return go.install(profile["iccid"])


@router.post("/media", status_code=204)
def media(body: Media, user: AuthenticatedTraveler, db: DatabaseSession):
    result = db.execute(
        text("""UPDATE esim_profile SET audio_mb=:audio,video_mb=:video,readings_at=now()
        WHERE owner_id=:uid AND id=:id AND environment=:env"""),
        body.model_dump() | {"uid": user["id"], "env": profile_environment()},
    )
    if not result.rowcount:
        raise HTTPException(404)
    db.commit()
