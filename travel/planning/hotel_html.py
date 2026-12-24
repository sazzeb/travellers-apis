"""Extract only published hotel facts. Never treat a starting rate as a trip quote."""

import json
import re
import unicodedata
from datetime import date
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup

from .hotel_http import absolute, domain

ROOM = re.compile(
    r"\b(?:room[s]?|suites?|apartment[s]?|villa[s]?|studio[s]?|bungalows?|camera|camere|doppia|tripla|"
    r"quadrupla|matrimoniale|appartament[oi]|chambres?|habitaci[oó]n(?:es)?|quartos?|apartamentos?|"
    r"(?:doppel|einzel|familien|zweibett|dreibett|mehrbett|turm|komfort|vierbett)?zimmer|kamers?|номер\w*|oda(?:lar)?|deluxe|superior|classic|standard|junior)\b|客室|房间|객실",
    re.I,
)
BOOK = re.compile(
    r"\b(?:book(?:ing)?|reserv\w*|check (?:online|availability)|prenot\w*|r[eé]serv\w*|buchen|boka|rezerv\w*)\b|预订|予約",
    re.I,
)
SERVICE = re.compile(
    r"\b(?:spa|wellness|restaurant[s]?|dining|breakfast|bar|gym|fitness|pool|swimming pool|sauna|"
    r"ristorante|piscina|benessere|colazione|centro benessere|relax area|terrazza|bistrot|"
    r"restaurante|piscine|petit d[eé]jeuner|desayuno|schwimmbad|frühstück|terrace|hammam)\b|温泉|レストラン",
    re.I,
)
AMENITY = re.compile(
    r"wi-?fi|air conditioning|aria condizionata|climatisation|aire acondicionado|mini[- ]?bar|"
    r"hairdryer|asciugacapelli|parking|parcheggio|flat[- ]screen TV|LCD screen TV|sauna|"
    r"private bathroom|bagno privato|swimming pool|piscina|breakfast|colazione|fitness cent(?:er|re)|"
    r"\b(?:WLAN|Klimaanlage|Frühstück|Parkplatz|Parkplätze|Haartrockner|Föhn|Aufzug|"
    r"desayuno|aparcamiento|gimnasio|secador de pelo|baño privado|ascensor|"
    r"petit.déjeuner|sèche.cheveux|salle de bains privative|ascenseur|piscine|fitnessraum)\b",
    re.I,
)
DECOR = re.compile(
    r"(?:logo|favicon|icon|flag|sprite|loader|pixel|marker|avatar|badge|sponsor|award|placeholder|"
    r"tracking|tripadvisor|facebook|instagram|payment|blank\.|/intro[-.]|poster[-.]|bg-view-demo|\.svg|\.gif|\.ico|"
    r"(?:^|[/_.-])(?:sketch|illustration|floorplan|floor-plan)(?:[/_.-]|$)|"
    r"translate\.|translation|/sep\.|footer_sep|under-construction|/popup-|/shutterstock_|/widget|/default-avatar|/social-share|/teilen-vorschau)",
    re.I,
)
NIGHT = re.compile(
    r"\b(?:night|nacht|notte|nuit|noite|noche|gece|nightly|NIU|Übernachtung)\b|一泊|每晚",
    re.I,
)
CURRENCY = r"EUR|USD|GBP|CHF|CAD|AUD|JPY|NZD|PLN|CZK|HUF|DKK|SEK|NOK|INR|THB|ZAR|BRL|MXN|KRW|IDR|MYR|VND|€|£|US\$|\$"
MONEY = re.compile(
    rf"(?<!\w)(?:({CURRENCY})\s*(\d[\d.,\u00a0]*)|"
    rf"(\d[\d.,\u00a0]*)\s*({CURRENCY}))(?!\w)",
    re.I,
)
HEADING = 'h1,h2,h3,h4,h5,h6,[itemprop="name"],.post_title_box a,a.title,.room-title,.room-name,.card-title,.card-room__link,.w-pricing-item-title,.heading > p:first-child > strong'
NOT_ROOM = re.compile(
    r"\b(?:steam room|room equipment|room overview|dining room|function rooms?|club room for events|"
    r"seminar|banquet|wedding|getting married|restaurant|menu|meeting|conference|event|spa packages?|"
    r"restauration en chambre|service en chambre|room service|desayuno en la habitaci[oó]n|"
    r"see rooms|in all rooms|all rooms have|rooms available|rooms (?:and|&) availability|rooms on \d|hotel rooms in|"
    r"rooms (?:to|for every|for quality|with balconies)|rooms and apartments|"
    r"hotel & rooms|superior hotel|hotel in|jedes zimmer|tarifa \d+ horas|"
    r"lounge bar|timeless|cozy rooms|the club room|a room\. time|rooms, suites|wellness packages?)\b"
    r"|^\d+ (?:unique|rooms)|^rooms? & suites? |^comfortable rooms,|^room for two —",
    re.I,
)
NON_ROOM_RATE = re.compile(
    r"\b(?:credit|voucher|cashback|savings?|discount|resort fee|parking fee|gift card|"
    r"food and beverage|turndown|upgrade fee|off your stay)\b|"
    r"\b(?:dep[oó]sito|fianza|caution|kaution|deposit|supplemento?|supplément|"
    r"suplemento|package|paquete|forfait|arrangement|per stay|per person|pro person|par personne|por persona)\b"
    r"|/(?:ud|unit)\b",
    re.I,
)
HOTELS = {
    "hotel",
    "lodgingbusiness",
    "resort",
    "bedandbreakfast",
    "hostel",
    "motel",
    "campground",
}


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
        len(core) >= 2
        and len(address) >= 8
        and address in given
        and all(w in given for w in core)
    )


