"""Streaming readers for Travel Wise provider releases."""
import bz2
import gzip
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pyarrow.parquet as pq

from .releases import Source


def read_unesco(path: Path):
    if path.suffix.lower() == ".json":
        with path.open(encoding="utf-8") as stream:
            for row in json.load(stream):
                point = row.get("geo_point_2d") or {}
                yield row["id_no"], row["name_en"], point.get("lat"), point.get("lon")
        return
    for _, row in ET.iterparse(path, events=("end",)):
        if row.tag == "row":
            yield (row.findtext("id_number"), row.findtext("site"),
                   row.findtext("latitude"), row.findtext("longitude"))
            row.clear()


def read_wikidata(path: Path):
    opener = bz2.open if path.suffix == ".bz2" else gzip.open
    with opener(path, "rt", encoding="utf8") as stream:
        for line in stream:
            line = line.strip().rstrip(",")
            if line in ("[", "]", ""):
                continue
            item = json.loads(line)
            claims = item.get("claims", {})
            if "P1435" not in claims and "P757" not in claims:
                continue
            for claim in claims.get("P625", []):
                point = claim["mainsnak"].get("datavalue", {}).get("value", {})
                if claim["rank"] != "deprecated" and point.get("globe", "").endswith("/Q2"):
                    yield item["id"], point["latitude"], point["longitude"]
                    break


def read_openstreetmap(path: Path):
    import osmium
    for node in osmium.FileProcessor(str(path), osmium.osm.NODE):
        if "amenity" in node.tags and node.location.valid():
            yield "node", str(node.id), node.location.lat, node.location.lon


def read_ticketmaster(path: Path):
    import ijson
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        for event in ijson.items(stream, "events.item"):
            venue = event.get("venue") or {}
            day = event.get("eventStartLocalDate")
            if day and event.get("eventStatus") not in ("cancelled", "canceled"):
                yield event["eventId"], day, venue.get("venueLatitude"), venue.get("venueLongitude")


def read_open_meteo(path: Path):
    # Daily temperature NetCDF, produced by decoding the provider archive.
    import xarray as xr
    with xr.open_dataset(path) as ds:
        field = ds["temperature_2m_mean"].transpose("time", "latitude", "longitude")
        if field.attrs.get("units") not in ("degC", "°C", "degree_Celsius", "degrees_Celsius"):
            raise ValueError("Expected daily mean air temperature in Celsius")
        for index in range(field.sizes["time"]):
            daily = field.isel(time=index).to_series().dropna()
            for (lat, lon), value in daily.items():
                lon = (float(lon) + 180) % 360 - 180
                yield f"{lat}:{lon}", str(field.time.values[index])[:10], float(value), lat, lon


def parquet_records(path, columns):
    for batch in pq.ParquetFile(path).iter_batches(columns=columns):
        yield from batch.to_pylist()


def read_foursquare(path: Path):
    for place in parquet_records(path, ["fsq_place_id", "latitude", "longitude"]):
        yield place["fsq_place_id"], place["latitude"], place["longitude"]


def read_overture(path: Path):
    for place in parquet_records(path, ["id", "bbox"]):
        box = place["bbox"]
        yield place["id"], (box["ymin"] + box["ymax"]) / 2, (box["xmin"] + box["xmax"]) / 2


PROVIDER_READERS = {
    Source.unesco: read_unesco,
    Source.wikidata: read_wikidata,
    Source.openstreetmap: read_openstreetmap,
    Source.ticketmaster: read_ticketmaster,
    Source.open_meteo: read_open_meteo,
    Source.overture: read_overture,
    Source.foursquare: read_foursquare,
}


def records(source: Source, path: Path):
    return PROVIDER_READERS[source](path)
