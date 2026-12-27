"""Convert authorized Booking.com Demand 3.2 details batches, never fetch during search."""

import json
from urllib.parse import urlsplit

from .places import Place


def english(values):
    if not values:
        return None
    return values.get("en-us") or values.get("en-gb") or values.get("en")


def secure_url(url, domain):
    if not url or "!" in url:
        return None
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.scheme == "https" and (host == domain or host.endswith("." + domain)):
        return url
    return None


def booking_stays(paths, catalog_path):
    """Resolve provider IDs using a local catalog, without guessing cities or star ratings."""
    catalog = json.loads(catalog_path.read_text())
    for path in paths:
        for row in json.loads(path.read_text())["data"]:
            if row.get("accommodation_status") != "open":
                continue
            location = row["location"]
            coords = location["coordinates"]
            city = catalog["cities"][str(location["city"])]
            if city["country"].upper() != location["country"].upper():
                raise ValueError(f"Country mismatch for Booking.com property {row['id']}")
            rating = row.get("rating") or {}
            score = rating.get("review_score")
            if not rating.get("number_of_reviews") or not score:
                score = None
            url = secure_url((row.get("url") or {}).get("web"), "booking.com")
            photos = {}
            for photo in sorted(row.get("photos") or [], key=lambda p: not p.get("main_photo")):
                urls = photo.get("url") or {}
                image = secure_url(urls.get("large") or urls.get("standard"), "bstatic.com")
                if image:
                    photos[image] = None
            times = row.get("checkin_checkout_times") or {}
            facilities = catalog.get("facilities", {})
            rooms = [english(room.get("name")) for room in row.get("rooms") or []]
            name = english(row.get("name"))
            if not name:
                raise ValueError(f"Missing English name for Booking.com property {row['id']}")
            yield Place(
                id=f"booking:{row['id']}",
                kind="stay",
                name=name,
                city=city["name"],
                country=location["country"].upper(),
                regions=city.get("regions", []),
                address=english(location.get("address")),
                lat=coords["latitude"],
                lon=coords["longitude"],
                stay_type=catalog.get("types", {}).get(str(row.get("accommodation_type"))),
                description=english((row.get("description") or {}).get("text")),
                booking_url=url,
                photos=list(photos)[:12],
                checkin=(times.get("checkin_from") or "")[:5] or None,
                checkout=(times.get("checkout_to") or "")[:5] or None,
                room_types=list(dict.fromkeys(filter(None, rooms))),
                amenities=[
                    facilities[str(f["id"])]
                    for f in row.get("facilities") or []
                    if str(f["id"]) in facilities
                ],
                booking_policies=row.get("policies") or {},
                rating_out_of_five=score / 2 if score is not None else None,
                details={"booking_id": row["id"], "rating": rating},
                source=url or "https://www.booking.com/",
                attribution="Booking.com",
            )
