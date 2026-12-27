"""Match carrier allowances and priced coverage without triggering a purchase."""

from fastapi import HTTPException

from travel import esim_sandbox
from travel.connectivity.geography import nearby_countries
from travel.connectivity.schemas import Route
from travel.core.settings import settings


def profile_environment():
    # Disabling sales should not lock customers out of existing carrier profiles.
    return "test" if settings.booking_mode == "test" else "live"


def eligible_plan(plan, route):
    if plan["days"] < route.days:
        return None
    if route.test:
        if profile_environment() != "test":
            raise HTTPException(409)
        plan = esim_sandbox.preview(plan, voice=route.voice, sms=route.sms)
    services = {
        a["type"] for a in plan["allowances"] if a.get("unlimited") or (a.get("amount") or 0) > 0
    }
    if (
        "DATA" in services
        and (not route.voice or "VOICE" in services)
        and (not route.sms or "SMS" in services)
    ):
        return plan
    return None


def match_plans(route: Route, catalogue, *, fallback: bool):
    # Only clients that display exclusions may opt into partial matches.
    best = 1 if fallback else len(route.countries)
    priced = []
    available = set()
    missing_prices = False
    suggest = fallback and len(route.countries) == 1
    for candidate in catalogue:
        count = len(route.countries.intersection(candidate["countries"]))
        if count < best and not suggest:
            continue
        plan = eligible_plan(candidate, route)
        if not plan:
            continue
        if not plan["price"]:
            missing_prices |= count >= best
            continue
        if count < best:
            available.update(plan["countries"])
            continue
        if count > best:
            best = count
            priced.clear()
        priced.append(plan)
    if missing_prices and not priced:
        raise HTTPException(503, "Carrier did not provide matching plan prices")
    priced.sort(key=lambda p: (p["price"]["amount"], p["days"], len(p["countries"]), p["name"]))
    if not fallback:
        return priced
    nearby = (
        nearby_countries(next(iter(route.countries)), available) if suggest and not priced else []
    )
    return dict(plans=priced, nearby=nearby)
