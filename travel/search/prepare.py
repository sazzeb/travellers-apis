"""Refresh complete public snapshots and train the domestic fare models locally."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from urllib.request import urlopen

from travel.core.settings import settings

from .fare_models import train_fares

PARKS = "https://services1.arcgis.com/1mtXwieMId59thmg/arcgis/rest/services/Texas_State_Parks_Public_Areas/FeatureServer"
FARES = "https://data.transportation.gov/resource/4f3n-jbg2.json"
TRAILS = "https://services2.arcgis.com/AdANuqkEYBjM0KGO/arcgis/rest/services/Texas_State_Park_Trails/FeatureServer"


def fetch(endpoint, **params):
    with urlopen(endpoint + "?" + urlencode(params), timeout=60) as response:
        return json.load(response)


def park_snapshot():
    result = {}
    for layer, fields in [
        (0, "ParkName,Type,City,Availability,URL"),
        (1, "ParkName,Descriptor"),
        (3, "ParkName,SiteName"),
        (4, "ParkName,Name"),
        ("trails", "Name"),
    ]:
        endpoint = f"{TRAILS}/0/query" if layer == "trails" else f"{PARKS}/{layer}/query"
        ids = sorted(fetch(endpoint, where="1=1", returnIdsOnly="true", f="json")["objectIds"])
        records = []
        for i in range(0, len(ids), 150):
            page = fetch(
                endpoint,
                objectIds=",".join(map(str, ids[i : i + 150])),
                outFields=fields,
                outSR=4326,
                f="json",
                returnGeometry=str(layer == 0).lower(),
            )
            records.extend(page["features"])
        if not records or len(records) != len(ids):
            raise ValueError("Incomplete park layer")
        result[str(layer)] = records
    return result


def fare_snapshot(end_year):
    rows = []
    for year in range(end_year - 2, end_year + 1):
        where = f"year={year}"
        expected = int(fetch(FARES, **{"$where": where, "$select": "count(*) as n"})[0]["n"])
        year_rows = fetch(
            FARES,
            **{
                "$where": where,
                "$select": "city1,city2,nsmiles,fare,year,quarter",
                "$limit": 50000,
            },
        )
        if len(year_rows) != expected or {r["quarter"] for r in year_rows} != set("1234"):
            raise ValueError(f"Incomplete annual fare release: {year}")
        rows.extend(year_rows)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--end-year", type=int, required=True, help="Latest complete DOT reporting year"
    )
    args = parser.parse_args()
    folder = settings.search_data_dir
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as scratch:
        temp = Path(scratch)
        parks = park_snapshot()
        fares = fare_snapshot(args.end_year)
        bundle = train_fares(fares)
        price_year = args.end_year - 1
        meta, prices = fetch(
            "https://api.worldbank.org/v2/country/all/indicator/PA.NUS.GDP.PLI",
            date=price_year,
            format="json",
            per_page=1000,
        )
        if len(prices) != meta["total"]:
            raise ValueError("Incomplete country price index")
        levels = {r["country"]["id"]: r["value"] for r in prices if r["value"] and r["value"] > 0}
        ratios = {iso: value / levels["US"] for iso, value in levels.items()}
        (temp / "snapshot.json").write_text(
            json.dumps(
                {"parks": parks, "fares": bundle, "price_levels": ratios, "price_year": price_year}
            )
        )
        (temp / "snapshot.json").replace(folder / "snapshot.json")
    print(
        f"Published {len(parks['0'])} park records and models from {len(fares)} market observations."
    )
    print(bundle["validation"])


if __name__ == "__main__":
    main()
