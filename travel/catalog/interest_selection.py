"""Build diverse, non-repeating discovery cards from the read-only guide inventory."""

import json
import logging
import random
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
from itertools import islice

from travel.images import resolve_image, resolve_listing
from travel.images.prices import dataset_prices
from travel.images.sources import dataset_sources, normalized_fields
from travel.planning.inventory import inventory

from .event_selection import DAILY_COUNT, country_order
from .weekly import COUNTRIES
from .weekly_stays import HISTORIC_RATE, POLICY, UNSUITABLE, listing_url, stay_type

QUOTAS = {
    "supermarket": 2,
    "stay": 9,
    "restaurant": 8,
    "shopping": 10,
    "heritage": 11,
    "event": DAILY_COUNT,
}
PER_DAY = sum(QUOTAS.values())
HERITAGE = re.compile(
    r"\b(?:unesco|heritage|museum|museo|castle|cathedral|palace|monastery|archaeolog\w*|"
    r"temple|mosque|synagogue|shrine|abbey|ruins|ancient|fortress|citadel|pagoda|"
    r"histori[ck]\w*|château|basilica|memorial|pyramid|fort|church|old town)\b",
    re.I,
)
GROCERY = re.compile(
    r"\b(?:supermarket|hypermarket|grocery|supermercado|minimart|interspar|tesco|"
    r"aldi|lidl|carrefour|sainsbury.?s|whole foods|k-market|econsave|northmart|"
    r"morriss?ons|woolworths|waitrose|uwajimaya|coop abc|kaufland|rewe|edeka)\b",
    re.I,
)
STORE = re.compile(r"\b(?:mall|shopping cent(?:re|er)|plaza|market hall|shopping complex)\b", re.I)
EAT = re.compile(
    r"\b(?:restaurant|diner|dining|cuisine|bistro|café|cafe|kitchen|bakery|pizza|grill|seafood|steak|ramen|noodle|eatery|sushi|barbecue|bbq|meals?|dishes|lunch|dinner)\b",
    re.I,
)
SHOP = re.compile(
    r"\b(?:mall|market|baza+ar|souk|souq|shopping|shops?|stores?|outlet|boutique|mercado|plaza|crafts?|galleria|retail|department store)\b",
    re.I,
)
logger = logging.getLogger(__name__)


def category_for(row):
    name = row["name"]
    description = row.get("description") or ""
    text = f"{name} {description}"
    if row["kind"] == "stay":
        return "stay"
    if row["kind"] == "see" and HERITAGE.search(text):
        return "heritage"
    if row["kind"] == "eat" and EAT.search(text):
        return "restaurant"
    if row["kind"] == "buy":
        grocery = GROCERY.search(name) or (
            GROCERY.search(description[:36])
            and not re.match(r"(?:has|contains|includes|services|with)\b", description, re.I)
            and not STORE.search(description)
        )
        if not STORE.search(name) and grocery:
            return "supermarket"
        if SHOP.search(text):
            return "shopping"
    return None


def identity(item):
    return " ".join(item["name"].casefold().split())


class Exclusions:
    def __init__(self, records=()):
        self.ids = set()
        self.photos = set()
        self.names = set()
        for item in records:
            self.add(item)

    def contains(self, item):
        return (
            item["id"] in self.ids
            or identity(item) in self.names
            or item.get("photo") in self.photos
        )

    def add(self, item):
        self.ids.add(item["id"])
        self.names.add(identity(item))
        self.photos.add(item["photo"])


