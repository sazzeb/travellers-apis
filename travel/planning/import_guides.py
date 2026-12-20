"""Build an atomic, offline place index from a complete English Wikivoyage XML dump.
Optional --supplier is JSONL in the Place schema, including date/party-specific quotes.
"""

import argparse
import bz2
from collections import defaultdict
import hashlib
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import urlopen
import shutil
import xml.etree.ElementTree as ET

import mwparserfromhell

from travel.core.settings import settings
from travel.search.geography import gazetteer, normalize
from .places import Place
from .booking import booking_stays

KINDS = {
    "sleep": "stay",
    "eat": "eat",
    "drink": "drink",
    "buy": "buy",
    "see": "see",
    "do": "do",
}
TYPES = {
    "bed & breakfast": r"bed (?:and|&) breakfast|\bb&b\b",
    "hotel": r"hotel|hôtel|albergo",
    "boutique hotel": r"boutique hotel",
    "resort": r"resort",
    "hostel": r"hostel",
    "guesthouse": r"guest ?house|pension",
    "villa": r"\bvillas?\b",
    "cabin": r"\bcabins?\b",
    "apartment": r"apartments?",
    "campsite": r"campground|camping|campsite",
    "homestay": r"homestay",
}
THEMES = {
    "hiking": "hiking|walking trail",
    "kayaking": "kayak|canoe",
    "markets": "market|bazaar",
    "museums": "museum",
    "beach": "beach",
    "nightlife": "nightclub",
    "music": "live music|concert",
    "unesco": "unesco|world heritage",
    "gardens": "botanic|garden",
    "gallery": "gallery",
    "comedy": "comedy",
    "festival": "festival",
    "spa": r"\bspa\b",
    "coffee": "coffee|café",
    "shopping": "shopping|boutique|mall",
    "exercise": "fitness|gymnasium",
}


def clean(code):
    text = str(code).strip()
    text = re.sub(r"\{\{([A-Z]{3})\|([^{}]+)\}\}", r"\1 \2", text)
    return mwparserfromhell.parse(text).strip_code().strip() if text else ""


def listing_fields(text):
    # Parse individual balanced templates; avoid retaining an uncompressed dump or page AST.
    start = re.compile(r"\{\{\s*(?:sleep|eat|drink|buy|see|do|listing)\s*\|", re.I)
    brackets = re.compile(r"\{\{|\}\}")
    pos = 0
    while match := start.search(text, pos):
        depth = 1
        pos = match.end()
        for token in brackets.finditer(text, pos):
            depth += 1 if token[0] == "{{" else -1
            if not depth:
                pos = token.end()
                templates = mwparserfromhell.parse(
                    text[match.start() : pos]
                ).filter_templates(recursive=False)
                if templates:
                    template = templates[0]
                    values = {
                        str(p.name).strip().lower(): clean(p.value)
                        for p in template.params
                        if str(p.value).strip()
                    }
                    kind = KINDS.get(
                        values.get("type")
                        if str(template.name).strip().lower() == "listing"
                        else str(template.name).strip().lower()
                    )
                    if kind:
                        yield kind, values
                break


def guide_pages(path):
    with bz2.open(path) as stream:
        events = ET.iterparse(stream, events=("start", "end"))
        _, root = next(events)
        for event, page in events:
            if event != "end" or not page.tag.endswith("}page"):
                continue
            if page.findtext("{*}ns") == "0":
                yield page.findtext("{*}title"), page.findtext(".//{*}text") or ""
            root.clear()


def guide_place(city, kind, row, regions, country, article):
    try:
        lat, lon = float(row["lat"]), float(row.get("long") or row["lon"])
    except (KeyError, ValueError):
        return None
    name = row.get("name")
    if (
        not name
        or not (-90 <= lat <= 90 and -180 <= lon <= 180)
        or (lat, lon) == (0, 0)
    ):
        return None
    identifier = (
        row.get("wikidata")
        or hashlib.sha256(f"{article}:{name}:{kind}".encode()).hexdigest()[:20]
    )
    info = name + " " + row.get("content", "")
    tags = [k for k, pattern in THEMES.items() if re.search(pattern, info, re.I)]
    types = [k for k, pattern in TYPES.items() if re.search(pattern, name, re.I)]
    source = "https://en.wikivoyage.org/wiki/" + quote(article.replace(" ", "_"))
    image = row.get("image")
    return Place(
        id="wv:" + identifier,
        country=country,
        regions=regions,
        city=city,
        lat=lat,
        lon=lon,
        kind=kind,
        name=name,
        description=row.get("content"),
        address=row.get("address"),
        tags=tags,
        stay_type=(types[-1] if types else None) if kind == "stay" else None,
        website=row.get("url"),
        phone=row.get("phone"),
        hours=row.get("hours"),
        published_price=row.get("price"),
        checkin=row.get("checkin"),
        checkout=row.get("checkout"),
        photos=["https://commons.wikimedia.org/wiki/Special:FilePath/" + quote(image)]
        if image
        else [],
        source=source,
        attribution="Wikivoyage contributors, CC BY-SA 4.0; edited listing. Images have their own Commons licenses.",
        last_updated=row.get("lastedit"),
        details={
            k: v
            for k, v in row.items()
            if k
            not in {
                "name",
                "price",
                "hours",
                "lat",
                "long",
                "lon",
                "address",
                "content",
                "url",
                "phone",
                "checkin",
                "checkout",
                "lastedit",
            }
        },
    )


