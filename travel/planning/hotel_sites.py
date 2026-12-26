"""Audit/enrich a Travel Server response: python -m travel.planning.hotel_sites results.json
Also accepts a TravelWise JSON export or --id <inventory-id>. No reservation requests.
"""

import argparse
import json
import logging
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from hashlib import sha256
from html import unescape
from pathlib import Path
from threading import Lock
from time import monotonic, time
from urllib.parse import urlsplit

import httpx

from travel.core.settings import settings

from .hotel_html import parse_page
from .hotel_http import Site, absolute, domain
from .hotel_rooms import (
    clean_rooms,
    merge,
    merge_pages,
    room_options,
    unique,
)
from .hotel_rooms import (
    with_room_options as with_room_options,
)
from .inventory import inventory
from .listing_html import key
from .places import Place

log = logging.getLogger(__name__)
_workers = ThreadPoolExecutor(max_workers=10, thread_name_prefix="hotel-site")
_lock = Lock()
_pending = {}
FOREGROUND_SECONDS = 10
INSPECTION_SECONDS = 36
_host_locks = [Lock() for _ in range(128)]


def sitemap_rooms(client, home):
    """Discover room detail URLs from an advertised sitemap on a single-property site."""
    base = home["source"]
    if not home.get("matched_hotel") or not re.fullmatch(
        r"/(?:[a-z]{2}/?)?", urlsplit(base).path or "/"
    ):
        return []
    maps = unique(
        [m for rules in client.robots.values() for m in rules.site_maps() or []]
    )

    def same_site(link):
        u = absolute(base, link)
        return u if u and domain(u) == domain(base) else None

    def locations(url):
        _, body = client.get(url)
        # Read only literal loc values. Never resolve external XML entities.
        return unique(
            [
                same_site(unescape(loc.strip()))
                for loc in re.findall(
                    r"<loc>\s*([^<]{1,2000})\s*</loc>",
                    body.decode("utf-8", "replace"),
                    re.I,
                )
            ]
        )

    roots = [
        u
        for link in maps
        if (u := same_site(link)) and urlsplit(u).path.endswith(".xml")
    ]
    if not roots:
        return []
    root = min(roots, key=lambda u: "/en/" not in u)
    paths = locations(root)
    nested = [
        u
        for u in paths
        if urlsplit(u).path.endswith(".xml")
        and re.search(r"room|suite|accomm?odation|zimmer|chambre|habitacion", u, re.I)
    ]
    for child in nested[:2]:
        paths.extend(locations(child))
    return [
        (2, u)
        for u in paths
        if re.search(
            r"/(?:rooms?(?:-suites)?|suites|zimmer|chambres|habitaciones|accomm?odations?)/[^/]+",
            urlsplit(u).path,
            re.I,
        )
        and not u.endswith(".xml")
    ][:8]


def wikidata_site(stay, seconds):
    """Resolve only an exact guide entity, not a similarly named search hit."""
    if not re.fullmatch(r"wv:Q[1-9]\d*", stay.id):
        return None
    qid = stay.id[3:]
    response = httpx.get(
        "https://www.wikidata.org/w/api.php",
        params={
            "action": "wbgetclaims",
            "entity": qid,
            "property": "P856",
            "format": "json",
        },
        headers={
            "User-Agent": "TravelWise/1.0 (https://github.com/sazzeb/travellers-apis)"
        },
        timeout=min(3, seconds),
        follow_redirects=False,
    )
    response.raise_for_status()
    claims = response.json()["claims"].get("P856", [])
    for claim in sorted(claims, key=lambda c: c.get("rank") != "preferred"):
        if claim.get("rank") == "deprecated":
            continue
        value = claim["mainsnak"].get("datavalue", {}).get("value")
        if isinstance(value, str) and value.startswith(("https://", "http://")):
            return value
    return None


