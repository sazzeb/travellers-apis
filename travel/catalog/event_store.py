"""Publish a complete offline snapshot from local Discovery Feed JSON files or --download."""

import argparse
import gzip
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

from travel.core.settings import settings
from travel.search.geography import normalize


def store_path():
    return settings.search_data_dir / "ticketmaster.sqlite"


def feed_rows(path):
    import ijson

    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        prefix = "item" if stream.peek(128).lstrip().startswith(b"[") else "events.item"
        yield from ijson.items(stream, prefix, use_float=True)


def download_feeds(folder):
    if not settings.ticketmaster_api_key:
        raise ValueError("Ticketmaster Discovery key not configured")
    query = urlencode({"apikey": settings.ticketmaster_api_key.get_secret_value()})
    with urlopen(
        "https://app.ticketmaster.com/discovery-feed/v2/events?" + query, timeout=30
    ) as response:
        countries = json.load(response)["countries"]
    for country, formats in countries.items():
        feed = formats["JSON"]
        if not country.isalpha() or len(country) != 2 or feed["country_code"] != country:
            raise ValueError("Invalid Discovery Feed country")
        path = folder / f"{country}.json.gz"
        if urlsplit(feed["uri"]).scheme != "https":
            raise ValueError("Invalid Discovery Feed download URL")
        with urlopen(feed["uri"], timeout=90) as source, path.open("wb") as target:
            shutil.copyfileobj(source, target)
        yield path, int(feed["num_events"]), feed["last_updated"]
        path.unlink()


def publish(feeds, output):
    """Keep raw records, including TBA and cancelled events, separate from scheduling."""
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / "events.sqlite"
        with closing(sqlite3.connect(staged)) as db, db:
            db.execute("""CREATE TABLE event(id TEXT PRIMARY KEY, name TEXT, city TEXT,
                        country TEXT, day TEXT, updated TEXT, payload TEXT NOT NULL)""")
            for path, expected, updated in feeds:
                count = 0
                for row in feed_rows(path):
                    venue = row.get("venue") or {}
                    if not row.get("eventId") or not row.get("eventName"):
                        raise ValueError(f"Invalid event in {path.name}")
                    db.execute(
                        "INSERT INTO event VALUES (?,?,?,?,?,?,?)",
                        (
                            row["eventId"],
                            normalize(row["eventName"]),
                            normalize(venue.get("venueCity") or ""),
                            venue.get("venueCountryCode"),
                            row.get("eventStartLocalDate"),
                            updated,
                            json.dumps(row),
                        ),
                    )
                    count += 1
                if (expected is None and not count) or (expected is not None and count != expected):
                    raise ValueError(
                        f"Incomplete feed {path.name}: {count} events, expected {expected}"
                    )
            total = db.execute("SELECT count(*) FROM event").fetchone()[0]
            if not total:
                raise ValueError("No Ticketmaster events; existing snapshot unchanged")
            db.execute("CREATE INDEX by_city ON event(city,country,day)")
            db.execute("CREATE INDEX by_date ON event(day,id)")
        staged.replace(output)
    return total


def event_city_hints(start, end):
    """Read only classification hints for shortlisting; not proof of a usable event."""
    path = store_path()
    if not path.is_file():
        return {}
    result = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            """
            SELECT DISTINCT city, country, json_extract(payload,'$.classificationSegment'),
                   json_extract(payload,'$.classificationGenre'), json_extract(payload,'$.classificationSubGenre')
            FROM event WHERE day BETWEEN ? AND ?
              AND json_extract(payload,'$.eventStartLocalTime') IS NOT NULL
              AND lower(coalesce(json_extract(payload,'$.eventStatus'),'')) NOT IN
                  ('cancelled','canceled','postponed')
        """,
            (start.isoformat(), end.isoformat()),
        )
        for city, country, *labels in rows:
            result.setdefault((city, country), {"event"}).update(v for v in labels if v)
    return result


def offline_events(
    *,
    city=None,
    country=None,
    start=None,
    end=None,
    keyword=None,
    segment=None,
    limit=-1,
    offset=0,
    include_prices=False,
):
    path = store_path()
    if not path.is_file():
        raise FileNotFoundError("Ticketmaster snapshot not published")
    filters, values = [], []
    for clause, value in (
        ("city = ?", normalize(city) if city else None),
        ("country = ?", country),
        ("day >= ?", start),
        ("day <= ?", end),
        ("instr(name, ?) > 0", normalize(keyword) if keyword else None),
        ("lower(json_extract(payload, '$.classificationSegment')) = ?", segment),
    ):
        if value is not None:
            filters.append(clause)
            values.append(value)
    where = " AND ".join(filters) or "1"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            f"SELECT payload,updated FROM event WHERE {where} ORDER BY day,id LIMIT ? OFFSET ?",
            [*values, limit, offset],
        )
        return [
            discovery_record(json.loads(payload), updated, include_prices=include_prices)
            for payload, updated in rows
        ]


def discovery_record(row, updated, *, include_prices=False):
    """Map the flat feed format to the Discovery fields consumed by trip planning."""
    venue = row.get("venue") or {}
    start = {
        "localDate": row.get("eventStartLocalDate"),
        "localTime": row.get("eventStartLocalTime"),
    }
    image = row.get("eventImageUrl")
    extra = {}
    if include_prices:
        extra["priceRanges"] = row.get("priceRanges") or [
            {
                "min": row.get("ticketMinPrice"),
                "max": row.get("ticketMaxPrice"),
                "currency": row.get("currencyCode"),
            }
        ]
    return {
        **extra,
        "id": row["eventId"],
        "name": row["eventName"],
        "url": row.get("primaryEventUrl"),
        "info": row.get("eventInfo"),
        "pleaseNote": row.get("eventNotes"),
        "snapshot_updated": updated,
        "dates": {"start": start, "status": {"code": row.get("eventStatus")}},
        "images": [{"url": image}] if image else [],
        "classifications": [
            {
                key: {"name": row.get(field) or ""}
                for key, field in (
                    ("segment", "classificationSegment"),
                    ("genre", "classificationGenre"),
                    ("subGenre", "classificationSubGenre"),
                )
            }
        ],
        "_embedded": {
            "venues": [
                {
                    "name": venue.get("venueName"),
                    "url": venue.get("venueUrl"),
                    "city": {"name": venue.get("venueCity")},
                    "country": {"countryCode": venue.get("venueCountryCode")},
                    "state": {"stateCode": venue.get("venueStateCode")},
                    "address": {"line1": venue.get("venueStreet")},
                    "location": {
                        "latitude": venue.get("venueLatitude"),
                        "longitude": venue.get("venueLongitude"),
                    },
                }
            ]
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--download", action="store_true", help="Replace snapshot with all listed country feeds"
    )
    args = parser.parse_args()
    output = store_path()
    if args.download:
        with TemporaryDirectory() as temp:
            count = publish(download_feeds(Path(temp)), output)
    else:
        paths = sorted(settings.dataset_raw_dir.glob(settings.ticketmaster_input))
        feeds = (
            (p, None, datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat())
            for p in paths
        )
        count = publish(feeds, output)
    print(f"Published {count} events to {output}")


if __name__ == "__main__":
    main()
