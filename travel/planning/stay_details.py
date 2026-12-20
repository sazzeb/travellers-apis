"""Shortlist enrichment. Only join media on an explicit guide Wikidata ID."""

from concurrent.futures import ThreadPoolExecutor, wait
from functools import lru_cache
import re
from time import monotonic, time
from urllib.parse import quote, unquote, urlsplit

import httpx

from .places import Place

_media = ThreadPoolExecutor(max_workers=3, thread_name_prefix="stay-gallery")
_headers = {"User-Agent": "TravelWise/1.0 (https://github.com/sazzeb/travellers-apis)"}


def _gallery(category, deadline):
    """Use only direct files from this property's own Commons category."""
    remaining = deadline - monotonic()
    if remaining <= 0:
        return []
    response = httpx.get(
        "https://commons.wikimedia.org/w/api.php",
        params={
            "action": "query",
            "list": "categorymembers",
            "cmtitle": category,
            "cmtype": "file",
            "cmlimit": 500,
            "format": "json",
            "formatversion": 2,
        },
        headers=_headers,
        timeout=remaining,
    )
    response.raise_for_status()
    # A category may include pictures of the surrounding city, people, logos
    # or events. Require property-name words in the file name as well.
    words = re.findall(r"[^\W_]{3,}", category.removeprefix("Category:").casefold())
    words = [
        w for w in words if w not in {"hotel", "hotels", "the", "resort", "and", "spa"}
    ]
    if not words:
        return []
    matches = []
    for item in response.json()["query"]["categorymembers"]:
        name = item["title"].removeprefix("File:").replace("_", " ")
        if not re.search(r"\.(?:jpe?g|webp|png)$", name, re.I) or re.search(
            r"logo|poster|stamp|advert|postcard|rebuild|demolition|construction|map of|view from|plan of",
            name,
            re.I,
        ):
            continue
        tokens = set(re.findall(r"[^\W_]+", name.casefold()))
        if all(word in tokens for word in words[:2]):
            matches.append(name)
    return matches[:8]


def guide_room_notes(stay: Place) -> Place:
    """Keep guide excerpts distinct from supplier inventory or room availability."""
    if not stay.id.startswith("wv:") or stay.room_types or not stay.description:
        return stay
    sentences = re.split(r"(?<=[.!?])\s+", stay.description)
    notes = [
        s
        for s in sentences
        if re.search(
            r"\b(?:(?:single|double|twin|family|deluxe|private|shared|king|queen|standard) rooms?"
            r"|suites?|dormitories|dorm beds?|rooms? (?:have|include|with|feature|offer))\b",
            s,
            re.I,
        )
    ]
    if not notes:
        return stay
    return stay.model_copy(
        update={"details": {**stay.details, "guide_room_notes": notes[:3]}}
    )


@lru_cache(maxsize=128)
def _images(ids: tuple[str, ...], hour: int, gallery=True):
    response = httpx.get(
        "https://www.wikidata.org/w/api.php",
        params={
            "action": "wbgetentities",
            "ids": "|".join(ids),
            "props": "claims|sitelinks",
            "sitefilter": "commonswiki",
            "format": "json",
            "formatversion": 2,
        },
        headers=_headers,
        timeout=4,
    )
    response.raise_for_status()
    entities = response.json()["entities"]
    images = {}
    pending = {}
    deadline = monotonic() + 4
    for qid in ids:
        names = []
        for claim in entities.get(qid, {}).get("claims", {}).get("P18", []):
            if claim.get("rank") == "deprecated":
                continue
            snak = claim.get("mainsnak", {})
            name = snak.get("datavalue", {}).get("value")
            if (
                snak.get("datatype") == "commonsMedia"
                and isinstance(name, str)
                and name
            ):
                names.append(name.replace("_", " "))
        images[qid] = names[:5]
        category = (
            entities.get(qid, {})
            .get("sitelinks", {})
            .get("commonswiki", {})
            .get("title", "")
        )
        if gallery and len(names) < 5 and category.startswith("Category:"):
            pending[qid] = _media.submit(_gallery, category, deadline)
    if pending:
        done, _ = wait(pending.values(), timeout=max(0, deadline - monotonic()))
        for qid, job in pending.items():
            if job in done and not job.exception():
                images[qid].extend(job.result())
    return images


_file_path = "https://commons.wikimedia.org/wiki/Special:FilePath/"


@lru_cache(maxsize=128)
def _thumbnails(names, hour):
    """Resolve exact file titles in batches rather than redirecting each client to full-size files."""
    response = httpx.get(
        "https://commons.wikimedia.org/w/api.php",
        params={
            "action": "query",
            "titles": "|".join("File:" + n for n in names),
            "prop": "imageinfo",
            "iiprop": "url",
            "iiurlwidth": 500,
            "format": "json",
            "formatversion": 2,
        },
        headers=_headers,
        timeout=2,
    )
    response.raise_for_status()
    found = {}
    for page in response.json()["query"]["pages"]:
        for info in page.get("imageinfo", []):
            src = info.get("thumburl")
            if (
                src
                and urlsplit(src).scheme == "https"
                and urlsplit(src).hostname
                in {
                    "thumb.wikimedia.org",
                    "upload.wikimedia.org",
                }
            ):
                found[page["title"].removeprefix("File:")] = src
    return found


def activity_photos(places: list[Place]) -> list[Place]:
    """Keep the original photo as a fallback if the smaller version fails."""
    places = enrich_photos(places, activities=True)
    files = {
        src: unquote(src.removeprefix(_file_path)).replace("_", " ")
        for p in places
        for src in p.photos[:1]
        if src.startswith(_file_path)
    }
    names = sorted(set(files.values()))
    thumbnails = {}
    for start in range(0, len(names), 50):
        try:
            thumbnails.update(
                _thumbnails(tuple(names[start : start + 50]), int(time() // 3600))
            )
        except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError):
            break
    result = []
    for place in places:
        if place.photos and (src := thumbnails.get(files.get(place.photos[0]))):
            place = place.model_copy(update={"photos": [src, *place.photos]})
        result.append(place)
    return result


def enrich_photos(stays: list[Place], *, activities=False) -> list[Place]:
    ids = tuple(
        sorted(
            {
                s.id[3:]
                for s in stays
                if re.fullmatch(r"wv:Q[1-9]\d*", s.id)
                and len(s.photos) < (1 if activities else 5)
            }
        )
    )
    if not ids:
        return stays
    try:
        hour = int(time() // 3600)
        if activities:
            images = {}
            for start in range(0, len(ids), 50):
                images.update(_images(ids[start : start + 50], hour, False))
        else:
            images = _images(ids, hour)
    except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError):
        return stays
    results = []
    for stay in stays:
        names = (
            images.get(stay.id.removeprefix("wv:"), [])
            if stay.id.startswith("wv:")
            else []
        )
        known = {unquote(url.split("/")[-1]).replace("_", " ") for url in stay.photos}
        additions = list(dict.fromkeys(name for name in names if name not in known))[
            : max(0, 7 - len(stay.photos))
        ]
        if not additions:
            results.append(stay)
            continue
        files = [quote(name, safe="") for name in additions]
        results.append(
            stay.model_copy(
                update={
                    "photos": stay.photos
                    + [
                        "https://commons.wikimedia.org/wiki/Special:FilePath/" + f
                        for f in files
                    ],
                    "details": {
                        **stay.details,
                        "photo_credits": stay.details.get("photo_credits", [])
                        + [
                            "https://commons.wikimedia.org/wiki/File:" + f
                            for f in files
                        ],
                    },
                }
            )
        )
    return results