def amount(value):
    s = str(value).strip().rstrip(".,").replace("\xa0", "").replace(" ", "")
    if not re.fullmatch(r"\d+(?:[.,]\d{3})*(?:[.,]\d{1,2})?", s):
        return None
    parts = re.split(r"[.,]", s)
    cents = parts.pop() if len(parts) > 1 and len(parts[-1]) <= 2 else ""
    number = float("".join(parts) + "." + cents)
    return number if 0 < number <= 1_000_000 else None


def rate(value, unit="", currency=None, *, country=None):
    value = str(value or "")
    if currency is None:
        matches = list(MONEY.finditer(value))
        if len(matches) != 1:
            return None
        a, b, c, d = matches[0].groups()
        currency, value = a or d, b or c
    if not isinstance(currency, str):
        return None
    currency = currency.upper()
    if currency == "$":
        # Never interpret every dollar sign as USD. Reject ambiguous ranges
        # and conflicting currency labels, even within a single room card.
        if country != "US" or re.search(
            r"\b(?:CAD|AUD|NZD|MXN|EUR|GBP)\b|\d\s*[-–—]\s*\d", unit, re.I
        ):
            return None
        currency = "USD"
    code = {"€": "EUR", "£": "GBP", "US$": "USD"}.get(currency, currency)
    price = amount(value)
    if not price or not re.fullmatch("[A-Z]{3}", code):
        return None
    if NON_ROOM_RATE.search(unit) or re.search(
        r"(?:per|pro|por|par|/)\s*(?:person|guest|adult|ospite|pax)|week|month|package|deposit|tax|supplement|settimana|semaine|semana|woche|\d+\s+(?:nights|notti|nuits|noches|nächte)",
        unit,
        re.I,
    ):
        return None
    return {
        "amount": price,
        "currency": code,
        "per_night": bool(NIGHT.search(unit)),
        "from_price": bool(
            re.search(
                r"\b(?:from|starting at|starts? at|as low as|a partire|desde|ab|[aà] partir|lowPrice)\b", unit, re.I
            )
        ),
    }


def values(value):
    return value if isinstance(value, list) else [value] if value else []


