"""Combine geographic records into distinct trip bases, retaining source evidence."""

import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import numpy as np
from sklearn.neighbors import BallTree

from travel.core.settings import settings

from .fare_models import predict_markets
from .geography import City, distance, find_city, gazetteer

TAG_WORDS = {
    "beach": r"\bbeaches?\b|\bsandy beach",
    "markets": r"\bmarket(?:place| hall| square)?s?\b",
    "hiking": r"\btrail(?:head)?s?\b|\bhiking\b",
    "kayaking": r"kayak|canoe",
    "museums": r"\bmuseums?\b",
    "music": r"\blive music\b",
}
# Editorial trip ideas supplement, rather than impersonate, provider or booking inventory.
COASTAL_GUIDES = {
    ("Valencia", "ES"): ("Mercado Central", "Malvarrosa Beach", "https://www.visitvalencia.com/en"),
    ("Barcelona", "ES"): ("La Boqueria", "Barceloneta Beach", "https://www.barcelonaturisme.com/"),
    ("Split", "HR"): ("Pazar green market", "Bačvice Beach", "https://visitsplit.com/en"),
    ("Dubrovnik", "HR"): (
        "Gundulić Square market",
        "Banje Beach",
        "https://tzdubrovnik.hr/lang/en/",
    ),
    ("Naples", "IT"): (
        "Pignasecca market",
        "Bagno Elena",
        "https://www.italia.it/en/campania/naples",
    ),
}

# Named activity ideas; these do not establish availability, safety or admission prices.
OUTDOOR_GUIDES = {
    "Austin, TX": (
        "kayaking",
        "Paddle Lady Bird Lake",
        "https://www.austintexas.org/things-to-do/outdoors/",
    ),
    "Denver, CO": (
        "hiking",
        "Explore the Trading Post Trail at Red Rocks",
        "https://www.redrocksonline.com/explore-red-rocks/recreation/",
    ),
    "Minneapolis, MN": (
        "kayaking",
        "Paddle the Chain of Lakes",
        "https://www.minneapolisparks.org/parks-destinations/parks-lakes/chain_of_lakes_regional_park/",
    ),
    "Nashville, TN": (
        "hiking",
        "Walk the trails at Radnor Lake",
        "https://tnstateparks.com/parks/radnor-lake",
    ),
    "Portland, OR": (
        "hiking",
        "Walk a section of Forest Park's Wildwood Trail",
        "https://www.portland.gov/parks/forest-park",
    ),
    "Phoenix, AZ": (
        "hiking",
        "Visit South Mountain Park trails",
        "https://www.phoenix.gov/administration/departments/parks.html",
    ),
    "Atlanta, GA": ("hiking", "Choose a Chattahoochee River trail", "https://www.nps.gov/chat/"),
    "Cleveland, OH": ("hiking", "Explore Cuyahoga Valley trails", "https://www.nps.gov/cuva/"),
    "Las Vegas, NV": (
        "hiking",
        "Visit Red Rock Canyon trails",
        "https://www.blm.gov/programs/national-conservation-lands/nevada/red-rock-canyon",
    ),
    "San Antonio, TX": (
        "kayaking",
        "Explore the Mission Reach paddling trail",
        "https://www.sariverauthority.org/",
    ),
}


@dataclass
class Base:
    key: str
    name: str
    city: City
    latitude: float
    longitude: float
    kind: str = "city"
    evidence: dict[str, str] = field(default_factory=dict)
    outings: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)


def add_features(base, text, label):
    for tag, pattern in TAG_WORDS.items():
        if re.search(pattern, text, re.I):
            base.evidence.setdefault(tag, label)


def city_base(bases, city):
    key = f"{city.market}:{city.country}"
    if key not in bases:
        bases[key] = Base(key, city.name, city, city.latitude, city.longitude)
    return bases[key]


def heritage_records(path):
    if path.suffix.lower() == ".json":
        yield from json.loads(path.read_bytes())
        return
    for _, row in ET.iterparse(path, events=("end",)):
        if row.tag == "row":
            if row.findtext("latitude") and row.findtext("longitude"):
                yield {
                    "id_no": row.findtext("id_number"),
                    "name_en": row.findtext("site"),
                    "short_description_en": row.findtext("short_description"),
                    "iso_codes": re.findall("[A-Z]{2}", (row.findtext("iso_code") or "").upper()),
                    "geo_point_2d": {
                        "lat": float(row.findtext("latitude")),
                        "lon": float(row.findtext("longitude")),
                    },
                }
            row.clear()


