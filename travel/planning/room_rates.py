"""Validate published rates, structured offers and room-specific search links."""

import re
from datetime import date
from urllib.parse import parse_qs, urlencode, urlsplit

from .hotel_http import absolute
from .listing_html import MONEY, amount, clean, text, values

NIGHT = re.compile(
    r"\b(?:night|nacht|notte|nuit|noite|noche|gece|nightly|NIU|Übernachtung)\b|一泊|每晚",
    re.I,
)
NON_ROOM_RATE = re.compile(
    r"\b(?:credit|voucher|cashback|savings?|discount|resort fee|parking fee|gift card|"
    r"food and beverage|turndown|upgrade fee|off your stay)\b|"
    r"\b(?:dep[oó]sito|fianza|caution|kaution|deposit|supplemento?|supplément|"
    r"suplemento|package|paquete|forfait|arrangement|per stay|per person|pro person|par personne|por persona)\b"
    r"|/(?:ud|unit)\b",
    re.I,
)


def rate(value, unit="", currency=None, *, country=None):
    value = str(value or "")
    if currency is None:
        matches = list(MONEY.finditer(value))
        if len(matches) != 1:
            return None
        a, b, c, d = matches[0].groups()
        currency, value = a or d, b or c
    if not isinstance(currency, str):
        return None
    currency = currency.upper()
    if currency == "$":
        # Never interpret every dollar sign as USD. Reject ambiguous ranges
        # and conflicting currency labels, even within a single room card.
        if country != "US" or re.search(
            r"\b(?:CAD|AUD|NZD|MXN|EUR|GBP)\b|\d\s*[-–—]\s*\d", unit, re.I
        ):
            return None
        currency = "USD"
    code = {"€": "EUR", "£": "GBP", "US$": "USD"}.get(currency, currency)
    price = amount(value)
    if not price or not re.fullmatch("[A-Z]{3}", code):
        return None
    if NON_ROOM_RATE.search(unit) or re.search(
        r"(?:per|pro|por|par|/)\s*(?:person|guest|adult|ospite|pax)|week|month|package|deposit|tax|supplement|settimana|semaine|semana|woche|\d+\s+(?:nights|notti|nuits|noches|nächte)",
        unit,
        re.I,
    ):
        return None
    return {
        "amount": price,
        "currency": code,
        "per_night": bool(NIGHT.search(unit)),
        "from_price": bool(
            re.search(
                r"\b(?:from|starting at|starts? at|as low as|a partire|desde|ab|[aà] partir|lowPrice)\b",
                unit,
                re.I,
            )
        ),
    }


def room_offer(offer, *, country=None):
    """Only an explicitly room-scoped price, never a package or a dated quote."""
    if not isinstance(offer, dict):
        return None
    if re.search(
        r"SoldOut|OutOfStock|Discontinued", str(offer.get("availability")), re.I
    ):
        return None
    specs = values(offer.get("priceSpecification")) or [offer]
    if len(specs) != 1 or not isinstance(specs[0], dict):
        return None
    spec = specs[0]
    today = date.today()
    for row in (offer, spec):
        for field in ("validFrom", "validThrough", "priceValidUntil"):
            if not row.get(field):
                continue
            try:
                boundary = date.fromisoformat(str(row[field])[:10])
            except ValueError:
                return None
            if boundary > today if field == "validFrom" else boundary < today:
                return None
    unit = " ".join(
        clean(row.get(k))
        for row in (offer, spec)
        for k in ("unitText", "unitCode", "description", "name")
    )
    if spec.get("referenceQuantity") and isinstance(spec["referenceQuantity"], dict):
        qty = spec["referenceQuantity"]
        if str(qty.get("value", 1)) != "1":
            return None
        unit += " " + clean(qty.get("unitText") or qty.get("unitCode"))
    price = spec.get("price")
    if price is None:
        price = spec.get("lowPrice") or spec.get("minPrice")
        unit += " lowPrice"
    return rate(
        price,
        unit,
        spec.get("priceCurrency") or offer.get("priceCurrency"),
        country=country,
    )


def room_search(card, url):
    """Retain the room selector, not the site's default date, guests or session."""
    links = set()
    for a in card.select('a[href*="productCode="]'):
        href = absolute(url, a["href"])
        if not href or not href.startswith("https://"):
            continue
        parsed = urlsplit(href)
        query = parse_qs(parsed.query)
        required = (
            "hotelCodes",
            "productCode",
            "dateIn",
            "lengthOfStayValue",
            "product[0][adultNumber]",
        )
        if not all(len(query.get(k, [])) == 1 for k in required):
            continue
        params = {
            k: query[k][0]
            for k in ("hotelCodes", "productCode", "client", "languageCode")
            if k in query
        }
        if all(re.fullmatch(r"[\w.-]{1,80}", v) for v in params.values()):
            links.add(parsed._replace(query=urlencode(params)).geturl())
    return links.pop() if len(links) == 1 else None


def card_rate(card, context, country=None):
    """A machine-readable amount and its currency must belong to the same card."""
    amounts = card.select('[itemprop="price"],[data-price],[data-room-price]')
    if card.has_attr("data-price") or card.has_attr("data-room-price"):
        amounts.append(card)
    if len(amounts) != 1:
        return None
    node = amounts[0]
    currency = (
        node.get("data-currency")
        or node.get("data-price-currency")
        or card.get("data-currency")
    )
    currencies = card.select('[itemprop="priceCurrency"]')
    if not currency and len(currencies) == 1:
        currency = currencies[0].get("content") or text(currencies[0])
    raw = (
        node.get("content")
        or node.get("data-room-price")
        or node.get("data-price")
        or text(node)
    )
    unit = card.select_one('[itemprop="unitText"],[itemprop="unitCode"]')
    return rate(
        raw,
        context
        + " "
        + clean((unit.get("content") or text(unit)) if unit else node.get("data-unit")),
        currency,
        country=country,
    )
