"""Shared evidence extraction for property and activity listings."""

import re
import unicodedata
from urllib.parse import urlsplit

from .hotel_http import absolute

DECOR = re.compile(
    r"(?:logo|favicon|icon|flag|sprite|loader|pixel|marker|avatar|badge|sponsor|award|placeholder|"
    r"tracking|tripadvisor|facebook|instagram|payment|blank\.|/intro[-.]|poster[-.]|bg-view-demo|\.svg|\.gif|\.ico|"
    r"(?:^|[/_.-])(?:sketch|illustration|floorplan|floor-plan)(?:[/_.-]|$)|"
    r"translate\.|translation|/sep\.|footer_sep|under-construction|/popup-|/shutterstock_|/widget|/default-avatar|/social-share|/teilen-vorschau)",
    re.I,
)
CURRENCY = r"EUR|USD|GBP|CHF|CAD|AUD|JPY|NZD|PLN|CZK|HUF|DKK|SEK|NOK|INR|THB|ZAR|BRL|MXN|KRW|IDR|MYR|VND|€|£|US\$|\$"
MONEY = re.compile(
    rf"(?<!\w)(?:({CURRENCY})\s*(\d[\d.,\u00a0]*)|"
    rf"(\d[\d.,\u00a0]*)\s*({CURRENCY}))(?!\w)",
    re.I,
)


def clean(value):
    return " ".join(str(value or "").split())


def text(node):
    return clean(node.get_text(" ", strip=True)) if node else ""


def key(value):
    return (
        " ".join(
            re.findall(
                r"\w+",
                unicodedata.normalize("NFKD", value.casefold())
                .encode("ascii", "ignore")
                .decode(),
            )
        )
        or value.casefold()
    )


def amount(value):
    s = str(value).strip().rstrip(".,").replace("\xa0", "").replace(" ", "")
    if not re.fullmatch(r"\d+(?:[.,]\d{3})*(?:[.,]\d{1,2})?", s):
        return None
    parts = re.split(r"[.,]", s)
    cents = parts.pop() if len(parts) > 1 and len(parts[-1]) <= 2 else ""
    number = float("".join(parts) + "." + cents)
    return number if 0 < number <= 1_000_000 else None


def values(value):
    return value if isinstance(value, list) else [value] if value else []


def images(node, url):
    for im in node.select(
        'img,source[srcset],source[data-srcset],[style*="url("],[data-bg],[data-background],div[data-src],meta[property="og:image"]'
    ):
        if (
            im.name == "source"
            and im.find_parent("picture")
            and im.parent.select_one(
                'img[data-src]:not([data-src^="data:"]),img[src]:not([src^="data:"])'
            )
        ):
            continue
        if im.find_parent(
            ["div", "span", "section", "li", "a", "ul"],
            class_=re.compile(
                r"facilit|logo|footer|social|icon(?![_-]chevron)|lang-switch", re.I
            ),
        ):
            continue
        if any(
            str(im.get(k, "")).isdigit() and int(im[k]) < 100
            for k in ("width", "height")
        ):
            continue
        srcset = im.get("data-srcset") or im.get("srcset", "")
        bg = re.search(r"""url\(['"]?([^'")]+)""", im.get("style", ""))
        src = (
            im.get("data-src")
            or im.get("nitro-lazy-src")
            or im.get("data-lazy-src")
            or im.get("data-original")
            or im.get("data-bg")
            or im.get("data-background")
            or (bg and bg[1])
            or im.get("content")
            or (srcset and re.split(r",\s+(?=\S)", srcset)[-1].strip().split(" ")[0])
            or im.get("src")
        )
        if im.name == "div" and not re.search(
            r"\.(?:jpe?g|webp|avif|png)(?:\?|$)", src or "", re.I
        ):
            continue
        photo = absolute(url, src)
        if (
            photo
            and not DECOR.search(urlsplit(photo).path)
            and not re.search(
                r"/(?:i\d+|qr|deskIT|tabletIT|mobileIT)\.\w+$", urlsplit(photo).path
            )
        ):
            if re.search(
                r"(?:translate|language|award|logo|flag|sprite|icon)\b",
                im.get("alt", ""),
                re.I,
            ):
                continue
            yield photo