def add_heritage(bases, path):
    by_country = defaultdict(list)
    for city in sorted(set(gazetteer()[0].values()), key=lambda c: (c.country, c.name, c.latitude)):
        by_country[city.country].append(city)
    indices = {
        iso: BallTree(np.radians([(c.latitude, c.longitude) for c in cities]), metric="haversine")
        for iso, cities in by_country.items()
    }
    for site in heritage_records(path):
        point = site.get("geo_point_2d")
        if not point:
            continue
        lat, lon = point["lat"], point["lon"]
        nearest = []
        for iso in site["iso_codes"] or []:
            if iso in indices:
                distances, ids = indices[iso].query(np.radians([[lat, lon]]))
                nearest.append((distances.item() * 6371, by_country[iso][ids.item()]))
        if not nearest:
            continue
        km, city = min(nearest, key=lambda pair: pair[0])
        name = site["name_en"]
        if km <= 40:
            base = city_base(bases, city)
        else:
            key = f"unesco:{site['id_no']}"
            base = bases[key] = Base(key, name, city, lat, lon, "heritage site")
        base.evidence.setdefault("unesco", name)
        base.outings.append(name)
        add_features(base, name + " " + (site.get("short_description_en") or ""), name)
        base.sources.append(f"https://whc.unesco.org/en/list/{site['id_no']}/")


def add_parks(bases, layers):
    features = defaultdict(set)
    for record in layers.get("trails", []):
        name = record["attributes"]["Name"] or ""
        park, _, trail = name.partition(": ")
        if "trail" in trail.lower():
            features[park].add(trail)
    for layer, label in [("1", "Descriptor"), ("3", "SiteName"), ("4", "Name")]:
        for item in layers[layer]:
            attrs = item["attributes"]
            if attrs[label]:
                features[attrs["ParkName"]].add(attrs[label])
    for item in layers["0"]:
        a, point = item["attributes"], item["geometry"]
        key = "park:" + a["ParkName"]
        if a["Availability"] != "Open for Public Use" or key in bases:
            continue
        lat, lon = point["y"], point["x"]
        town = City(a["City"] or a["ParkName"], "US", "TX", lat, lon)
        base = bases[key] = Base(key, a["ParkName"] + " " + a["Type"], town, lat, lon, "park")
        for label in sorted(features[a["ParkName"]]):
            add_features(base, label, label)
            if re.search(
                "trail|picnic|overlook|launch|center|museum|blind|beach|pond|garden|playground",
                label,
                re.I,
            ):
                base.outings.append(label)
        base.sources.append(a["URL"] or "https://tpwd.texas.gov/state-parks/")
        if "hiking" in base.evidence:
            base.sources.append(
                "https://services2.arcgis.com/AdANuqkEYBjM0KGO/arcgis/rest/services/Texas_State_Park_Trails/FeatureServer"
            )


def version(path):
    return path.stat().st_mtime_ns if path.is_file() else None


def catalog():
    raw = settings.dataset_raw_dir / settings.unesco_input
    snapshot = settings.search_data_dir / "snapshot.json"
    return load(raw, version(raw), snapshot, version(snapshot))


@lru_cache(maxsize=1)
def load(raw: Path, raw_version, snapshot: Path, snapshot_version):
    bases, predictions, markets = {}, {}, {}
    year, price_year, prices = None, None, {}
    if raw_version:
        add_heritage(bases, raw)
    for (name, country), (market, beach, link) in COASTAL_GUIDES.items():
        city = find_city(f"{name}, {country}")
        if city and city.country == country:
            base = city_base(bases, city)
            base.evidence.update(
                markets=market,
                beach=beach,
                walkable=f"Plan a walking stop around {market}; verify distances",
            )
            base.outings.extend([market, beach])
            base.sources.append(link)
            # The UNESCO coordinate may fall in a suburb rather than the traveler's city.
            for nearby in bases.values():
                if (
                    nearby is not base
                    and "unesco" in nearby.evidence
                    and nearby.city.country == country
                    and distance(city.latitude, city.longitude, nearby.latitude, nearby.longitude)
                    < 20
                ):
                    base.evidence.setdefault("unesco", nearby.evidence["unesco"])
                    base.sources.extend(url for url in nearby.sources if "whc.unesco.org" in url)
                    break
    if snapshot_version:
        data = json.loads(snapshot.read_bytes())
        prices = data.get("price_levels", {})
        price_year = data.get("price_year")
        add_parks(bases, data["parks"])
        fares = data["fares"]
        predictions = predict_markets(fares)
        year = fares["reference_year"]
        for key in predictions:
            for market in key.split("|")[:2]:
                if market in markets:
                    continue
                if city := find_city(market):
                    markets[market] = city
                    base = city_base(bases, city)
                    if not base.sources:
                        base.sources.append("https://data.transportation.gov/d/4f3n-jbg2")
    for market, (interest, activity, source) in OUTDOOR_GUIDES.items():
        if city := find_city(market):
            base = city_base(bases, city)
            base.evidence[interest] = activity
            base.outings.append(activity)
            base.sources.append(source)
    return list(bases.values()), predictions, year, prices, price_year
