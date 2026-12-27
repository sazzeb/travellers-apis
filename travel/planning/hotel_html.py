"""Extract only published hotel facts. Never treat a starting rate as a trip quote."""

import re

from bs4 import BeautifulSoup

from travel.planning.hotel_gallery import (
    collect_amenities,
    collect_gallery,
    collect_property_links,
    embedded_photos,
)
from travel.planning.hotel_metadata import guest_rating, identifies, structured
from travel.planning.hotel_room_cards import (
    collect_rate_tables,
    collect_room_cards,
    collect_room_links,
    distinguish_occupancies,
)

from .listing_html import key, text
from .room_rates import rate as rate
from .room_rates import room_offer as room_offer


def parse_page(data, url, stay, *, home=False, alternate=False):
    soup = BeautifulSoup(data, "html.parser")
    result = {
        "photos": [],
        "rooms": [],
        "services": [],
        "amenities": [],
        "links": [],
        "source": url,
    }
    title = " ".join(
        n.get("content") or text(n) for n in soup.select('title,h1,meta[property="og:site_name"]')
    )
    if re.search(
        r"domain (?:for sale|is parked)|under construction|site maintenance|domain parking|actualmente en parking|dominio en venta|domaine en vente",
        text(soup.title) or title,
        re.I,
    ):
        raise ValueError("Parked or unavailable website")
    structured(soup, url, stay, result)
    if home and not result.get("rating"):
        # Require an explicit numeric scale (not the hotel's classification)
        # and a nearby review count. Never infer a scale from a bare score.
        match = re.search(
            r"(?<![\d.])(\d{1,2}(?:[.,]\d+)?)\s*(?:/|out of|sur|von|de)\s*(5|10|100)"
            r"\s*(?:stars?|étoiles|Sterne)?\s*([1-9]\d{0,2}(?:[., ]\d{3})+|[1-9]\d*)\s*"
            r"(?:reviews|avis|bewertungen|opiniones|reseñas|beoordelingen)\b",
            text(soup)[:6000],
            re.I,
        )
        if match:
            result["rating"] = guest_rating(
                {
                    "ratingValue": match[1],
                    "bestRating": match[2],
                    "reviewCount": re.sub(r"\D", "", match[3]),
                },
                url,
            )
    if (
        home
        and not identifies(stay, title + " " + text(soup)[:2000])
        and not result.get("matched_hotel")
    ):
        raise ValueError("Property identity not confirmed")
    if alternate:
        # A brand site, redirect or email domain alone is not evidence that
        # this is the correct branch. Require independent location/contact data.
        visible = key(title + " " + text(soup)[:20000])
        address = key(stay.address or "").replace(" ", "")
        phone = re.sub(r"\D", "", stay.phone or "")
        city = key(stay.city or "")
        if not (
            (city and f" {city} " in f" {visible} " and identifies(stay, title))
            or (len(address) >= 8 and address in visible.replace(" ", ""))
            or (len(phone) >= 8 and phone in re.sub(r"\D", "", visible))
        ):
            raise ValueError("Alternate property identity not confirmed")
    room_photos = embedded_photos(soup, url)
    collect_property_links(soup, url, result, home=home)
    collect_gallery(soup, url, result)
    collect_rate_tables(soup, url, stay.country, result)
    collect_room_links(soup, url, result)
    collect_room_cards(soup, url, stay.country, room_photos, result)
    distinguish_occupancies(result["rooms"])
    collect_amenities(soup, result)
    if (
        result["rooms"]
        and soup.select_one(".loop-listing-room")
        and re.search(r"see availability|check availability|book now|see room", text(soup), re.I)
    ):
        result.setdefault("booking", url)
    if result["rooms"] and soup.select_one('[data-bloc-name="room"],.hb-accom-listing-item'):
        result.setdefault("booking", url)
    return result
