"""Read-only venue price and photo discovery. Display evidence, not a party quote."""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, wait
from itertools import zip_longest
import httpx
from secrets import token_urlsafe
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .hotel_html import MONEY, amount, key, text, values, images, DECOR
from .hotel_http import Site, absolute, domain
from .stay_details import activity_photos, _headers

log = logging.getLogger(__name__)
DINING = {"eat", "drink"}
MENU = re.compile(
    r"\b(?:menus?|menüs?|food|drinks?|speisekarte|getränkekarte|carte|carta|platos|menú|menù|kaart|pratos|lunch|dinner|frühstück|breakfast)\b",
    re.I,
)
MENU_LINK = re.compile(
    r"\b(?:menus?|menüs?|menú|menù|speisekarte|getränkekarte|kaart|menukaart|carta|carte|"
    r"breakfast|frühstück|lunch|dinner|desayuno|dîner|pranzo|cena)\b",
    re.I,
)
SPECIAL_MENU = re.compile(
    r"\b(?:20\d\d|specials?|valentines?|weihnacht\w*|noel|christmas|silvester|groups?|"
    r"gruppen\w*|private|wedding|events?|blog|lexicon|news|archive)\b",
    re.I,
)
ENTRY = re.compile(
    r"\b(?:tickets?|admission|entrance|entry|adults?|standard|general|regular|eintritt\w*|erwachsene\w*|entrées?|adultes?|entradas?|adultos?|ingresso|adulti|volwassenen|toegang|billets?|tarifs?|preise|prices|precios|tariffe|tarieven)\b",
    re.I,
)
EXCLUDE = re.compile(
    r"\b(?:shipping|delivery|deposit|donate|donation|membership|parking|gift|voucher|gutschein|versand|shop|store|yearly|annual|monthly|abo|jahreskart\w*|anstatt|merchandise|souvenir|discount|discounted|save|fine|refund|livraison|abonnement|lieferung|bestellwert|kg)\b",
    re.I,
)
FREE = re.compile(
    r"(?:free(?: admission| entry)?|admission free|free of charge|eintritt frei|entrée gratuite|entrada gratuita|ingresso gratuito|gratis)[.!]?",
    re.I,
)
MONEY_TEXT = re.compile(
    MONEY.pattern + r"|(?<!\w)\$\s*\d+(?:\.\d{1,2})?|\b\d+(?:[.,]\d{1,2})?\s+euros?\b",
    re.I,
)
SPECIAL = re.compile(
    r"\b(?:kids?|children|kinder|group[s]?|gruppen\w*|groepen|groupes?|student[s]?|reduced|senior[s]?|concession|family|suppl[eé]ment|surcharge|extra|enfants?|niños?|ermäßigt)\b|\+\s*(?:[€$£]|\d)",
    re.I,
)


def link(value):
    return absolute("", value)


def tag(label, basis, source=None):
    return {"label": label, "basis": basis, "source": link(source)}


def number(value):
    if str(value) in ("0", "0.0", "0.00"):
        return 0
    return amount(value)


def offer_label(offer):
    currency = str(offer.get("priceCurrency") or offer.get("currency") or "").upper()
    low = number(offer.get("price", offer.get("lowPrice", offer.get("min"))))
    high = number(offer.get("highPrice", offer.get("max")))
    if not re.fullmatch("[A-Z]{3}", currency) or low is None:
        return None
    if high is not None and high < low:
        return None
    if high is not None and high > low:
        return f"{currency} {low:,.2f}–{high:,.2f}"
    if not low and ("price" in offer or high == 0):
        return "Free"
    prefix = "" if "price" in offer or high == low else "From "
    return f"{prefix}{currency} {low:,.2f}"


def venue_urls(p):
    urls = [p.menu, p.website] if p.kind in DINING else [p.website, p.booking_url]
    if p.kind == "event":
        urls = [p.booking_url, p.website, p.source]
    return list(
        dict.fromkeys(
            u
            for v in urls
            if (u := link(v)) and not urlsplit(u).path.lower().endswith(".pdf")
        )
    )


