"""Find hotel websites and candidate room pages from published property data."""

import re
from html import unescape
from urllib.parse import urlsplit

import httpx

from .hotel_http import absolute, domain
from .hotel_rooms import (
    room_options,
    unique,
)
from .listing_html import key


def sitemap_rooms(client, home):
    """Discover room detail URLs from an advertised sitemap on a single-property site."""
    base = home["source"]
    if not home.get("matched_hotel") or not re.fullmatch(
        r"/(?:[a-z]{2}/?)?", urlsplit(base).path or "/"
    ):
        return []
    maps = unique([m for rules in client.robots.values() for m in rules.site_maps() or []])

    def same_site(link):
        u = absolute(base, link)
        return u if u and domain(u) == domain(base) else None

    def locations(url):
        _, body = client.get(url)
        # Read only literal loc values. Never resolve external XML entities.
        return unique(
            [
                same_site(unescape(loc.strip()))
                for loc in re.findall(
                    r"<loc>\s*([^<]{1,2000})\s*</loc>",
                    body.decode("utf-8", "replace"),
                    re.I,
                )
            ]
        )

    roots = [u for link in maps if (u := same_site(link)) and urlsplit(u).path.endswith(".xml")]
    if not roots:
        return []
    root = min(roots, key=lambda u: "/en/" not in u)
    paths = locations(root)
    nested = [
        u
        for u in paths
        if urlsplit(u).path.endswith(".xml")
        and re.search(r"room|suite|accomm?odation|zimmer|chambre|habitacion", u, re.I)
    ]
    for child in nested[:2]:
        paths.extend(locations(child))
    return [
        (2, u)
        for u in paths
        if re.search(
            r"/(?:rooms?(?:-suites)?|suites|zimmer|chambres|habitaciones|accomm?odations?)/[^/]+",
            urlsplit(u).path,
            re.I,
        )
        and not u.endswith(".xml")
    ][:8]


def wikidata_site(stay, seconds):
    """Resolve only an exact guide entity, not a similarly named search hit."""
    if not re.fullmatch(r"wv:Q[1-9]\d*", stay.id):
        return None
    qid = stay.id[3:]
    response = httpx.get(
        "https://www.wikidata.org/w/api.php",
        params={
            "action": "wbgetclaims",
            "entity": qid,
            "property": "P856",
            "format": "json",
        },
        headers={"User-Agent": "TravelWise/1.0 (https://github.com/sazzeb/travellers-apis)"},
        timeout=min(3, seconds),
        follow_redirects=False,
    )
    response.raise_for_status()
    claims = response.json()["claims"].get("P856", [])
    for claim in sorted(claims, key=lambda c: c.get("rank") != "preferred"):
        if claim.get("rank") == "deprecated":
            continue
        value = claim["mainsnak"].get("datavalue", {}).get("value")
        if isinstance(value, str) and value.startswith(("https://", "http://")):
            return value
    return None


def contact_site(stay):
    """Use only a property-specific contact domain. Never send the email address."""
    email = stay.details.get("email")
    if not isinstance(email, str) or email.count("@") != 1:
        return None
    host = email.rsplit("@", 1)[1].strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host):
        return None
    tokens = set(key(stay.name).split()) - {
        "hotel",
        "hotels",
        "resort",
        "guest",
        "house",
        "lodge",
        "hostel",
        "apartments",
    }
    if not any(len(word) >= 4 and word in host.split(".")[0] for word in tokens):
        return None
    return "https://" + host + "/"


def provider_site(stay):
    provider = stay.details.get("foursquare")
    return provider.get("website") if isinstance(provider, dict) else None


def listed_url(stay):
    """Require an actual property/booking URL, never a guide citation or guessed host."""
    for value in (stay.website, provider_site(stay), stay.booking_url):
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            if re.search(r"\s", value) or not absolute(value, value):
                continue
            # Preserve the inventory spelling so background and foreground
            # lookups share the same cache key, including a missing final "/".
            return value
    return None


def stay_evidence(stay):
    """Prefer usable property evidence over a bare link, never a budget estimate."""
    rooms = room_options(stay)
    priced = any(r.get("rate") for r in rooms)
    return (
        bool(stay.photos),
        priced,
        bool(stay.published_price),
        bool(rooms or stay.room_types),
        bool(stay.amenities),
        stay.rating_out_of_five is not None,
        bool(stay.quote or stay.reviews or stay.details.get("official_site", {}).get("services")),
    )


def has_contact(stay):
    return bool(
        stay.website
        or stay.booking_url
        or provider_site(stay)
        or contact_site(stay)
        or re.fullmatch(r"wv:Q[1-9]\d*", stay.id)
    )
