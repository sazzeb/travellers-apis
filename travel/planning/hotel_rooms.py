"""Merge property evidence and resolve published room options without network I/O."""

import logging
import re
from collections import Counter
from urllib.parse import urlsplit

from .hotel_http import absolute
from .listing_html import DECOR, key
from .places import Place
from .room_rates import rate

log = logging.getLogger(__name__)


def clean_rooms(data):
    # A default social preview shared by different rooms belongs in the gallery only.
    if data and data.get("rooms"):
        counts = Counter(r.get("image") for r in data["rooms"] if r.get("image"))
        rooms = []
        for item in data["rooms"]:
            room = dict(item)
            if key(room["name"]) in {
                "room details",
                "room information",
                "room features",
            }:
                continue
            card_image = room.pop("card_image", None)
            if counts[room.get("image")] > 1 and card_image != room.get("image"):
                room.pop("image", None)
            room["name"] = room["name"].split(" | ", 1)[0].strip()
            rooms.append(room)
        data = {**data, "rooms": rooms}
    return data


def unique(items):
    return list(dict.fromkeys(v for v in items if v))


def merge_room(previous, room):
    """Prefer a sourced rate and discard contradictory prices, even on later pages."""
    previous = dict(previous)
    room = dict(room)
    if previous.get("conflict"):
        room.pop("rate", None)
    if previous.get("rate") and room.get("rate"):
        old, new = previous["rate"], room["rate"]
        if any(old[k] != new[k] for k in ("amount", "currency")):
            # Conflicting offers are not a reliable rate.
            previous.pop("rate")
            previous["conflict"] = True
            room.pop("rate", None)
        # Structured data often repeats the visible amount without
        # the listing's "from" and "per night" qualifiers.
        elif old.get("per_night") and not new.get("per_night"):
            room.pop("rate", None)
            previous["rate"] = {
                **old,
                "from_price": old.get("from_price") or new.get("from_price"),
            }
        elif old.get("from_price"):
            room = {**room, "rate": {**new, "from_price": True}}
    return {
        **previous,
        **{
            k: v
            for k, v in room.items()
            if v
            and (
                not previous.get(k)
                or k == "rate"
                or (room.get("rate") and k in ("source", "description", "link"))
            )
        },
    }


def merge_pages(pages):
    photos, rooms, amenities, services = {}, {}, {}, {}
    rating = booking = None
    for page in pages:
        rating = rating or page.get("rating")
        booking = booking or page.get("booking")
        for url in page["photos"]:
            path = re.sub(r"(-\d+x\d+(?:-\d+)?)+(?=\.)", "", urlsplit(url).path)
            path = re.sub(r"/cdn-cgi/image/[^/]+/", "/", path)
            photos.setdefault(path if "." in path or ":4by3" in path else url, url)
        for item in page["amenities"]:
            amenities.setdefault(key(item), item)
        for item in page["services"]:
            if not services.get(key(item["name"]), {}).get("image"):
                services[key(item["name"])] = item
        for room in page["rooms"]:
            title = room["name"]
            base = re.sub(r" - \d+\s*sm$", "", title, flags=re.I)
            if key(base) in rooms:
                title = base
            name = (
                key(re.sub(r"^4[- ]beds", "four beds", title, flags=re.I))
                .replace(" for single use", " single use")
                .removeprefix("dus ")
            )
            if name in (
                "rooms suites",
                "rooms and suites",
                "room list",
                "rooms and availability",
                "rooms availability",
                "our rooms",
                "camere rooms",
                "rooms camere",
            ):
                continue
            previous = rooms.get(name, {})
            if (
                previous
                and previous.get("guests")
                and room.get("guests")
                and previous["guests"] != room["guests"]
            ):
                name += " " + str(room["guests"]) + " guests"
                previous = rooms.get(name, {})
            rooms[name] = merge_room(previous, room)
    for name, pattern in [
        ("Breakfast", r"breakfast|colazione|desayuno"),
        ("Swimming pool", r"piscina|swimming.pool"),
        ("Sauna", "sauna"),
    ]:
        if any(re.search(pattern, item, re.I) for item in amenities):
            image = next(
                (url for url in photos.values() if re.search(pattern, url, re.I)), None
            )
            if image:
                services.setdefault(
                    key(name),
                    {"name": name, "image": image, "link": pages[0]["source"]},
                )
    # Prefer a mix of hotel, room and service views over a row of the same facade.
    gallery = list(photos.values())
    exterior = next(
        (
            src
            for src in gallery
            if re.search(
                r"(?:fronte-hotel|facade|exterior|esterni|façade|aussenansicht)",
                urlsplit(src).path,
                re.I,
            )
        ),
        None,
    )
    featured = (
        ([exterior] if exterior else gallery[:1])
        + [r.get("image") for r in list(rooms.values())[:1]]
        + [s.get("image") for s in services.values()]
        + [r.get("image") for r in list(rooms.values())[1:2]]
    )
    return {
        "photos": unique(featured + gallery)[:15],
        "rooms": list(rooms.values())[:100],
        "services": sorted(services.values(), key=lambda s: not s.get("image"))[:12],
        "amenities": list(amenities.values())[:32],
        "rating": rating,
        "booking": booking,
        "offers": list(
            {o["link"]: o for p in pages for o in p.get("offers", [])}.values()
        )[:8],
        "sources": [p["source"] for p in pages],
    }