def inventory_tag(p, estimate):
    if p.kind == "event":
        for row in p.details.get("priceRanges") or []:
            if isinstance(row, dict) and (label := offer_label(row)):
                return tag(label, "Ticket listing", p.booking_url or p.source)
    if estimate is not None:
        return tag(
            "Free" if estimate == 0 else f"USD {estimate:,.2f}",
            "Party estimate",
            p.source,
        )
    if p.kind in DINING:
        for row in p.menu_items:
            offer = {"price": row["USD"], "currency": "USD"} if "USD" in row else row
            if label := offer_label(offer):
                item = row.get("item") or row.get("name") or "Menu item"
                return tag(f"{item} · {label}", "Menu example", p.menu or p.source)
    guide = " ".join((p.published_price or "").split())
    if FREE.fullmatch(guide) or MONEY_TEXT.search(guide):
        return tag(
            guide,
            "Guide price" + (f" · {p.last_updated}" if p.last_updated else ""),
            p.source,
        )
    urls = venue_urls(p)
    return tag(
        "Check price" if urls else "Price unavailable",
        "Not verified",
        urls[0] if urls else None,
    )


def nodes(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from nodes(item)
    elif isinstance(obj, dict):
        yield obj
        for field in (
            "@graph",
            "mainEntity",
            "hasMenu",
            "hasMenuSection",
            "hasMenuItem",
            "itemListElement",
            "item",
        ):
            yield from nodes(obj.get(field))


def structured_nodes(soup):
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except (ValueError, RecursionError):
            continue
        yield from nodes(data)


def matches_event(node, p):
    return key(str(node.get("name") or "")) == key(p.name) and (
        not p.event_start
        or not node.get("startDate")
        or str(node["startDate"])[:10] == p.event_start.date().isoformat()
    )


def page_photos(soup, url, p):
    """Prefer named photos and the page's own preview over generic markup."""
    found = []

    def include(value):
        if isinstance(value, dict):
            value = value.get("contentUrl") or value.get("url")
        src = absolute(url, value)
        if not src or src in found:
            return
        path = urlsplit(src).path
        if DECOR.search(
            re.sub(r"poster[-.]", "", path, flags=re.I) if p.kind == "event" else path
        ):
            return
        if re.search(
            r"(?:\.pdf|\.mp4|\.webm)$|qr[-_]?code|cookie|banner[-_]ad|gravatar|/icons?/|newsletter|geschenkidee|gift[-_]?card|captcha|recaptcha|menue_angebote|cookieconsent|whatsapp|google[-_]?maps|/maps/|site[-_]?default",
            urlsplit(src).path,
            re.I,
        ):
            return
        found.append(src)

    title = key(" ".join([text(soup.title), text(soup.find("h1"))]))
    event_nodes = matching = False
    for node in structured_nodes(soup):
        if p.kind == "event":
            if not any(
                str(t).lower().endswith("event") for t in values(node.get("@type"))
            ):
                continue
            event_nodes = True
            if not matches_event(node, p):
                continue
            matching = True
        elif key(str(node.get("name") or "")) != key(p.name):
            continue
        for photo in values(node.get("image")):
            include(photo)
    if p.kind == "event" and (
        (event_nodes and not matching) or key(p.name) not in title
    ):
        return found[:3]
    # Never use a general event calendar's neighbouring posters.
    for meta in soup.select(
        'meta[property="og:image"],meta[property="og:image:secure_url"],meta[name="twitter:image"],link[rel="image_src"]'
    ):
        include(meta.get("content") or meta.get("href"))
    if p.kind == "event" and not found:
        for im in soup.select("img[alt]"):
            if key(p.name) in key(im["alt"]):
                include(im.get("data-src") or im.get("src"))
    if p.kind != "event":
        for photo in images(soup.find("main") or soup, url):
            include(photo)
            if len(found) >= 3:
                break
    return found[:3]


def structured(soup, p, url):
    for node in structured_nodes(soup):
        types = {str(v).split("/")[-1].lower() for v in values(node.get("@type"))}
        name = str(node.get("name") or "")
        if p.kind in DINING:
            if "menuitem" not in types or not name or EXCLUDE.search(name):
                continue
        elif p.kind == "event":
            if not any(t.endswith("event") for t in types) or not matches_event(
                node, p
            ):
                continue
        elif not types.intersection(
            {
                "touristattraction",
                "museum",
                "landmarksorhistoricalbuildings",
                "amusementpark",
                "zoo",
                "theater",
                "performingartstheater",
                "sportsactivitylocation",
            }
        ):
            continue
        elif key(name) != key(p.name):
            continue
        for offer in values(node.get("offers")):
            if (
                not isinstance(offer, dict)
                or SPECIAL.search(str(offer.get("name", "")))
                or EXCLUDE.search(str(offer.get("name", "")))
            ):
                continue
            if label := offer_label(offer):
                if p.kind in DINING:
                    return tag(f"{name[:65]} · {label}", "Menu example", url)
                qualifier = offer.get("name")
                return tag(
                    f"{qualifier} · {label}" if qualifier else label,
                    "Ticket offer",
                    url,
                )


def price_lines(soup):
    # Start with an actual amount and climb only to the nearest short label.
    # Never pair a figure with an arbitrary heading elsewhere on the page.
    for token in soup.find_all(
        string=lambda s: s and (MONEY_TEXT.search(s) or FREE.fullmatch(s.strip())),
        limit=150,
    ):
        if token.find_parent(
            [
                "footer",
                "nav",
                "header",
                "script",
                "style",
                "noscript",
                "head",
                "template",
            ]
        ):
            continue
        for el in list(token.parents)[:5]:
            line = text(el)
            if (
                len(MONEY_TEXT.findall(token.strip())) == 2
                and "/" in token
                and re.match(r"^(?:regular|standard)\s*/\s*reduced\b", line, re.I)
            ):
                yield el, "Regular / reduced: " + token.strip()
                break
            if len(line) > 110:
                if len(line) <= 450 and len(MONEY_TEXT.findall(token.strip())) == 2:
                    continue
                break
            if re.search(
                r"[^\W\d_]{3,}",
                re.sub(
                    r"\b(?:USD|EUR|GBP|CHF|CAD|AUD|JPY|euros?)\b", "", line, flags=re.I
                ),
            ):
                yield el, line
                break
            sibling = el.find_previous_sibling()
            if (
                sibling
                and len(text(sibling)) <= 35
                and ENTRY.search(text(sibling))
                and not MONEY_TEXT.search(text(sibling))
            ):
                yield el, text(sibling) + " " + line
                break


def extract(html, url, p, *, menu_page=False):
    soup = (
        html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, "html.parser")
    )
    if result := structured(soup, p, url):
        return result, []
    dining = p.kind in DINING
    cue = MENU_LINK if dining else ENTRY
    links = []
    for a in soup.select("a[href]"):
        href = absolute(url, a["href"])
        if not href or href == url or domain(href) != domain(url):
            continue
        label = text(a) + " " + urlsplit(href).path.replace("-", " ")
        if dining and SPECIAL_MENU.search(label + " " + urlsplit(href).query):
            continue
        if (
            cue.search(label)
            and not EXCLUDE.search(label)
            and not href.lower().endswith(".pdf")
        ):
            links.append(href)
    # Do not scrape an unrelated show's amount from a general event calendar.
    if p.kind == "event":
        title = key(text(soup.find("h1")) or text(soup.title))
        events = [
            node
            for node in structured_nodes(soup)
            if any(str(t).lower().endswith("event") for t in values(node.get("@type")))
        ]
        if key(p.name) not in title or any(
            not matches_event(node, p) for node in events
        ):
            return None, []
        links = []
    menu_page = menu_page or bool(
        MENU.search(urlsplit(url).path) or MENU.search(text(soup.find("h1")))
    )
    for el, line in price_lines(soup):
        if not 3 <= len(line) <= 110 or EXCLUDE.search(line):
            continue
        if SPECIAL.search(line) and not line.startswith("Regular / reduced: "):
            continue
        # A heading such as "Free entry" often introduces an eligibility list.
        if (
            not dining
            and FREE.fullmatch(line)
            and " " in line
            and el.name == "p"
            and not el.find_next_sibling(["ol", "ul"])
            and not MONEY_TEXT.search(text(soup))
            and not SPECIAL.search(text(el.parent))
        ):
            return tag(line, "Admission", url), links
        if not MONEY_TEXT.search(line):
            continue
        if dining:
            if not (
                menu_page
                or MENU.search(line)
                or el.find_parent(class_=re.compile(r"(?:menu|food)[-_]item"))
            ) or not re.search(r"[^\W\d_]{3,}", line):
                continue
            return tag(line, "Menu example", url), links
        if ENTRY.search(line) and not re.search(
            r"\b(?:groups?|groupes?|gruppen)\b", urlsplit(url).path, re.I
        ):
            return tag(
                line, "Ticket listing" if p.kind == "event" else "Admission", url
            ), links
    return None, list(dict.fromkeys(links))


