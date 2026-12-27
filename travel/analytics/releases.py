"""Build an atomic, read-only recommendation store from complete provider releases."""

import argparse
import hashlib
import json
import os
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Literal

import duckdb
from pydantic import BaseModel, Field, model_validator

from travel.core.settings import settings


class Source(StrEnum):
    unesco = "unesco"
    wikidata = "wikidata"
    open_meteo = "open_meteo"
    foursquare = "foursquare"
    overture = "overture"
    openstreetmap = "openstreetmap"
    ticketmaster = "ticketmaster"


# Each table is a provider-specific analytical projection, not a replacement for raw data.
COLUMNS = {
    Source.unesco: {"site_id": "VARCHAR", "name": "VARCHAR"},
    Source.wikidata: {"qid": "VARCHAR"},
    Source.open_meteo: {"cell_id": "VARCHAR", "day": "DATE", "mean_temp_c": "DOUBLE"},
    Source.foursquare: {"fsq_place_id": "VARCHAR"},
    Source.overture: {"gers_id": "VARCHAR"},
    Source.openstreetmap: {"osm_type": "VARCHAR", "osm_id": "VARCHAR"},
    Source.ticketmaster: {"event_id": "VARCHAR", "day": "DATE"},
}

STORE = settings.dataset_store


class Asset(BaseModel):
    path: Path
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Release(BaseModel):
    source: Source
    version: str = Field(min_length=1)
    scope: str = Field(min_length=1)
    coverage: Literal["full"]
    inventory_url: str = Field(min_length=1)
    inventory: Path
    raw: list[Asset] = Field(min_length=1)
    parquet: list[Asset] = Field(min_length=1)


class Manifest(BaseModel):
    releases: list[Release]

    @model_validator(mode="after")
    def require_all(self):
        if len(self.releases) != len(Source) or {r.source for r in self.releases} != set(Source):
            raise ValueError("Require exactly one complete release for each of the seven sources")
        return self


def verified_paths(root, assets):
    paths = []
    for asset in assets:
        path = (root / asset.path).resolve(strict=True)
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != asset.sha256:
                raise ValueError(f"Checksum mismatch: {path}")
        paths.append(str(path))
    if len(set(paths)) != len(paths):
        raise ValueError("Duplicate asset in release")
    return paths


def ingest(db, release, paths):
    source = release.source
    columns = COLUMNS[source] | {"latitude": "DOUBLE", "longitude": "DOUBLE"}
    fields = ", ".join(f'CAST("{key}" AS {kind}) AS "{key}"' for key, kind in columns.items())
    db.execute(f"CREATE TEMP TABLE staged AS SELECT {fields} FROM read_parquet(?)", [paths])
    missing = " OR ".join(f'"{key}" IS NULL' for key in columns)
    invalid = db.sql(f"""SELECT count(*), count(*) FILTER (WHERE {missing}
        OR NOT (latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180))
        FROM staged""").fetchone()
    if not invalid[0] or invalid[1]:
        raise ValueError(f"{source}: missing rows or invalid fields")
    keys = list(COLUMNS[source])[:1]
    if source in (Source.openstreetmap, Source.open_meteo):
        keys = list(COLUMNS[source])[:2]
    if db.sql(
        f"SELECT 1 FROM staged GROUP BY {','.join(keys)} HAVING count(*)>1 LIMIT 1"
    ).fetchone():
        raise ValueError(f"{source}: duplicate analytical record")
    grid = (
        "least(359,floor((latitude+90)*2))::INT AS y, least(719,floor((longitude+180)*2))::INT AS x"
    )
    if source == Source.unesco:
        query = f"SELECT *, {grid} FROM staged"
    elif source == Source.open_meteo:
        query = f"""SELECT {grid}, month(day) AS month,
            avg((mean_temp_c BETWEEN 15 AND 28)::INT) AS mild_fraction
            FROM staged GROUP BY ALL"""
    elif source == Source.ticketmaster:
        query = f"SELECT {grid}, day, count(*) AS n FROM staged GROUP BY ALL"
    else:
        query = f"SELECT {grid}, count(*) AS n FROM staged GROUP BY ALL"
    db.execute(f"CREATE TABLE {source} AS {query}")
    db.execute("DROP TABLE staged")
    db.execute(
        "INSERT INTO releases VALUES (?,?,?,?)",
        [str(source), release.version, release.scope, release.inventory_url],
    )


def build(manifest_path: Path, output: Path):
    manifest = Manifest.model_validate_json(manifest_path.read_bytes())
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        staged = Path(scratch) / "release.duckdb"
        with duckdb.connect(str(staged)) as db:
            db.execute(
                "CREATE TABLE releases(source VARCHAR PRIMARY KEY, version VARCHAR, scope VARCHAR, inventory VARCHAR)"
            )
            for release in manifest.releases:
                # Independent provider listing, normalized to {relative object path: bytes}.
                inventory = json.loads((manifest_path.parent / release.inventory).read_bytes())
                actual = {
                    asset.path.as_posix(): (manifest_path.parent / asset.path).stat().st_size
                    for asset in release.raw
                }
                if actual != inventory:
                    raise ValueError(
                        f"{release.source}: raw files do not match the release inventory"
                    )
                verified_paths(manifest_path.parent, release.raw)
                ingest(db, release, verified_paths(manifest_path.parent, release.parquet))
        os.replace(staged, output)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path, nargs="?", default=settings.dataset_manifest)
    parser.add_argument("--output", type=Path, default=STORE)
    args = parser.parse_args()
    build(args.manifest, args.output)