def room_offer(offer, *, country=None):
    """Only an explicitly room-scoped price, never a package or a dated quote."""
    if not isinstance(offer, dict):
        return None
    if re.search(
        r"SoldOut|OutOfStock|Discontinued", str(offer.get("availability")), re.I
    ):
        return None
    specs = values(offer.get("priceSpecification")) or [offer]
    if len(specs) != 1 or not isinstance(specs[0], dict):
        return None
    spec = specs[0]
    today = date.today()
    for row in (offer, spec):
        for field in ("validFrom", "validThrough", "priceValidUntil"):
            if not row.get(field):
                continue
            try:
                boundary = date.fromisoformat(str(row[field])[:10])
            except ValueError:
                return None
            if (boundary > today if field == "validFrom" else boundary < today):
                return None
    unit = " ".join(
        clean(row.get(k))
        for row in (offer, spec)
        for k in ("unitText", "unitCode", "description", "name")
    )
    if spec.get("referenceQuantity") and isinstance(spec["referenceQuantity"], dict):
        qty = spec["referenceQuantity"]
        if str(qty.get("value", 1)) != "1":
            return None
        unit += " " + clean(qty.get("unitText") or qty.get("unitCode"))
    price = spec.get("price")
    if price is None:
        price = spec.get("lowPrice") or spec.get("minPrice")
        unit += " lowPrice"
    return rate(price, unit, spec.get("priceCurrency") or offer.get("priceCurrency"),
                country=country)


def room_search(card, url):
    """Retain the room selector, not the site's default date, guests or session."""
    links = set()
    for a in card.select('a[href*="productCode="]'):
        href = absolute(url, a["href"])
        if not href or not href.startswith("https://"):
            continue
        parsed = urlsplit(href)
        query = parse_qs(parsed.query)
        required = (
            "hotelCodes",
            "productCode",
            "dateIn",
            "lengthOfStayValue",
            "product[0][adultNumber]",
        )
        if not all(len(query.get(k, [])) == 1 for k in required):
            continue
        params = {
            k: query[k][0]
            for k in ("hotelCodes", "productCode", "client", "languageCode")
            if k in query
        }
        if all(re.fullmatch(r"[\w.-]{1,80}", v) for v in params.values()):
            links.add(parsed._replace(query=urlencode(params)).geturl())
    return links.pop() if len(links) == 1 else None


def card_rate(card, context, country=None):
    """A machine-readable amount and its currency must belong to the same card."""
    amounts = card.select('[itemprop="price"],[data-price],[data-room-price]')
    if card.has_attr("data-price") or card.has_attr("data-room-price"):
        amounts.append(card)
    if len(amounts) != 1:
        return None
    node = amounts[0]
    currency = (
        node.get("data-currency")
        or node.get("data-price-currency")
        or card.get("data-currency")
    )
    currencies = card.select('[itemprop="priceCurrency"]')
    if not currency and len(currencies) == 1:
        currency = currencies[0].get("content") or text(currencies[0])
    raw = (
        node.get("content")
        or node.get("data-room-price")
        or node.get("data-price")
        or text(node)
    )
    unit = card.select_one('[itemprop="unitText"],[itemprop="unitCode"]')
    return rate(
        raw,
        context
        + " "
        + clean((unit.get("content") or text(unit)) if unit else node.get("data-unit")),
        currency,
        country=country,
    )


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


def documents(data, stay):
    if isinstance(data, list):
        for row in data:
            yield from documents(row, stay)
    elif isinstance(data, dict):
        types = {str(t).split("/")[-1].lower() for t in values(data.get("@type"))}
        address = data.get("address")
        street = address.get("streetAddress", "") if isinstance(address, dict) else ""
        if types & HOTELS and not identifies(
            stay, clean(data.get("name")) + " " + clean(street)
        ):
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
                n["itemprop"]: n.get("content") or text(n)
                for n in aggregate.select("[itemprop]")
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
        by_id = {
            n["@id"]: n
            for n in nodes
            if isinstance(n.get("@id"), str) and n.get("@type")
        }
        def resolve(value):
            if isinstance(value, dict) and isinstance(value.get("@id"), str):
                return {**by_id.get(value["@id"], {}), **value}
            return value

        associated = {}
        for offer in nodes:
            for item in values(offer.get("itemOffered")):
                if isinstance(item, dict):
                    associated.setdefault(str(item.get("@id") or id(item)), []).append(
                        offer
                    )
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
                    if src and not DECOR.search(
                        src.split("/")[-1].replace("Avatar_", "")
                    ):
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
                        offer = {**offer, "priceSpecification": [
                            resolve(spec) for spec in values(offer["priceSpecification"])
                        ]}
                    if parsed := room_offer(offer, country=stay.country):
                        priced.append(
                            {
                                **room,
                                "rate": parsed,
                                "link": absolute(url, offer.get("url")) or room["link"],
                            }
                        )
                result["rooms"].extend(priced or [room])