def commons_candidate(p, pages):
    """Coordinates alone never identify a depicted business or landmark."""
    ignore = {
        "de",
        "des",
        "der",
        "del",
        "la",
        "le",
        "les",
        "the",
        "el",
        "du",
        "di",
        "l",
        "an",
        "am",
        "of",
        "a",
        "and",
    }
    tokens = set(key(p.name).split()) - ignore
    if not tokens or max(map(len, tokens)) < 4:
        return None
    if not tokens - {
        "cafe",
        "bar",
        "restaurant",
        "park",
        "market",
        "halles",
        "museum",
        "church",
        "hotel",
        "christmas",
        "flea",
        "beach",
        "mercadillo",
    }:
        tokens.update(key(p.city).split())
    for item in pages:
        title = item.get("title", "").removeprefix("File:").replace("_", " ")
        if not re.search(r"\.(?:jpe?g|webp|png)$", title, re.I) or DECOR.search(title):
            continue
        if re.search(
            r"\b(?:map|plan|postcard|cartoon|stamp|view from|demolition|construction|sign|plaque|ticket)\b",
            title,
            re.I,
        ):
            continue
        if not tokens.issubset(key(title).split()):
            continue
        for info in item.get("imageinfo", []):
            src = link(info.get("thumburl") or info.get("url"))
            credit = link(info.get("descriptionurl"))
            if (
                src
                and credit
                and domain(src) in {"upload.wikimedia.org", "thumb.wikimedia.org"}
                and domain(credit) == "commons.wikimedia.org"
            ):
                return src, credit


