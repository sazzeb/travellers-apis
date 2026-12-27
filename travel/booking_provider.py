"""Payment and supplier boundaries. Only the hosted Stripe page handles card data."""

import hmac
import time
from datetime import date, datetime, timedelta, timezone
from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from travel.core.settings import settings


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["stay", "activity", "event", "dining"]
    place: str = Field(min_length=1, max_length=300)
    name: str = Field(min_length=1, max_length=250)
    day: date
    until: date | None = None
    start: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d( \(\+1d\))?$")
    guests: int = Field(ge=1, le=100, strict=True)
    rooms: int | None = Field(None, ge=1, le=100, strict=True)
    room: str | None = Field(None, min_length=1, max_length=250)
    cents: int = Field(gt=0, le=99_999_999, strict=True)


class RequestedItem(Item):
    # A published range or non-USD listing needs a fresh supplier price.
    cents: int | None = Field(None, gt=0, le=99_999_999, strict=True)


class Hold(BaseModel):
    hold: str = Field(min_length=1, max_length=500)
    currency: Literal["usd"]
    expires: AwareDatetime
    items: list[Item] = Field(min_length=1, max_length=100)


def available():
    mode = settings.booking_mode
    if mode not in ("test", "live"):
        return False
    key = settings.stripe_secret_key
    secret = settings.stripe_webhook_secret
    if not (
        key
        and key.get_secret_value().startswith(f"sk_{mode}_")
        and secret
        and secret.get_secret_value().startswith("whsec_")
    ):
        return False
    return mode == "test" or bool(
        settings.booking_app_url.scheme == "https"
        and (supplier_ready() or (settings.esim_go_sales_enabled and settings.esim_go_api_key))
    )


def supplier_ready():
    return bool(
        settings.booking_supplier_url
        and settings.booking_supplier_url.scheme == "https"
        and settings.booking_supplier_token
    )


def stripe(path, data=None, key=None):
    headers = {"Stripe-Version": "2025-03-31.basil"}
    if key:
        headers["Idempotency-Key"] = str(key)
    try:
        response = httpx.request(
            "GET" if data is None else "POST",
            "https://api.stripe.com/v1/" + path,
            data=data,
            headers=headers,
            auth=(settings.stripe_secret_key.get_secret_value(), ""),
            timeout=8,
        )
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "Payment service unavailable") from None


def hosted(order, customer):
    booking = order["kind"] == "booking"
    esim = order["kind"] == "esim"
    if esim and (settings.booking_mode != "test" or order["environment"] != "test"):
        raise HTTPException(409)
    setup = order["kind"] == "card"
    oid = str(order["id"])
    route = "/account/trips?tab=booking&" if booking else "/account/wallet?"
    if esim:
        route = "/account/esim?"
    url = str(settings.booking_app_url).rstrip("/") + route + "order=" + oid
    data = {
        "mode": "setup" if setup else "payment",
        "customer": customer,
        "payment_method_types[0]": "card",
        "client_reference_id": oid,
        "success_url": url,
        "cancel_url": url + "&cancel=1",
        "expires_at": int((order["expires"] + timedelta(minutes=32)).timestamp()),
    }
    if not setup:
        data.update(
            {
                # Stripe handles eligible local currencies; the ledger stays in USD.
                "adaptive_pricing[enabled]": "true",
                "saved_payment_method_options[payment_method_save]": "enabled",
                "saved_payment_method_options[payment_method_remove]": "enabled",
            }
        )
        # This customer is exclusive to TravelWise. Setup is explicitly opt-in.
        for i, value in enumerate(("always", "limited", "unspecified")):
            data[f"saved_payment_method_options[allow_redisplay_filters][{i}]"] = value
        label = "TravelWise test eSIM · one-time plan" if esim else "TravelWise wallet credit"
        lines = order["items"] if booking else [{"name": label, "cents": order["amount"]}]
        for i, line in enumerate(lines):
            prefix = f"line_items[{i}]"
            data[prefix + "[quantity]"] = 1
            data[prefix + "[price_data][currency]"] = "usd"
            data[prefix + "[price_data][unit_amount]"] = line["cents"]
            data[prefix + "[price_data][product_data][name]"] = line["name"]
    return stripe("checkout/sessions", data, "checkout-" + oid)