def contact_site(stay):
    """Use only a property-specific contact domain. Never send the email address."""
    email = stay.details.get("email")
    if not isinstance(email, str) or email.count("@") != 1:
        return None
    host = email.rsplit("@", 1)[1].strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host):
        return None
    tokens = set(key(stay.name).split()) - {
        "hotel",
        "hotels",
        "resort",
        "guest",
        "house",
        "lodge",
        "hostel",
        "apartments",
    }
    if not any(len(word) >= 4 and word in host.split(".")[0] for word in tokens):
        return None
    return "https://" + host + "/"


def provider_site(stay):
    provider = stay.details.get("foursquare")
    return provider.get("website") if isinstance(provider, dict) else None


def listed_url(stay):
    """Require an actual property/booking URL, never a guide citation or guessed host."""
    for value in (stay.website, provider_site(stay), stay.booking_url):
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            if re.search(r"\s", value) or not absolute(value, value):
                continue
            # Preserve the inventory spelling so background and foreground
            # lookups share the same cache key, including a missing final "/".
            return value
    return None


def stay_evidence(stay):
    """Prefer usable property evidence over a bare link, never a budget estimate."""
    rooms = room_options(stay)
    priced = any(r.get("rate") for r in rooms)
    return (
        bool(stay.photos),
        priced,
        bool(stay.published_price),
        bool(rooms or stay.room_types),
        bool(stay.amenities),
        stay.rating_out_of_five is not None,
        bool(stay.quote or stay.reviews or stay.details.get("official_site", {}).get("services")),
    )


def has_contact(stay):
    return bool(
        stay.website or stay.booking_url
        or provider_site(stay)
        or contact_site(stay)
        or re.fullmatch(r"wv:Q[1-9]\d*", stay.id)
    )


def crawl(stay, seconds=25, *, progress=None):
    """Try independently linked contacts under one deadline, regardless of hotel ID."""
    end = monotonic() + seconds
    attempted = set()
    blocked = set()
    issues = []
    data = None
    contacts = [stay.website, provider_site(stay), stay.booking_url, contact_site(stay)]
    # Look up a Wikidata official URL only when a direct contact is insufficient.
    for i in range(len(contacts) + 1):
        remaining = end - monotonic()
        if remaining <= 0:
            issues.append("Site deadline")
            break
        if i == len(contacts):
            try:
                value = wikidata_site(stay, remaining)
            except (
                httpx.HTTPError,
                OSError,
                KeyError,
                TypeError,
                AttributeError,
                ValueError,
            ):
                issues.append("Official website lookup unavailable")
                break
        else:
            value = contacts[i]
        if not isinstance(value, str) or not value.startswith(("http://", "https://")):
            continue
        url = absolute(value, value)
        if not url:
            continue
        url = re.sub("^http:", "https:", url)
        if (
            domain(url) in blocked
            or (domain(url), urlsplit(url).path.rstrip("/")) in attempted
        ):
            continue
        attempted.add((domain(url), urlsplit(url).path.rstrip("/")))
        remaining = end - monotonic()
        if remaining <= 0:
            issues.append("Site deadline")
            break
        try:
            # Leave time for a second contact if the first host stalls.
            reserve = 0
            if i == 0 and (any(contacts[1:]) or re.fullmatch(r"wv:Q[1-9]\d*", stay.id)):
                reserve = min(4, remaining / 3)
            candidate = crawl_site(
                stay, url, remaining - reserve, alternate=i != 0,
                progress=progress if data is None else None,
            )
        except (ValueError, httpx.HTTPError, OSError) as exc:
            issues.append(type(exc).__name__ + ": " + str(exc)[:120])
            if "403" in str(exc) or "robots.txt" in str(exc):
                blocked.add(domain(url))
            continue
        if data is None:
            data = candidate
        else:
            for field in ("photos", "amenities", "sources", "issues"):
                data[field] = unique(data[field] + candidate[field])
            # A second verified contact may supply rates for the first site's
            # rooms. Only join identical categories, never by order or fuzzy name.
            if data.get("rooms") and candidate.get("rooms"):
                names = {key(r["name"]) for r in data["rooms"]}
                matched = [r for r in candidate["rooms"] if key(r["name"]) in names]
                if matched:
                    data["rooms"] = merge_pages(
                        [
                            {
                                **data,
                                "source": data["sources"][0],
                                "rooms": data["rooms"] + matched,
                            }
                        ]
                    )["rooms"]
            for field in ("rooms", "services", "offers", "rating", "booking"):
                if not data.get(field):
                    data[field] = candidate.get(field)
        if (
            data["rooms"]
            and len(data["photos"]) >= 5
            and data["amenities"]
            and all(
                (r.get("rate") or r.get("rate_search")) and r.get("image")
                for r in data["rooms"]
            )
        ):
            break
    if data is None:
        return {"issues": issues or ["No verified contact website"]}
    data["issues"] = unique(issues + data["issues"])
    return data


