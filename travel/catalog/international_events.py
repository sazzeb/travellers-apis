"""Read dated, public AllEvents calendars; never infer a venue from the requested city."""

import base64
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from html import unescape
from urllib.parse import urlsplit

import httpx

from travel.images.fetch import PublicFetcher

from .weekly import COUNTRIES

logger = logging.getLogger(__name__)
# Rotate markets rather than letting one large city's inventory set the weekly mix.
MARKETS = (
    ("sydney", "melbourne", "brisbane"),
    ("buenos-aires",),
    ("lagos",),
    ("nairobi", "accra", "cape-town"),
    ("singapore",),
    ("hong-kong",),
    ("seoul", "mumbai", "bangkok"),
    ("mexico-city",),
    ("london", "manchester"),
    ("berlin", "hamburg"),
    ("madrid", "barcelona"),
    ("paris",),
    ("amsterdam",),
    ("dublin",),
    ("lisbon", "vienna", "budapest"),
)
CODES = {row["name"].casefold(): code for code, row in COUNTRIES.items()}
CODES.update({"korea, south": "KR", "uk": "GB", "united states of america": "US"})
CALENDAR = re.compile(r'_this\.events_data\s*=\s*(?=\[\{"event_id")')
UNSUITABLE = re.compile(
    r"\b(?:sold out|cancelled|canceled|postponed|online|webinar|networking|speed dating|"
    r"cover charge|bar admission|porn|fetish|job fair|bootcamp|career|business seminar|"
    r"airport transfer|parking|skip.the.line|playroom pass|self.guided|vip upgrade)\b",
    re.I,
)
TYPES = {
    "festivals": "Festival",
    "concerts": "Concert",
    "theatre": "Theatre",
    "comedy": "Comedy",
    "dance": "Dance",
    "music": "Music",
    "performances": "Performance",
    "performing-arts": "Performing arts",
    "art": "Arts",
    "food-drinks": "Food & drink",
    "exhibitions": "Exhibition",
    "parties": "Party",
    "workshops": "Workshop",
}


def gallery(row):
    # The card's 500px thumbnail can point to an original public banner on the CDN.
    banner = row.get("banner_url") or ""
    if banner.startswith("https://cdn-ip.allevents.in/"):
        token = urlsplit(banner).path.rsplit("/", 1)[-1].split(".")[0]
        try:
            original = base64.urlsafe_b64decode(token + "===").decode()
            if original.startswith("https://cdn-az.allevents.in/events"):
                yield original
        except ValueError:
            pass
    yield row.get("thumb_url_large")
    yield banner


def calendar_record(row, day):
    venue = row.get("venue") or {}
    country = CODES.get((venue.get("country") or "").strip().casefold())
    name = unescape(row.get("eventname_raw") or row.get("eventname") or "").strip()
    if not country or not venue.get("city") or not row.get("event_id") or not name:
        return None
    if UNSUITABLE.search(name + " " + (row.get("label") or "")):
        return None
    stamp, _, clock = (row.get("start_time_display") or "").partition(" at ")
    if stamp != day.strftime("%a %b %d %Y"):
        return None
    local_time = datetime.strptime(clock, "%I:%M %p").time().isoformat() if clock else None
    tags = {v.lower() for v in row.get("categories") or []}
    tags.update((row.get("custom_params") or {}).get("merged_lookup") or [])
    genre = next((label for tag, label in TYPES.items() if tag in tags), "Live event")
    tickets = row.get("tickets") or {}
    return {
        "id": "ae:" + str(row["event_id"]),
        "name": name,
        "url": row.get("event_url"),
        "dates": {
            "start": {"localDate": day.isoformat(), "localTime": local_time},
            "status": {"code": "scheduled"},
        },
        "images": list(gallery(row)),
        "classifications": [{"genre": {"name": genre}}],
        "priceRanges": [
            {
                "min": tickets.get("min_ticket_price"),
                "max": tickets.get("max_ticket_price"),
                "currency": tickets.get("ticket_currency"),
            }
        ],
        "_embedded": {
            "venues": [
                {
                    "name": row.get("location_raw") or row.get("location"),
                    "city": {"name": venue["city"]},
                    "country": {"countryCode": country},
                }
            ]
        },
    }


def parse_calendar(html, day):
    match = CALENDAR.search(html)
    if not match:
        return []
    rows, _ = json.JSONDecoder().raw_decode(html, match.end())
    events = []
    for row in rows[:100]:
        try:
            if event := calendar_record(row, day):
                events.append(event)
        except (AttributeError, ValueError, TypeError):
            continue
    return events


def calendar(city, day):
    try:
        with closing(PublicFetcher()) as fetcher:
            page = fetcher.get(f"https://allevents.in/{city}/{day.isoformat()}")
            return parse_calendar(page.data.decode(), day)
    except (OSError, ValueError, httpx.HTTPError):
        logger.warning("No usable event calendar for %s on %s", city, day)
        return []


def international_events(day):
    cities = [group[day.toordinal() % len(group)] for group in MARKETS]
    with ThreadPoolExecutor(max_workers=4) as workers:
        for rows in workers.map(lambda city: calendar(city, day), cities):
            yield from rows
