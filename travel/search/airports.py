"""Scheduled passenger airports from the public-domain OurAirports airports.csv."""

import csv
from functools import lru_cache
from pathlib import Path

from .geography import City, departure_place, distance


@lru_cache(maxsize=1)
def airports():
    with Path(__file__).with_suffix(".csv").open(encoding="utf8") as stream:
        return {r["code"]: r for r in csv.DictReader(stream)}


PREFERRED_HUBS = {("Dallas", "US"): "DFW", ("Paris", "FR"): "CDG", ("Chicago", "US"): "ORD"}


@lru_cache(maxsize=2048)
def gateway(city):
    preferred = PREFERRED_HUBS.get((city.name, city.country))
    candidates = []
    for code, row in airports().items():
        if row["country"] != city.country:
            continue
        km = distance(city.latitude, city.longitude, float(row["lat"]), float(row["lon"]))
        if km <= 100:
            candidates.append((code != preferred, row["type"] != "large_airport", km, code))
    return min(candidates)[-1] if candidates else None


def departure_city(value):
    row = airports().get(value.upper()) if len(value) == 3 else None
    if not row:
        return departure_place(value)
    municipality = row["city"].split(" (")[0]
    if value.upper() == "DFW":
        municipality = "Dallas"
    return City(
        municipality or row["name"],
        row["country"],
        row["region"].split("-")[-1],
        float(row["lat"]),
        float(row["lon"]),
    )