def guides(path):
    parents, listings = {}, defaultdict(list)
    for title, text in guide_pages(path):
        parent = re.search(r"\{\{\s*ispartof\s*\|\s*([^}|\n]+)", text, re.I)
        # MediaWiki accepts underscores as spaces in article links and breadcrumb titles.
        parents[title] = parent[1].replace("_", " ").strip() if parent else title.rpartition("/")[0]
        listings[title].extend(listing_fields(text))
    countries = {normalize(c["name"]): code for code, c in gazetteer()[1].items()}
    countries.update(
        {
            "united states of america": "US",
            "united kingdom": "GB",
            "south korea": "KR",
            "czech republic": "CZ",
            "republic of ireland": "IE",
            "netherlands": "NL",
        }
    )
    for title, records in listings.items():
        region, chain = title, []
        while region and region not in chain and len(chain) < 30:
            chain.append(region)
            if country := countries.get(normalize(region)):
                for kind, row in records:
                    place = guide_place(
                        title.split("/")[0], kind, row, chain, country, title
                    )
                    if place:
                        yield place
                break
            region = parents.get(region, "")


def merge_supplier_details(listing: Place, supplier: Place) -> Place:
    """An authorized supplier can extend an existing property by its exact inventory ID."""
    if (listing.kind != "stay" or supplier.kind != "stay" or listing.id != supplier.id
            or listing.country != supplier.country
            or normalize(listing.name) != normalize(supplier.name)
            or abs(listing.lat - supplier.lat) > 0.001 or abs(listing.lon - supplier.lon) > 0.001):
        raise ValueError(f"Conflicting supplier identity for {listing.id}")
    values = supplier.model_dump(exclude_unset=True, exclude_none=True)
    for key in ("photos", "reviews", "amenities", "room_types"):
        values[key] = list(dict.fromkeys([*getattr(supplier, key), *getattr(listing, key)]))
    values["details"] = {**listing.details, **supplier.details, "listing_source": listing.source}
    values["attribution"] = listing.attribution + "; " + supplier.attribution
    return Place.model_validate(listing.model_dump() | values)


def build(path, records, *, supplements=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as tmp:
        dest = Path(tmp) / "places.sqlite"
        with sqlite3.connect(dest) as conn:
            conn.execute("""CREATE TABLE place(id TEXT PRIMARY KEY, kind TEXT, country TEXT, city TEXT,
                          lat REAL, lon REAL, payload TEXT NOT NULL)""")
            def combined():
                yield from records
                for supplier in supplements:
                    previous = conn.execute("SELECT payload FROM place WHERE id=?", (supplier.id,)).fetchone()
                    if previous and supplier.kind == "stay":
                        yield merge_supplier_details(Place.model_validate_json(previous[0]), supplier)
                    else:
                        yield supplier

            for p in combined():
                conn.execute(
                    "INSERT OR REPLACE INTO place VALUES (?,?,?,?,?,?,?)",
                    (
                        p.id,
                        p.kind,
                        p.country,
                        normalize(p.city),
                        p.lat,
                        p.lon,
                        p.model_dump_json(exclude_defaults=True),
                    ),
                )
            conn.execute("CREATE INDEX by_scope ON place(kind,country,city)")
            conn.execute("CREATE INDEX by_location ON place(country,lat,lon)")
            counts = dict(conn.execute("SELECT kind,count(*) FROM place GROUP BY kind"))
            if not counts.get("stay"):
                raise ValueError(
                    "No geolocated accommodations; existing index unchanged"
                )
        conn.close()
        dest.replace(path)
    return counts


def download(path):
    base = "https://dumps.wikimedia.org/enwikivoyage/latest/enwikivoyage-latest-"
    path.parent.mkdir(parents=True, exist_ok=True)
    with urlopen(base + "sha1sums.txt", timeout=30) as listing:
        sums = listing.read().decode().splitlines()
    (checksum,) = [
        line.split()[0] for line in sums if line.endswith("-pages-articles.xml.bz2")
    ]
    with TemporaryDirectory(dir=path.parent) as directory:
        tmp = Path(directory) / "dump.bz2"
        with (
            urlopen(base + "pages-articles.xml.bz2", timeout=90) as remote,
            tmp.open("wb") as out,
        ):
            shutil.copyfileobj(remote, out)
        with tmp.open("rb") as downloaded:
            if hashlib.file_digest(downloaded, "sha1").hexdigest() != checksum:
                raise ValueError(
                    "Wikimedia checksum mismatch; existing release unchanged"
                )
        tmp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "dump",
        nargs="?",
        type=Path,
        default=settings.dataset_raw_dir / "wikivoyage/pages.xml.bz2",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Fetch and verify the latest complete English release",
    )
    parser.add_argument("--supplier", type=Path)
    parser.add_argument("--booking-details", type=Path, nargs="+", help="Demand 3.2 details response files")
    parser.add_argument("--booking-catalog", type=Path, help="Local city, facility and property type labels")
    args = parser.parse_args()
    if bool(args.booking_details) != bool(args.booking_catalog):
        parser.error("Provide both --booking-details and --booking-catalog")
    if args.download:
        download(args.dump)

    def records():
        yield from guides(args.dump)
        if args.booking_details:
            yield from booking_stays(args.booking_details, args.booking_catalog)
    def supplements():
        if args.supplier:
            with args.supplier.open() as stream:
                for line in stream:
                    yield Place.model_validate_json(line)

    print(build(settings.search_data_dir / "places.sqlite", records(), supplements=supplements()))


if __name__ == "__main__":
    main()