_geo_lock = Lock()


def nearby_photo(p):
    # Serialize this fallback independently of the venue requests.
    with _geo_lock:
        response = httpx.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "geosearch",
                "ggsnamespace": 6,
                "ggsradius": 250,
                "ggscoord": f"{p.lat}|{p.lon}",
                "ggslimit": 50,
                "prop": "imageinfo",
                "iiprop": "url|size",
                "iiurlwidth": 500,
                "format": "json",
                "formatversion": 2,
            },
            headers=_headers,
            timeout=3,
        )
        sleep(0.15)
    response.raise_for_status()
    return commons_candidate(p, response.json().get("query", {}).get("pages", []))


def can_use_commons(p):
    return (
        not p.photos
        and p.id.startswith("wv:")
        and (not p.id.startswith("wv:Q") or not venue_urls(p))
        and p.kind != "event"
    )


def fetch_details(p):
    result = {"photos": [], "photo_sources": {}}

    def read(html, url, menu_page):
        soup = BeautifulSoup(html, "html.parser")
        for photo in page_photos(soup, url, p):
            if len(result["photos"]) < 3 and photo not in result["photos"]:
                result["photos"].append(photo)
                result["photo_sources"][photo] = url
        if p.kind == "buy" or result.get("price_tag"):
            return []
        price, links = extract(soup, url, p, menu_page=menu_page)
        if price:
            result["price_tag"] = price
            return []
        return links

    deadline = monotonic() + 7
    urls = venue_urls(p)
    visited = set()
    for url in dict.fromkeys(
        [u.replace("http://", "https://", 1) for u in urls] + urls
    ):
        if monotonic() >= deadline:
            break
        address = url.split("://", 1)[-1]
        if address in visited:
            continue
        site = Site(url, seconds=deadline - monotonic())
        try:
            final, html = site.get(url, landing=True)
            if domain(final) != domain(url):
                # A renamed venue may move to a new official site; verify identity.
                title = text(BeautifulSoup(html, "html.parser").title)
                if key(p.name) not in key(title):
                    continue
            visited.add(address)
            links = read(
                html, final, address == (link(p.menu) or "").split("://", 1)[-1]
            )
            if result["photos"] and (result.get("price_tag") or p.kind == "buy"):
                return result
            for href in links[:2]:
                try:
                    page, html = site.get(href)
                    if (
                        p.kind in DINING
                        and not p.menu
                        and domain(page) == domain(final)
                        and MENU_LINK.search(urlsplit(page).path.replace("-", " "))
                    ):
                        result.setdefault("menu", page)
                    read(html, page, p.kind in DINING)
                    if result.get("price_tag") and result["photos"]:
                        return result
                except (TimeoutError, ValueError, OSError):
                    continue
        except Exception as exc:
            log.debug("Venue price unavailable for %s (%s)", p.id, type(exc).__name__)
        finally:
            site.client.close()
    if not result["photos"] and can_use_commons(p):
        try:
            if photo := nearby_photo(p):
                result["photos"].append(photo[0])
                result["photo_sources"][photo[0]] = photo[1]
        except (ValueError, TypeError, AttributeError, httpx.HTTPError):
            log.debug("No matching Commons photo for %s", p.id)
    return result


