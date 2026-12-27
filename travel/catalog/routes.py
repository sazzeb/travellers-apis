from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from redis import RedisError
from sqlalchemy import select, text

from travel.catalog.model import Destination
from travel.catalog.schemas import PlaceIn, PlaceOut, VectorQuery
from travel.core.cache import destination_cache
from travel.core.dependencies import DatabaseSession
from travel.identity.editor_access import catalog_writer
from travel.planning.locations import destination_locations
from travel.planning.suggestions import suggestions

router = APIRouter(prefix="/api/v1/destinations", tags=["Destination catalog"])
Limit = Annotated[int, Query(ge=1, le=100)]

# Public geography for the pre-login picker, not the protected trip planner.
router.add_api_route("/locations", destination_locations, methods=["GET"])


@router.get("/suggestions")
def suggest_places(
    q: Annotated[str, Query(min_length=2, max_length=120)], offset: Annotated[int, Query(ge=0)] = 0
):
    return suggestions(q, offset)


@router.get("", response_model=list[PlaceOut])
def destinations(db: DatabaseSession, after: Annotated[int, Query(ge=0)] = 0, limit: Limit = 25):
    query = select(Destination).where(Destination.id > after).order_by(Destination.id).limit(limit)
    return db.scalars(query).all()


@router.post("", response_model=PlaceOut, status_code=201, dependencies=[Depends(catalog_writer)])
def create_destination(body: PlaceIn, db: DatabaseSession):
    place = Destination(
        **body.model_dump(exclude={"vector"}),
        embedding=body.vector.embedding if body.vector else None,
    )
    with db.begin():
        db.add(place)
        db.flush()
        result = PlaceOut.model_validate(place)
    return result


@router.get("/nearby", response_model=list[PlaceOut])
def nearby(
    db: DatabaseSession,
    latitude: Annotated[float, Query(ge=-90, le=90)],
    longitude: Annotated[float, Query(ge=-180, le=180)],
    radius_m: Annotated[int, Query(ge=1, le=200000)] = 10000,
    limit: Limit = 25,
):
    return (
        db.execute(
            text("""
        SELECT id, name, description, latitude, longitude FROM destinations
        CROSS JOIN (SELECT ST_SetSRID(ST_MakePoint(:lon,:lat),4326)::geography AS origin) q
        WHERE ST_DWithin(ST_SetSRID(ST_MakePoint(longitude,latitude),4326)::geography, origin, :radius)
        ORDER BY ST_Distance(ST_SetSRID(ST_MakePoint(longitude,latitude),4326)::geography, origin), id
        LIMIT :limit
    """),
            {"lon": longitude, "lat": latitude, "radius": radius_m, "limit": limit},
        )
        .mappings()
        .all()
    )


@router.post("/semantic", response_model=list[PlaceOut])
def similar(body: VectorQuery, db: DatabaseSession, limit: Limit = 10):
    query = (
        select(Destination)
        .where(Destination.embedding.is_not(None))
        .order_by(Destination.embedding.cosine_distance(body.embedding))
        .limit(limit)
    )
    return db.scalars(query).all()


@router.get("/{place_id}", response_model=PlaceOut)
def destination(place_id: int, db: DatabaseSession):
    key = f"travel:v1:destination:{place_id}"
    try:
        cached = destination_cache.get(key)
        if cached:
            return PlaceOut.model_validate_json(cached)
    except (RedisError, ValueError):
        pass
    place = db.get(Destination, place_id)
    if place is None:
        raise HTTPException(404, "Destination not found")
    result = PlaceOut.model_validate(place)
    try:
        destination_cache.setex(key, 120, result.model_dump_json())
    except RedisError:
        pass
    return result
