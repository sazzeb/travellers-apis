"""Read-only venue price and photo discovery. Display evidence, not a party quote."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor, wait
from itertools import zip_longest
from secrets import token_urlsafe
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from .hotel_http import Site, domain
from .listing_html import DECOR, key, text
from .places import DINING
from .stay_details import _headers, activity_photos
from .venue_html import MENU_LINK, extract, inventory_tag, link, page_photos, venue_urls
from .venue_html import tag as tag

log = logging.getLogger(__name__)


def commons_candidate(p, pages):
    """Coordinates alone never identify a depicted business or landmark."""
    ignore = {
        "de",
        "des",
        "der",
        "del",
        "la",
        "le",
        "les",
        "the",
        "el",
        "du",
        "di",
        "l",
        "an",
        "am",
        "of",
        "a",
        "and",
    }
    tokens = set(key(p.name).split()) - ignore
    if not tokens or max(map(len, tokens)) < 4:
        return None
    if not tokens - {
        "cafe",
        "bar",
        "restaurant",
        "park",
        "market",
        "halles",
        "museum",
        "church",
        "hotel",
        "christmas",
        "flea",
        "beach",
        "mercadillo",
    }:
        tokens.update(key(p.city).split())
    for item in pages:
        title = item.get("title", "").removeprefix("File:").replace("_", " ")
        if not re.search(r"\.(?:jpe?g|webp|png)$", title, re.I) or DECOR.search(title):
            continue
        if re.search(
            r"\b(?:map|plan|postcard|cartoon|stamp|view from|demolition|construction|sign|plaque|ticket)\b",
            title,
            re.I,
        ):
            continue
        if not tokens.issubset(key(title).split()):
            continue
        for info in item.get("imageinfo", []):
            src = link(info.get("thumburl") or info.get("url"))
            credit = link(info.get("descriptionurl"))
            if (
                src
                and credit
                and domain(src) in {"upload.wikimedia.org", "thumb.wikimedia.org"}
                and domain(credit) == "commons.wikimedia.org"
            ):
                return src, credit


_geo_lock = Lock()


def nearby_photo(p):
    # Serialize this fallback independently of the venue requests.
    with _geo_lock:
        response = httpx.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "geosearch",
                "ggsnamespace": 6,
                "ggsradius": 250,
                "ggscoord": f"{p.lat}|{p.lon}",
                "ggslimit": 50,
                "prop": "imageinfo",
                "iiprop": "url|size",
                "iiurlwidth": 500,
                "format": "json",
                "formatversion": 2,
            },
            headers=_headers,
            timeout=3,
        )
        sleep(0.15)
    response.raise_for_status()
    return commons_candidate(p, response.json().get("query", {}).get("pages", []))


def can_use_commons(p):
    return (
        not p.photos
        and p.id.startswith("wv:")
        and (not p.id.startswith("wv:Q") or not venue_urls(p))
        and p.kind != "event"
    )


def fetch_details(p):
    result = {"photos": [], "photo_sources": {}}

    def read(html, url, menu_page):
        soup = BeautifulSoup(html, "html.parser")
        for photo in page_photos(soup, url, p):
            if len(result["photos"]) < 3 and photo not in result["photos"]:
                result["photos"].append(photo)
                result["photo_sources"][photo] = url
        if p.kind == "buy" or result.get("price_tag"):
            return []
        price, links = extract(soup, url, p, menu_page=menu_page)
        if price:
            result["price_tag"] = price
            return []
        return links

    deadline = monotonic() + 7
    urls = venue_urls(p)
    visited = set()
    for url in dict.fromkeys(
        [u.replace("http://", "https://", 1) for u in urls] + urls
    ):
        if monotonic() >= deadline:
            break
        address = url.split("://", 1)[-1]
        if address in visited:
            continue
        site = Site(url, seconds=deadline - monotonic())
        try:
            final, html = site.get(url, landing=True)
            if domain(final) != domain(url):
                # A renamed venue may move to a new official site; verify identity.
                title = text(BeautifulSoup(html, "html.parser").title)
                if key(p.name) not in key(title):
                    continue
            visited.add(address)
            links = read(
                html, final, address == (link(p.menu) or "").split("://", 1)[-1]
            )
            if result["photos"] and (result.get("price_tag") or p.kind == "buy"):
                return result
            for href in links[:2]:
                try:
                    page, html = site.get(href)
                    if (
                        p.kind in DINING
                        and not p.menu
                        and domain(page) == domain(final)
                        and MENU_LINK.search(urlsplit(page).path.replace("-", " "))
                    ):
                        result.setdefault("menu", page)
                    read(html, page, p.kind in DINING)
                    if result.get("price_tag") and result["photos"]:
                        return result
                except (TimeoutError, ValueError, OSError):
                    continue
        except Exception as exc:
            log.debug("Venue price unavailable for %s (%s)", p.id, type(exc).__name__)
        finally:
            site.client.close()
    if not result["photos"] and can_use_commons(p):
        try:
            if photo := nearby_photo(p):
                result["photos"].append(photo[0])
                result["photo_sources"][photo[0]] = photo[1]
        except (ValueError, TypeError, AttributeError, httpx.HTTPError):
            log.debug("No matching Commons photo for %s", p.id)
    return result


# Bound network time independently of the number of stays. Reuse completed
# lookups on repeat searches and share work across simultaneous requests.
_pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="venue-details")
_commons = ThreadPoolExecutor(max_workers=2, thread_name_prefix="venue-commons")
_cache = {}
_lock = Lock()


def lookup(p):
    identity = (p.id, p.name, p.kind, p.event_start, p.lat, p.lon, tuple(venue_urls(p)))
    with _lock:
        now = monotonic()
        if identity in _cache:
            expiry, token, future = _cache[identity]
            if expiry > now or not future.done():
                return token, future
        if len(_cache) >= 2000:
            for k, (_, _, f) in list(_cache.items()):
                if f.done():
                    del _cache[k]
                    break
        if sum(not f.done() for _, _, f in _cache.values()) >= 240:
            return None
        future = _pool.submit(fetch_details, p)
        token = token_urlsafe(18)
        _cache[identity] = (now + 1800, token, future)
        return token, future


def activity_updates(tokens: list[str]):
    """Only read opaque jobs already started by the planner. Never fetch client URLs."""
    requested = set(tokens[:240])
    with _lock:
        jobs = {
            t: f
            for expiry, t, f in _cache.values()
            if t in requested and expiry > monotonic()
        }
    return {
        t: ({} if f.exception() else f.result()) for t, f in jobs.items() if f.done()
    }


def apply_details(stop, result):
    place = stop["place"]
    if result.get("menu") and place.kind in DINING and not place.menu:
        place = stop["place"] = place.model_copy(update={"menu": result["menu"]})
    if result.get("price_tag") and place.kind != "buy":
        stop["price_tag"] = result["price_tag"]
    if result.get("photos"):
        stop["place"] = place.model_copy(
            update={
                "photos": list(dict.fromkeys([*place.photos, *result["photos"]])),
                "details": {
                    **place.details,
                    "photo_sources": {
                        **place.details.get("photo_sources", {}),
                        **result["photo_sources"],
                    },
                },
            }
        )


def enrich_prices(plans, live, seconds=4):
    groups = []
    for plan in plans:
        groups.append(
            [
                v
                for day in plan["itinerary"]
                for v in [
                    *day["stops"],
                    *day.get("activity_ideas", []),
                    *day.get("meal_suggestions", []),
                    day.get("arrival_suggestion"),
                ]
                if v
            ]
        )
    jobs = []
    for batch in zip_longest(*groups):
        for stop in batch:
            if not stop:
                continue
            p = stop["place"]
            if p.kind != "buy":
                stop["price_tag"] = inventory_tag(
                    p, stop.get("estimated_party_price_usd")
                )
            if (
                live
                and (venue_urls(p) or can_use_commons(p))
                and (
                    not p.photos
                    or (
                        p.kind != "buy"
                        and stop["price_tag"]["basis"] != "Party estimate"
                    )
                )
            ):
                if job := lookup(p):
                    jobs.append((stop, *job))
    if not live or not seconds:
        return
    all_stops = [s for group in groups for s in group]
    commons = _commons.submit(activity_photos, [s["place"] for s in all_stops])
    done, _ = wait([commons, *(f for _, _, f in jobs)], timeout=seconds)
    if commons in done and not commons.exception():
        for stop, place in zip(all_stops, commons.result()):
            stop["place"] = place
    for stop, token, future in jobs:
        if future not in done:
            stop["activity_lookup"] = token
        elif not future.exception():
            apply_details(stop, future.result())
    for plan in plans:
        if plan.get("event"):
            first = next(
                (
                    s["place"]
                    for d in plan["itinerary"]
                    for s in d["stops"]
                    if s["place"].kind == "event"
                ),
                None,
            )
            if first:
                plan["event"]["photos"] = first.photos
