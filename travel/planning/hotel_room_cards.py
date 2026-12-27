"""Parse room listings, occupancy variants, rates and room-specific links."""

import re
from urllib.parse import urlsplit

from travel.planning.hotel_patterns import HEADING, NOT_ROOM, ROOM, SERVICE

from .hotel_http import absolute, domain
from .listing_html import CURRENCY, DECOR, MONEY, clean, images, key, text
from .room_rates import NIGHT, card_rate, rate, room_search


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
        if item and item.select_one(".flowContent .details") and len(item.select("h3")) == 1:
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
        headings = {text(h) for h in parent.select(HEADING, limit=6) if not MONEY.search(text(h))}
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
    return heading if len(heading.parent.select(HEADING, limit=2)) > 1 else heading.parent


def distinguish_occupancies(rooms):
    # Keep separately priced occupancy variants distinct, without inventing
    # a difference between two offers for the same occupancy.
    capacities = {}
    for room in rooms:
        if room.get("guests"):
            capacities.setdefault(room["name"], set()).add(room["guests"])
    for room in rooms:
        if room.get("guests") and len(capacities[room["name"]]) > 1:
            room["name"] += f" · {room['guests']} guests"


def collect_rate_tables(soup, url, country, result):
    for row in soup.select("table tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) < 2:
            continue
        label = text(cells[0])
        if not ROOM.search(label) or len(label) > 90 or "?" in label:
            continue
        table = row.find_parent("table")
        if not table:
            continue
        header_row = table.find("tr")
        header = text(header_row)
        # Do not pick a season, a meal plan or a price range on behalf of a guest.
        context = text(row) + " " + header
        price = rate(text(row), context, country=country)
        # Accept a bare amount only under a single, explicitly denominated
        # nightly column. Never pick one of several seasons or occupancies.
        if not price and len(cells) == 2 and header_row is not row:
            columns = header_row.find_all(["th", "td"], recursive=False)
            if len(columns) == 2 and NIGHT.search(text(columns[1])):
                currencies = re.findall(rf"(?<!\w)(?:{CURRENCY})(?!\w)", text(columns[1]), re.I)
                if len(currencies) == 1 and not NOT_ROOM.search(label):
                    price = rate(text(cells[1]), context, currencies[0], country=country)
        if price and NIGHT.search(context) and not MONEY.search(header):
            result["rooms"].append({"name": label, "source": url, "rate": price})


def collect_room_links(soup, url, result):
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
                    result["rooms"].append({"name": text(a), "source": url, "link": link})


def collect_room_cards(soup, url, country, room_photos, result):
    for heading in soup.select(HEADING):
        name = text(heading).strip(" -–|")
        if (
            not 3 <= len(name) <= (150 if heading.find_parent(class_="card__infos") else 90)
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
            or re.search(r"\b(?:banquet|u-shape|classroom|business events)\b", text(card), re.I)
        ):
            continue
        if room_photos.get(name):
            result["photos"].extend(room_photos[name])
            card = heading.find_parent(class_=re.compile("rooms?.*info")) or card
        image = next(iter(room_photos.get(name, [])), None) or next(images(card, url), None)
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
                    if ROOM.search(label) and all(key(label) in key(text(t)) for t in titles):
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
        link = detail_url or (absolute(url, a.get("href")) if a and a.get("href") != "#" else None)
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
                name += " bar" if service_section["id"] == "bar-panel" else " restaurant"
            section = heading.find_parent("section")
            result["services"].append(
                {
                    "name": name,
                    "image": image or (next(images(section, url), None) if section else None),
                    "link": link
                    or url + ("#" + section["id"] if section and section.has_attr("id") else ""),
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
                filter(None, [bed, text(card.select_one(".elementor-widget-text-editor"))])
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
        ) or re.search(r"\bMax\.?\s*(\d{1,2})\s+(?:people|guests|personas)", text(card), re.I)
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
                len(desc) >= 30 and re.search(r"\b(?:beds?|bathroom|shower|balcony)\b", desc, re.I)
            )
        ):
            continue
        if (len(name.split()) > 9 and not (bedding or room_photos.get(name))) or re.search(
            r"\b(?:book|discover|view all|find |explore|offer|our |your |gallery|service|scopri|prenota|tutte)",
            name,
            re.I,
        ):
            continue
        context = (text(price) + " " + clean(price.get("title"))) if price else text(card)
        unit = text(card).replace(name, "", 1)
        if not price:
            context = unit
        # A dollar amount in promotional prose isn't a nightly rate. Only
        # accept a labeled price, a rate phrase or a standalone price line.
        if (
            not price
            and "$" in context
            and not re.search(
                r"(?:\b(?:from|rates?|starting at)\s*:?\s*\$|\$\s*[\d,.]+\s*(?:/|per\s+)(?:night|nt)\b)",
                context,
                re.I,
            )
            and not MONEY.fullmatch(context.strip())
        ):
            context = ""
        parsed = (
            rate(
                context, unit + " " + (clean(price.get("title")) if price else ""), country=country
            )
            if len(prices) <= 1
            else None
        )
        if not parsed and len(prices) <= 1 and not MONEY.search(unit):
            parsed = card_rate(card, unit, country)
        if generic_heading and not (
            name.casefold() == "suites"
            and parsed
            and link
            and len(desc) >= 20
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
