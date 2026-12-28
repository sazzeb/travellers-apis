"""Read prices only from the current listing or its explicitly linked pricing pages."""

import re
from dataclasses import replace
from itertools import islice
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from travel.planning.hotel_http import absolute, domain
from travel.planning.hotel_patterns import HOTELS, ROOM
from travel.planning.listing_html import key, text
from travel.planning.room_rates import NIGHT
from travel.planning.venue_html import ENTRY, MENU, structured_nodes

from .money import CODE_TOKEN, EXCLUDE
from .pages import SKIP, UNRELATED
from .prices import ROOM_LABEL, PriceContext, available
from .sources import Sources, normalized_fields, values

ROOM_TYPES = {"hotelroom", "room", "suite", "apartment", "accommodation"}
SEATING = re.compile(
    r"\b(?:tickets?|seats?|seating|admission|balcony|orchestra|floor|terrace|standing|"
    r"mezzanine|stalls|section|front row|premium|vip|general admission|early bird|box seats?|"
    r"grandstand|upper deck|lower deck|reserved|bleachers|pit)\b",
    re.I,
)
PRICE_LINK = {
    "stay": re.compile(r"\b(?:rooms?|suites?|rates?|tariffs?|accommodations?)\b", re.I),
    "event": re.compile(r"\b(?:tickets?|seating|prices?|box office)\b", re.I),
    "eat": MENU,
    "drink": MENU,
}
SKIP_LINK = re.compile(
    r"\b(?:gift|parking|refund|policy|login|logout|account|cart|checkout|cancel|faq|newsletter)\b",
    re.I,
)


def _types(node):
    return {str(t).rsplit("/", 1)[-1].lower() for t in values(node.get("@type"))}


def _structured(node, ctx):
    row = normalized_fields(node)
    if not available(row):
        return
    types = _types(node)
    if ctx.kind == "stay":
        rooms = [
            room
            for room in values(node.get("containsPlace"))
            if isinstance(room, dict) and (not room.get("@type") or _types(room) & ROOM_TYPES)
        ]
        rooms.extend(values(node.get("rooms")))
        if types & ROOM_TYPES:
            rooms.append(node)
        yield from ctx.options(rooms, "room")
        if types & ROOM_TYPES:
            return
    if node.get("isAccessibleForFree") is True:
        if price := ctx.offer("Free"):
            yield price
    if node.get("priceRange"):
        yield from ctx.options(node["priceRange"])
    for offer in values(node.get("offers") or node.get("makesOffer")):
        if not isinstance(offer, dict):
            continue
        item = offer.get("itemOffered")
        category = ctx.category
        if isinstance(item, dict) and item.get("name"):
            offer = {**offer, "name": item["name"]}
            if ctx.kind == "stay" and _types(item) & ROOM_TYPES:
                category = "room"
        elif types & {"menuitem", "product"} and node.get("name"):
            offer = {**offer, "name": node["name"]}
        yield from ctx.options([offer], category)


def _table_row(card):
    cells = card.find_all(["th", "td"], recursive=False)
    if len(cells) != 2 or not card.find("td"):
        return None
    table = card.find_parent("table")
    first = table.find("tr") if table else None
    header = first.find_all("th", recursive=False) if first and first is not card else []
    hint = text(first) if len(header) == 2 else ""
    codes = CODE_TOKEN.findall(text(header[1])) if hint else []
    return text(cells[0]), text(cells[1]), hint, codes[0] if len(codes) == 1 else None


def _visible(soup, ctx):
    selector = (
        "tr, article, li, p, .price, .ticket-price, .room-price, .ticket, .room, .menu-item, "
        "[data-price], [data-room-price], [itemprop=offers]"
    )
    parsed = set()
    for card in soup.select(selector, limit=400):
        if card.find_parent(["footer", "nav", "aside", "template", "del", "s"]) or card.select_one(
            "del,s"
        ):
            continue
        if any(
            id(n) in parsed
            or n.has_attr("hidden")
            or n.get("aria-hidden") == "true"
            or UNRELATED.search(" ".join([n.get("id", ""), *n.get("class", [])]))
            or re.search(r"display:\s*none|visibility:\s*hidden", n.get("style", ""), re.I)
            for n in (card, *islice(card.parents, 6))
        ):
            continue
        line = text(card)
        if len(line) > 240 or EXCLUDE.search(line):
            continue
        if card.name == "tr":
            table = _table_row(card)
            if not table:
                continue
            label, raw, header, code = table
        else:
            header = ""
            label = (
                card.get("data-section")
                or card.get("data-room")
                or text(card.select_one("h2,h3,h4,[itemprop=name]"))
            )
            amount_tag = card.select_one('[itemprop="price"]')
            currency_tag = card.select_one('[itemprop="priceCurrency"]')
            code = card.get("data-currency") or (
                currency_tag and (currency_tag.get("content") or text(currency_tag))
            )
            raw = (
                card.get("data-price")
                or card.get("data-room-price")
                or (amount_tag and (amount_tag.get("content") or text(amount_tag)))
            )
        hint = f"{header} {label} {line}"
        category = ctx.category
        if ctx.kind == "event":
            if not (
                SEATING.search(hint)
                or card.get("data-section")
                or "ticket-price" in card.get("class", [])
                or card.get("itemprop") == "offers"
            ):
                continue
        elif ctx.kind == "stay":
            if not (
                ROOM.search(hint)
                or ROOM_LABEL.search(hint)
                or NIGHT.search(hint)
                or card.get("data-room")
            ):
                continue
            if label and (ROOM.search(label) or ROOM_LABEL.search(label) or card.get("data-room")):
                category = "room"
        elif ctx.kind in ("eat", "drink"):
            if not (
                MENU.search(ctx.url) or MENU.search(hint) or "menu-item" in card.get("class", [])
            ):
                continue
        elif not (
            ENTRY.search(hint)
            or SEATING.search(hint)
            or NIGHT.search(hint)
            or card.has_attr("data-price")
            or "price" in card.get("class", [])
        ):
            continue
        offer = {"price": raw or line, "unit": card.get("data-unit") or hint}
        if code:
            offer["currency"] = code
        if price := ctx.offer(offer, category, label or None):
            parsed.add(id(card))
            yield price


