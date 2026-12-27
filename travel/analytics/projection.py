"""Project provider files to the analytical schemas consumed by travel.datasets."""

import argparse
import os
import tempfile
from itertools import islice
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from travel.analytics.releases import COLUMNS, Source
from travel.core.settings import settings

from .readers import records


def project(source, path, output):
    types = {"VARCHAR": pa.string(), "DOUBLE": pa.float64(), "DATE": pa.string()}
    fields = COLUMNS[source] | {"latitude": "DOUBLE", "longitude": "DOUBLE"}
    schema = pa.schema([(k, types[v]) for k, v in fields.items()])
    output.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        target = Path(scratch) / "part.parquet"
        rows = iter(records(source, path))
        with pq.ParquetWriter(target, schema, compression="zstd") as writer:
            while batch := list(islice(rows, 16384)):
                values = []
                for row in batch:
                    if any(value is None for value in row):
                        continue
                    values.append(
                        dict(
                            zip(
                                fields,
                                [
                                    float(value) if kind == "DOUBLE" else str(value)
                                    for value, kind in zip(row, fields.values())
                                ],
                            )
                        )
                    )
                writer.write_table(pa.Table.from_pylist(values, schema=schema))
        os.replace(target, output)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Source, choices=list(Source))
    parser.add_argument("input", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    args = parser.parse_args()
    if (args.input is None) != (args.output is None):
        parser.error("Supply both input and output, or omit both to use the dataset settings")
    if args.input is not None:
        project(args.source, args.input, args.output)
    else:
        pattern = getattr(settings, f"{args.source}_input")
        paths = sorted(p for p in settings.dataset_raw_dir.glob(pattern) if p.is_file())
        if not paths:
            parser.error(f"No files match {settings.dataset_raw_dir / pattern}")
        for path in paths:
            relative = path.relative_to(settings.dataset_raw_dir)
            target = settings.dataset_features_dir / relative.parent / (relative.name + ".parquet")
            if args.source == Source.unesco and len(paths) == 1:
                target = settings.dataset_features_dir / "unesco/sites.parquet"
            project(args.source, path, target)
