"""Bounded live enrichment. No traveler details or free-text prompts leave the API."""

import calendar
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import lru_cache
from math import isfinite
from statistics import mean
from time import time
from urllib.parse import urlencode
from urllib.request import urlopen

from fastapi import HTTPException

from travel.catalog.event_store import offline_events, store_path
from travel.catalog.events import discovery_events
from travel.core.settings import settings

from .geography import normalize


@lru_cache(maxsize=64)
def music_sample(country, month, year, cache_hour, snapshot_revision=None):
    first = date(year, month or 1, 1)
    last = date(year, month or 12, calendar.monthrange(year, month or 12)[1])
    if snapshot_revision is not None:
        rows = offline_events(
            country=country, start=first.isoformat(), end=last.isoformat(), segment="music"
        )
    else:
        rows = discovery_events(
            {
                "countryCode": country,
                "classificationName": "Music",
                "size": 200,
                "localStartDateTime": f"{first}T00:00:00,{last}T23:59:59",
            }
        )
    found = {}
    for event in rows:
        if event.get("dates", {}).get("status", {}).get("code") in {
            "cancelled",
            "canceled",
            "postponed",
        }:
            continue
        for venue in event.get("_embedded", {}).get("venues", []):
            city = normalize(venue.get("city", {}).get("name") or "")
            if not city or not venue.get("name"):
                continue
            state = venue.get("state", {}).get("stateCode", "")
            found.setdefault(
                (city, state if country == "US" else ""),
                {
                    "name": event["name"],
                    "venue": venue["name"],
                    "url": event.get("url"),
                    "availability_url": f"/api/v1/events/{event['id']}/availability",
                    "ticket_availability": "unknown",
                    "date": event["dates"]["start"].get("localDate"),
                },
            )
    return found


def events_for(trip, live):
    if "music" not in trip.interests or not live and not store_path().is_file():
        return {}, "not requested"
    countries = trip.countries or list({o.country for o in trip_origin_cities(trip)})
    if len(countries) != 1:
        return {}, "no single search country"
    args = (countries[0], trip.month, trip.year or date.today().year, int(time() // 3600))
    if live:
        try:
            return music_sample(*args), countries[0]
        except (HTTPException, ValueError, KeyError, TypeError):
            pass
    try:
        return music_sample(*args, store_path().stat().st_mtime_ns), countries[0]
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return {}, "unavailable"


def trip_origin_cities(trip):
    from .airports import departure_city

    return [departure_city(group.city) for group in trip.origins]


@lru_cache(maxsize=128)
def weather_month(points, year, month):
    end_day = calendar.monthrange(year, month)[1]
    params = {
        "latitude": ",".join(str(p[0]) for p in points),
        "longitude": ",".join(str(p[1]) for p in points),
        "start_date": f"{year}-{month:02d}-01",
        "end_date": f"{year}-{month:02d}-{end_day}",
        "daily": "temperature_2m_min,temperature_2m_max",
        "timezone": "auto",
    }
    host = "archive-api.open-meteo.com"
    if settings.open_meteo_api_key:
        host = "customer-archive-api.open-meteo.com"
        params["apikey"] = settings.open_meteo_api_key.get_secret_value()
    with urlopen(f"https://{host}/v1/archive?" + urlencode(params), timeout=6) as response:
        data = json.load(response)
    if not isinstance(data, list):
        data = [data]
    if len(data) != len(points):
        raise ValueError("Incomplete weather response")
    return [row["daily"] for row in data]


def typical_weather(bases, month):
    points = tuple((round(b.latitude, 3), round(b.longitude, 3)) for b in bases)
    if not month or not points:
        return {}
    last = date.today().year - 1
    samples = {base.key: [] for base in bases}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {
            y: pool.submit(weather_month, points, y, month) for y in range(last - 2, last + 1)
        }
        for year, future in futures.items():
            try:
                for base, day in zip(bases, future.result(), strict=True):
                    low = [v for v in day["temperature_2m_min"] if v is not None and isfinite(v)]
                    high = [v for v in day["temperature_2m_max"] if v is not None and isfinite(v)]
                    if len(low) >= 25 and len(high) >= 25:
                        samples[base.key].append((year, mean(low), mean(high)))
            except (OSError, ValueError, TypeError, KeyError):
                continue
    return {
        key: {
            "years": [r[0] for r in rows],
            "mean_daily_low_c": round(mean(r[1] for r in rows), 1),
            "mean_daily_high_c": round(mean(r[2] for r in rows), 1),
            "source": "Open-Meteo archive",
        }
        for key, rows in samples.items()
        if rows
    }
