"""Select dated performances and festivals with independently usable ticket and image data."""

import logging
import random
import re
import sqlite3
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date
from hashlib import sha256

from fastapi import HTTPException

from travel.core.settings import settings
from travel.images import ImagePolicy, resolve_listing
from travel.planning.hotel_http import absolute

from .event_store import offline_events, store_path
from .events import discovery_page
from .international_events import international_events
from .weekly import COUNTRIES

DAILY_COUNT = 10
POLICY = ImagePolicy(max_side=960)
FESTIVAL = re.compile(r"\b(?:fest(?:ival)?s?|carnival|fiesta|matsuri|mardi gras)\b", re.I)
CULTURE = re.compile(
    r"\b(?:jazz|folk|ballet|opera|dance|salsa|flamenco|classical|theatre|world|cultural|heritage|orchestra|gospel|blues)\b",
    re.I,
)
EXCLUDE = re.compile(
    r"\b(?:parking|fast lane|add[- ]?on|upsell|vip upgrade|not an event ticket|test event)\b", re.I
)
logger = logging.getLogger(__name__)


def sources(day: date):
    stamp = day.isoformat()
    yield international_events(day)
    if store_path().is_file():
        try:
            yield offline_events(start=stamp, end=stamp, limit=1000, include_prices=True)
        except (OSError, sqlite3.Error):
            logger.warning("Local event feed unavailable for %s", day)
    if not settings.ticketmaster_api_key:
        return
    # TicketWeb typically publishes ticket bands; supplement from the whole Discovery catalog.
    for filters in (
        {"source": "ticketweb"},
        {"classificationName": "Arts & Theatre", "locale": "*"},
    ):
        try:
            data = discovery_page(
                {
                    "localStartDateTime": f"{stamp}T00:00:00,{stamp}T23:59:59",
                    "size": 200,
                    **filters,
                }
            )
            yield data.get("_embedded", {}).get("events", [])
        except HTTPException as exc:
            if exc.status_code == 429:
                return
            logger.warning("Event feed unavailable for %s (%s)", day, exc.status_code)


def candidate(row, day):
    dates = row.get("dates") or {}
    start = dates.get("start") or {}
    if (
        start.get("localDate") != day.isoformat()
        or start.get("dateTBA")
        or start.get("dateTBD")
        or row.get("test")
        or ((dates.get("status") or {}).get("code") or "").lower() not in ("onsale", "scheduled")
    ):
        return None
    name = " ".join((row.get("name") or "").split())
    url = absolute("", row.get("url"))
    venues = (row.get("_embedded") or {}).get("venues") or []
    if not name or not row.get("id") or not url or not venues or EXCLUDE.search(name):
        return None
    venue = venues[0]
    city = (venue.get("city") or {}).get("name")
    country = (venue.get("country") or {}).get("countryCode")
    if not city or country not in COUNTRIES:
        return None
    classification = (row.get("classifications") or [{}])[0]
    labels = [(classification.get(k) or {}).get("name") for k in ("genre", "segment")]
    label = next(
        (v for v in labels if v and v not in ("Undefined", "Other", "Miscellaneous")), "Live event"
    )
    if FESTIVAL.search(name):
        label = "Festival"
    # A zeroed provider range is often an absent price, not free admission.
    bands = [
        p
        for p in row.get("priceRanges") or []
        if isinstance(p, dict)
        and re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?", str(p.get("min")))
        and float(p["min"]) > 0
    ]
    local_time = start.get("localTime")
    if start.get("timeTBA") or not re.fullmatch(
        r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", local_time or ""
    ):
        local_time = None
    return {
        "id": row["id"],
        "name": name,
        "kind": "event",
        "url": url,
        "country": country,
        "city": city,
        "venue": venue.get("name"),
        "type": label,
        "day": day.isoformat(),
        "time": local_time,
        "images": row.get("images"),
        "priceRanges": bands,
    }


def verify(item):
    resolved = resolve_listing({**item, "startDate": item["day"]}, POLICY)
    if not resolved.image:
        return None
    price = next(
        (p for p in resolved.price_ranges if p.unit == "ticket" and p.currency and p.minimum > 0),
        None,
    )
    if not price:
        return None
    image = resolved.image.content
    listing = {k: v for k, v in item.items() if k not in ("images", "priceRanges", "kind")}
    listing.update(
        continent=COUNTRIES[item["country"]]["continentcode"],
        countryName=COUNTRIES[item["country"]]["name"],
        photo=sha256(image).hexdigest(),
        photoSource=resolved.page_url or resolved.image_url or item["url"],
        price=asdict(price),
        options=[asdict(p) for p in resolved.option_ranges if p.currency == price.currency],
    )
    return listing, image


def priority(item):
    if item["type"] == "Festival":
        return 0
    if CULTURE.search(item["name"] + " " + item["type"]):
        return 1
    return 2


def country_order(countries, prior, rng):
    """Interleave continents and favor countries not yet featured this week."""
    counts = Counter(e.get("country") for e in prior)
    regions = defaultdict(list)
    for country in countries:
        regions[COUNTRIES[country]["continentcode"]].append(country)
    for codes in regions.values():
        codes.sort(key=lambda code: (counts[code], rng.random()), reverse=True)
    while regions:
        for region in rng.sample(list(regions), len(regions)):
            yield regions[region].pop()
            if not regions[region]:
                del regions[region]


def select_day(day, prior, *, count=DAILY_COUNT, feeds=sources, check=verify):
    ids = {e["id"] for e in prior}
    photos = {e["photo"] for e in prior}
    names = {e["name"].casefold() for e in prior}
    rng = random.SystemRandom()
    groups = defaultdict(list)
    for rows in feeds(day):
        for row in rows:
            item = candidate(row, day)
            if item and item["id"] not in ids and item["name"].casefold() not in names:
                groups[item["country"]].append(item)
    for group in groups.values():
        group.sort(
            key=lambda item: (not item["priceRanges"], priority(item), rng.random()), reverse=True
        )

    chosen = []
    counts = Counter()
    attempts = Counter()
    order = list(country_order(groups, prior, rng))
    with ThreadPoolExecutor(max_workers=8) as workers:
        # Give underrepresented markets another chance when a photo or price fails.
        # Never publish a single-country fallback when a provider goes offline.
        for limit in (1, 2):
            for _ in range(6):
                pending = {}
                # When just one slot remains, try several markets rather than
                # spending the remaining rounds on one bad listing at a time.
                batch_size = max(3, count - len(chosen))
                for code in order:
                    if counts[code] >= limit:
                        continue
                    while groups[code]:
                        item = groups[code].pop()
                        if item["id"] not in ids and item["name"].casefold() not in names:
                            pending[code] = workers.submit(check, item)
                            attempts[code] += 1
                            break
                    if len(pending) == batch_size:
                        break
                if not pending:
                    break
                for code, future in pending.items():
                    result = future.result()
                    if not result:
                        continue
                    event, image = result
                    if (
                        event["id"] in ids
                        or event["photo"] in photos
                        or event["name"].casefold() in names
                    ):
                        continue
                    ids.add(event["id"])
                    photos.add(event["photo"])
                    names.add(event["name"].casefold())
                    counts[code] += 1
                    chosen.append((event, image))
                    if len(chosen) == count:
                        return chosen
                order.sort(
                    key=lambda code: (
                        counts[code],
                        not groups[code] or not groups[code][-1]["priceRanges"],
                        attempts[code],
                    )
                )
    raise RuntimeError(f"Only {len(chosen)} verified events for {day}; skipping incomplete day")
