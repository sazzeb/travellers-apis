"""Identify the property and resolve structured hotel and room metadata."""

import json
import re
from urllib.parse import urlsplit

from travel.planning.hotel_patterns import HOTELS

from .hotel_http import absolute
from .listing_html import DECOR, clean, key, text, values
from .room_rates import room_offer


def identifies(stay, name):
    """Require distinctive listing tokens; a generic 'Hotel' is not an identity."""
    # Use a guide's local-script alias literally, without dropping Unicode.
    alias = stay.details.get("alt")
    if isinstance(alias, str) and not alias.isascii() and len(alias.strip()) >= 5:
        if clean(alias).casefold() in clean(name).casefold():
            return True
    words = set(key(stay.name).split()) - {
        "hotel",
        "resort",
        "relais",
        "the",
        "and",
        "dei",
        "di",
        "la",
        "guest",
        "house",
        "estate",
    }
    words = {w for w in words if len(w) >= 3}
    given = key(name).replace(" ", "")
    if words and all(w in given for w in words):
        return True
    # A guide may retain a former transport qualifier after a hotel is renamed.
    # Require both distinctive name tokens, plus the original street address.
    core = words - {"airport", "station"}
    address = key(stay.address or "").replace(" ", "")
    return (
        len(core) >= 2 and len(address) >= 8 and address in given and all(w in given for w in core)
    )


def documents(data, stay):
    if isinstance(data, list):
        for row in data:
            yield from documents(row, stay)
    elif isinstance(data, dict):
        types = {str(t).split("/")[-1].lower() for t in values(data.get("@type"))}
        address = data.get("address")
        street = address.get("streetAddress", "") if isinstance(address, dict) else ""
        if types & HOTELS and not identifies(stay, clean(data.get("name")) + " " + clean(street)):
            return
        yield data
        for field in (
            "@graph",
            "mainEntity",
            "containsPlace",
            "accommodation",
            "hasAccommodation",
            "itemListElement",
            "item",
            "itemOffered",
            "makesOffer",
            "offers",
        ):
            yield from documents(data.get(field), stay)


def guest_rating(rating, url):
    try:
        score = float(str(rating["ratingValue"]).replace(",", "."))
        scale = float(rating.get("bestRating", 5))
        count = int(rating.get("reviewCount") or rating.get("ratingCount") or 0)
        if 0 < score <= scale and scale in (5, 10, 100) and count > 0:
            return {
                "score": score,
                "scale": scale,
                "count": count,
                "source": url,
                "kind": "reviews" if rating.get("reviewCount") else "ratings",
            }
    except (TypeError, ValueError, OverflowError, KeyError):
        return None


def structured(soup, url, stay, result):
    for aggregate in soup.select('[itemprop="aggregateRating"]'):
        parent = aggregate.find_parent(
            attrs={"itemtype": re.compile(r"/(?:Hotel|Resort|LodgingBusiness)$", re.I)}
        )
        if not parent:
            continue
        name = parent.select_one('[itemprop="name"]')
        if name and identifies(stay, name.get("content") or text(name)):
            fields = {
                n["itemprop"]: n.get("content") or text(n) for n in aggregate.select("[itemprop]")
            }
            if rating := guest_rating(fields, url):
                result["rating"] = rating
    # A page can split a room, offer, price specification and image into
    # distinct JSON-LD blocks. Resolve only explicit IDs on this page.
    nodes = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            nodes.extend(list(documents(json.loads(script.string or ""), stay)))
        except (ValueError, RecursionError):
            continue
    if nodes:
        # Offers can be siblings in an @graph or wrap their itemOffered.
        by_id = {n["@id"]: n for n in nodes if isinstance(n.get("@id"), str) and n.get("@type")}

        def resolve(value):
            if isinstance(value, dict) and isinstance(value.get("@id"), str):
                return {**by_id.get(value["@id"], {}), **value}
            return value

        associated = {}
        for offer in nodes:
            for item in values(offer.get("itemOffered")):
                if isinstance(item, dict):
                    associated.setdefault(str(item.get("@id") or id(item)), []).append(offer)
        for node in nodes:
            types = {str(t).split("/")[-1].lower() for t in values(node.get("@type"))}
            name = clean(node.get("name"))
            if types & HOTELS:
                result["matched_hotel"] = True
                for item in values(node.get("image")):
                    item = resolve(item)
                    src = absolute(
                        url,
                        item.get("url") or item.get("contentUrl")
                        if isinstance(item, dict)
                        else item,
                    )
                    if src and not DECOR.search(src.split("/")[-1].replace("Avatar_", "")):
                        result["photos"].append(src)
                for item in values(node.get("amenityFeature")):
                    item = resolve(item)
                    if (
                        isinstance(item, dict)
                        and str(item.get("value", True)).strip().lower() in {"true", "1", "yes"}
                        and item.get("name")
                    ):
                        result["amenities"].append(clean(item["name"])[:90])
                rating = resolve(node.get("aggregateRating"))
                if isinstance(rating, dict) and (score := guest_rating(rating, url)):
                    result["rating"] = score
            if types & {"hotelroom", "suite", "apartment", "room"} and name:
                room = {
                    "name": name[:100],
                    "source": url,
                    "link": absolute(url, node.get("url")),
                    "description": clean(node.get("description"))[:200],
                }
                for item in values(node.get("image")):
                    item = resolve(item)
                    photo = absolute(
                        url,
                        (item.get("contentUrl") or item.get("url"))
                        if isinstance(item, dict)
                        else item,
                    )
                    if photo and not re.search(
                        r"logo|placeholder|favicon|\.svg", urlsplit(photo).path, re.I
                    ):
                        room["image"] = photo
                        result["photos"].append(photo)
                        break
                capacity = node.get("occupancy")
                if isinstance(capacity, dict):
                    n = capacity.get("maxValue") or capacity.get("value")
                    if str(n).isdigit() and 0 < int(n) < 100:
                        room["guests"] = int(n)
                offers = values(node.get("offers")) or associated.get(
                    str(node.get("@id") or id(node)), []
                )
                priced = []
                for offer in offers:
                    if not isinstance(offer, dict):
                        continue
                    offer = resolve(offer)
                    if offer.get("priceSpecification"):
                        offer = {
                            **offer,
                            "priceSpecification": [
                                resolve(spec) for spec in values(offer["priceSpecification"])
                            ],
                        }
                    if parsed := room_offer(offer, country=stay.country):
                        priced.append(
                            {
                                **room,
                                "rate": parsed,
                                "link": absolute(url, offer.get("url")) or room["link"],
                            }
                        )
                result["rooms"].extend(priced or [room])
