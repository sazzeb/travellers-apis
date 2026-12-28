"""Extract only media and public links belonging to the supplied record."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice
from urllib.parse import quote, unquote, urlsplit

from pydantic import BaseModel

from travel.planning.hotel_http import absolute
from travel.planning.listing_html import key

IMAGE_FIELDS = (
    "mainimageurl",
    "eventimageurl",
    "coverimage",
    "coverimageurl",
    "image",
    "images",
    "imageurl",
    "imageurls",
    "imagesurls",
    "photo",
    "photos",
    "photourl",
    "photourls",
    "picture",
    "pictures",
    "pictureurl",
    "media",
    "gallery",
    "banner",
    "bannerurl",
    "heroimage",
    "imagebytes",
    "imagebase64",
    "wikimediacommons",
    "thumbnail",
    "thumbnailurl",
)
PAGE_FIELDS = (
    "primaryeventurl",
    "website",
    "websites",
    "websiteurl",
    "contactwebsite",
    "officialwebsite",
    "url",
    "bookingurl",
    "ticketurl",
    "ticketsurl",
    "pricesurl",
    "priceurl",
    "pricingurl",
    "availabilityurl",
    "ratesurl",
    "roomsurl",
    "menu",
    "menuurl",
    "sourceurl",
    "source",
    "sources",
    "link",
)
DECOR = re.compile(
    r"(?:^|[\W_])(?:logos?|favicons?|icons?|sprites?|avatars?|badges?|widgets?|pixels?|"
    r"place[-_ ]?holder|no[-_ ]?(?:image|photo|picture)|(?:image|photo)[-_ ]?(?:missing|"
    r"not[-_ ]?found|unavailable)|default(?!/files/)|fallback|missing|dummy|blank|spacer|loading|"
    r"tracking|ads?|captcha|qrcode|sponsors?|social[-_ ]?share|maps?|flags?|tenantlogos?|"
    r"generic|nav|promos?|rewards?|awards?|gift[-_ ]?cards?|newsletter|sign[-_ ]?up)(?:[\W_]|$)"
    r"|\.(?:svg|ico|pdf|mp4|webm)$",
    re.I,
)


def decorative(url: str) -> bool:
    return bool(DECOR.search(unquote(urlsplit(url).path)))


def photo_url(base: str, value: str) -> str | None:
    if not isinstance(value, str) or not value.strip() or value.startswith(("#", "?")):
        return None
    if value[:11].lower() == "data:image/":
        return value if len(value) > 1024 else None
    url = absolute(base, value)
    if url and not decorative(url):
        parts = urlsplit(url)
        if parts.hostname == "commons.wikimedia.org" and parts.path.startswith(
            "/wiki/Special:FilePath/"
        ):
            return _commons(unquote(parts.path.split("/", 3)[-1]))
        return url
    return None


def values(value):
    if isinstance(value, (list, tuple)):
        return value[:128]
    return () if value is None else (value,)


def normalized_fields(record):
    return (
        {re.sub("[_:-]", "", k.lower()): v for k, v in record.items() if isinstance(k, str)}
        if isinstance(record, Mapping)
        else {}
    )


def _claims(record, key):
    for claim in values(normalized_fields(record.get("claims")).get(key)):
        if isinstance(claim, Mapping) and claim.get("rank") != "deprecated":
            value = normalized_fields(
                normalized_fields(claim.get("mainsnak")).get("datavalue")
            ).get("value")
            if isinstance(value, str):
                yield value


def _commons(filename: str):
    return "https://commons.wikimedia.org/wiki/File:" + quote(filename.replace(" ", "_"), safe="")


def commons_file(url: str) -> bool:
    parts = urlsplit(url)
    return parts.hostname == "commons.wikimedia.org" and parts.path.startswith("/wiki/File:")


def _size_hint(value):
    # Provider dimensions are ordering hints only. Decoded dimensions decide eligibility.
    def dimension(key):
        s = str(value.get(key, ""))
        return int(s) if s.isdecimal() and len(s) <= 6 else 0

    return dimension("width") * dimension("height") if isinstance(value, Mapping) else 0


def image_values(value, depth=0):
    if depth > 4:
        return
    for item in sorted(values(value), key=_size_hint, reverse=True):
        if isinstance(item, (str, bytes)):
            yield item
        elif isinstance(item, Mapping):
            obj = normalized_fields(item)
            if (
                obj.get("fallback")
                or obj.get("placeholder")
                or obj.get("type") in ("video", "audio")
            ):
                continue
            prefix, suffix = obj.get("prefix"), obj.get("suffix")
            if isinstance(prefix, str) and isinstance(suffix, str):
                yield prefix + "original" + suffix
            for field in (
                "original",
                "large",
                "contenturl",
                "url",
                "src",
                "href",
                "image",
                "imageurl",
                "images",
                "items",
                "sizes",
                "medium",
                "thumbnailurl",
            ):
                if field in obj:
                    yield from image_values(obj[field], depth + 1)


@dataclass(frozen=True)
class Sources:
    images: tuple[str | bytes, ...]
    pages: tuple[str, ...]
    name: str
    event: bool
    day: str
    identifier: str


def _page_links(row, blocks):
    for block in blocks:
        for field in PAGE_FIELDS:
            for value in values(block.get(field)):
                if isinstance(value, Mapping):
                    value = value.get("url")
                if isinstance(value, str) and value.startswith(("//", "www.")):
                    value = "https:" + value if value.startswith("//") else "https://" + value
                if url := absolute("", value):
                    yield url
    for value in _claims(row, "p856"):
        if url := absolute("", value):
            yield url


def _image_links(row, blocks, pages):
    base = pages[0] if pages else ""
    wiki = any(urlsplit(url).hostname.endswith(".wikivoyage.org") for url in pages)
    for block in blocks:
        for field in IMAGE_FIELDS:
            entries = block.get(field)
            if field in ("imagesurls", "imageurls", "photourls") and isinstance(entries, str):
                entries = re.split(r",\s*(?=https?://)", entries, maxsplit=128)
            for value in islice(image_values(entries), 128):
                if isinstance(value, bytes) or value[:5].lower() == "data:":
                    yield value
                    continue
                if field == "imagebase64":
                    yield "data:image/unknown;base64," + value
                    continue
                value = value.strip()
                if value.startswith("File:") and not value[5:].startswith("/"):
                    value = _commons(value[5:])
                elif wiki and field == "image" and "/" not in value and "." in value:
                    value = _commons(value)
                elif value.startswith("//"):
                    value = "https:" + value
                elif not value.startswith(("/", "./", "../")) and "://" not in value:
                    # Do not turn provider IDs or missing-value labels into page requests.
                    if not re.search(r"\.(?:jpe?g|webp|png|avif)(?:[?#]|$)", value, re.I):
                        continue
                if url := photo_url(base, value):
                    yield url
    for value in _claims(row, "p18"):
        if url := photo_url("", _commons(value)):
            yield url


def dataset_sources(record: Mapping | BaseModel) -> Sources:
    if isinstance(record, BaseModel):
        record = record.model_dump()
    row = normalized_fields(record)
    blocks = [row, *(normalized_fields(row.get(k)) for k in ("details", "properties", "tags"))]
    blocks.append(normalized_fields(blocks[1].get("officialsite")))
    pages = tuple(dict.fromkeys(_page_links(row, blocks)))
    images = tuple(dict.fromkeys(_image_links(row, blocks, pages)))
    name = row.get("name") or row.get("eventname") or row.get("nameen") or row.get("title")
    kind = str(row.get("kind") or row.get("type") or row.get("@type") or "").lower()
    event = (
        kind.endswith("event")
        or kind
        in (
            "event",
            "festival",
            "concert",
            "sports",
        )
        or any(
            row.get(k) is not None
            for k in (
                "eventid",
                "eventname",
                "primaryeventurl",
                "salestatus",
                "startsat",
                "seatprices",
                "seatingprices",
                "ticketprices",
                "eventstart",
                "ticketminprice",
                "seatmap",
            )
        )
        or bool(normalized_fields(row.get("dates")).get("start") and not row.get("kind"))
    )
    start = normalized_fields(row.get("start") or normalized_fields(row.get("dates")).get("start"))
    day = (
        row.get("eventstart")
        or row.get("eventstartlocaldate")
        or row.get("startdate")
        or start.get("localdate")
        or row.get("startsat")
        or (row.get("date") if event else None)
    )
    return Sources(
        images,
        pages,
        name if isinstance(name, str) else "",
        event,
        str(day or "")[:10],
        str(row.get("eventid") or row.get("id") or "").removeprefix("tm:"),
    )


def source_record(data: bytes, source: Sources):
    """Match a public JSON feed to one listing; never merge results from an array."""
    document = json.loads(data)
    rows = document if isinstance(document, list) else [document]
    matched = []
    for row in rows[:128]:
        if not isinstance(row, Mapping) or row.get("error"):
            continue
        found = dataset_sources(row)
        if source.identifier and found.identifier and source.identifier != found.identifier:
            continue
        if source.name and found.name and key(source.name) != key(found.name):
            continue
        if source.day and found.day and source.day != found.day:
            continue
        identified = (source.identifier and found.identifier) or (source.name and found.name)
        if not identified and (len(rows) > 1 or source.event and source.name):
            continue
        matched.append(row)
    return matched[0] if len(matched) == 1 else None
