"""Live event search, independent of the offline Ticketmaster dataset."""
import json
from typing import Annotated
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from fastapi import APIRouter, HTTPException, Query

from travel.core.settings import settings

router = APIRouter(prefix="/api/v1/events", tags=["Event search"])


@router.get("/search")
def search_events(q: Annotated[str, Query(min_length=1, max_length=200)],
                  city: Annotated[str | None, Query(max_length=100)] = None,
                  limit: Annotated[int, Query(ge=1, le=50)] = 20):
    params = {"keyword": q, "size": limit}
    if city:
        params["city"] = city
    return [{"id": event["id"], "name": event["name"], "url": event.get("url"),
             "start": event.get("dates", {}).get("start", {})} for event in discovery_events(params)]


def discovery_events(params):
    if not settings.ticketmaster_api_key:
        raise HTTPException(503, "Ticketmaster search is not configured")
    url = "https://app.ticketmaster.com/discovery/v2/events.json?" + urlencode(
        {**params, "apikey": settings.ticketmaster_api_key.get_secret_value()})
    try:
        with urlopen(url, timeout=8) as response:
            data = json.load(response)
    except HTTPError as exc:
        if exc.code == 429:
            raise HTTPException(429, "Ticketmaster search rate limit reached") from None
        raise HTTPException(502, "Ticketmaster search unavailable") from None
    except (URLError, OSError, ValueError):
        raise HTTPException(502, "Ticketmaster search unavailable") from None

    return data.get("_embedded", {}).get("events", [])
