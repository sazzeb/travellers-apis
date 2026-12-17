"""Shared geographic lookup. City coordinates are reference points, not route times."""
from dataclasses import dataclass
from functools import lru_cache
from math import asin, cos, radians, sin, sqrt
import unicodedata

import geonamescache


def normalize(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(c))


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
        city = City(record["name"], record["countrycode"], record["admin1code"],
                    record["latitude"], record["longitude"])
        cities[normalize(city.name)] = city
        cities[normalize(city.market)] = city
        if city.country == "US" and city.state in states:
            cities[normalize(f"{city.name}, {states[city.state]['name']}")] = city
        cities[normalize(f"{city.name}, {city.country}")] = city
    countries = source.get_countries()
    return cities, countries


def find_city(name):
    return gazetteer()[0].get(normalize(name))
