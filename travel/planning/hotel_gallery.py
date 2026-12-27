"""Extract property photos, amenities and official website links."""

import json
import re
from urllib.parse import urlsplit

from travel.planning.hotel_patterns import AMENITY, BOOK, ROOM, SERVICE

from .hotel_http import absolute, domain
from .listing_html import DECOR, clean, images, key, text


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


def collect_amenities(soup, result):
    for tag in soup.select("li,p,.lead,[itemprop='amenityFeature']"):
        sentence = text(tag)
        # Only a standalone positive facility on the property page; never
        # infer an accessible entrance from a room, lift or nearby station.
        if (
            tag.name == "li"
            and "?" not in sentence
            and not tag.has_attr("itemprop")
            and not tag.select_one(
                'del,s,strike,[aria-disabled="true"],.unavailable,.disabled,.excluded'
            )
        ):
            if key(sentence) in {
                "step free entrance",
                "step free main entrance",
                "no step entrance",
                "stufenloser eingang",
                "entree sans marche",
                "entrada sin escalones",
                "ingresso senza gradini",
            } and not re.search(
                "disabled|unavailable|excluded|not-included", str(tag.get("class")), re.I
            ):
                result["amenities"].append("Step-free entrance")
        if len(sentence) > 600 or re.search(
            r"\b(no|not|senza|non|sin|kein|sans|nearby|vicino|near)\b", sentence, re.I
        ):
            continue
        result["amenities"].extend(AMENITY.findall(sentence))


def collect_property_links(soup, url, result, *, home):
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
            root = re.sub(r"^/[a-z]{2}(?:-[a-z]{2})?/", "/", property_root[1], flags=re.I)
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
        if re.fullmatch(r"english|en|eng", label, re.I) or anchor.get("hreflang") == "en":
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
            label,
            re.I,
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


def collect_gallery(soup, url, result):
    """Remove shared navigation only after extracting booking and detail links."""
    for node in soup.select(
        'nav,header nav,footer,script,style,noscript,form,[class*="faq" i],.related-hotels,[class*="nearby-hotels"],[class*="related-post"],[class*="blog-grid"]'
    ):
        node.decompose()
    result["photos"].extend(images(soup.find("main") or soup, url))
    if not result["photos"] and soup.find("main"):
        result["photos"].extend(images(soup, url))
