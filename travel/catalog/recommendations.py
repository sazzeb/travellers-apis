from datetime import date
from typing import Annotated, Literal

import duckdb
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from travel.analytics.releases import STORE

router = APIRouter(prefix="/api/v1", tags=["Travel recommendations"])


class Recommendation(BaseModel):
    site_id: str
    name: str
    latitude: float
    longitude: float
    mild_weather_probability: float
    heritage_entities: int
    places: int
    mapped_places: int
    amenities: int
    events: int
    score: float


@router.get("/recommendations", response_model=list[Recommendation])
def recommendations(
    day: date,
    interest: Literal["culture", "events", "explore"] = "explore",
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
):
    if not STORE.is_file():
        raise HTTPException(503, "A complete seven-source release has not been published")
    with duckdb.connect(str(STORE), read_only=True) as db:
        result = db.execute(
            """
            WITH signals AS (
                SELECT u.site_id,u.name,u.latitude,u.longitude,
                       w.mild_fraction AS mild_weather_probability,
                       coalesce(k.n,0) AS heritage_entities, coalesce(f.n,0) AS places,
                       coalesce(o.n,0) AS mapped_places, coalesce(s.n,0) AS amenities,
                       coalesce(t.n,0) AS events
                FROM unesco u JOIN open_meteo w USING (x,y)
                LEFT JOIN wikidata k USING (x,y) LEFT JOIN foursquare f USING (x,y)
                LEFT JOIN overture o USING (x,y) LEFT JOIN openstreetmap s USING (x,y)
                LEFT JOIN ticketmaster t ON u.x=t.x AND u.y=t.y AND t.day=?
                WHERE w.month=?
            )
            SELECT *, mild_weather_probability
                + ln(1+heritage_entities)*? + ln(1+events)*?
                + (ln(1+places)+ln(1+mapped_places)+ln(1+amenities))*?/3 AS score
            FROM signals ORDER BY score DESC,site_id LIMIT ?
        """,
            [
                day,
                day.month,
                2 if interest == "culture" else 1,
                2 if interest == "events" else 1,
                2 if interest == "explore" else 1,
                limit,
            ],
        )
        columns = [column[0] for column in result.description]
        return [dict(zip(columns, row)) for row in result.fetchall()]
