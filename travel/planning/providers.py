"""Bounded, read-only place and event enrichment. No traveler identities are sent."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta
from functools import lru_cache
from time import time

from fastapi import HTTPException

from travel.catalog.event_store import offline_events, store_path
from travel.catalog.events import discovery_events, inventory_status
from travel.search.geography import distance

from .places import Place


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
            "localStartDateTime": start.isoformat() + "T00:00:00," + end.isoformat() + "T23:59:59",
        }
    )
    return event_places(raw, city, country, start, end)


def event_places(raw, city, country, start, end):
    events = []
    for e in raw:
        dates = e.get("dates", {})
        if (dates.get("status", {}).get("code") or "").lower() in {
            "cancelled",
            "canceled",
            "postponed",
        }:
            continue
        try:
            begin = local_time(dates.get("start", {}))
            finish = local_time(dates.get("end", {}))
        except ValueError:
            continue
        if not begin or not start <= begin.date() <= end:
            continue
        section = next(iter(e.get("classifications", [])), {})
        genres = [
            section.get(k, {}).get("name", "").lower() for k in ("segment", "genre", "subGenre")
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
            try:
                lat, lon = float(xy["latitude"]), float(xy["longitude"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
            events.append(
                Place(
                    id="tm:" + e["id"],
                    name=e["name"],
                    kind="event",
                    country=country,
                    city=city,
                    lat=lat,
                    lon=lon,
                    tags=genres + [category],
                    address=v.get("address", {}).get("line1"),
                    description=e.get("info") or e.get("description"),
                    event_category=category,
                    event_start=begin,
                    event_end=finish,
                    booking_url=e.get("url"),
                    seat_map=e.get("seatmap", {}).get("staticUrl"),
                    photos=[p["url"] for p in e.get("images", []) if p.get("url")],
                    source=e.get("url") or "https://www.ticketmaster.com/",
                    attribution="Ticketmaster Discovery Feed"
                    if "snapshot_updated" in e
                    else "Ticketmaster Discovery",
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
                            "snapshot_updated",
                        )
                        if k in e
                    }
                    | {
                        "venue": v.get("name"),
                        "venue_details": v,
                        "venue_url": v.get("url"),
                        "availability_url": f"/api/v1/events/{e['id']}/availability",
                        "ticket_availability": "unknown",
                    },
                )
            )
            break
    return events


def trip_events(city, country, start, end, hour, live):
    if live:
        try:
            return city_events(city, country, start, end, hour), "live"
        except (HTTPException, OSError, ValueError, KeyError, TypeError):
            if not store_path().is_file():
                raise
    raw = offline_events(city=city, country=country, start=start.isoformat(), end=end.isoformat())
    return event_places(raw, city, country, start, end), "offline"


def check_scheduled_tickets(plans, notes):
    """Check selected events only, without modifying hourly cached Discovery records."""
    checked = {}
    for plan in plans:
        for day in plan["itinerary"]:
            for stop in day["stops"]:
                event = stop["place"]
                if event.kind != "event" or not event.id.startswith("tm:"):
                    continue
                if event.id not in checked:
                    try:
                        checked[event.id] = inventory_status(event.id[3:])
                    except HTTPException as exc:
                        checked[event.id] = None
                        warning = (
                            "Ticketmaster inventory check failed. Check tickets with the seller."
                        )
                        if warning not in notes:
                            notes.append(warning)
                        if exc.status_code == 429:
                            return
                status = checked[event.id]
                if not status:
                    continue
                details = {
                    **event.details,
                    "inventory": status,
                    "ticket_availability": status["primary"],
                }
                stop["place"] = event.model_copy(update={"details": details})
                summary = plan["event"]
                if (
                    summary
                    and details.get("availability_url")
                    and summary.get("availability_url") == details["availability_url"]
                ):
                    summary.update(ticket_availability=status["primary"], inventory=status)


enrichment_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="travelwise-places")


def start_event_lookups(stays, first, nights, wants_events, live):
    """Start one lookup per shortlisted city while independent providers run."""
    events = {}
    hour = int(time() // 3600)
    for stay in stays:
        city = (stay.city, stay.country)
        if first and wants_events and city not in events and (live or store_path().is_file()):
            events[city] = enrichment_pool.submit(
                trip_events, *city, first, first + timedelta(days=nights), hour, live
            )
    return events


def shortlist_enrichment(stays, first, nights, wants_events, live, radius, *, events=None):
    if events is None:
        events = start_event_lookups(stays, first, nights, wants_events, live)
    # One wait budget per search, not per city. Drop queued work on timeout.
    _, pending = wait(events.values(), timeout=8)
    for future in pending:
        future.cancel()
    notes, result = set(), {}
    for stay in stays:
        data = []
        status = "not requested"
        if wants_events:
            status = "offline snapshot unavailable" if first else "requires exact dates"
        future = events.get((stay.city, stay.country))
        if future in pending:
            notes.add("Ticketmaster lookup timed out; some events may be missing.")
            status = "unavailable"
        elif future is not None:
            try:
                records, origin = future.result()
                matches = nearby_matches(stay, records, radius)
                data.extend(matches)
                status = "available" if matches else "no matching events"
                if origin == "offline":
                    status = "offline: " + status
                    notes.add(
                        "Ticketmaster snapshot used; schedules may change. Ticket availability is not verified."
                    )
            except (HTTPException, OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                notes.add("Ticketmaster enrichment unavailable.")
                status = "unavailable"
        result[stay.id] = data, status
    return result, sorted(notes)


def nearby_matches(stay, records, radius):
    return [
        p
        for p in records
        if p.country == stay.country
        and p.kind != "stay"
        and distance(stay.lat, stay.lon, p.lat, p.lon) <= radius
    ]