def embedded_photos(soup, url):
    """Read JSON photo arrays beside a room name, never execute page scripts."""
    photos = {}
    for script in soup.select("script:not([src])"):
        for match in re.finditer(
            r'\bphotos\s*:\s*(\[[^\]]{1,20000}\])\s*,\s*name\s*:\s*("[^"]{1,100}")',
            script.string or "",
        ):
            try:
                photos[json.loads(match[2])] = [
                    u
                    for src in json.loads(match[1])
                    if (u := absolute(url, src)) and not DECOR.search(u)
                ]
            except ValueError:
                continue
    return photos


def linked_room_card(heading, url):
    """Some cards split photo, title and detail actions across sibling links."""
    card = heading.find_parent(["li", "article"])
    if not card or not card.find("img") or len(card.select(HEADING, limit=2)) != 1:
        return None, None
    links = set()
    for anchor in card.select("a[href]"):
        href = anchor["href"].strip()
        if not href or href.startswith("#"):
            continue
        link = absolute(url, href)
        if not link or domain(link) != domain(url) or urlsplit(link).query:
            continue
        if re.search(
            r"/(?:rooms|suites|chambres|zimmer|habitaciones|camere|quartos)/[^/]+/?$",
            urlsplit(link).path,
            re.I,
        ):
            links.add(link)
    if len(links) == 1:
        return card, links.pop()
    # Some categories only expose a dated booking action, not a permalink.
    if card.find_parent(class_=re.compile(r"(?:^|[-_])rooms?[-_]")) and card.select_one(
        'a[href*="productCode="]'
    ):
        return card, None
    return None, None


