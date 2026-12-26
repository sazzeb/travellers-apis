"""Read menu, ticket and admission evidence from supplied venue pages."""

import json
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .hotel_http import absolute, domain
from .listing_html import DECOR, MONEY, amount, images, key, text, values
from .places import DINING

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
