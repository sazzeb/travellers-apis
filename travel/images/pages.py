"""Find editorial images on a supplied source page without following unrelated links."""

import re
from itertools import islice
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from travel.planning.hotel_http import absolute
from travel.planning.listing_html import key, text
from travel.planning.venue_html import structured_nodes

from .sources import DECOR, Sources, commons_file, image_values, photo_url, values

META = {
    "og:image",
    "og:image:secure_url",
    "og:image:url",
    "twitter:image",
    "twitter:image:src",
    "image",
    "thumbnailurl",
}
BACKGROUND = re.compile(r"""url\(\s*['"]?([^'")]+)""", re.I)
SKIP = re.compile(r"\b(?:not found|access denied|just a moment|forbidden|404|captcha)\b", re.I)
ADVERT = re.compile(
    r"\b(?:shop (?:online|now)|book (?:your|now)|join today|clearance|clearout|"
    r"coupons?|sponsored|advertisement|special offers?)\b|% off\b",
    re.I,
)
UNRELATED = re.compile(
    r"(?:^|[\W_])(?:ads?|advertising|sponsored|promo(?:s|tion|spot)?|related|"
    r"recommended|similar|newsletter|social|footer|logos?)(?:[\W_]|$)",
    re.I,
)


def _srcset(raw):
    options = []
    for entry in raw.split(",")[:32]:
        parts = entry.split()
        if parts and not parts[0].startswith("data:"):
            hint = parts[-1].rstrip("wx")
            size = float(hint) if re.fullmatch(r"\d{1,5}(?:\.\d{1,3})?", hint) else 0
            options.append((size, parts[0]))
    for _, url in sorted(options, reverse=True):
        yield url


def _inline_images(tag):
    parent = tag.find_parent("a", href=True)
    if parent and re.search(r"\.(?:jpg|jpeg|png|webp|avif)(?:[?#]|$)", parent["href"], re.I):
        yield parent["href"]
    for field in ("data-srcset", "srcset"):
        yield from _srcset(tag.get(field, ""))
    for field in (
        "data-original",
        "data-lazy",
        "data-full",
        "data-large",
        "data-src",
        "data-lazy-src",
        "data-bg",
        "data-background",
        "src",
    ):
        if tag.get(field):
            yield tag[field]
    if match := BACKGROUND.search(tag.get("style", "")):
        yield match[1].strip()


def _editorial(tag, restricted, matches):
    if tag.find_parent(["footer", "nav", "aside", "template"]):
        return False
    # A picture's source elements share the fallback img's alt text and role.
    image = tag
    if tag.name == "source":
        image = tag.find_parent("picture").find("img") or tag
    label = image.get("alt", "")
    if restricted and not matches(label):
        return False
    if DECOR.search(
        " ".join([label, image.get("id", ""), *image.get("class", [])])
    ) or ADVERT.search(label):
        return False
    if any(re.fullmatch(r"\d{1,2}", image.get(k, "")) for k in ("width", "height")):
        return False
    for node in (image, *islice(image.parents, 5)):
        if UNRELATED.search(" ".join([node.get("id", ""), *node.get("class", [])])):
            return False
    return True


def page_images(data: bytes, url: str, source: Sources):
    soup = BeautifulSoup(data, "html.parser")
    # A Commons file page also contains other files, author badges and related images.
    if commons_file(url):
        if original := soup.select_one("#file a[href]"):
            if link := photo_url(url, original["href"]):
                yield link
        if preview := soup.select_one("#file img"):
            for value in _inline_images(preview):
                if link := photo_url(url, value):
                    yield link
        return
    title = " ".join([text(soup.title), text(soup.find("h1"))])
    if SKIP.search(title):
        return
    base_tag = soup.find("base", href=True)
    base = (absolute(url, base_tag["href"]) if base_tag else None) or url
    name = key(source.name)

    def matches(label):
        return bool(name and f" {name} " in f" {key(label)} ")

    # A destination guide or calendar may describe many different listings.
    # Only use page-wide previews when the page itself identifies this listing.
    guide = urlsplit(url).hostname.endswith(".wikivoyage.org")
    restricted = (guide or source.event) and not matches(title)
    nodes = list(islice(structured_nodes(soup), 512))
    if any(
        "itemListElement" in node and "BreadcrumbList" not in values(node.get("@type"))
        for node in nodes
    ):
        restricted = True
    has_event = False
    for node in nodes:
        types = {str(t).split("/")[-1].lower() for t in values(node.get("@type"))}
        label = str(node.get("name") or "")
        if source.event:
            if not any(t.endswith("event") for t in types):
                continue
            has_event = True
            if (
                not name
                or key(label) != name
                or (
                    source.day
                    and node.get("startDate")
                    and str(node["startDate"])[:10] != source.day
                )
            ):
                restricted = True
                continue
        elif types & {"website", "organization", "breadcrumblist", "person"}:
            continue
        elif (restricted or (label and name)) and not matches(label):
            continue
        data_field = (
            node
            if "imageobject" in types
            else node.get("image") or node.get("photo") or node.get("primaryImageOfPage")
        )
        for value in image_values(data_field):
            if link := photo_url(base, value):
                yield link

    if restricted and has_event:
        return

    if not restricted:
        for tag in soup.find_all(["meta", "link"], limit=256):
            prop = tag.get("property") or tag.get("name") or tag.get("itemprop") or ""
            if prop.lower() in META or "image_src" in tag.get("rel", []):
                if link := photo_url(base, tag.get("content") or tag.get("href")):
                    yield link

    main = soup.find("main") or soup
    for tag in main.select(
        "img, picture source, [data-bg], [data-background], [style*=url]", limit=256
    ):
        if not _editorial(tag, restricted, matches):
            continue
        for value in _inline_images(tag):
            if link := photo_url(base, value):
                yield link