def places(excluded, categories):
    with inventory() as db:
        for (payload,) in db.execute("""
            SELECT payload FROM place WHERE kind IN ('buy','eat','stay','see') AND
            (json_array_length(payload,'$.photos')>0 OR
             (kind='buy' AND json_extract(payload,'$.website') IS NOT NULL AND
              (payload LIKE '%supermarket%' OR payload LIKE '%grocery%' OR payload LIKE '%hypermarket%')))
        """):
            row = json.loads(payload)
            if row.get("country") not in COUNTRIES or not all(
                row.get(k) for k in ("id", "name", "city")
            ):
                continue
            category = category_for(row)
            if category not in categories or excluded.contains(row) or not listing_url(row):
                continue
            if UNSUITABLE.search(row.get("description") or "") or HISTORIC_RATE.search(
                row.get("published_price") or ""
            ):
                continue
            if (
                category not in ("shopping", "supermarket")
                and not row.get("published_price")
                and not row.get("website")
            ):
                continue
            yield category, row


def ordered_candidates(rows, rng):
    groups = defaultdict(list)
    for row in rows:
        groups[row["country"]].append(row)
    for queue in groups.values():
        rng.shuffle(queue)
        queue.sort(
            key=lambda r: (
                bool(r.get("photos")),
                bool(r.get("published_price")),
                r.get("last_updated") or "",
            )
        )
    while groups:
        preferred = max(
            (bool(q[-1].get("photos")), bool(q[-1].get("published_price"))) for q in groups.values()
        )
        codes = [
            code
            for code, q in groups.items()
            if (bool(q[-1].get("photos")), bool(q[-1].get("published_price"))) == preferred
        ]
        for code in country_order(codes, [], rng):
            yield groups[code].pop()
            if not groups[code]:
                del groups[code]


def verify_place(category, row):
    # A shop is a destination, not a specific product. Never invent an admission
    # price or present the price of a product as the cost of visiting the store.
    if category in ("supermarket", "shopping"):
        result = resolve_image(row, POLICY)
        _, prices, _ = dataset_prices(normalized_fields(row), dataset_sources(row))
    else:
        result = resolve_listing(row, POLICY)
        prices = result.prices
        if not prices:
            return None
    if not result.image:
        return None
    if category == "stay":
        prices = [
            p for p in prices if p.category in ("base", "room") and p.currency and p.minimum > 0
        ]
        if not prices:
            return None
    image = result.image.content
    code = row["country"]
    labels = {
        "heritage": "Cultural heritage",
        "supermarket": "Supermarket",
        "shopping": "Shopping",
        "restaurant": "Restaurant",
    }
    listing = {
        "id": row["id"],
        "name": row["name"].strip(),
        "category": category,
        "type": stay_type(row) if category == "stay" else labels[category],
        "city": row["city"],
        "country": code,
        "countryName": COUNTRIES[code]["name"],
        "continent": COUNTRIES[code]["continentcode"],
        "url": listing_url(row),
        "source": row.get("source"),
        "attribution": row.get("attribution"),
        "photoSource": result.page_url or result.image_url or listing_url(row),
        "photo": sha256(image).hexdigest(),
        "price": asdict(prices[0]) if prices else None,
    }
    return listing, image


def select_places(needs, excluded, *, records=places, check=verify_place):
    groups = defaultdict(list)
    rng = random.SystemRandom()
    for category, row in records(excluded, needs):
        groups[category].append(row)
    queues = {key: ordered_candidates(groups[key], rng) for key in needs}
    counts = defaultdict(int)
    with ThreadPoolExecutor(max_workers=10) as workers:
        while queues:
            batch = []
            for key in list(queues):
                take = min(needs[key] - counts[key], max(2, 10 // len(queues)))
                rows = list(islice(queues[key], take))
                if not rows:
                    del queues[key]
                    continue
                batch.extend(
                    (key, workers.submit(check, key, row))
                    for row in rows
                    if not excluded.contains(row)
                )
            for key, future in batch:
                try:
                    result = future.result()
                except (ValueError, TypeError, KeyError, OSError):
                    logger.warning("Rejected malformed %s listing", key)
                    continue
                if not result or excluded.contains(result[0]):
                    continue
                excluded.add(result[0])
                counts[key] += 1
                yield result