def crawl_site(stay, url, seconds, *, alternate, progress=None):
    client = Site(url, seconds)
    pages = []
    visited = set()
    attempts = 0
    issues = []
    try:

        def fetch(link):
            nonlocal attempts
            attempts += 1
            visited.add(link)
            final, data = client.get(link, landing=not pages)
            visited.add(final)
            return parse_page(
                data,
                final,
                stay,
                home=not pages,
                alternate=not pages and (alternate or domain(final) != domain(url)),
            )

        try:
            home = fetch(url)
        except httpx.TimeoutException:
            # Retry only transient transport failures, within the same site budget.
            if client.end - monotonic() < 2 or domain(url) != client.domain:
                raise
            home = fetch(url)
        pages.append(home)
        if progress:
            progress(merge_pages(pages))
        english = next((u for priority, u in home["links"] if priority == 0), None)
        if english and english.rstrip("/") not in {u.rstrip("/") for u in visited}:
            try:
                translated = fetch(english)
                if translated["photos"] or translated["rooms"] or translated["links"]:
                    if not translated.get("rating") and home.get("rating"):
                        translated["rating"] = home["rating"]
                    # Language switches can drop room prices and galleries.
                    # Keep original room data only for identical labels or if
                    # the translation and its child pages have no room list.
                    translated["photos"] = unique(translated["photos"] + home["photos"])
                    translated["links"].extend(
                        link for link in home["links"] if link[0] == 1 and link not in translated["links"]
                    )
                    pages = [translated]
                    if progress:
                        progress(merge_pages(pages))
            except (ValueError, httpx.HTTPError, OSError):
                issues.append("English version unavailable; using local language")
        if not pages[0]["rooms"] and not any(
            priority in (2, 5) for priority, _ in pages[0]["links"]
        ):
            try:
                pages[0]["links"].extend(sitemap_rooms(client, pages[0]))
            except (ValueError, httpx.HTTPError, OSError):
                issues.append("Room sitemap unavailable")
        pending = dict.fromkeys(pages[0]["links"])
        while pending:
            priority, link = min(pending, key=lambda pair: pair[0])
            del pending[priority, link]
            if attempts >= 10 or monotonic() >= client.end:
                issues.append("Site inspection limit reached")
                break
            if (
                link in visited
                or priority == 0
                or link.rstrip("/") in {v.rstrip("/") for v in visited}
            ):
                continue
            # Don't add a second inventory in a different language when the
            # English listing already supplied the room categories.
            if (
                urlsplit(pages[0]["source"]).path.startswith("/en/")
                and re.match(
                    r"^/(habitaciones|chambres|zimmer|camere|quartos)(?:[./-]|$)",
                    urlsplit(link).path,
                )
                and any(p["rooms"] for p in pages[1:] if "/en/" in p["source"])
            ):
                continue
            try:
                # Rate indexes can take longer to render than the brochure.
                # Keep the existing absolute site and shortlist deadlines.
                client.page_timeout = 14 if priority == 1 else 7
                page = fetch(link)
                pages.append(page)
                if progress:
                    progress(merge_pages(pages))
                # Follow room detail and tariff pages discovered on an index,
                # retaining the existing property scope, deadline and page cap.
                if priority in (1, 2):
                    details = {
                        r.get("link")
                        for r in page["rooms"]
                        if not r.get("rate") or not r.get("image")
                    }
                    for rank, child in page["links"]:
                        if (rank == 1 and child != page.get("booking")) or (
                            rank in (2, 5) and child in details
                        ):
                            pending.setdefault((rank, child))
            except (ValueError, httpx.HTTPError, OSError) as exc:
                issues.append(type(exc).__name__ + ": " + str(exc)[:80])
        if pages[0] is not home and home["rooms"]:
            names = {key(r["name"]) for page in pages for r in page["rooms"]}
            same = [r for r in home["rooms"] if not names or key(r["name"]) in names]
            if same:
                pages.append({**home, "rooms": same})
        return {**merge_pages(pages), "issues": unique(issues)}
    finally:
        client.client.close()


