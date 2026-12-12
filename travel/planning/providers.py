"""Bounded, read-only place and event enrichment. No traveler identities are sent."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import lru_cache
import json
from time import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fastapi import HTTPException
from travel.catalog.events import discovery_events
from travel.core.settings import settings
from travel.search.geography import distance
from .places import Place
from .preferences import canonical


def local_time(data):
    if (
        data.get("dateTBD")
        or data.get("timeTBA")
        or data.get("timeTBD")
        or data.get("noSpecificTime")
    ):
        return None
    if data.get("localDate") and data.get("localTime"):
        return datetime.fromisoformat(data["localDate"] + "T" + data["localTime"])
    return None


@lru_cache(maxsize=256)
def city_events(city: str, country: str, start: date, end: date, hour: int):
    raw = discovery_events(
        {
            "city": city,
            "countryCode": country,
            "size": 100,
            "localStartDateTime": start.isoformat()
            + "T00:00:00,"
            + end.isoformat()
            + "T23:59:59",
        }
    )
    events = []
    for e in raw:
        dates = e.get("dates", {})
        if dates.get("status", {}).get("code") in {
            "cancelled",
            "canceled",
            "postponed",
        }:
            continue
        begin = local_time(dates.get("start", {}))
        if not begin or not start <= begin.date() <= end:
            continue
        section = next(iter(e.get("classifications", [])), {})
        genres = [
            section.get(k, {}).get("name", "").lower()
            for k in ("segment", "genre", "subGenre")
        ]
        category = next(
            (
                g
                for g in ("comedy", "festival", "music", "sports", "theatre")
                if any(g in v for v in genres + [e["name"].lower()])
            ),
            next((g for g in genres if g), "event"),
        )
        for v in e.get("_embedded", {}).get("venues", []):
            xy = v.get("location", {})
            if not xy.get("latitude") or not xy.get("longitude"):
                continue
            events.append(
                Place(
                    id="tm:" + e["id"],
                    name=e["name"],
                    kind="event",
                    country=country,
                    city=city,
                    lat=float(xy["latitude"]),
                    lon=float(xy["longitude"]),
                    tags=genres + [category],
                    address=v.get("address", {}).get("line1"),
                    description=e.get("info") or e.get("description"),
                    event_category=category,
                    event_start=begin,
                    event_end=local_time(dates.get("end", {})),
                    booking_url=e.get("url"),
                    seat_map=e.get("seatmap", {}).get("staticUrl"),
                    photos=[p["url"] for p in e.get("images", []) if p.get("url")],
                    source=e["url"],
                    attribution="Ticketmaster Discovery",
                    details={
                        k: e[k]
                        for k in (
                            "priceRanges",
                            "sales",
                            "accessibility",
                            "ticketLimit",
                            "pleaseNote",
                            "ageRestrictions",
                            "products",
                            "promoter",
                            "dates",
                            "classifications",
                        )
                        if k in e
                    }
                    | {
                        "venue": v.get("name"),
                        "venue_details": v,
                        "venue_url": v.get("url"),
                    },
                )
            )
            break
    return events


enrichment_pool = ThreadPoolExecutor(
    max_workers=3, thread_name_prefix="travelwise-places"
)


def shortlist_enrichment(stays, first, nights, wants_events, live, radius):
    """Deduplicate city/date queries across anchors and bound simultaneous provider traffic."""
    events, nearby = {}, {}
    hour = int(time() // 3600)
    for stay in stays:
        city = (stay.city, stay.country)
        if live and first and wants_events and city not in events:
            events[city] = enrichment_pool.submit(
                city_events, *city, first, first + timedelta(days=nights), hour
            )
        if live and settings.foursquare_places_api_key:
            nearby[stay.id] = enrichment_pool.submit(
                local_places, round(stay.lat, 3), round(stay.lon, 3), hour
            )
    notes, result = set(), {}
    for stay in stays:
        data = []
        status = (
            "requires live data and exact dates" if wants_events else "not requested"
        )
        for future, provider in (
            (nearby.get(stay.id), "Foursquare"),
            (events.get((stay.city, stay.country)), "Ticketmaster"),
        ):
            if future is None:
                continue
            try:
                records = future.result()
                data.extend(
                    p
                    for p in records
                    if p.country == stay.country
                    and distance(stay.lat, stay.lon, p.lat, p.lon) <= radius
                )
                if provider == "Ticketmaster":
                    status = "available"
            except (HTTPException, OSError, ValueError, KeyError, TypeError):
                notes.add(f"{provider} enrichment unavailable.")
                if provider == "Ticketmaster":
                    status = "unavailable"
        result[stay.id] = data, status
    return result, sorted(notes)


@lru_cache(maxsize=128)
def local_places(lat, lon, hour):
    # This is a Places API service key, not the Foursquare bulk-download credential.
    token = settings.foursquare_places_api_key.get_secret_value()
    fields = (
        "fsq_place_id,name,latitude,longitude,categories,location,description,website,tel,"
        "rating,price,menu,photos,tips,hours,attributes,tastes,place_actions"
    )
    url = "https://places-api.foursquare.com/places/search?" + urlencode(
        {"ll": f"{lat},{lon}", "radius": 10000, "limit": 50, "fields": fields}
    )
    req = Request(
        url,
        headers={
            "Authorization": "Bearer " + token,
            "X-Places-Api-Version": "2025-06-17",
        },
    )
    with urlopen(req, timeout=5) as r:
        data = json.load(r)
    places = []
    for row in data["results"]:
        categories = [c["name"] for c in row.get("categories", [])]
        text = " ".join(categories).lower()
        groups = [
            ("eat", ("restaurant", "diner", "bakery", "café")),
            ("drink", ("bar", "coffee", "pub")),
            ("buy", ("store", "mall", "market", "shop")),
            ("see", ("museum", "gallery", "monument")),
            ("do", ("park", "trail", "gym", "beach", "spa")),
        ]
        kind = next((k for k, words in groups if any(w in text for w in words)), None)
        location = row.get("location", {})
        if (
            not kind
            or not location.get("country")
            or row.get("latitude") is None
            or row.get("longitude") is None
        ):
            continue
        pid = row["fsq_place_id"]
        places.append(
            Place(
                id="fsq:" + pid,
                name=row["name"],
                kind=kind,
                lat=row["latitude"],
                lon=row["longitude"],
                city=location.get("locality") or "",
                country=location["country"],
                source=f"https://foursquare.com/v/{pid}",
                attribution="Foursquare",
                tags=[canonical(c) for c in categories],
                address=location.get("formatted_address"),
                description=row.get("description"),
                website=row.get("website"),
                phone=row.get("tel"),
                rating_out_of_five=row["rating"] / 2
                if row.get("rating") is not None
                else None,
                menu=row.get("menu"),
                hours=row.get("hours", {}).get("display"),
                reviews=[t["text"] for t in row.get("tips", []) if t.get("text")],
                photos=[
                    p["prefix"] + "original" + p["suffix"]
                    for p in row.get("photos", [])
                    if p.get("prefix") and p.get("suffix")
                ],
                details={
                    k: row[k]
                    for k in (
                        "categories",
                        "price",
                        "hours",
                        "attributes",
                        "place_actions",
                        "tastes",
                    )
                    if k in row
                },
            )
        )
    return places
