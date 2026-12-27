"""Prefix lookup over the bundled worldwide GeoNames towns and subdivisions."""

from bisect import bisect_left
from functools import lru_cache
from threading import Lock

import geonamescache

from travel.search.geography import normalize

from .locations import directory


@lru_cache(maxsize=1)
def _index():
    divisions, _ = directory()
    source = geonamescache.GeonamesCache(min_city_population=1000)
    countries = source.get_countries()
    entries = {}
    for code, areas in divisions.items():
        if code in countries:
            for region in areas.values():
                entries[region, code, "", False] = (0, "")
    for row in source.get_cities().values():
        code, admin = row["countrycode"], row["admin1code"]
        if code not in countries:
            continue
        region = divisions[code].get(admin, "")
        key = row["name"], code, region, True
        entries[key] = max(entries.get(key, (0, "")), (row["population"], admin))
    return sorted(
        (normalize(name), -population, name, code, region, admin, countries[code]["iso3"], city)
        for (name, code, region, city), (population, admin) in entries.items()
    )


_loading = Lock()


def suggestions(query, offset):
    # Concurrent cold requests should only load the large town directory once.
    with _loading:
        rows = _index()
    term = normalize(query.strip())
    if len(term) < 2:
        return {"places": [], "more": False}
    start = bisect_left(rows, (term,))
    end = bisect_left(rows, (term + "\U0010ffff",))
    matches = sorted(rows[start:end], key=lambda r: (r[0] != term, r[1], r[0]))
    places = []
    for _, _, name, code, region, admin, iso3, city in matches[offset : offset + 20]:
        area = admin if code == "US" else region
        label = f"{name}, {area}" if area and area != name else name
        places.append(
            {
                "code": code,
                "region": region if city else name,
                "city": name if city else "",
                "label": f"{label} ({iso3})",
            }
        )
    return {"places": places, "more": offset + 20 < len(matches)}
