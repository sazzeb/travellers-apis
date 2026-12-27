"""Country labels and proximity for carrier route alternatives."""

from functools import lru_cache

from geonamescache import GeonamesCache

from travel.search.geography import distance, normalize

GEOGRAPHY = GeonamesCache().get_countries()


COUNTRIES = {code: country["name"] for code, country in GEOGRAPHY.items()}


@lru_cache(maxsize=1)
def country_reference_points():
    # Approximate proximity by capital, falling back to the largest listed city.
    points = {}
    for city in GeonamesCache().get_cities().values():
        code = city["countrycode"]
        if code not in GEOGRAPHY:
            continue
        capital = normalize(city["name"]) == normalize(GEOGRAPHY[code]["capital"] or "")
        rank = (capital, city["population"])
        if code not in points or rank > points[code][0]:
            points[code] = (rank, (city["latitude"], city["longitude"]))
    return {code: point for code, (_, point) in points.items()}


def nearby_countries(origin, available):
    points = country_reference_points()
    borders = set((GEOGRAPHY.get(origin, {}).get("neighbours") or "").split(","))
    ranked = []
    for code in available.intersection(COUNTRIES) - {origin}:
        km = (
            distance(*points[origin], *points[code])
            if origin in points and code in points
            else float("inf")
        )
        if code in borders or km <= 2000:
            ranked.append((code not in borders, km, code))
    return [code for _, _, code in sorted(ranked)[:3]]
