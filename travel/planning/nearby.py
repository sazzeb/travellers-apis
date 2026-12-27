"""Discovery is local to a listed property, not the spaced trip shortlist."""

from datetime import timedelta

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from travel.search.catalog import catalog
from travel.search.geography import KM_PER_MILE, distance, normalize
from travel.search.intent import SearchRequest, interpret

from .anchors import compare, in_scope
from .builder import recover_form_choices
from .hotel_rooms import room_options
from .hotel_sites import enrich_shortlist, listed_url, with_cached_sites
from .inventory import inventory
from .places import Place
from .preferences import Preferences, start_date
from .responses import DetailedResult
from .service import _plan
from .stay_details import enrich_photos

MAX_NEARBY = 30


class NearbyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    search: SearchRequest
    origin_id: str = Field(min_length=1, max_length=256)
    radius: int = Field(ge=1, le=10, strict=True)
    exclude_ids: list[str] = Field(default_factory=list, max_length=10)


class ReplaceRequest(NearbyRequest):
    stay_id: str = Field(min_length=1, max_length=256)


def candidates(db, request):
    row = db.execute(
        "SELECT payload FROM place WHERE kind='stay' AND id=?", (request.origin_id,)
    ).fetchone()
    if not row:
        raise HTTPException(404, "Stay not found")
    origin = Place.model_validate_json(row[0])
    # Use the country/latitude index, then great-circle distance (including
    # across the date line). Never enlarge the requested radius to fill a list.
    degrees = request.radius * KM_PER_MILE / 110
    rows = db.execute(
        """SELECT lat,lon,payload FROM place
        WHERE country=? AND lat BETWEEN ? AND ? AND kind='stay' AND id<>?""",
        (origin.country, origin.lat - degrees, origin.lat + degrees, origin.id),
    )
    found = []
    for lat, lon, payload in rows:
        miles = distance(origin.lat, origin.lon, lat, lon) / KM_PER_MILE
        if miles > request.radius:
            continue
        stay = Place.model_validate_json(payload)
        url = listed_url(stay)
        if stay.id in request.exclude_ids or not url:
            continue
        if url not in (stay.website, stay.booking_url):
            stay = stay.model_copy(update={"website": url})
        if normalize(stay.name) == normalize(origin.name) and miles < 0.05:
            continue
        found.append((miles, stay))
    return sorted(found, key=lambda item: (item[0], item[1].id))


def nearby(request: NearbyRequest):
    try:
        search = recover_form_choices(request.search)
        trip, _ = interpret(search)
        prefs = Preferences.from_request(search, trip)
        first = start_date(search, trip)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    with inventory() as db:
        rows = candidates(db, request)
    _, fares, _, prices, _ = catalog()
    miles = {s.id: d for d, s in rows}

    def eligible(stay):
        if (trip.countries and stay.country not in trip.countries) or not in_scope(
            stay, trip, prefs
        ):
            return None
        if stay.details.get("website_status") == "unverified_property":
            return None
        anchor = compare(stay, trip, prefs, first, fares, prices, {})
        return anchor if anchor and not anchor.costs["over_by"] else None

    shortlist = []
    seen = set()
    for stay in with_cached_sites([s for _, s in rows]):
        key = (normalize(stay.name), round(stay.lat, 3), round(stay.lon, 3))
        if key not in seen and eligible(stay):
            seen.add(key)
            shortlist.append(stay)
            if len(shortlist) == MAX_NEARBY:
                break
    if search.live_data and shortlist:
        shortlist = enrich_photos(enrich_shortlist(shortlist, live=True, limit=MAX_NEARBY))
    results = []
    for stay in shortlist:
        anchor = eligible(stay)
        if not anchor:
            continue
        stay = anchor.stay  # compare removes expired and mismatched supplier quotes
        site = stay.details.get("official_site") or {}
        rating = site.get("rating") or {}
        # A country allowance can inform the trip budget, never a property's price.
        priced = anchor.price_basis in {"dated supplier quote", "published guide estimate"}
        example = None
        if not priced and trip.nights:
            example = next(
                (
                    {"name": room["name"], "rate": room["rate"], "source": room["source"]}
                    for room in room_options(stay)
                    if room.get("rate") and room.get("source")
                ),
                None,
            )
        results.append(
            {
                **stay.model_dump(
                    include={
                        "id",
                        "name",
                        "city",
                        "address",
                        "description",
                        "amenities",
                        "stay_type",
                        "rating_out_of_five",
                        "published_price",
                        "source",
                        "attribution",
                    }
                ),
                "photos": stay.photos[:5],
                "reviews": rating.get("count") or len(stay.reviews),
                "miles": miles[stay.id],
                "total": anchor.costs["lodging"] if priced and trip.nights else None,
                "published_room": example,
                "basis": anchor.price_basis,
                "expires_at": stay.quote.expires_at if stay.quote else None,
            }
        )
    return {
        "stays": results,
        "nights": trip.nights,
        "travelers": trip.travelers,
        "rooms": trip.rooms or (1 if trip.shared_stay else (trip.travelers + 1) // 2),
        "start": first,
        "end": first + timedelta(days=trip.nights) if first else None,
    }


def replace(request: ReplaceRequest) -> DetailedResult:
    with inventory() as db:
        chosen = next((s for _, s in candidates(db, request) if s.id == request.stay_id), None)
    if not chosen:
        raise HTTPException(404, "Stay outside this search")
    # Rebuild costs, visits and transfers from the new anchor. Never accept
    # property details, prices or coordinates supplied by a client.
    return _plan(request.search.model_copy(update={"limit": 1}), selected_stay=chosen)