def cache_path(stay, *, legacy=False):
    identity = json.dumps(
        [
            "hotel-html-v6" if legacy else "hotel-html-v9",
            stay.id,
            stay.name,
            stay.country,
            stay.city,
            stay.address,
            stay.website if legacy else stay.website or provider_site(stay),
            *([] if legacy else [stay.booking_url]),
            contact_site(stay),
            provider_site(stay),
        ]
    )
    return (
        settings.search_data_dir
        / "hotel-sites"
        / (sha256(identity.encode()).hexdigest() + ".json")
    )


def read_entry(stay):
    try:
        entry = json.loads(cache_path(stay).read_bytes())
        if isinstance(entry, dict) and isinstance(entry.get("timestamp"), (int, float)):
            return entry
    except (OSError, ValueError):
        pass
    return None


def cached(stay):
    entry = read_entry(stay)
    if entry:
        if (
            entry.get("cached_at")
            and time() - entry["snapshot_timestamp"] >= 30 * 86400
        ):
            return None
        if entry.get("sources") and not entry.get("cached_at"):
            # Partial inspections can recover sooner than complete galleries.
            lifetime = 86400 if entry.get("photos") and any(
                r.get("rate") for r in entry.get("rooms", [])
            ) else 3600
        else:
            lifetime = 300
        if 0 <= time() - entry["timestamp"] < lifetime:
            return entry
    return None


def previous_snapshot(stay, issues):
    """Keep stable evidence through temporary outages; never renew its original age."""
    previous = read_entry(stay)
    if not previous and stay.website and not stay.booking_url:
        # Preserve earlier stable photos during a parser upgrade, never old rates.
        try:
            previous = json.loads(cache_path(stay, legacy=True).read_bytes())
        except (OSError, ValueError, TypeError):
            previous = None
    if not isinstance(previous, dict) or not previous.get("sources") or not previous.get("checked_at"):
        return None
    if not isinstance(previous.get("timestamp"), (float, int)):
        return None
    original = previous.get("snapshot_timestamp", previous["timestamp"])
    if not 0 <= time() - original < 30 * 86400:
        return None
    if any("identity" in reason or "Parked" in reason for reason in issues):
        return None
    return {
        "sources": previous["sources"],
        "photos": previous.get("photos", []),
        "amenities": previous.get("amenities", []),
        "services": previous.get("services", []),
        "rooms": [
            {k: v for k, v in room.items() if k not in ("rate", "link", "rate_search")}
            for room in previous.get("rooms", [])
        ],
        "rating": None,
        "booking": None,
        "offers": [],
        "issues": issues,
        "cached_at": previous.get("cached_at") or previous["checked_at"],
        "snapshot_timestamp": original,
    }


