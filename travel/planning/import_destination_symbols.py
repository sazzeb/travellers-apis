"""Refresh the offline symbol index: python -m travel.planning.import_destination_symbols.

GeoNames (CC BY 4.0) supplies administrative and city IDs. Wikidata (CC0)
links IDs to flags, arms, seals, logos or place photos; individual Commons files have
their own licenses. No symbol lookup requests run during a trip search.
"""

import csv
import io
import re
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote

import geonamescache
import httpx

from travel.search.geography import normalize

from .inventory import inventory, stays
from .locations import city_label, directory, region_key, stay_region

ADMIN = "https://download.geonames.org/export/dump/admin1CodesASCII.txt"
ENDPOINT = "https://query.wikidata.org/sparql"
OUTPUT = Path(__file__).with_name("destination_symbols.tsv")
QUERY = """
SELECT ?id ?item ?kind ?file ?label WHERE {
 MATCH_PLACES
 VALUES (?kind ?direct ?statement ?value) {
  ("flag" wdt:P41 p:P41 ps:P41)
  ("arms" wdt:P94 p:P94 ps:P94)
  ("seal" wdt:P158 p:P158 ps:P158)
  ("logo" wdt:P154 p:P154 ps:P154)
  ("photo" wdt:P18 p:P18 ps:P18)
 }
 ?item ?direct ?file; ?statement ?claim .
 ?claim ?value ?file .
 FILTER NOT EXISTS { ?claim pq:P582 ?end . FILTER(?end < NOW()) }
 FILTER NOT EXISTS { ?claim pq:P580 ?start . FILTER(?start > NOW()) }
 OPTIONAL { ?item rdfs:label ?label . FILTER(LANG(?label)="en") }
}
"""


def destinations(client):
    divisions, _ = directory()
    ids = defaultdict(set)
    admin = client.get(ADMIN).raise_for_status().text
    for line in admin.splitlines():
        code, name, _, identifier = line.split("\t")
        country, area = code.split(".", 1)
        if divisions[country].get(area) == name:
            ids[country, name, ""].add(identifier)

    def add_cities(minimum, wanted=None):
        for city in geonamescache.GeonamesCache(min_city_population=minimum).get_cities().values():
            country = city["countrycode"]
            areas = divisions[country]
            area = areas.get(city["admin1code"]) if areas else ""
            key = (country, area, normalize(city["name"]))
            if area is not None and (wanted is None or key in wanted):
                ids[key].add(str(city["geonameid"]))

    add_cities(15000)
    # Include smaller towns in the stay inventory without loading the large
    # gazetteer in the running API. Never resolve a name across regions.
    with inventory() as db:
        towns = {
            (
                s.country,
                stay_region(s) if divisions[s.country] else "",
                normalize(city_label(s.city)),
            )
            for s in stays(db, [])
        }
    add_cities(500, towns.difference(ids))
    return {key: next(iter(values)) for key, values in ids.items() if len(values) == 1}


def lookup(client, batch, *, subdivisions=False):
    if subdivisions:
        # Some first-level entities use a different GeoNames ID from their
        # administrative seat. Require an explicit country → subdivision
        # relationship as well as a unique matching regional name.
        codes = " ".join(f'"{code}"' for code in sorted({cc for cc, _ in batch}))
        match = f"VALUES ?id {{ {codes} }} ?country wdt:P297 ?id; wdt:P150 ?item ."
    else:
        ids = " ".join(f'"{identifier}"' for identifier in batch)
        match = f"VALUES ?id {{ {ids} }} ?item wdt:P1566 ?id ."
    query = QUERY.replace("MATCH_PLACES", match)
    for attempt in range(4):
        try:
            response = client.get(ENDPOINT, params={"query": query}, headers={"Accept": "text/csv"})
            if response.status_code not in {429, 502, 503, 504} or attempt == 3:
                response.raise_for_status()
                break
            time.sleep(int(response.headers.get("retry-after", 5 * (attempt + 1))))
        except httpx.TransportError:
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    rows = csv.DictReader(io.StringIO(response.content.decode("utf-8")))
    if rows.fieldnames != ["id", "item", "kind", "file", "label"]:
        raise ValueError("Unexpected Wikidata response; existing index unchanged")
    candidates = defaultdict(lambda: defaultdict(set))
    for row in rows:
        filename = unquote(row["file"].split("/Special:FilePath/")[-1])
        if re.search(
            r"\b(?:former|historical|unofficial|proposed|placeholder)\b|\d{4}\s*[-–]\s*\d{4}",
            filename,
            re.I,
        ):
            continue
        if filename.lower().endswith(
            (".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp")
        ) and not any(char in filename for char in "/\t\r\n"):
            item = row["item"].rsplit("/", 1)[-1]
            identifier = row["id"]
            if subdivisions:
                identifier = batch.get((identifier, region_key(row["label"])))
                if not identifier:
                    continue
            candidates[identifier][item, normalize(row["label"])].add((row["kind"], filename))
    for identifier, items in candidates.items():
        if len(items) != 1:
            if subdivisions:
                continue
            items = {key: files for key, files in items.items() if key[1] == batch[identifier]}
            if len(items) != 1:
                continue
        (item, _), files = next(iter(items.items()))
        for kind in ("flag", "arms", "seal", "logo", "photo"):
            names = [name for tag, name in files if tag == kind]
            if len(names) == 1:
                yield identifier, (item, kind, names[0])
                break


def complete_regions(client, places, symbols):
    areas = defaultdict(list)
    for (cc, region, city), identifier in places.items():
        if not city and identifier not in symbols:
            areas[cc, region_key(region)].append(identifier)
    countries = sorted({cc for cc, _ in areas})
    for start in range(0, len(countries), 10):
        group = countries[start : start + 10]
        batch = {key: ids[0] for key, ids in areas.items() if key[0] in group and len(ids) == 1}
        if batch:
            symbols.update(lookup(client, batch, subdivisions=True))
            time.sleep(1)


def main():
    with httpx.Client(
        timeout=65,
        follow_redirects=True,
        headers={
            "User-Agent": "TravelWise/1.0 (destination directory; offline geographic data import)"
        },
    ) as client:
        places = destinations(client)
        labels = {
            identifier: city or normalize(area) for (_, area, city), identifier in places.items()
        }
        identifiers = sorted(labels)
        symbols = {}
        for start in range(0, len(identifiers), 350):
            batch = identifiers[start : start + 350]
            symbols.update(lookup(client, {key: labels[key] for key in batch}))
            print(
                f"{start + len(batch)}/{len(identifiers)} ids; {len(symbols)} symbols", flush=True
            )
            time.sleep(1)
        complete_regions(client, places, symbols)
    write_index(places, symbols)


def write_index(places, symbols):
    if not symbols:
        raise ValueError("Empty symbol index")
    temp = OUTPUT.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as target:
        for key, identifier in sorted(places.items()):
            if identifier in symbols:
                print(*key, identifier, *symbols[identifier], sep="\t", file=target)
    temp.replace(OUTPUT)


if __name__ == "__main__":
    main()
