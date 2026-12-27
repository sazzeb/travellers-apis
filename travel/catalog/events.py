"""Ticketmaster Discovery, dated pagination, and independent inventory checks."""

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from time import monotonic, sleep
from typing import Annotated
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fastapi import APIRouter, HTTPException, Path, Query, Response

from travel.core.settings import settings

from .event_store import offline_events

router = APIRouter(prefix="/api/v1/events", tags=["Event search"])


@router.get("/search")
def search_events(
    response: Response,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    city: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    page: Annotated[int, Query(ge=0, le=10000000)] = 0,
    live_data: bool = True,
    start: date | None = None,
    end: date | None = None,
):
    if (start is None) != (end is None) or start and end < start:
        raise HTTPException(422, "Supply an ordered start and end date together")
    if live_data and start:
        params = {
            "keyword": q,
            "size": 200,
            "localStartDateTime": f"{start}T00:00:00,{end}T23:59:59",
        }
        if city:
            params["city"] = city
        results = discovery_events(params)
        results.sort(
            key=lambda e: (e.get("dates", {}).get("start", {}).get("localDate") or "", e["id"])
        )
        events = results[page * limit : (page + 1) * limit]
        more = len(results) > (page + 1) * limit
    elif live_data:
        if page * limit >= 1000:
            raise HTTPException(
                422, "Discovery paging limit reached; narrow the search or use the offline feed."
            )
        params = {"keyword": q, "size": limit, "page": page, "sort": "date,asc"}
        if city:
            params["city"] = city
        data = discovery_page(params)
        events = data.get("_embedded", {}).get("events", [])
        pages = data.get("page", {}).get("totalPages", 1)
        more = page + 1 < pages and (page + 1) * limit < 1000
        response.headers["X-Results-Truncated"] = str(
            pages * limit > 1000 and data.get("page", {}).get("totalElements", 1001) > 1000
        ).lower()
    else:
        try:
            events = offline_events(
                keyword=q,
                city=city,
                limit=limit + 1,
                offset=page * limit,
                start=start.isoformat() if start else None,
                end=end.isoformat() if end else None,
            )
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "Offline Ticketmaster snapshot unavailable") from None
        more = len(events) > limit
    if more:
        response.headers["X-Next-Page"] = str(page + 1)
    return [
        {
            "id": event["id"],
            "name": event["name"],
            "url": event.get("url"),
            "start": event.get("dates", {}).get("start", {}),
            "sale_status": event.get("dates", {}).get("status", {}).get("code"),
            "images": event.get("images", []),
            "venues": event.get("_embedded", {}).get("venues", []),
            "snapshot_updated": event.get("snapshot_updated"),
            "availability_url": f"/api/v1/events/{event['id']}/availability",
        }
        for event in events[:limit]
    ]


_request_lock = Lock()
_next_request = 0.0


def _ticketmaster(request):
    global _next_request
    # Shared by concurrent city queries to stay within the default five requests/second.
    with _request_lock:
        delay = _next_request - monotonic()
        if delay > 0:
            sleep(delay)
        _next_request = monotonic() + 0.21
    try:
        with urlopen(request, timeout=8) as response:
            return json.load(response)
    except HTTPError as exc:
        if exc.code == 429:
            raise HTTPException(429, "Ticketmaster rate limit reached") from None
        raise HTTPException(502, "Ticketmaster unavailable") from None
    except (URLError, OSError, ValueError):
        raise HTTPException(502, "Ticketmaster unavailable") from None


@router.get("/{event_id}/availability")
def availability(
    event_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9._-]{1,100}$")], response: Response
):
    response.headers["Cache-Control"] = "no-store"
    return inventory_status(event_id)


def inventory_status(event_id):
    key = settings.ticketmaster_inventory_api_key
    if not key:
        raise HTTPException(503, "Ticketmaster Inventory Status access is not configured")
    query = urlencode({"events": event_id, "apikey": key.get_secret_value()})
    rows = _ticketmaster(
        Request(
            "https://app.ticketmaster.com/inventory-status/v1/availability?" + query, method="POST"
        )
    )
    if not isinstance(rows, list):
        raise HTTPException(502, "Invalid Ticketmaster inventory response")
    row = next(
        (
            r
            for r in rows
            if isinstance(r, dict) and (r.get("eventId") or r.get("eventid")) == event_id
        ),
        {},
    )
    return {
        "id": event_id,
        "primary": row.get("status") or "UNKNOWN",
        "resale": row.get("resaleStatus") or "UNKNOWN",
        "guaranteed": False,
        "checked_at": datetime.now(timezone.utc),
        "price_ranges": row.get("priceRanges", []),
        "currency": row.get("currency"),
    }


def discovery_page(params):
    if not settings.ticketmaster_api_key:
        raise HTTPException(503, "Ticketmaster search is not configured")
    url = "https://app.ticketmaster.com/discovery/v2/events.json?" + urlencode(
        {**params, "apikey": settings.ticketmaster_api_key.get_secret_value()}
    )
    data = _ticketmaster(url)
    if not isinstance(data, dict) or "page" not in data and "_embedded" not in data:
        raise HTTPException(502, "Invalid Ticketmaster search response")
    return data


def discovery_events(params):
    """Walk every page, subdividing busy local time ranges before the 1,000-result cap."""
    params = {**params, "sort": "id,asc", "page": 0}
    data = discovery_page(params)
    metadata = data.get("page", {})
    pages = metadata.get("totalPages", 1)
    size = metadata.get("size", params.get("size", 20))
    if metadata.get("totalElements", 0) > 1000 or (pages - 1) * size >= 1000:
        window = params.get("localStartDateTime")
        if not window:
            raise HTTPException(502, "Ticketmaster results require a narrower date range")
        start, end = map(datetime.fromisoformat, window.split(","))
        if start >= end:
            raise HTTPException(502, "Ticketmaster paging limit exceeded at a single start time")
        mid = start + timedelta(seconds=int((end - start).total_seconds()) // 2)
        events = {}
        for left, right in ((start, mid), (mid + timedelta(seconds=1), end)):
            subrange = f"{left.isoformat()},{right.isoformat()}"
            for event in discovery_events({**params, "localStartDateTime": subrange}):
                events[event["id"]] = event
        return list(events.values())

    events = {}
    for page in range(pages):
        if page:
            data = discovery_page({**params, "page": page})
        batch = data.get("_embedded", {}).get("events", [])
        if not batch and metadata.get("totalElements", 0):
            raise HTTPException(502, "Incomplete Ticketmaster page")
        for event in batch:
            events[event["id"]] = event
    return list(events.values())
