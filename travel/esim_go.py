"""eSIM Go v2.5. Only the purchase flow may submit a paid transaction."""

import re
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from threading import Lock
from time import monotonic
from urllib.parse import quote, urlparse

import httpx
from fastapi import HTTPException

from travel.core.settings import settings


class CarrierRejectedError(Exception):
    """A definite order refusal, unlike a timeout or an ambiguous response."""


def request(path, *, body=None, params=None):
    key = settings.esim_go_api_key
    if not key:
        raise HTTPException(503, "Carrier not configured")
    try:
        response = httpx.request(
            "POST" if body is not None else "GET",
            "https://api.esim-go.com/v2.5/" + path,
            params=params,
            json=body,
            headers={"X-API-Key": key.get_secret_value()},
            timeout=8,
            follow_redirects=False,
        )
        if path == "orders" and response.status_code in (400, 401, 403, 422):
            raise CarrierRejectedError()
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) and not (path == "catalogue" and isinstance(data, list)):
            raise ValueError()
        return data
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "Carrier unavailable") from None


def country(entry):
    return entry.get("country", entry).get("iso", "").upper()


def catalogue_currency():
    # Catalogue prices use the organisation's currency, not necessarily the wallet's.
    try:
        organisations = request("organisation").get("organisations") or []
    except HTTPException:
        # A transient failure here would otherwise strip prices from every bundle.
        organisations = request("organisation").get("organisations") or []
    codes = {org.get("currency") for org in organisations if isinstance(org, dict)}
    if len(codes) == 1:
        code = codes.pop()
        if isinstance(code, str) and re.fullmatch("[A-Z]{3}", code):
            return code
    return None


def catalogue_price(value, currency):
    if not currency:
        return None
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 < amount <= 999999:
            # Match the USD checkout rounding without trusting catalogue prices for payment.
            if currency == "USD":
                amount = amount.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
            return {"currency": currency, "amount": float(amount)}
    except InvalidOperation:
        pass
    return None


def normalise(raw, currency=None):
    coverage, networks, network_speeds = set(), {}, {}
    possible = {}
    for field in ("countries", "roamingEnabled", "countryNetworks"):
        for entry in raw.get(field) or []:
            code = country(entry)
            if not re.fullmatch("[A-Z]{2}", code):
                continue
            coverage.add(code)
            for network in entry.get("potentialNetworks") or []:
                name = network.get("brandName") or network.get("name")
                if name:
                    possible.setdefault(code, {})[name] = network.get("speeds") or []
            for network in entry.get("networks") or []:
                name = network.get("brandName") or network.get("name")
                if not name:
                    continue
                operators = network_speeds.setdefault(code, {})
                operators[name] = sorted(
                    set(operators.get(name, [])) | set(network.get("speeds") or [])
                )
    for code, operators in network_speeds.items():
        networks[code] = sorted(operators)
    allowances = []
    for a in raw.get("allowances") or []:
        if a.get("type") not in ("DATA", "VOICE", "SMS"):
            continue
        if a.get("unlimited") is not True and not (
            isinstance(a.get("amount"), (int, float)) and a["amount"] > 0
        ):
            continue
        allowances.append(
            {k: a.get(k) for k in ("type", "amount", "unit", "service", "unlimited", "description")}
        )
    if not any(a["type"] == "DATA" for a in allowances) and (
        raw.get("dataAmount") or raw.get("unlimited")
    ):
        allowances.append(
            dict(
                type="DATA",
                amount=raw.get("dataAmount"),
                unit="MB",
                unlimited=bool(raw.get("unlimited")),
            )
        )
    speed = raw.get("speed") or []
    if isinstance(speed, dict):
        speed = speed.get("speeds") or []
    return dict(
        code=raw["name"],
        name=raw.get("description") or raw["name"],
        days=int(raw["duration"]),
        countries=sorted(coverage),
        networks=networks,
        price=catalogue_price(raw.get("price"), currency),
        networkSpeeds=network_speeds,
        possibleNetworks=possible,
        speeds=speed,
        allowances=allowances,
        autostart=raw.get("autostart"),
        autorenew=raw.get("autorenew"),
        profileName=raw.get("profileName"),
        billingType=raw.get("billingType"),
    )


_catalogue = {}
_valid_until = 0
_lock = Lock()
_PAGE_SIZE = 500


def catalogue():
    # The country query only matches base countries, not roaming destinations.
    # Read all pages and locally intersect the complete coverage sets.
    global _catalogue, _valid_until
    with _lock:
        if monotonic() < _valid_until:
            return _catalogue
        result = {}
        currency = catalogue_currency()
        if not currency:
            raise HTTPException(503, "Cannot verify the currency for carrier prices")
        for page in range(1, 101):
            raw = request("catalogue", params={"page": page, "perPage": _PAGE_SIZE})
            rows = raw if isinstance(raw, list) else raw.get("bundles")
            if not isinstance(rows, list):
                raise HTTPException(502)
            for row in rows:
                if not isinstance(row, dict) or row.get("billingType") not in (None, "FixedCost"):
                    continue
                try:
                    plan = normalise(row, currency)
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
                if plan["countries"] and plan["allowances"] and plan["days"] > 0:
                    result[plan["code"]] = plan
            pages = raw.get("pageCount") if isinstance(raw, dict) else None
            if not rows or (page >= pages if isinstance(pages, int) else len(rows) < _PAGE_SIZE):
                break
        if not any(plan["price"] for plan in result.values()):
            raise HTTPException(503, "Carrier did not provide plan prices")
        _catalogue, _valid_until = result, monotonic() + 3600
        return result


