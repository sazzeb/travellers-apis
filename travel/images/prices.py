"""Normalize record and offer prices without borrowing amounts between options."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from itertools import islice

from pydantic import ValidationError

from travel.planning.hotel_http import absolute
from travel.planning.hotel_patterns import NOT_ROOM, ROOM
from travel.planning.listing_html import key
from travel.planning.places import Quote
from travel.planning.room_rates import NIGHT, NON_ROOM_RATE

from .money import CODE_TOKEN, EXCLUDE, Price, StayTerms, amount, currency, parse_money
from .sources import Sources, normalized_fields, values

ROOM_LABEL = re.compile(r"\b(?:singles?|doubles?|twins?|king|queen|family|dorms?|apts?)\b", re.I)
GENERIC_RATE = re.compile(
    r"(?:rooms?(?: and apartments)?|nightly|tickets?|admission|base|room rates?|ticket prices?|rates?|prices?)",
    re.I,
)
UNAVAILABLE = re.compile(
    r"soldout|offsale|outofstock|discontinued|unavailable|cancelled|canceled|expired|postponed"
)
PRICE_LOW = ("lowprice", "minprice", "pricemin", "minimumprice", "ticketminprice")
LOW = (*PRICE_LOW, "minimum", "min")
HIGH = ("highprice", "maxprice", "pricemax", "maximumprice", "maximum", "max", "ticketmaxprice")
NIGHTLY = ("nightlyrate", "nightlyprice", "pricepernight", "ratepernight")
AMOUNTS = (
    "price",
    "amount",
    "rate",
    "value",
    "ticketprice",
    "seatprice",
    "roomprice",
    "baseprice",
    *NIGHTLY,
)
CURRENCIES = ("pricecurrency", "currency", "currencycode")
POSITIONS = (
    "section",
    "sectionname",
    "seatsection",
    "seatingsection",
    "seatcategory",
    "seatposition",
    "seattype",
    "seat",
    "position",
    "tier",
)
LABELS = (
    *POSITIONS,
    "tickettype",
    "roomtype",
    "roomname",
    "room",
    "label",
    "name",
    "item",
    "type",
)
ROOM_FIELDS = ("rooms", "roomrates", "roomprices", "roomoptions", "roomtypes")
SEAT_FIELDS = (
    "seatprices",
    "seatingprices",
    "seatingsections",
    "seatingoptions",
    "seating",
    "sections",
    "seats",
    "ticketprices",
    "tickets",
    "tiers",
)
SUBOFFERS = ("offers", "pricespecification", "prices", "priceranges", "pricerange")
PRICED_FIELDS = frozenset((*LOW, *HIGH, *AMOUNTS, "usd", *SUBOFFERS))
NON_OPTIONS = frozenset(
    (
        *CURRENCIES,
        *LABELS,
        "id",
        "guests",
        "count",
        "quantity",
        "capacity",
        "available",
        "description",
        "unit",
        "tax",
        "fees",
        "estimated",
        "status",
    )
)


def first(row, keys):
    return next((row[k] for k in keys if row.get(k) is not None), None)


def listing_available(row):
    dates = normalized_fields(row.get("dates"))
    status = " ".join(
        str(row.get(k, ""))
        for k in ("availability", "status", "eventstatus", "salestatus", "ticketavailability")
    )
    status += " " + str(dates.get("status", ""))
    return (
        not UNAVAILABLE.search(re.sub(r"[\s_-]", "", status.lower()))
        and row.get("available") is not False
        and not row.get("soldout")
    )


def available(row):
    if not listing_available(row) or any(
        row.get(k) for k in ("conflict", "estimated", "isestimate", "isestimated")
    ):
        return False
    now = datetime.now(timezone.utc)
    for field in ("validfrom", "validthrough", "pricevaliduntil", "expiresat"):
        if not row.get(field):
            continue
        raw = str(row[field])
        try:
            if len(raw) == 10:
                boundary, current = date.fromisoformat(raw), now.date()
            else:
                boundary, current = datetime.fromisoformat(raw), now
                if boundary.tzinfo is None:
                    return False
            if (field == "validfrom" and boundary > current) or (
                field != "validfrom" and boundary < current
            ):
                return False
        except (ValueError, OverflowError):
            return False
    return True


def _label(row):
    value = first(row, LABELS)
    if isinstance(value, Mapping):
        value = value.get("name")
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return " ".join(str(value).split())[:120] or None
    return None


def _unit(category, row, context):
    if category in ("room", "base"):
        if row.get("pernight") is True or NIGHT.search(context):
            return "night"
        return "room"
    if re.search(r"(?:\bper |/)(?:person|adult|guest)\b", context, re.I):
        return "person"
    return {"menu": "item", "merchandise": "item", "admission": "person", "stay_total": "stay"}.get(
        category, category
    )


@dataclass(frozen=True)
class PriceContext:
    kind: str
    country: str
    code: str | None
    origin: str = "dataset"
    url: str | None = None

    @property
    def category(self):
        return {
            "event": "ticket",
            "stay": "base",
            "eat": "menu",
            "drink": "menu",
            "buy": "merchandise",
            "see": "admission",
            "do": "admission",
            "esim": "plan",
        }.get(self.kind, "price")

    def offer(self, raw, category=None, label=None):
        """Parse one scoped offer, keeping price, currency, qualifiers and label together."""
        category = category or self.category
        row = normalized_fields(raw) if isinstance(raw, Mapping) else {"price": raw}
        if not available(row):
            return None
        label = label or _label(row)
        if label and GENERIC_RATE.fullmatch(label):
            label = None
            if category == "room":
                category = "base"
        value = first(row, AMOUNTS)
        if isinstance(value, Mapping):
            nested = normalized_fields(value)
            row = {**row, **nested}
            if not available(nested):
                return None
            value = first(nested, AMOUNTS)
            label = label or _label(nested)
        code = first(row, CURRENCIES)
        code = currency(code, self.country) if code is not None else self.code
        if row.get("usd") is not None:
            code, value = "USD", row["usd"]
        info = " ".join(
            str(row.get(k) or "") for k in ("unit", "unittext", "unitcode", "pricetype", "basis")
        ).replace("_", " ")
        if any(k in row for k in NIGHTLY):
            info += " per night"
        plan = row.get("name") if label and label != row.get("name") else None
        context = f"{label or ''} {plan or ''} {info} {value if isinstance(value, str) else ''}"
        if EXCLUDE.search(context) or re.search(
            r"\b(?:fees?|tax|taxes|tips?|add.on)\b", context, re.I
        ):
            return None
        if category in ("room", "base") and (
            NON_ROOM_RATE.search(context)
            or NOT_ROOM.search(context)
            or re.search(
                r"\b(?:weeks?|months?|\d+\s+nights?|breakfast|extra bed|dinner|lunch)\b|/\s*(?:person|guest|adult)\b",
                context,
                re.I,
            )
        ):
            return None
        if any(k in row for k in LOW + HIGH):
            low, high = amount(first(row, LOW)), amount(first(row, HIGH))
            if (
                low is None
                or not code
                or (any(k in row for k in HIGH) and (high is None or high < low))
            ):
                return None
        elif isinstance(value, str) and amount(value) is None:
            parsed = parse_money(value, self.country, code)
            if not parsed:
                return None
            low, high, code, parsed_label = parsed
            if (
                not label
                and parsed_label
                and not GENERIC_RATE.fullmatch(parsed_label)
                and not re.fullmatch(
                    r"(?:per )?(?:night|person|ticket|adult|guest)", parsed_label, re.I
                )
            ):
                label = parsed_label[:120]
        else:
            low = amount(value)
            if low is None or not code:
                return None
            high = low
        if row.get("fromprice") is True and high == low:
            high = None
        if category == "base" and label and (ROOM.search(label) or ROOM_LABEL.search(label)):
            category = "room"
        if category == "room" and not label:
            return None
        if low == 0 and (high is None or category in ("base", "room", "stay_total", "plan")):
            return None
        guests = row.get("guests")
        guests = guests if type(guests) is int and 0 < guests < 100 else None
        source = (
            self.url if self.origin == "source" else absolute("", row.get("source")) or self.url
        )
        return Price(
            category,
            label,
            code,
            low,
            high,
            _unit(category, row, context),
            self.origin,
            source,
            guests,
        )

    def options(self, entries, category=None, *, keyed=False, named_only=False, terms=None):
        """Only explicit price maps may use dictionary keys as room/seat names."""
        for label, item in _entries(entries, keyed):
            if (
                named_only
                and not label
                and not isinstance(item, Mapping)
                and not (isinstance(item, str) and parse_money(item, self.country))
            ):
                # A ticket count, section number or room name alone is not a rate.
                continue
            yield from self._offers(item, category, label, terms or {}, 0)

    def _offers(self, item, category, label, inherited, depth):
        row = normalized_fields(item) if isinstance(item, Mapping) else {"price": item}
        if not available(row):
            return
        if first(row, CURRENCIES) is not None:
            inherited = {k: v for k, v in inherited.items() if k != "currency"}
        row = {**inherited, **row}
        label = label or _label(row)
        if self.kind == "event" and first(row, POSITIONS) is not None:
            category = "ticket"
        if PRICED_FIELDS.intersection(row):
            if price := self.offer(row, category, label):
                yield price
        if depth >= 3:
            return
        terms = {
            k: row[k] for k in ("unit", "pernight", "guests", "source", "fromprice") if k in row
        }
        if code := first(row, CURRENCIES):
            terms["currency"] = code
        for field in SUBOFFERS:
            for child in values(row.get(field)):
                # A fare or rate plan must not overwrite the parent section or room.
                preserve = (
                    category in ("room", "ticket") and label and not GENERIC_RATE.fullmatch(label)
                )
                name = label if preserve else _label(normalized_fields(child)) or label
                yield from self._offers(child, category, name, terms, depth + 1)


def _entries(entries, keyed):
    fields = normalized_fields(entries)
    if (
        keyed
        and isinstance(entries, Mapping)
        and PRICED_FIELDS.isdisjoint(fields)
        and NON_OPTIONS.isdisjoint(fields)
    ):
        for label, entry in islice(entries.items(), 128):
            if isinstance(label, str) and label.strip():
                for item in values(entry) or (None,):
                    yield label, item
    else:
        for item in values(entries):
            yield None, item


def price_context(row, sources: Sources):
    kind = str(row.get("kind") or row.get("category") or row.get("type") or "").lower()
    if sources.event or kind in ("event", "concert", "festival", "sports"):
        kind = "event"
    elif kind in (
        "stay",
        "accommodation",
        "accommodations",
        "hotel",
        "hostel",
        "resort",
        "lodging",
    ) or any(row.get(k) for k in ROOM_FIELDS):
        kind = "stay"
    elif not kind and (row.get("priceranges") or any(row.get(k) for k in SEAT_FIELDS)):
        kind = "event"
    else:
        kind = {
            "restaurant": "eat",
            "food": "eat",
            "bar": "drink",
            "shopping": "buy",
            "mall": "buy",
            "heritage": "see",
            "culture": "see",
        }.get(kind, kind)
    country = str(row.get("country") or row.get("countrycode") or "").upper()
    return PriceContext(
        kind,
        country,
        currency(first(row, CURRENCIES), country),
        url=absolute("", row.get("source") or row.get("sourceurl")),
    )


def _stay_total(raw, ctx):
    try:
        quote = Quote.model_validate(raw)
    except ValidationError:
        return None
    if (
        quote.expires_at <= datetime.now(timezone.utc)
        or quote.checkout <= quote.checkin
        or quote.checkin < date.today()
    ):
        return None
    price = ctx.offer(
        {
            "usd": quote.total_usd_including_fees,
            "guests": quote.guests,
            "source": quote.booking_url,
        },
        "stay_total",
    )
    if price:
        terms = StayTerms(
            quote.checkin.isoformat(),
            quote.checkout.isoformat(),
            quote.rooms,
            quote.expires_at.isoformat(),
        )
        return replace(price, stay=terms)
    return None


def _block_prices(block, ctx):
    if not available(block):
        return
    if first(block, CURRENCIES) is not None:
        ctx = replace(ctx, code=currency(first(block, CURRENCIES), ctx.country))
    # Provider spend levels (notably Foursquare's 1–4) are not monetary prices.
    if "fsqplaceid" not in block:
        for field in (
            "price",
            "publishedprice",
            "baseprice",
            "baserate",
            *NIGHTLY,
            "ticketprice",
        ):
            raw = block.get(field)
            if raw is None:
                continue
            entries = (
                re.split(r"[;\n]|,\s+", raw, maxsplit=128) if isinstance(raw, str) else values(raw)
            )
            for value in entries[:128]:
                terms = {
                    k: block[k]
                    for k in ("pernight", "unit", "fromprice", "pricetype", "basis")
                    if k in block
                }
                terms[field if field in AMOUNTS else "price"] = value
                if price := ctx.offer(terms):
                    yield price
        if any(k in block for k in PRICE_LOW):
            if price := ctx.offer(
                {k: block[k] for k in (*LOW, *HIGH, "unit", "pernight") if k in block}
            ):
                yield price
    for field in SUBOFFERS:
        yield from ctx.options(block.get(field), keyed=field == "prices")
    if ctx.kind == "stay":
        terms = {k: block[k] for k in ("unit", "pernight") if k in block}
        for field in ROOM_FIELDS:
            yield from ctx.options(
                block.get(field),
                "room",
                keyed=True,
                named_only=field in ("rooms", "roomtypes", "roomoptions"),
                terms=terms,
            )
        if block.get("quote") and (price := _stay_total(block["quote"], ctx)):
            yield price
    elif ctx.kind == "event":
        for field in SEAT_FIELDS:
            yield from ctx.options(
                block.get(field), "ticket", keyed=True, named_only=not field.endswith("prices")
            )
    else:
        yield from ctx.options(block.get("menuitems"), "menu")
        yield from ctx.options(block.get("merchandise"), "merchandise")
    if ctx.kind != "stay" and "visitpriceperpersonusd" in block:
        if price := ctx.offer({"usd": block["visitpriceperpersonusd"], "unit": "per person"}):
            yield price
    if block.get("isaccessibleforfree") is True or block.get("isfree") is True:
        if price := ctx.offer("Free"):
            yield price


def _blocks(row):
    details = normalized_fields(row.get("details"))
    return [
        row,
        details,
        normalized_fields(row.get("inventory")),
        normalized_fields(details.get("inventory")),
        normalized_fields(details.get("officialsite")),
        normalized_fields(row.get("properties")),
    ]


def _option_names(blocks, kind):
    fields = ROOM_FIELDS if kind == "stay" else SEAT_FIELDS if kind == "event" else ()
    for block in blocks:
        if not available(block):
            continue
        for field in fields:
            for name, value in _entries(block.get(field), keyed=True):
                if name:
                    if available(normalized_fields(value)):
                        yield key(name)
                    continue
                if isinstance(value, str):
                    if field in (
                        "roomtypes",
                        "sections",
                        "seats",
                        "seating",
                        "tiers",
                    ) and not (CODE_TOKEN.search(value) or re.search(r"[$£€]|\b\d+[.,]\d+", value)):
                        yield key(value)
                else:
                    row = normalized_fields(value)
                    if (
                        available(row)
                        and (label := _label(row))
                        and not GENERIC_RATE.fullmatch(label)
                    ):
                        yield key(label)


def dataset_prices(row: Mapping, sources: Sources):
    """Return published amounts and the explicitly advertised options still lacking rates."""
    ctx = price_context(row, sources)
    blocks = _blocks(row)
    prices = tuple(dict.fromkeys(price for block in blocks for price in _block_prices(block, ctx)))
    missing = set(_option_names(blocks, ctx.kind)) - {key(p.label) for p in prices if p.label}
    return ctx, prices, missing
