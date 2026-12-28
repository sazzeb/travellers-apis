"""Select priced listings with verified images, or inspect a standalone local image."""

import argparse
import json
import sys
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

import ijson

from .money import PriceFilter
from .quality import MAX_BYTES, ImagePolicy
from .resolver import resolve_image, resolve_listing, verified_listings


def _records(args):
    if args.id:
        from travel.planning.inventory import inventory

        with inventory() as db:
            for identifier in args.id:
                row = db.execute("SELECT payload FROM place WHERE id = ?", (identifier,)).fetchone()
                if row:
                    yield json.loads(row[0])
                elif len(args.id) == 1:
                    raise SystemExit("Unknown place ID")
    elif args.file:
        with args.file.open("rb") as stream:
            yield {"id": args.file.name, "image": stream.read(MAX_BYTES + 1)}
    elif args.url:
        yield {"url": args.url}
    elif args.dataset:
        for path in args.dataset:
            with path.open("rb") as stream:
                if stream.peek(4096).lstrip().startswith(b"["):
                    yield from ijson.items(stream, "item")
                else:
                    yield from ijson.items(stream, "", multiple_values=True)
    else:
        for line in sys.stdin:
            if line.strip():
                yield json.loads(line)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--file", type=Path)
    source.add_argument("--id", action="append", help="Place ID; repeat for fallback candidates")
    source.add_argument("--url", help="Public listing page")
    source.add_argument(
        "--dataset",
        action="append",
        type=Path,
        help="JSON array, object or JSON Lines; repeat for fallback datasets",
    )
    parser.add_argument("--limit", type=int, help="Number of accepted listings")
    parser.add_argument("--currency")
    parser.add_argument("--min-price", type=float)
    parser.add_argument("--max-price", type=float)
    parser.add_argument("--option", help="Room, seating section or item label")
    parser.add_argument("--unit", help="For example: night, ticket, stay, item")
    parser.add_argument("--category", help="For example: base, room, stay_total, ticket")
    parser.add_argument("--min-width", type=int, default=ImagePolicy.min_width)
    parser.add_argument("--min-height", type=int, default=ImagePolicy.min_height)
    parser.add_argument("--max-side", type=int, default=ImagePolicy.max_side)
    parser.add_argument("--output-dir", type=Path, help="Save only verified WebP images")
    args = parser.parse_args(argv)
    try:
        policy = ImagePolicy(args.min_width, args.min_height, args.max_side)
        filters = PriceFilter(
            args.currency, args.min_price, args.max_price, args.option, args.unit, args.category
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    records = _records(args)
    if args.file or args.url or (args.id and len(args.id) == 1):
        row = next(records)
        result = (
            resolve_image(row, policy)
            if args.file
            else resolve_listing(row, policy, price_filter=filters)
        )
        results = [(row, result)]
    else:
        results = verified_listings(records, policy, price_filter=filters, limit=args.limit)
    for record, result in results:
        row = record if isinstance(record, dict) else {}
        report = {
            "id": row.get("id") or row.get("eventId") or row.get("id_no"),
            "name": row.get("name") or row.get("eventName") or row.get("name_en"),
            "accepted": result.image is not None,
            "origin": result.origin,
            "image_url": result.image_url,
            "page_url": result.page_url,
            "rejections": [asdict(r) for r in result.rejections],
        }
        if not args.file:
            report.update(
                prices=[asdict(p) for p in result.prices],
                price_ranges=[asdict(r) for r in result.price_ranges],
                option_ranges=[asdict(r) for r in result.option_ranges],
            )
        if image := result.image:
            report.update(
                original=asdict(image.original),
                final=asdict(image.final),
                adjustments=image.adjustments,
            )
            if args.output_dir:
                args.output_dir.mkdir(parents=True, exist_ok=True)
                path = args.output_dir / (sha256(image.content).hexdigest() + ".webp")
                path.write_bytes(image.content)
                report["file"] = str(path)
        print(json.dumps(report, default=str), flush=True)


if __name__ == "__main__":
    main()
