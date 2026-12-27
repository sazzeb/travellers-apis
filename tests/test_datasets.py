import hashlib
import json
from datetime import date

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from travel.datasets import COLUMNS, build
from travel.main import app


def test_publish_rank_and_reject_corruption(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    releases = []
    for source, columns in COLUMNS.items():
        row = {column: "id" for column in columns}
        row.update(latitude=30.25, longitude=-97.25)
        if "day" in row:
            row["day"] = date(2026, 8, 1)
        if "mean_temp_c" in row:
            row["mean_temp_c"] = 20.0
        path = tmp_path / f"{source}.parquet"
        pq.write_table(pa.Table.from_pylist([row]), path)
        asset = {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        inventory = tmp_path / f"{source}.json"
        inventory.write_text(json.dumps({path.name: path.stat().st_size}))
        releases.append(
            dict(
                source=source,
                version="test",
                scope="fixture",
                coverage="full",
                inventory_url="test-inventory",
                inventory=inventory.name,
                raw=[asset],
                parquet=[asset],
            )
        )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"releases": releases}))
    output = tmp_path / "data/recommendations.duckdb"
    build(manifest, output)
    client = TestClient(app)
    params = {"day": "2026-08-01", "interest": "culture"}
    result = client.get("/api/v1/recommendations", params=params).json()[0]
    assert result["mild_weather_probability"] == 1
    assert result["events"] == result["places"] == result["mapped_places"] == 1
    assert result["amenities"] == result["heritage_entities"] == 1
    path.write_bytes(b"x" * path.stat().st_size)
    with pytest.raises(ValueError, match="Checksum"):
        build(manifest, output)
    assert client.get("/api/v1/recommendations", params=params).json()[0] == result
