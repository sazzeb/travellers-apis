"""Shared geographic lookup. City coordinates are reference points, not route times."""

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from math import asin, cos, radians, sin, sqrt
from pathlib import Path

import geonamescache

KM_PER_MILE = 1.609344


def normalize(value):
    return "".join(
        c for c in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(c)
    )


@dataclass(frozen=True)
class City:
    name: str
    country: str
    state: str
    latitude: float
    longitude: float

    @property
    def market(self):
        return f"{self.name}, {self.state}" if self.country == "US" else self.name


def distance(lat1, lon1, lat2, lon2):
    a = sin(radians(lat2 - lat1) / 2) ** 2
    b = cos(radians(lat1)) * cos(radians(lat2)) * sin(radians(lon2 - lon1) / 2) ** 2
    return 12742 * asin(sqrt(min(1, a + b)))


@lru_cache(maxsize=1)
def gazetteer():
    source = geonamescache.GeonamesCache()
    states = source.get_us_states()
    cities = {}
    for record in sorted(source.get_cities().values(), key=lambda r: r["population"]):
        city = City(
            record["name"],
            record["countrycode"],
            record["admin1code"],
            record["latitude"],
            record["longitude"],
        )
        cities[normalize(city.name)] = city
        cities[normalize(city.market)] = city
        if city.country == "US" and city.state in states:
            cities[normalize(f"{city.name}, {states[city.state]['name']}")] = city
        cities[normalize(f"{city.name}, {city.country}")] = city
    countries = source.get_countries()
    return cities, countries


def find_city(name):
    return gazetteer()[0].get(normalize(name))


@lru_cache(maxsize=1)
def _departure_index():
    """Match the city + subdivision labels supplied by browser geolocation."""
    # GeoNames uses numeric subdivision codes here, while devices and travelers
    # often supply the postal abbreviations.
    postal = {
        "CA.01": "ab",
        "CA.02": "bc",
        "CA.03": "mb",
        "CA.04": "nb",
        "CA.05": "nl",
        "CA.07": "ns",
        "CA.08": "on",
        "CA.09": "pe",
        "CA.10": "qc",
        "CA.11": "sk",
        "CA.12": "yt",
        "CA.13": "nt",
        "CA.14": "nu",
        "AU.01": "act",
        "AU.02": "nsw",
        "AU.03": "nt",
        "AU.04": "qld",
        "AU.05": "sa",
        "AU.06": "tas",
        "AU.07": "vic",
        "AU.08": "wa",
    }
    regions = {}
    path = Path(__file__).parents[1] / "planning" / "admin1.tsv"
    for line in path.read_text(encoding="utf-8").splitlines():
        code, label = line.split("\t")
        admin = code.split(".", 1)[1]
        region = normalize(label)
        labels = {region, region.removeprefix("state of "), admin.lower()}
        for suffix in (" state", " province", " region", " territory"):
            labels.add(region.removesuffix(suffix))
        if region == "fct":
            labels.add("federal capital territory")
        if code in postal:
            labels.add(postal[code])
        regions[code] = labels
    by_name = {}
    for city in set(gazetteer()[0].values()):
        by_name.setdefault(normalize(city.name), []).append(city)
    return regions, by_name


@lru_cache(maxsize=1)
def _towns():
    # Only load the larger bundled gazetteer for misses. Do not alter the
    # population-ranked destination lookup or invent a nearby departure.
    towns = {}
    source = geonamescache.GeonamesCache(min_city_population=1000)
    for row in source.get_cities().values():
        city = City(
            row["name"], row["countrycode"], row["admin1code"], row["latitude"], row["longitude"]
        )
        towns.setdefault(normalize(city.name), []).append(city)
    return towns


@lru_cache(maxsize=1)
def _census_divisions():
    """US Census county divisions, sometimes returned as a device's locality."""
    # 2025 Census Gazetteer, 2025_Gaz_cousubs_national.zip: rows ending in
    # " CCD", retaining USPS, NAME (without suffix), INTPTLAT and INTPTLONG.
    # https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2025_Gazetteer/
    divisions = {}
    path = Path(__file__).with_name("us_census_divisions.tsv")
    for line in path.read_text(encoding="utf-8").splitlines():
        state, name, lat, lon = line.split("\t")
        city = City(name, "US", state, float(lat), float(lon))
        # A state can have multiple divisions with the same name. Keep
        # them all so ambiguous origins are rejected rather than guessed.
        divisions.setdefault(normalize(name), []).append(city)
    return divisions


@lru_cache(maxsize=2048)
def departure_place(value):
    value = re.sub(r"\s*[-‐‑‒–—]\s*", "-", value)
    parts = [" ".join(part.split()) for part in value.split(",")]
    if not all(parts) or len(parts) > 3:
        return None
    if normalize(parts[0]) in {"nyc", "new york"}:
        parts[0] = "New York City"
    if len(parts) > 1 and "." in parts[1] and len(parts[1]) <= 6:
        parts[1] = parts[1].replace(".", "")
    if city := find_city(", ".join(parts)):
        return city
    regions, cities = _departure_index()
    countries = gazetteer()[1]
    # Geocoders may omit the first comma ("Denton Texas, USA"). Preserve
    # both qualifiers and only accept an unambiguous match.
    candidates = []
    if len(parts) > 1:
        candidates.append((parts[0], parts[1], parts[2] if len(parts) == 3 else ""))
    if len(parts) < 3:
        words = parts[0].split()
        candidates.extend(
            (" ".join(words[:i]), " ".join(words[i:]), parts[1] if len(parts) == 2 else "")
            for i in range(1, len(words))
        )
    if len(parts) == 1:
        candidates.append((parts[0], "", ""))

    def matching(index, *, division=False):
        for name, area, country_name in candidates:
            area = normalize(area)
            key = normalize(name)
            if division:
                key = key.removesuffix(" ccd")
            for city in index.get(key, []):
                country = countries[city.country]
                aliases = {
                    city.country.lower(),
                    normalize(country["name"]),
                    country["iso3"].lower(),
                }
                if city.country == "GB":
                    aliases.add("uk")
                if country_name and normalize(country_name) not in aliases:
                    continue
                region = regions.get(f"{city.country}.{city.state}", ())
                short_area = re.sub(r" (state|province|region|territory)$", "", area)
                if area in region or short_area in region:
                    yield city
                elif not division and (not area or (not country_name and area in aliases)):
                    yield city

    matches = set(matching(cities)) or set(matching(_towns()))
    # Only accept state-qualified divisions after ordinary cities and towns.
    if not matches:
        matches = set(matching(_census_divisions(), division=True))
    return next(iter(matches)) if len(matches) == 1 else None
