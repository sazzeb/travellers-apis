"""Filter stay inventory and attach local evidence before requesting provider data."""

import sqlite3
from collections import defaultdict
from datetime import timedelta
from functools import lru_cache

from travel.catalog.event_store import event_city_hints
from travel.search.catalog import heritage_records
from travel.search.geography import normalize

from .anchors import in_scope
from .hotel_sites import (
    listed_url,
    with_cached_sites,
)
from .inventory import (
    area_tags,
    nearby_interests,
    spatial_indexes,
    stays,
)
from .places import Place
from .preferences import canonical


@lru_cache(maxsize=1)
def heritage_sites(path, revision):
    sites = []
    for row in heritage_records(path):
        point = row.get("geo_point_2d")
        if not point:
            continue
        for country in row.get("iso_codes") or []:
            sites.append(
                Place(
                    id=f"unesco:{row['id_no']}",
                    name=row["name_en"],
                    kind="see",
                    tags=["unesco"],
                    lat=point["lat"],
                    lon=point["lon"],
                    city="",
                    country=country,
                    description=row.get("short_description_en"),
                    source=f"https://whc.unesco.org/en/list/{row['id_no']}/",
                    attribution="UNESCO World Heritage Centre",
                )
            )
    points = defaultdict(list)
    for site in sites:
        points[site.country, "unesco"].append((site.lat, site.lon))
    return sites, spatial_indexes(points)


def select_candidate_stays(db, countries, trip, prefs, selected_stay, audit_limit, audit_stays):
    candidates = []
    omitted_no_url = 0
    inventory_stays = [selected_stay] if selected_stay else stays(db, countries)
    for stay in inventory_stays:
        if selected_stay and countries and stay.country not in countries:
            continue
        if not in_scope(stay, trip, prefs):
            continue
        url = listed_url(stay)
        if not url:
            omitted_no_url += 1
            continue
        if url != stay.website and url != stay.booking_url:
            stay = stay.model_copy(update={"website": url})
        candidates.append(stay)
    if audit_limit is not None and audit_stays is not None:
        candidates = [audit_stays[s.id] for s in candidates if s.id in audit_stays]
    elif prefs.builder.include_alternatives and audit_limit is None:
        candidates = with_cached_sites(candidates)
    return candidates, omitted_no_url


def collect_interest_tags(candidates, index, prefs, heritage_indexes, first, nights):
    tags = nearby_interests(
        candidates, area_tags(index, index.stat().st_mtime_ns), prefs.discovery_tags
    )
    if heritage_indexes:
        for identifier, matches in nearby_interests(
            candidates, heritage_indexes, {"unesco"}
        ).items():
            tags[identifier].update(matches)
    if first and prefs.wants_events:
        try:
            hints = event_city_hints(first, first + timedelta(days=nights))
        except sqlite3.Error:
            hints = {}  # Optional snapshot; normal enrichment reports availability.
        city_tags = {key: {canonical(v) for v in values} for key, values in hints.items()}
        if city_tags:
            for stay in candidates:
                tags[stay.id].update(city_tags.get((normalize(stay.city), stay.country), ()))
    return tags