def collect(stay, seconds, *, progress=None):
    try:
        data = crawl(stay, seconds, progress=progress)
    except Exception as exc:
        # One malformed or inaccessible property must not break the other nine.
        log.info("Hotel contact unavailable for %s: %s", stay.id, type(exc).__name__)
        data = {"issues": [type(exc).__name__ + ": " + str(exc)[:120]]}
    if not data.get("sources"):
        data = previous_snapshot(stay, data.get("issues", [])) or data
    data.update(
        timestamp=time(),
        checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    path = cache_path(stay)
    try:
        path.parent.mkdir(exist_ok=True, parents=True)
        with tempfile.NamedTemporaryFile(
            dir=path.parent, mode="w", delete=False
        ) as tmp:
            json.dump(data, tmp, ensure_ascii=False, allow_nan=False)
        Path(tmp.name).replace(path)
    except OSError:
        log.warning("Cannot persist hotel enrichment for %s", stay.id)
    return data


def cached_room_updates(ids: list[str], include_details: bool = False):
    """Update older saved results using server-owned inventory, without crawling on demand."""
    result = {}
    with inventory() as db:
        for identifier in unique(ids[:10]):
            row = db.execute(
                "SELECT payload FROM place WHERE kind='stay' AND id=?", (identifier,)
            ).fetchone()
            if not row:
                continue
            stay = Place.model_validate_json(row[0])
            with _lock:
                active = _pending.get(cache_path(stay).name)
                if active and not active[0].done():
                    continue
            data = cached(stay)
            if data and data.get("cached_at") and not include_details:
                continue
            enriched = merge(stay, data)
            options = room_options(enriched)
            if include_details and (data or options):
                # Only publish property facts. A background check must never
                # replace a trip quote, recalculate costs or change the ranking.
                result[identifier] = {
                    "rooms": options,
                    "photos": enriched.photos,
                    "amenities": enriched.amenities,
                    "room_types": enriched.room_types,
                    "booking_url": enriched.booking_url,
                    "rating_out_of_five": enriched.rating_out_of_five,
                    "official_site": enriched.details.get("official_site"),
                    "website_status": enriched.details.get("website_status"),
                }
            elif options:
                result[identifier] = options
    return result


def missing(stay):
    site = stay.details.get("official_site", {})
    rooms = room_options(stay)
    checks = {
        "five_banner_photos": len(stay.photos) >= 5,
        "room_descriptions": bool(rooms) and all(r.get("description") for r in rooms),
        "offers": bool(site.get("offers")),
        "review_count": bool((site.get("rating") or {}).get("count")),
        "room_types": bool(stay.room_types),
        "room_photos": bool(rooms) and all(r.get("image") for r in rooms),
        "published_room_prices": bool(rooms) and all(r.get("rate") for r in rooms),
        "nightly_basis": bool(rooms)
        and all((r.get("rate") or {}).get("per_night") for r in rooms),
        "services": bool(stay.amenities or site.get("services")),
        "amenities": bool(stay.amenities),
        "activity_cards": any(s.get("image") for s in site.get("services", [])),
        "rating": stay.rating_out_of_five is not None,
        "reviews": bool(stay.reviews),
        "booking_link": bool(stay.booking_url),
        "supplier_quote": bool(stay.quote),
    }
    return [k for k, v in checks.items() if not v]


def with_cached_sites(stays):
    # No outbound requests during candidate discovery or per-stay filesystem probes.
    try:
        files = {
            p.name for p in (settings.search_data_dir / "hotel-sites").glob("*.json")
        }
    except OSError:
        files = set()
    return [
        merge(s, cached(s))
        if files and has_contact(s) and cache_path(s).name in files
        else s
        for s in stays
    ]


def inspect_one(stay, deadline, snapshot):
    def publish(data):
        # In-memory only: the persistent cache must contain the final crawl.
        checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with _lock:
            snapshot["latest"] = {**data, "checked_at": checked_at}

    # Serialize requests to the same host, but never conflate two hotel paths.
    lock = _host_locks[
        hash(
            domain(stay.website or provider_site(stay) or stay.booking_url or contact_site(stay) or stay.id)
        )
        % len(_host_locks)
    ]
    if not lock.acquire(timeout=max(0, deadline - monotonic())):
        return None
    try:
        remaining = deadline - monotonic()
        return collect(stay, remaining, progress=publish) if remaining > 0 else None
    finally:
        lock.release()


def enrich_shortlist(stays, live, *, limit=20):
    """Bound the whole batch wait, the queue and concurrent traffic per domain."""
    records = {}
    work = {}
    started = monotonic()
    snapshots = {}
    # Normal searches include up to ten reserves; nearby searches can show
    # thirty properties. Both share the same queue and batch deadline.
    for stay in stays[:min(limit, 30)]:
        if not has_contact(stay) or stay.details.get("website_status") in (
            "cached",
            "inspected",
            "access_restricted",
            "unverified_property",
            "unavailable",
            "timed_out",
        ):
            continue
        data = cached(stay)
        if data is not None:
            records[stay.id] = data
        elif live and missing(stay):
            try:
                identifier = cache_path(stay).name
            except ValueError:
                continue
            with _lock:
                for k in list(_pending):
                    if _pending[k][0].done():
                        _pending.pop(k)
                if identifier not in _pending and len(_pending) < 30:
                    snapshot = {}
                    task = _workers.submit(inspect_one, stay, started + INSPECTION_SECONDS, snapshot)
                    _pending[identifier] = task, snapshot
                if identifier in _pending:
                    work[stay.id], snapshots[stay.id] = _pending[identifier]
    refreshing = set()
    if work:
        done, _ = wait(work.values(), timeout=max(0, started + FOREGROUND_SECONDS - monotonic()))
        records.update(
            {k: f.result() for k, f in work.items() if f in done and not f.exception()}
        )
        # Slow booking pages can finish after the trip has rendered. Serve
        # verified pages now; never issue a second crawl from the client.
        with _lock:
            for k, task in work.items():
                if task not in done:
                    refreshing.add(k)
                    records[k] = snapshots[k].get("latest")
    result = []
    for s in stays:
        if s.id in records and records[s.id]:
            result.append(merge(s, records[s.id]))
        elif s.details.get("website_status") or not live:
            result.append(s)
        else:
            result.append(
                s.model_copy(
                    update={
                        "details": {
                            **s.details,
                            "website_status": "no_website"
                            if not has_contact(s)
                            else "timed_out",
                        }
                    }
                )
            )
        if s.id in refreshing:
            row = result[-1]
            result[-1] = row.model_copy(update={
                "details": {**row.details, "room_refresh_pending": True}
            })
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, nargs="?")
    parser.add_argument("--id", action="append", default=[])
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    ids = []
    if args.results:
        rows = json.loads(args.results.read_text())
        if isinstance(rows, dict):
            rows = rows.get("recommendations") or rows.get("alternatives") or []
        ids = [r["accommodation"]["id"] for r in rows]
    ids = unique(ids + args.id)
    if not ids:
        parser.error("Supply a result JSON file or --id")
    # Re-resolve IDs in the server inventory. Never fetch a URL from an imported response.
    stays = []
    with inventory() as db:
        for identifier in ids:
            row = db.execute(
                "SELECT payload FROM place WHERE kind='stay' AND id=?", (identifier,)
            ).fetchone()
            if not row:
                parser.error(f"Not in stay inventory: {identifier}")
            stays.append(Place.model_validate_json(row[0]))

    def audit(stay):
        data = None if args.refresh else cached(stay)
        if data is None and has_contact(stay):
            data = collect(stay, 60)
        enriched = merge(stay, data)
        data = clean_rooms(data)
        rooms = (data or {}).get("rooms", [])
        return {
            "id": stay.id,
            "name": stay.name,
            "website": stay.website,
            "status": enriched.details.get("website_status", "no_website"),
            "before": missing(stay),
            "after": missing(enriched),
            "photos": len(enriched.photos),
            "room_count": len(rooms),
            "published_prices": sum(bool(r.get("rate")) for r in rooms),
            "amenities": enriched.amenities,
            "site": data or {"issues": ["No contact website"]},
        }

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(audit, stays))
    report = json.dumps(rows, indent=2, ensure_ascii=False)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report + "\n")
        for row in rows:
            print(
                row["name"],
                row["photos"],
                row["room_count"],
                row["published_prices"],
                row["amenities"][:3],
                row["site"].get("issues", [])[:2],
                flush=True,
            )
    else:
        print(report)


if __name__ == "__main__":
    main()