# Bound network time independently of the number of stays. Reuse completed
# lookups on repeat searches and share work across simultaneous requests.
_pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="venue-details")
_commons = ThreadPoolExecutor(max_workers=2, thread_name_prefix="venue-commons")
_cache = {}
_lock = Lock()


def lookup(p):
    identity = (p.id, p.name, p.kind, p.event_start, p.lat, p.lon, tuple(venue_urls(p)))
    with _lock:
        now = monotonic()
        if identity in _cache:
            expiry, token, future = _cache[identity]
            if expiry > now or not future.done():
                return token, future
        if len(_cache) >= 2000:
            for k, (_, _, f) in list(_cache.items()):
                if f.done():
                    del _cache[k]
                    break
        if sum(not f.done() for _, _, f in _cache.values()) >= 240:
            return None
        future = _pool.submit(fetch_details, p)
        token = token_urlsafe(18)
        _cache[identity] = (now + 1800, token, future)
        return token, future


def activity_updates(tokens: list[str]):
    """Only read opaque jobs already started by the planner. Never fetch client URLs."""
    requested = set(tokens[:240])
    with _lock:
        jobs = {
            t: f
            for expiry, t, f in _cache.values()
            if t in requested and expiry > monotonic()
        }
    return {
        t: ({} if f.exception() else f.result()) for t, f in jobs.items() if f.done()
    }


def apply_details(stop, result):
    place = stop["place"]
    if result.get("menu") and place.kind in DINING and not place.menu:
        place = stop["place"] = place.model_copy(update={"menu": result["menu"]})
    if result.get("price_tag") and place.kind != "buy":
        stop["price_tag"] = result["price_tag"]
    if result.get("photos"):
        stop["place"] = place.model_copy(
            update={
                "photos": list(dict.fromkeys([*place.photos, *result["photos"]])),
                "details": {
                    **place.details,
                    "photo_sources": {
                        **place.details.get("photo_sources", {}),
                        **result["photo_sources"],
                    },
                },
            }
        )


def enrich_prices(plans, live, seconds=4):
    groups = []
    for plan in plans:
        groups.append(
            [
                v
                for day in plan["itinerary"]
                for v in [
                    *day["stops"],
                    *day.get("activity_ideas", []),
                    *day.get("meal_suggestions", []),
                    day.get("arrival_suggestion"),
                ]
                if v
            ]
        )
    jobs = []
    for batch in zip_longest(*groups):
        for stop in batch:
            if not stop:
                continue
            p = stop["place"]
            if p.kind != "buy":
                stop["price_tag"] = inventory_tag(
                    p, stop.get("estimated_party_price_usd")
                )
            if (
                live
                and (venue_urls(p) or can_use_commons(p))
                and (
                    not p.photos
                    or (
                        p.kind != "buy"
                        and stop["price_tag"]["basis"] != "Party estimate"
                    )
                )
            ):
                if job := lookup(p):
                    jobs.append((stop, *job))
    if not live or not seconds:
        return
    all_stops = [s for group in groups for s in group]
    commons = _commons.submit(activity_photos, [s["place"] for s in all_stops])
    done, _ = wait([commons, *(f for _, _, f in jobs)], timeout=seconds)
    if commons in done and not commons.exception():
        for stop, place in zip(all_stops, commons.result()):
            stop["place"] = place
    for stop, token, future in jobs:
        if future not in done:
            stop["activity_lookup"] = token
        elif not future.exception():
            apply_details(stop, future.result())
    for plan in plans:
        if plan.get("event"):
            first = next(
                (
                    s["place"]
                    for d in plan["itinerary"]
                    for s in d["stops"]
                    if s["place"].kind == "event"
                ),
                None,
            )
            if first:
                plan["event"]["photos"] = first.photos