def merge(stay, data):
    data = clean_rooms(data)
    if not data or not data.get("sources"):
        if data and data.get("issues"):
            reason = data["issues"][0]
            status = "unavailable"
            if "403" in reason or "robots.txt" in reason:
                status = "access_restricted"
            elif "identity" in reason or "Parked" in reason:
                status = "unverified_property"
            elif "timeout" in reason.lower() or "deadline" in reason.lower():
                status = "timed_out"
            return stay.model_copy(
                update={"details": {**stay.details, "website_status": status}}
            )
        return stay
    rating = data.get("rating")
    score = stay.rating_out_of_five
    if score is None and rating:
        score = round(5 * rating["score"] / rating["scale"], 2)
    details = {
        **stay.details,
        "official_site": {
            k: v
            for k, v in data.items()
            if k
            in (
                "sources",
                "rooms",
                "services",
                "rating",
                "checked_at",
                "cached_at",
                "offers",
            )
        },
        "website_status": "cached" if data.get("cached_at") else "inspected",
    }
    # Never set quote or published_price: a menu price is not a dated offer.
    try:
        return Place.model_validate(
            {
                **stay.model_dump(),
                "details": details,
                "photos": unique(
                    stay.photos
                    + [
                        photo
                        for photo in data["photos"]
                        if not DECOR.search(urlsplit(photo).path)
                    ]
                ),
                "amenities": unique(stay.amenities + data["amenities"]),
                "room_types": unique(
                    stay.room_types + [r["name"] for r in data["rooms"]]
                ),
                "booking_url": stay.booking_url or data["booking"],
                "rating_out_of_five": score,
            }
        )
    except ValueError:
        log.warning("Invalid property metadata for %s; using original record", stay.id)
        return stay


def room_options(stay):
    """Match explicit supplier/guide rows to the property's published rooms."""
    site = stay.details.get("official_site") or {}
    rooms = list(site.get("rooms", []))
    supplied = stay.details.get("rooms", [])
    if not isinstance(supplied, list):
        supplied = []
    rows = [
        r for r in supplied if isinstance(r, dict) and isinstance(r.get("name"), str)
    ]
    rates = stay.details.get("room_rates", {})
    images = stay.details.get("room_images", {})
    rates = rates if isinstance(rates, dict) else {}
    images = images if isinstance(images, dict) else {}
    names = unique(
        stay.room_types + [r["name"] for r in rooms] + list(rates) + list(images)
    )
    # Guide prices often describe the property or a range. Require an
    # explicit category label; a hotel's "from" price applies to no variant.
    guide = {}
    for line in re.split(r"[;\n]", stay.published_price or ""):
        label, sep, price = line.partition(":")
        if sep and label.strip() and price.strip():
            guide[key(label.strip())] = price.strip()
    source = next(
        (
            absolute(u, u)
            for u in (stay.source, stay.website, stay.booking_url)
            if u and u.startswith(("http://", "https://"))
        ),
        None,
    )
    rows.extend(
        {"name": name}
        for name in names
        if name in rates or name in images or key(name) in guide
    )
    for row in rows:
        name = row["name"].strip()
        if not name:
            continue
        reference = row.get("source")
        if not isinstance(reference, str) or not absolute(reference, reference):
            reference = source
        raw = (
            row.get("rate")
            or rates.get(name)
            or row.get("price")
            or guide.get(key(name))
        )
        terms = raw if isinstance(raw, dict) else row
        value = raw.get("amount") if isinstance(raw, dict) else raw
        unit = ("from " if terms.get("from_price") else "") + (
            "per night" if terms.get("per_night") else str(terms.get("unit") or "")
        )
        parsed = rate(
            value, unit + " " + str(value), terms.get("currency"), country=stay.country
        )

        def resource(value):
            base = reference or value
            return absolute(base, value) if isinstance(base, str) else None

        photo = resource(row.get("image") or images.get(name))
        if not photo and not parsed:
            continue
        rooms.append(
            {
                "name": name,
                "source": reference or "#stayQuote",
                "rate": parsed,
                "image": photo,
                "card_image": photo,
                "link": resource(row.get("link")),
                "description": row.get("description")
                if isinstance(row.get("description"), str)
                else None,
                "guests": row.get("guests")
                if isinstance(row.get("guests"), int) and 0 < row["guests"] < 100
                else None,
            }
        )
    if len(rooms) == len(site.get("rooms", [])):
        return rooms
    page = {
        "rooms": rooms,
        "photos": [],
        "services": [],
        "amenities": [],
        "source": source,
    }
    options = merge_pages([page])["rooms"]
    for room in options:
        room.pop("card_image", None)
    return options


def with_room_options(stay):
    if not (
        stay.details.get("rooms")
        or stay.details.get("room_rates")
        or stay.details.get("room_images")
        or ":" in (stay.published_price or "")
    ):
        return stay
    options = room_options(stay)
    if not options or options == stay.details.get("official_site", {}).get("rooms"):
        return stay
    return stay.model_copy(
        update={"details": {**stay.details, "room_options": options}}
    )
