"""Foursquare Places search and enrichment for shortlisted trips."""

import re
from collections import OrderedDict
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import httpx

from travel.core.settings import settings
from travel.search.geography import distance, normalize

from .places import Place
from .preferences import canonical

PRO_FIELDS = "fsq_place_id,name,latitude,longitude,categories,location,website,tel,date_closed"
PREMIUM_FIELDS = (
    "attributes,description,hours,hours_popular,menu,photos,place_actions,popularity,"
    "price,rating,stats,tastes,tips,veracity_rating"
)
KINDS = {
    "stay": r"hotels?|motels?|inns?|hostels?|resorts?|lodges?|bed (?:and|&) breakfast|lodging",
    "eat": r"restaurant|diner|bakery|cafe|bistro|pizzeria|food (?:truck|court)|ice cream|eatery",
    "drink": r"bar|coffee|pub|brewery|winery|lounge|nightclub|cocktail",
    "see": r"museum|gallery|monument|landmark|historic site|aquarium|zoo|castle|memorial",
    "do": r"park|trail|gym|beach|spa|theater|theatre|cinema|stadium|music venue|garden|bowling|golf",
    "buy": r"store|mall|market|shop|boutique|outlet|supermarket",
}


_cache = OrderedDict()
_cache_lock = Lock()
# Serialize identical cache misses without blocking unrelated areas on a slow lookup.
_area_locks = [Lock() for _ in range(64)]


def _web_link(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def _photos(rows):
    urls = {}
    for photo in rows or []:
        if not isinstance(photo, dict):
            continue
        prefix, suffix = photo.get("prefix"), photo.get("suffix")
        if _web_link(prefix) and isinstance(suffix, str) and suffix:
            url = prefix + "original" + suffix
            urls.setdefault(photo.get("fsq_photo_id") or photo.get("id") or url, url)
    return list(dict.fromkeys(urls.values()))


def _booking(actions):
    for item in actions or []:
        if not isinstance(item, dict):
            continue
        action = re.sub(r"[_-]+", " ", str(item.get("action", "")).lower()).strip()
        if action in {
            "reserve",
            "reservation",
            "reservations",
            "reserve a table",
            "make reservation",
            "book",
            "booking",
            "book a room",
            "book a table",
        }:
            if _web_link(item.get("url")):
                return item["url"]
    return None


def _place(row):
    categories = [c["name"] for c in row.get("categories") or [] if c.get("name")]
    text = normalize(" ".join(categories))
    kind = next((k for k, pattern in KINDS.items() if re.search(rf"\b(?:{pattern})\b", text)), None)
    location = row.get("location") or {}
    if not kind or not location.get("country") or row.get("date_closed"):
        return None
    pid = row["fsq_place_id"]
    rating = row.get("rating")
    if not isinstance(rating, (float, int)) or not 0 <= rating <= 10:
        rating = None
    hours = row.get("hours") or {}
    return Place(
        id="fsq:" + pid,
        name=row["name"],
        kind=kind,
        lat=row["latitude"],
        lon=row["longitude"],
        city=location.get("locality") or "",
        country=location["country"].upper(),
        source=f"https://foursquare.com/v/{pid}",
        attribution="Foursquare",
        tags=[canonical(c) for c in categories],
        address=location.get("formatted_address") or location.get("address"),
        description=row.get("description"),
        website=row.get("website"),
        phone=row.get("tel"),
        rating_out_of_five=rating / 2 if rating is not None else None,
        booking_url=_booking(row.get("place_actions")),
        menu=row.get("menu"),
        hours=hours.get("display"),
        reviews=[t["text"] for t in row.get("tips") or [] if isinstance(t, dict) and t.get("text")],
        photos=_photos(row.get("photos")),
        details={
            k: row[k]
            for k in (
                "fsq_place_id",
                "categories",
                "price",
                "hours",
                "hours_popular",
                "attributes",
                "place_actions",
                "tastes",
                "rating",
                "stats",
                "popularity",
                "veracity_rating",
            )
            if k in row
        },
    )


def _search(lat, lon, profile, key):
    fields = PRO_FIELDS
    if profile == "premium":
        fields += "," + PREMIUM_FIELDS
    response = httpx.get(
        "https://places-api.foursquare.com/places/search",
        params={
            "ll": f"{lat},{lon}",
            "radius": 10000,
            "limit": 50,
            "sort": "DISTANCE",
            "fields": fields,
        },
        headers={
            "Authorization": "Bearer " + key.get_secret_value(),
            "X-Places-Api-Version": "2025-06-17",
        },
        timeout=5,
        follow_redirects=False,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("Invalid Foursquare response")
    places = {}
    for row in data["results"]:
        try:
            place = _place(row)
        except (KeyError, ValueError, TypeError, AttributeError):
            # A malformed listing must not discard the rest of the search.
            continue
        if place:
            places[place.id] = place
    return list(places.values())


def local_places(stay):
    """One search shared by all stays and stops. None means the provider failed."""
    key = settings.foursquare_places_api_key
    if not key:
        return []
    area = (round(stay.lat, 3), round(stay.lon, 3), settings.foursquare_places_profile, key)
    with _area_locks[hash(area) % len(_area_locks)]:
        with _cache_lock:
            cached = _cache.get(area)
            if cached and cached[0] > monotonic():
                _cache.move_to_end(area)
                return cached[1]
        try:
            places = _search(*area)
        except (httpx.HTTPError, ValueError, OSError):
            places = None
        # Briefly cache failures too, so a refresh storm cannot multiply failed calls.
        with _cache_lock:
            _cache[area] = (monotonic() + (60 if places is None else 3600), places)
            _cache.move_to_end(area)
            if len(_cache) > 128:
                _cache.popitem(last=False)
        return places


def _match(place, candidates):
    matches = []
    for other in candidates:
        if place.country != other.country or place.kind != other.kind:
            continue
        if place.id == other.id:
            return other
        if normalize(place.name).strip() != normalize(other.name).strip():
            continue
        if distance(place.lat, place.lon, other.lat, other.lon) > 0.1:
            continue
        numbers = [re.match(r"\d+", p.address or "") for p in (place, other)]
        if all(numbers) and numbers[0][0] != numbers[1][0]:
            continue
        matches.append(other)
    return matches[0] if len(matches) == 1 else None


def _merge(original, fsq):
    # Keep guide IDs, supplier quotes and existing booking links intact.
    updates = {
        field: getattr(fsq, field)
        for field in (
            "description",
            "website",
            "phone",
            "address",
            "hours",
            "menu",
            "booking_url",
            "rating_out_of_five",
        )
        if getattr(original, field) in (None, "") and getattr(fsq, field) is not None
    }
    for field in ("photos", "reviews", "tags"):
        updates[field] = list(dict.fromkeys(getattr(original, field) + getattr(fsq, field)))
    updates["details"] = {
        **original.details,
        "foursquare": {
            **fsq.details,
            "source": fsq.source,
            "website": fsq.website,
        },
    }
    updates["attribution"] = original.attribution + "; Foursquare"
    return original.model_copy(update=updates)


def enrich_stay(stay, matches):
    match = _match(stay, matches)
    if not match:
        return stay
    return _merge(stay, match)


def merge_nearby(places, additions):
    for extra in additions:
        if extra.kind == "stay":
            continue
        original = _match(extra, places) if extra.id.startswith("fsq:") else None
        if original:
            places[places.index(original)] = _merge(original, extra)
        else:
            places.append(extra)
