import json
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from functools import lru_cache
from math import cos, radians

import numpy as np
from fastapi import HTTPException
from sklearn.neighbors import BallTree

from travel.core.settings import settings
from travel.search.geography import distance

from .guide_evidence import activity_tags
from .places import Place
from .preferences import canonical

NEIGHBORHOOD_KM = 16


@contextmanager
def inventory(path=None):
    path = (path or settings.search_data_dir / "places.sqlite").resolve()
    if not path.is_file():
        raise HTTPException(503, "Accommodation index missing; run travel.planning.import_guides")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        yield db
    finally:
        db.close()


def stays(db, countries):
    sql = "SELECT payload FROM place WHERE kind='stay'"
    if countries:
        sql += " AND country IN (SELECT value FROM json_each(?))"
    for (payload,) in db.execute(sql, [json.dumps(countries)] if countries else []):
        yield Place.model_validate_json(payload)


@lru_cache(maxsize=1)
def area_tags(path, index_version):
    """Index each kind/interest by its coordinates, not its city label."""
    points = defaultdict(list)
    with inventory(path) as db:
        rows = db.execute("""SELECT country,lat,lon,id,kind,json_extract(payload,'$.name'),
                             json_extract(payload,'$.description'),json_extract(payload,'$.tags'),
                             json_extract(payload,'$.amenities'),json_extract(payload,'$.upgrades'),
                             json_extract(payload,'$.event_category')
                             FROM place WHERE kind!='stay'""")
        for (
            country,
            lat,
            lon,
            identifier,
            kind,
            name,
            description,
            tags,
            amenities,
            upgrades,
            event,
        ) in rows:
            eligible = activity_tags(identifier, kind, name, description, json.loads(tags or "[]"))
            # Discovery hints only. A paid option is evidence only after selection.
            if amenities and amenities != "[]":
                eligible.update(json.loads(amenities))
            if upgrades and upgrades != "[]":
                for option in json.loads(upgrades):
                    eligible.update(option.get("tags", []))
            if event:
                eligible.add(event)
            if kind in {"buy", "do"}:
                eligible.add("shopping" if kind == "buy" else "recreation")
            for tag in {kind, *(canonical(t) for t in eligible)}:
                points[country, tag].append((lat, lon))
    return spatial_indexes(points)


def spatial_indexes(points):
    return {key: BallTree(np.radians(coords), metric="haversine") for key, coords in points.items()}


def nearby_interests(candidates, indexes, interests):
    result = defaultdict(set)
    by_country = defaultdict(list)
    for stay in candidates:
        by_country[stay.country].append(stay)
    for country, properties in by_country.items():
        coords = np.radians([(stay.lat, stay.lon) for stay in properties])
        for tag in interests | {"eat", "do", "see", "buy"}:
            tree = indexes.get((country, tag))
            if tree is None:
                continue
            counts = tree.query_radius(coords, r=NEIGHBORHOOD_KM / 6371, count_only=True)
            for i in np.flatnonzero(counts):
                result[properties[i].id].add(tag)
    return result


def neighborhood(db, stay, radius_km):
    lat_delta = radius_km / 110
    lon_delta = lat_delta / max(0.001, cos(radians(stay.lat)))
    rows = db.execute(
        """SELECT lat,lon,payload FROM place WHERE country=? AND kind!='stay'
        AND lat BETWEEN ? AND ? AND (abs(lon-?)<=? OR abs(lon-?)>=360-?)""",
        [
            stay.country,
            stay.lat - lat_delta,
            stay.lat + lat_delta,
            stay.lon,
            lon_delta,
            stay.lon,
            lon_delta,
        ],
    )
    places = []
    for lat, lon, payload in rows:
        km = distance(stay.lat, stay.lon, lat, lon)
        if km <= radius_km:
            place = Place.model_validate_json(payload)
            place.tags = sorted(
                activity_tags(place.id, place.kind, place.name, place.description, place.tags)
            )
            places.append((km, place))
    return [p for _, p in sorted(places, key=lambda pair: (pair[0], pair[1].id))]
