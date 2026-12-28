"""Build one immutable, geographically diverse homepage pool per seven-day window."""

import json
import logging
import random
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, datetime
from hashlib import sha256
from itertools import islice
from time import time

from travel.images import ImagePolicy, resolve_listing
from travel.planning.hotel_http import absolute
from travel.planning.inventory import inventory

from . import stay_store
from .stay_store import POOL_SIZE, batch_at
from .weekly import COUNTRIES, WEEK, ZONE, ensure_week, purge_due, sunday, target_days

POLICY = ImagePolicy(max_side=960)
logger = logging.getLogger(__name__)
UNSUITABLE = re.compile(
    r"\b(?:permanently closed|closed (?:until|since|for|down)|no longer (?:open|operating)|"
    r"destroyed|demolished|burned down|burnt down|out of business)\b",
    re.I,
)
HISTORIC_RATE = re.compile(
    r"\b(?:19|20)\d{2}\b(?=\s*(?:rates?|prices?|\)))|\b(?:as of|in) ((?:19|20)\d{2})\b", re.I
)
STAY_TYPE = re.compile(
    r"\b(b&b|bed (?:and|&) breakfast|resort|hostel|hotel|motel|guest ?house|inn|"
    r"lodge|villa|chalet|apartment|ryokan|cottage|cabin|bungalow|campground|hut|suites)\b",
    re.I,
)


def stay_type(row):
    supplied = (row.get("stay_type") or "").strip()
    if supplied.lower() not in (
        "",
        "other",
        "unknown",
        "accommodation",
        "accommodations",
        "lodging",
        "stay",
    ):
        return supplied
    for value in (row.get("name"), row.get("description")):
        match = STAY_TYPE.search(value or "")
        if match:
            return match[0].title()
    return "Hotel"


def candidates():
    with inventory() as db:
        rows = db.execute("""
            SELECT payload FROM place WHERE kind='stay' AND
            (json_array_length(payload,'$.photos') > 0 OR json_extract(payload,'$.website') IS NOT NULL
             OR json_extract(payload,'$.booking_url') IS NOT NULL)
        """)
        for (payload,) in rows:
            yield json.loads(payload)


def country_queues(records, rng, previous):
    groups = defaultdict(list)
    recent = str(date.today().year - 2)
    for row in records:
        country = row.get("country")
        if country not in COUNTRIES or not all(row.get(k) for k in ("id", "city", "name")):
            continue
        if row.get("kind") != "stay" or not listing_url(row):
            continue
        if UNSUITABLE.search(row.get("description") or ""):
            continue
        published = row.get("published_price") or ""
        if HISTORIC_RATE.search(published) or re.search(
            r"\b(?:over|weekends?|summer|winter|low season|high season)\b", published, re.I
        ):
            continue
        updated = row.get("last_updated") or ""
        if updated and updated < recent:
            continue
        # Prioritize direct evidence and avoid redisplaying last week's properties.
        priority = (
            row["id"] not in previous,
            bool(row.get("photos")),
            bool(published),
            bool(row.get("website")),
            bool(updated),
            rng.random(),
        )
        groups[country].append((priority, row))
    for group in groups.values():
        group.sort(key=lambda item: item[0])
    return groups


def country_order(groups, rng):
    """Interleave continents rather than weighting countries by inventory size."""
    continents = defaultdict(list)
    for code, group in groups.items():
        if group:
            continents[COUNTRIES[code]["continentcode"]].append(code)
    for codes in continents.values():
        codes.sort(key=lambda code: (*groups[code][-1][0][:3], rng.random()))
    while continents:
        priority = max(groups[codes[-1]][-1][0][:3] for codes in continents.values())
        for region in rng.sample(list(continents), len(continents)):
            if groups[continents[region][-1]][-1][0][:3] != priority:
                continue
            yield continents[region].pop()
            if not continents[region]:
                del continents[region]


def listing_url(row):
    for field in ("website", "booking_url", "source"):
        if link := absolute("", row.get(field)):
            return link
    return None


def coordinates(row):
    lat, lon = row.get("lat"), row.get("lon")
    if type(lat) not in (int, float) or type(lon) not in (int, float):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return {"lat": lat, "lon": lon}


def verify(row):
    point = coordinates(row)
    if not point:
        return None
    result = resolve_listing(row, POLICY)
    if not result.image:
        return None
    prices = [
        p for p in result.prices if p.category in ("base", "room") and p.minimum > 0 and p.currency
    ]
    if not prices:
        return None
    # Present a single published offer; don't combine distinct room types or currencies.
    price = min(
        prices,
        key=lambda p: (
            bool(p.label),
            p.unit != "night",
            p.currency != prices[0].currency,
            p.minimum,
        ),
    )
    image = result.image.content
    code = row["country"]
    stay = {
        **point,
        "id": row["id"],
        "name": row["name"],
        "city": row["city"],
        "country": code,
        "countryName": COUNTRIES[code]["name"],
        "type": stay_type(row),
        "url": listing_url(row),
        "price": asdict(price),
        "source": absolute("", row.get("source")),
        "attribution": row.get("attribution"),
        "photoSource": result.page_url or result.image_url or listing_url(row),
        "photo": sha256(image).hexdigest(),
    }
    return stay, image


def select_pool(records, previous=(), *, rng=None, check=verify):
    rng = rng or random.SystemRandom()
    groups = country_queues(records, rng, set(previous))
    selected = []
    photos = set()
    with ThreadPoolExecutor(max_workers=4) as workers:
        # Give each country a turn before retrying another property in that country.
        for _ in range(4):
            order = country_order(groups, rng)
            while len(selected) < POOL_SIZE:
                batch = list(islice(order, min(4, POOL_SIZE - len(selected))))
                if not batch:
                    break
                pending = [(code, workers.submit(check, groups[code].pop()[1])) for code in batch]
                for code, future in pending:
                    result = future.result()
                    if not result or result[0]["photo"] in photos:
                        continue
                    selected.append(result)
                    photos.add(result[0]["photo"])
                    del groups[code]
                    logger.info("Verified weekly stay %d/%d: %s", len(selected), POOL_SIZE, code)
            if len(selected) == POOL_SIZE:
                rng.shuffle(selected)
                return selected
    raise RuntimeError(
        f"Only {len(selected)} distinct verified stays; not publishing a partial pool"
    )


def read_pool(now):
    with stay_store.engine.connect() as db:
        return batch_at(db, sunday(datetime.fromtimestamp(now, ZONE).date()))


def refresh(now=None):
    with stay_store.refresh_connection() as db:
        if db is None:
            return False
        now = now or datetime.fromtimestamp(time(), ZONE)
        purge_due(db, now.date())
        for week in dict.fromkeys(sunday(day) for day in target_days(now)):
            ensure_week(db, week)
            current = batch_at(db, week)
            previous = None if current else batch_at(db, week - WEEK)
            db.commit()
            if current:
                continue
            selected = select_pool(
                candidates(), [s["id"] for s in previous["stays"]] if previous else []
            )
            with db.begin():
                stay_store.save_batch(db, week, selected)
        return True


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not refresh():
        raise SystemExit("Accommodation refresh in progress")