def signed(payload, signature):
    secret = settings.stripe_webhook_secret
    if not secret or settings.booking_mode not in ("test", "live"):
        return False
    fields = [part.strip().partition("=") for part in signature.split(",")]
    stamp = next((v for k, _, v in fields if k == "t"), "")
    if (
        not stamp.isascii()
        or not stamp.isdigit()
        or len(stamp) > 12
        or abs(time.time() - int(stamp)) > 300
    ):
        return False
    expected = hmac.digest(
        secret.get_secret_value().encode(), stamp.encode() + b"." + payload, "sha256"
    ).hex()
    return any(hmac.compare_digest(expected, v) for k, _, v in fields if k == "v1" and v.isascii())


def supplier(operation, oid, body):
    if not supplier_ready():
        raise HTTPException(503, "Supplier unavailable")
    try:
        response = httpx.post(
            str(settings.booking_supplier_url).rstrip("/") + "/" + operation,
            headers={
                "Authorization": "Bearer " + settings.booking_supplier_token.get_secret_value(),
                "Idempotency-Key": f"{operation}-{oid}",
            },
            json=body,
            timeout=8,
        )
        if response.status_code == 409 and operation == "hold":
            raise HTTPException(409, "Unavailable inventory")
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "Supplier unavailable") from None


def hold(oid, items):
    if settings.booking_mode != "live":
        if any(i.cents is None for i in items):
            raise HTTPException(409, "Supplier quote required")
        return None, [item.model_dump(mode="json") for item in items]
    # Do not even transmit browser prices or labels to the live supplier.
    request = [i.model_dump(mode="json", exclude={"name", "cents"}) for i in items]
    try:
        quote = Hold.model_validate(supplier("hold", oid, {"items": request}))
    except ValidationError:
        raise HTTPException(502, "Invalid supplier quote") from None
    if request != [
        i.model_dump(mode="json", exclude={"name", "cents"}) for i in quote.items
    ] or quote.expires < datetime.now(timezone.utc) + timedelta(minutes=45):
        raise HTTPException(409, "Incomplete or expired quote")
    return quote.hold, [i.model_dump(mode="json") for i in quote.items]


def reserve(order, email):
    if order["environment"] != "live":
        return "TEST-" + str(order["id"])[:12]
    result = supplier("confirm", order["id"], {"hold": order["hold"], "email": email})
    if result.get("status") == "rejected":
        return None
    ref = result.get("reference")
    if result.get("status") != "confirmed" or not isinstance(ref, str) or not ref.strip():
        raise HTTPException(503, "Reservation pending")
    return ref


def captured_charge(payment, amount):
    """Verify capture, not just authorization or a successful browser redirect."""
    intent = stripe("payment_intents/" + payment + "?expand[]=latest_charge")
    charge = intent.get("latest_charge")
    if (
        intent.get("id") != payment
        or intent.get("livemode") != (settings.booking_mode == "live")
        or intent.get("status") != "succeeded"
        or not isinstance(charge, dict)
        or charge.get("payment_intent") != payment
        or charge.get("status") != "succeeded"
        or not charge.get("paid")
        or not charge.get("captured")
        or charge.get("currency") != "usd"
        or charge.get("amount_captured") != amount
    ):
        raise HTTPException(503, "Payment not verified")
    return charge


def payment_label(charge):
    details = charge.get("payment_method_details") or {}
    card = details.get("card") or {}
    wallet = (card.get("wallet") or {}).get("type")
    if wallet:
        return {"apple_pay": "Apple Pay", "google_pay": "Google Pay"}.get(wallet, "Digital wallet")
    return "Card" if details.get("type") == "card" else None


def reversed_funds(charge, amount):
    """Read current charge state instead of adding duplicate or out-of-order event deltas."""
    if charge["disputed"]:
        disputes = stripe("disputes?charge=" + charge["id"])
        if not disputes.get("data") or any(
            dispute["status"] not in ("won", "warning_closed") for dispute in disputes["data"]
        ):
            return amount
    return charge["amount_refunded"]