def card_for(heading):
    if heading.name == "h3" and heading.find_parent(class_="flowContent"):
        item = heading.find_parent("li")
        if (
            item
            and item.select_one(".flowContent .details")
            and len(item.select("h3")) == 1
        ):
            return item
    listing = heading.find_parent(
        class_=[
            "loop-listing-room",
            "roomContainer",
            "room-box",
            "card-room",
            "diadao-room-item",
            "w-pricing-item",
        ]
    )
    if listing:
        return listing
    for parent in list(heading.parents)[:8]:
        if parent.name in ("body", "html", "nav"):
            break
        # A price in its own heading is part of the same card. A second
        # category is not: never look up into a group of neighbouring rooms.
        headings = {
            text(h)
            for h in parent.select(HEADING, limit=6)
            if not MONEY.search(text(h))
        }
        if len(headings) > 1:
            break
        if (
            parent.select_one(
                'img,[style*="url("],[class*="price"],[itemprop="price"],[data-price],[data-room-price],[data-bg],div[data-src]'
            )
            or parent.has_attr("data-price")
            or parent.has_attr("data-room-price")
            or (parent.name == "a" and parent.get("href", "").strip() not in ("", "#"))
        ):
            return parent
    return (
        heading if len(heading.parent.select(HEADING, limit=2)) > 1 else heading.parent
    )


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
        n.get("content") or text(n)
        for n in soup.select('title,h1,meta[property="og:site_name"]')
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
    base_path = urlsplit(url).path
    property_path = re.match(r"^(/[^/]+-hotel-[^/]+)\.html?$", base_path, re.I)
    # Scope brand sites to this property; do not follow chain-wide destinations.
    property_root = re.match(
        r"^(/hotel/[^/]+/|/(?:[a-z-]+/)?hotels/(?:[^/]+/)?[^/]+/|/(?:[a-z]{2}/)?(?:[^/]+-)?(?:hotel|hotelet|resort|hostel)-[^/]+/)",
        base_path,
        re.I,
    )
    for anchor in soup.select("a[href],link[hreflang][href]"):
        label = text(anchor) or clean(anchor.get("title"))
        href = absolute(url, anchor["href"])
        if not href:
            continue
        fragment = urlsplit(anchor["href"]).fragment
        if fragment and re.fullmatch(
            r"(?:booking|reservar|book-now|book|reservation|reservations|prenota)",
            fragment,
            re.I,
        ):
            if domain(href) == domain(url):
                result.setdefault("booking", href + "#" + fragment)
            continue
        if href == url or anchor["href"].startswith("#"):
            continue
        if re.search(
            r"cancel|login|contact|modify|cancell|contatt|privacy|checkout|logout",
            label + " " + href,
            re.I,
        ):
            continue
        path = urlsplit(href).path
        if re.match(r"^/en(?:/|$)", base_path) and re.match(
            r"^/(?:es|de|fr|pt|it|nl)(?:/|$)", path
        ):
            continue
        if property_path and not path.startswith(property_path[1] + "/"):
            continue
        if domain(href) != domain(url):
            # Preserve outbound booking links, but never crawl third-party engines.
            if (
                not property_root
                and href.startswith("https://")
                and re.fullmatch(
                    r"book (?:now|a room|online)|prenota ora|r[ée]server|reservar|(?:jetzt |zimmer )?buchen|reserveer",
                    label,
                    re.I,
                )
                and not SERVICE.search(path)
                and not re.search(
                    "roomtype|roomid|rateplan|checkin|arrival|sessionid|token",
                    href,
                    re.I,
                )
            ):
                result.setdefault("booking", href)
            continue
        if property_root and not path.startswith(property_root[1]):
            # A translated version may add a locale, not switch hotels.
            root = re.sub(
                r"^/[a-z]{2}(?:-[a-z]{2})?/", "/", property_root[1], flags=re.I
            )
            if not (path.startswith("/en/") and path[3:].startswith(root)):
                continue
        if re.search(
            r"\b(?:table|tavolo|restaurant|restaurants|ristorante|spa|meeting|event)\b",
            label + " " + path,
            re.I,
        ) and BOOK.search(label):
            continue
        if re.search(
            r"/(?:business-meetings|conference|meeting-rooms|weddings|event-rooms|banquets|function-rooms)(?:/|$)",
            path,
            re.I,
        ):
            continue
        if (
            re.fullmatch(r"english|en|eng", label, re.I)
            or anchor.get("hreflang") == "en"
        ):
            priority = 0
        elif (
            BOOK.fullmatch(label)
            or re.fullmatch(
                r"book (?:now|a room|online)|prenota ora|réserver maintenant|reserve now",
                label,
                re.I,
            )
            or re.fullmatch(r"/booking/(?:\w{2}/)?", path)
        ):
            priority = 1
            result.setdefault("booking", href)
        elif re.fullmatch(
            r"(?:(?:all|our|special|hotel|see all|discover the|nos|todas las|alle|nuestras) )?(?:offers|deals|packages|ofertas|angebote|offres|offerte|arrangements|forfaits)(?: & packages| especiales| spéciales| & deals)?",
            label,
            re.I,
        ):
            result.setdefault("offers", []).append({"name": label, "link": href})
            priority = 4
        elif anchor.has_attr("hreflang"):
            continue
        elif re.fullmatch(
            r"(?:room |our )?(?:rates|prices|tariffs|preise|zimmerpreise|tarifs|tariffe|prezzi|precios|tarifas|prijzen)",
            label,
            re.I,
        ):
            priority = 1
        elif ROOM.search(label) or ROOM.search(path):
            priority = (
                2
                if re.search(
                    r"rooms|camere|chambres|zimmer|habitaciones|quartos|客室",
                    label,
                    re.I,
                )
                else 5
            )
        elif re.fullmatch(
            r"accessibility(?: information)?|barrierefreiheit|accessibilit[àé]|accesibilidad",
            label, re.I,
        ):
            priority = 2
        elif SERVICE.search(label) or re.search(
            r"services|servizi|gallery|galleria|photos|galerie|servicios|activities|activités|experiences|actividades",
            label,
            re.I,
        ):
            priority = 3
        else:
            continue
        result["links"].append((priority, href))
    if home and not result.get("booking"):
        # A JS booking widget may have no deep link. Link the verified page
        # that contains the stay form, not its submission endpoint.
        for widget in soup.select('button, form, [role="button"]'):
            if re.fullmatch(
                r"check (?:rates|availability)|book(?: now| a room)?|zimmer buchen|réserver|reservar",
                text(widget),
                re.I,
            ) and not SERVICE.search(text(widget.parent)[:120]):
                if re.search(
                    r"check.in|check.out|arrival|departure|guests|rooms|chambres|zimmer|habitaciones",
                    text(soup),
                    re.I,
                ):
                    result["booking"] = url
                    break
    for node in soup.select(
        'nav,header nav,footer,script,style,noscript,form,[class*="faq" i],.related-hotels,[class*="nearby-hotels"],[class*="related-post"],[class*="blog-grid"]'
    ):
        node.decompose()
    result["photos"].extend(images(soup.find("main") or soup, url))
    if not result["photos"] and soup.find("main"):
        result["photos"].extend(images(soup, url))
    for row in soup.select("table tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) < 2:
            continue
        label = text(cells[0])
        if not ROOM.search(label) or len(label) > 90 or "?" in label:
            continue
        table = row.find_parent("table")
        header_row = table.find("tr")
        header = text(header_row)
        # Do not pick a season, a meal plan or a price range on behalf of a guest.
        context = text(row) + " " + header
        price = rate(text(row), context, country=stay.country)
        # Accept a bare amount only under a single, explicitly denominated
        # nightly column. Never pick one of several seasons or occupancies.
        if not price and len(cells) == 2 and header_row is not row:
            columns = header_row.find_all(["th", "td"], recursive=False)
            if len(columns) == 2 and NIGHT.search(text(columns[1])):
                currencies = re.findall(rf"(?<!\w)(?:{CURRENCY})(?!\w)", text(columns[1]), re.I)
                if len(currencies) == 1 and not NOT_ROOM.search(label):
                    price = rate(text(cells[1]), context, currencies[0], country=stay.country)
        if price and NIGHT.search(context) and not MONEY.search(header):
            result["rooms"].append({"name": label, "source": url, "rate": price})
    # Some templates publish the room categories only as a list of detail links.
    category = re.compile(
        r"^(?:single|double|triple|quadruple|junior|family|doppia|singola|tripla) (?:economy|classic|prestige|standard|suite|deluxe|superior|room)(?: plus)?$",
        re.I,
    )
    for group in soup.select("ul"):
        links = [a for a in group.select("li > a[href]") if category.fullmatch(text(a))]
        if len(links) >= 3:
            for a in links:
                link = absolute(url, a["href"])
                if link and domain(link) == domain(url):
                    result["rooms"].append(
                        {"name": text(a), "source": url, "link": link}
                    )
    for heading in soup.select(HEADING):
        name = text(heading).strip(" -–|")
        if (
            not 3
            <= len(name)
            <= (150 if heading.find_parent(class_="card__infos") else 90)
            or "?" in name
            or MONEY.search(name)
            or re.search(
                r"\b(?:faq|list|beyond|meeting|conference|timeless|ampie|events|choices|zimmertypen|room types|room options|room selection|room categories|offer|offers)\b",
                name,
                re.I,
            )
        ):
            continue
        linked_card, detail_url = linked_room_card(heading, url)
        is_room = (
            linked_card
            or ROOM.search(name)
            or name in room_photos
            or heading.find_parent(class_="hb-accom-listing-desc")
            or heading.find_parent(class_=["card-room", "room-box", "diadao-room-item"])
            or "room-tag" in heading.get("class", [])
        )
        service_section = heading.find_parent(
            id=re.compile(r"^(?:catering|bar|fitness|wellness|spa)-panel$")
        )
        is_service = (
            service_section
            or SERVICE.fullmatch(name)
            or (not is_room and len(name.split()) <= 4 and SERVICE.search(name))
        )
        if not is_room and not is_service:
            continue
        card = linked_card or card_for(heading)
        if is_room and (
            NOT_ROOM.search(name)
            or re.search(
                r"/(?:experiences-catalog|packages|offers|offres|ofertas|event-rooms)(?:/|$)",
                urlsplit(url).path,
                re.I,
            )
            or card.select_one('a[href*="business-meetings"],a[href*="meeting-rooms"]')
            or re.search(
                r"\b(?:banquet|u-shape|classroom|business events)\b", text(card), re.I
            )
        ):
            continue
        if room_photos.get(name):
            result["photos"].extend(room_photos[name])
            card = heading.find_parent(class_=re.compile("rooms?.*info")) or card
        image = next(iter(room_photos.get(name, [])), None) or next(
            images(card, url), None
        )
        category_photo = {}
        if not image and "w-pricing-item" in card.get("class", []):
            group = card.find_parent(class_="g-cols")
            section = card.find_parent(class_="w-tabs-section")
            if group and (photo := next(images(group, url), None)):
                titles = group.select(HEADING)
                if len(titles) == 1:
                    image = photo
                elif section:
                    # Shared galleries describe a category, not a particular variant.
                    label = text(section.select_one(".w-tabs-section-title"))
                    if ROOM.search(label) and all(
                        key(label) in key(text(t)) for t in titles
                    ):
                        category_photo = {
                            "category_image": photo,
                            "category_name": label,
                        }
        a = heading.find("a", href=True) or (
            heading
            if heading.name == "a"
            else card
            if card.name == "a"
            else card.find("a", href=True)
        )
        link = detail_url or (
            absolute(url, a.get("href")) if a and a.get("href") != "#" else None
        )
        if link and (
            DECOR.search(link)
            or re.search(r"/\(S\(|[?&](?:token|sessionid|dateIn)=", link, re.I)
            or re.search(r"\.(jpg|webp|jpeg|png)", link, re.I)
            or "#" in a["href"]
            and a["href"].startswith("#elementor-action")
        ):
            link = None
        if is_service:
            if service_section and service_section["id"] in (
                "bar-panel",
                "catering-panel",
            ):
                name += (
                    " bar" if service_section["id"] == "bar-panel" else " restaurant"
                )
            section = heading.find_parent("section")
            result["services"].append(
                {
                    "name": name,
                    "image": image
                    or (next(images(section, url), None) if section else None),
                    "link": link
                    or url
                    + (
                        "#" + section["id"]
                        if section and section.has_attr("id")
                        else ""
                    ),
                }
            )
            continue
        generic_heading = re.fullmatch(
            r"(?:the |our |le |les |las |nos |all )?(?:rooms?|camere|zimmer|suites|chambres|habitaciones|quartos|rooms?\s*(?:&|and)\s*suites?)",
            name,
            re.I,
        )
        prices = card.select(
            '[class*="price"],[class*="tariff"],[class*="prezzo"],[itemprop="price"]'
        )
        # Nested currency/amount spans describe one price, not two offers.
        price_nodes = {id(n) for n in prices}
        prices = [n for n in prices if not any(id(p) in price_nodes for p in n.parents)]
        # A nested currency span and its containing price label describe one
        # rate. Preserve "from" and "per night" on the outer label.
        if card.select_one(".box-price"):
            prices = card.select(".box-price")
        price = prices[0] if len(prices) == 1 else None
        desc = text(
            card.select_one(
                ".card-room__text, .thumb-infos p, .room-description, .w-pricing-item-features"
            )
            or card.find("p")
        )
        if desc == name or MONEY.search(desc):
            desc = next(
                (
                    text(p)
                    for p in card.select("p")
                    if len(text(p)) > 20 and not MONEY.search(text(p))
                ),
                "",
            )
        if "loop-listing-room" in card.get("class", []):
            bed = text(card.select_one('[data-mdttooltip="box"]'))
            desc = " · ".join(
                filter(
                    None, [bed, text(card.select_one(".elementor-widget-text-editor"))]
                )
            )
        if not desc or desc.lower() in ("room", "suite", "apartment"):
            desc = next(
                (
                    text(p)
                    for p in card.select("p")
                    if len(text(p)) > 15 and not MONEY.search(text(p))
                ),
                "",
            )
        capacity = re.search(
            r"\b([1-9]\d?)\s+(?:pers\.\s*max|guests?\s*max|max\.?\s*guests?|personnes?\b)",
            text(card),
            re.I,
        ) or re.search(
            r"\bMax\.?\s*(\d{1,2})\s+(?:people|guests|personas)", text(card), re.I
        )
        bedding = re.search(r"\bBedding (.+?)(?: See details|$)", text(card))
        if bedding and not desc:
            desc = bedding[1]
        if not desc and card.select_one(".thumb-infos"):
            desc = text(card.select_one(".thumb-infos")).removeprefix(name).strip()
        size = re.search(r"\b\d+(?:[.,]\d+)?\s*m²", text(card))
        if size and size[0] not in desc:
            desc = " · ".join(filter(None, [size[0], desc]))
        if (
            not image
            and not price
            and not card.select_one("[data-price],[data-room-price]")
            and not card.has_attr("data-price")
            and not card.has_attr("data-room-price")
            and not link
            and not MONEY.search(text(card))
            and not (
                len(desc) >= 30
                and re.search(r"\b(?:beds?|bathroom|shower|balcony)\b", desc, re.I)
            )
        ):
            continue
        if (
            len(name.split()) > 9 and not (bedding or room_photos.get(name))
        ) or re.search(
            r"\b(?:book|discover|view all|find |explore|offer|our |your |gallery|service|scopri|prenota|tutte)",
            name,
            re.I,
        ):
            continue
        context = (
            (text(price) + " " + clean(price.get("title"))) if price else text(card)
        )
        unit = text(card).replace(name, "", 1)
        if not price:
            context = unit
        # A dollar amount in promotional prose isn't a nightly rate. Only
        # accept a labeled price, a rate phrase or a standalone price line.
        if not price and "$" in context and not re.search(
            r"(?:\b(?:from|rates?|starting at)\s*:?\s*\$|\$\s*[\d,.]+\s*(?:/|per\s+)(?:night|nt)\b)",
            context, re.I,
        ) and not MONEY.fullmatch(context.strip()):
            context = ""
        parsed = (
            rate(context, unit + " " + (clean(price.get("title")) if price else ""),
                 country=stay.country)
            if len(prices) <= 1
            else None
        )
        if not parsed and len(prices) <= 1 and not MONEY.search(unit):
            parsed = card_rate(card, unit, stay.country)
        if generic_heading and not (
            name.casefold() == "suites" and parsed and link and len(desc) >= 20
            and len([h for h in card.select(HEADING) if not MONEY.search(text(h))]) == 1
        ):
            continue
        search = room_search(card, url) if linked_card else None
        # Twin and king variants sometimes intentionally reuse the same shot.
        # A social preview alone is not evidence for assigning it to a room.
        explicit_photo = (
            image
            and card.find("img")
            and sum(not MONEY.search(text(t)) for t in card.select(HEADING)) == 1
            and (detail_url or parsed or card.select_one('a[href*="productCode="]'))
        )
        result["rooms"].append(
            {
                "name": name,
                **({"guests": int(capacity[1])} if capacity else {}),
                "description": re.sub(
                    r"^" + re.escape(name) + r"\s*[-:]*\s*", "", desc, flags=re.I
                )[:180],
                "image": image,
                **category_photo,
                **({"card_image": image} if explicit_photo else {}),
                "rate": parsed,
                **({"rate_search": search} if search else {}),
                "source": url,
                "link": link,
            }
        )
    # Keep separately priced occupancy variants distinct, without inventing
    # a difference between two offers for the same occupancy.
    capacities = {}
    for room in result["rooms"]:
        if room.get("guests"):
            capacities.setdefault(room["name"], set()).add(room["guests"])
    for room in result["rooms"]:
        if room.get("guests") and len(capacities[room["name"]]) > 1:
            room["name"] += f" · {room['guests']} guests"
    for tag in soup.select("li,p,.lead,[itemprop='amenityFeature']"):
        sentence = text(tag)
        # Only a standalone positive facility on the property page; never
        # infer an accessible entrance from a room, lift or nearby station.
        if (tag.name == "li" and "?" not in sentence and not tag.has_attr("itemprop")
                and not tag.select_one('del,s,strike,[aria-disabled="true"],.unavailable,.disabled,.excluded')):
            if key(sentence) in {
                "step free entrance", "step free main entrance", "no step entrance",
                "stufenloser eingang", "entree sans marche", "entrada sin escalones",
                "ingresso senza gradini",
            } and not re.search("disabled|unavailable|excluded|not-included", str(tag.get("class")), re.I):
                result["amenities"].append("Step-free entrance")
        if len(sentence) > 600 or re.search(
            r"\b(no|not|senza|non|sin|kein|sans|nearby|vicino|near)\b", sentence, re.I
        ):
            continue
        result["amenities"].extend(AMENITY.findall(sentence))
    if (
        result["rooms"]
        and soup.select_one(".loop-listing-room")
        and re.search(
            r"see availability|check availability|book now|see room", text(soup), re.I
        )
    ):
        result.setdefault("booking", url)
    if result["rooms"] and soup.select_one(
        '[data-bloc-name="room"],.hb-accom-listing-item'
    ):
        result.setdefault("booking", url)
    return result