def coverage(code):
    # Regional catalogue rows can omit every roaming partner. Fetch them only on demand.
    plans = catalogue()
    plan = plans.get(code)
    if not plan:
        raise HTTPException(404)
    if not plan.get("detailed"):
        raw = request("catalogue/bundle/" + quote(code, safe=""))
        if raw.get("name") != code:
            raise HTTPException(502)
        details = normalise(raw)
        allowed = set(plan["countries"])
        extra = {
            key: {k: v for k, v in details[key].items() if k in allowed}
            for key in ("networks", "networkSpeeds", "possibleNetworks")
        }
        plan = plans[code] = (
            plan | {key: plan[key] | value for key, value in extra.items()} | {"detailed": True}
        )
    return {key: plan[key] for key in ("networks", "networkSpeeds", "possibleNetworks")}


def order(code, iccid, *, purchase=False):
    line = dict(type="bundle", item=code, quantity=1, allowReassign=False)
    if iccid:
        line["iccids"] = [iccid]
    value = request(
        "orders",
        body={"type": "transaction" if purchase else "validate", "assign": True, "order": [line]},
    )
    if not isinstance(value, dict):
        raise HTTPException(502)
    return value


def price(result, code):
    lines = result.get("order")
    if (
        result.get("currency") != "USD"
        or not isinstance(lines, list)
        or len(lines) != 1
        or not isinstance(lines[0], dict)
        or lines[0].get("item") != code
        or lines[0].get("quantity") != 1
    ):
        raise HTTPException(409, "Unavailable plan")
    try:
        amount = (Decimal(str(result.get("total"))) * 100).to_integral_value(rounding=ROUND_CEILING)
        if amount.is_finite() and 0 < amount <= 99_999_999:
            return int(amount)
    except InvalidOperation:
        pass
    raise HTTPException(409)


def validate(code, iccid):
    if (
        iccid
        and request(f"esims/{iccid}/compatible/" + quote(code, safe="")).get("compatible")
        is not True
    ):
        raise HTTPException(412, "Incompatible top-up")
    try:
        result = order(code, iccid)
    except CarrierRejectedError:
        raise HTTPException(409) from None
    if result.get("valid") is not True:
        raise HTTPException(409)
    return price(result, code)


def meters(assignment):
    rows = assignment.get("allowances") or []
    if not rows and str(assignment.get("callTypeGroup", "data")).lower() == "data":

        def mb(field):
            value = assignment.get(field)
            return value / 1_000_000 if isinstance(value, (int, float)) and value >= 0 else None

        rows = [
            dict(
                type="DATA",
                unit="MB",
                initialAmount=mb("initialQuantity"),
                remainingAmount=mb("remainingQuantity"),
                unlimited=assignment.get("unlimited"),
            )
        ]
    return [
        {
            k: a.get(k)
            for k in (
                "type",
                "unit",
                "initialAmount",
                "remainingAmount",
                "unlimited",
                "service",
                "description",
            )
        }
        for a in rows
        if a.get("type") in ("DATA", "VOICE", "SMS")
    ]


def snapshot(iccid):
    path = "esims/" + iccid
    info = request(path)
    if info.get("iccid") != iccid or info.get("state") not in (
        "active",
        "suspended",
        "deactivated",
    ):
        raise HTTPException(502)
    result = dict(
        state=info["state"],
        installation=info.get("profileStatus"),
        number=info.get("msisdn"),
        bundles=[],
        location=None,
    )
    if info["state"] == "deactivated":
        return result
    bundles = request(path + "/bundles", params={"includeUsed": "true", "limit": 200})
    if not isinstance(bundles.get("bundles"), list):
        raise HTTPException(502)
    for bundle in bundles["bundles"]:
        for a in bundle.get("assignments", []):
            result["bundles"].append(
                dict(
                    code=bundle["name"],
                    state=a["bundleState"].lower(),
                    starts=a.get("startTime"),
                    ends=a.get("endTime"),
                    meters=meters(a),
                )
            )
    try:
        loc = request(path + "/location")
        if loc.get("country"):
            result["location"] = dict(
                country=loc["country"],
                seen=loc.get("lastSeen"),
                network=loc.get("networkBrandName") or loc.get("networkName"),
            )
    except HTTPException:
        pass  # No attachment yet, or the carrier does not expose location.
    return result


def install(iccid):
    info = request("esims/" + iccid, params={"additionalFields": "installUrl"})
    if info.get("iccid") != iccid or info.get("profileStatus") != "Released":
        raise HTTPException(409)
    result = {k: info.get(k) for k in ("smdpAddress", "matchingId")}
    for key, host in (
        ("appleInstallUrl", "esimsetup.apple.com"),
        ("androidInstallUrl", "esimsetup.android.com"),
    ):
        url = info.get(key) or ""
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.netloc == host:
            result[key] = url
    if not (result["smdpAddress"] and result["matchingId"]) and len(result) == 2:
        raise HTTPException(503)
    return result