def page_prices(data: bytes, url: str, source: Sources, ctx: PriceContext):
    soup = BeautifulSoup(data, "html.parser")
    title = " ".join([text(soup.title), text(soup.find("h1"))])
    if SKIP.search(title):
        return (), ()
    ctx = replace(ctx, origin="source", url=url)
    name = key(source.name)
    named = bool(name and f" {name} " in f" {key(title)} ")
    nodes = list(islice(structured_nodes(soup), 512))
    events = [n for n in nodes if any(t.endswith("event") for t in _types(n))]
    hotels = [n for n in nodes if _types(n) & HOTELS]
    if ctx.kind == "event" or (not ctx.kind and events):
        ctx = replace(ctx, kind="event")
        scoped = [
            n
            for n in events
            if (key(str(n.get("name", ""))) == name if name else len(events) == 1)
            and (not source.day or not n.get("startDate") or str(n["startDate"])[:10] == source.day)
        ]
        if events and len(scoped) != 1:
            return (), ()
        dates = [
            str(tag.get("datetime") or tag.get("content") or "")[:10]
            for tag in soup.select('[itemprop="startDate"]', limit=16)
        ]
        if not events and source.day and dates and source.day not in dates:
            return (), ()
        restricted = len(events) > 1 or (name and not named)
    elif ctx.kind == "stay" or (not ctx.kind and hotels):
        ctx = replace(ctx, kind="stay")
        scoped = [n for n in hotels if not name or key(str(n.get("name", ""))) == name]
        if hotels and len(scoped) != 1:
            return (), ()
        restricted = len(hotels) > 1 or (name and title.strip() and not named and not scoped)
        if not restricted:
            scoped.extend(n for n in nodes if _types(n) & ROOM_TYPES)
    else:
        restricted = bool(name and title.strip() and not named)
        scoped = [
            n
            for n in nodes
            if _types(n)
            & {
                "touristattraction",
                "museum",
                "restaurant",
                "product",
                "menuitem",
                "place",
                "localbusiness",
                "service",
                "store",
                "park",
            }
            and (
                not name
                or key(str(n.get("name", ""))) == name
                or (named and _types(n) & {"menuitem", "product"})
            )
        ]
    prices = tuple(dict.fromkeys(price for node in scoped for price in _structured(node, ctx)))
    if restricted or (urlsplit(url).hostname.endswith(".wikivoyage.org") and not named):
        return prices, ()
    # Don't resurrect expired/sold-out structured offers from surrounding display text.
    if not prices and not any(
        not available(normalized_fields(n))
        or n.get("offers")
        or n.get("makesOffer")
        or n.get("containsPlace")
        for n in scoped
    ):
        prices = tuple(dict.fromkeys(_visible(soup, ctx)))
    elif prices and ctx.kind in ("event", "stay") and not any(p.label for p in prices):
        # A single aggregate offer may be accompanied by a visible seating/rate table.
        # Don't revive individual offers the structured data explicitly withdrew.
        offers = [
            o for node in scoped for o in values(node.get("offers") or node.get("makesOffer"))
        ]
        if all(
            available(normalized_fields(o)) and not o.get("offers")
            for o in offers
            if isinstance(o, dict)
        ) and not any(n.get("containsPlace") for n in scoped):
            named_rates = (
                p for p in _visible(soup, ctx) if p.label and p.category in ("room", "ticket")
            )
            prices += tuple(dict.fromkeys(named_rates))
    links = []
    cue = PRICE_LINK.get(ctx.kind, ENTRY)
    for anchor in soup.select("a[href]", limit=256):
        label = text(anchor)
        link = absolute(url, anchor["href"])
        if not link or link == url or domain(link) != domain(url) or not cue.search(label):
            continue
        if SKIP_LINK.search(label + " " + urlsplit(link).path):
            continue
        if ctx.kind == "event" and not re.fullmatch(
            r"(?:buy |get |view )?(?:tickets?|ticket prices|seating|prices?)", label, re.I
        ):
            continue
        links.append(link)
    return prices, tuple(dict.fromkeys(links))[:3]
