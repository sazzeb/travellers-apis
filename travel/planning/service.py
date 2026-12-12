from collections import defaultdict
from functools import lru_cache

from fastapi import HTTPException

from travel.core.settings import settings
from travel.search.catalog import catalog, heritage_records
from travel.search.enrichment import typical_weather
from travel.search.geography import distance, find_city, gazetteer
from travel.search.intent import SearchRequest, interpret
from travel.search.release_signals import cell, signals_for
from .anchors import compare, diversified, in_scope
from .builder import filter_options
from .inventory import (
    NEIGHBORHOOD_KM,
    area_tags,
    inventory,
    nearby_interests,
    neighborhood,
    spatial_indexes,
    stays,
)
from .preferences import Preferences, canonical, start_date
from .places import Place
from .providers import shortlist_enrichment
from .responses import DetailedResult
from .scheduler import itinerary, themes


def options():
    return {
        "filters": filter_options(),
        "countries": [
            {"code": code, "name": row["name"], "continent": row["continentcode"]}
            for code, row in gazetteer()[1].items()
        ],
    }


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


def render_plan(anchor, places, trip, prefs, first, weather, local, event_status):
    s = anchor.stay
    days = itinerary(s, places, trip, prefs, first)
    visits = [v["place"] for d in days for v in d["stops"]]
    evidence = dict(anchor.matched)
    for place in visits:
        for tag in themes(place) & prefs.themes:
            evidence.setdefault(tag, place.name)
    missing = set(prefs.themes) - set(evidence)
    missing.update(anchor.unknown)
    flags = []
    if anchor.price_basis != "dated supplier quote":
        flags.append(
            f"Lodging cost basis: {anchor.price_basis}. Room availability, fees and bookability are not verified."
        )
    if (
        trip.hotel_cap_usd
        and anchor.costs["nightly_allowance_per_unit"] > trip.hotel_cap_usd
    ):
        flags.append(
            f"Estimated nightly lodging exceeds the USD {trip.hotel_cap_usd:g} cap."
        )
    if anchor.unknown:
        flags.append("Needs review: " + ", ".join(sorted(anchor.unknown)))
    if anchor.costs["over_by"]:
        flags.append(
            f"Estimate exceeds the requested budget by USD {anchor.costs['over_by']}."
        )
    if not first:
        flags.append(
            "Dates are flexible. Fixed-date events and weekday opening hours need exact dates."
        )
    indoor = next(
        (
            p
            for p in places
            if p.kind == "see"
            and "museums" in themes(p)
            and not prefs.excluded.intersection(themes(p))
        ),
        None,
    )
    reviewed = {}
    applied = set(evidence)
    if "stay_type" in evidence:
        applied.add(evidence["stay_type"])
    for group, section in (
        ("TRIP_STYLE", "Pace"),
        ("ACTIVITY_TIMES", "Suggested windows"),
        ("ACTIVITY_TIMES", "Availability rules"),
        ("SEARCH_RULES", "If a field is missing"),
    ):
        applied.update(canonical(v) for v in prefs.builder.labels(group, section))
    for group, labels in prefs.selected.items():
        unresolved = sorted(labels - applied)
        if unresolved:
            reviewed[group] = unresolved
    event = next((p for p in visits if p.kind == "event"), None)
    return {
        "id": s.id,
        "destination": s.city,
        "latitude": s.lat,
        "longitude": s.lon,
        "country": s.country,
        "accommodation": s,
        "lodging_price_basis": anchor.price_basis,
        "itinerary": days,
        "costs": anchor.costs,
        "weather": weather,
        "why_it_fits": evidence,
        "unconfirmed_preferences": sorted(missing),
        "flags": flags,
        "sources": [s.source],
        "local_data": local,
        "event": {
            "name": event.name,
            "venue": event.details.get("venue") or event.city,
            "url": event.booking_url,
            "date": event.event_start.date().isoformat(),
        }
        if event and event.event_start
        else None,
        "group_activity_idea": next(
            (v.name for v in visits if v.kind in {"see", "do", "event", "buy"}),
            "No suitable group outing confirmed",
        ),
        "rainy_day_idea": (indoor.name if indoor else "No verified indoor alternative")
        if trip.rainy_day
        else None,
        "preference_review": reviewed,
        "event_data_status": event_status,
    }


def search(request: SearchRequest) -> DetailedResult:
    try:
        trip, limit = interpret(request)
        prefs = Preferences.from_request(request, trip)
        first = start_date(request, trip)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    _, fares, year, prices, _ = catalog()
    countries = trip.countries or (
        []
        if trip.destination or prefs.builder.regions
        else sorted({find_city(g.city).country for g in trip.origins})
    )
    index = settings.search_data_dir / "places.sqlite"
    raw = settings.dataset_raw_dir / settings.unesco_input
    heritage, heritage_indexes = (
        heritage_sites(raw, raw.stat().st_mtime_ns)
        if "unesco" in prefs.themes and raw.is_file()
        else ([], {})
    )
    with inventory(index) as db:
        candidates = [s for s in stays(db, countries) if in_scope(s, trip, prefs)]
        tags = nearby_interests(
            candidates, area_tags(index, index.stat().st_mtime_ns), prefs.themes
        )
        if heritage_indexes:
            for identifier, matches in nearby_interests(candidates, heritage_indexes, {"unesco"}).items():
                tags[identifier].update(matches)
        eligible = (
            compare(s, trip, prefs, first, fares, prices, tags) for s in candidates
        )
        selected = diversified(
            (a for a in eligible if a), limit, prefs.builder.minimum_spacing_miles
        )
        neighborhoods = {
            a.stay.id: neighborhood(db, a.stay, NEIGHBORHOOD_KM) for a in selected
        }
    bases = [a.base for a in selected]
    weather = typical_weather(bases, trip.month) if request.live_data and bases else {}
    local, status = signals_for(bases, trip) if bases else ({}, "not queried")
    result = []
    notes = [
        "Each result is a separate trip, based at one named accommodation. Times are local suggestions, not reservations.",
        "Day 1 and checkout day are included. Travel legs are distance-based estimates, not routed ETAs.",
        "Published prices and guide descriptions may be outdated. Unreported fields are unknown, not confirmations.",
        "Hotel, meal and activity allowances are estimates; only a matching unexpired supplier quote prices a stay for the selected party.",
        "Guide listings adapted from English Wikivoyage contributors (CC BY-SA 4.0). Each listing links to its source; Commons images have separate licenses.",
    ]
    wants_events = bool(
        prefs.selected.get("EVENTS_NIGHTLIFE")
        or prefs.themes & {"comedy", "festival", "music", "sports", "nightlife"}
    )
    enriched, enrichment_notes = shortlist_enrichment(
        [a.stay for a in selected],
        first,
        trip.nights,
        wants_events,
        request.live_data,
        NEIGHBORHOOD_KM,
    )
    notes.extend(enrichment_notes)
    for a in selected:
        s = a.stay
        places = neighborhoods[s.id]
        places.extend(
            p
            for p in heritage
            if p.country == s.country
            and distance(s.lat, s.lon, p.lat, p.lon) <= NEIGHBORHOOD_KM
        )
        additions, event_status = enriched[s.id]
        places.extend(additions)
        result.append(
            render_plan(
                a,
                places,
                trip,
                prefs,
                first,
                weather.get(s.id),
                local.get(cell(a.base), {}),
                event_status,
            )
        )
    if len(result) < limit:
        notes.append(
            "Fewer distinct stays satisfied the geographic, spacing and selection rules; no substitute countries or invented hotels were added."
        )
    return {
        "interpreted": trip,
        "builder": prefs.builder,
        "requested_limit": limit,
        "recommendations": result,
        "notes": notes,
        "model": {
            "fare_reference_year": year,
            "ranking": "Lodging evidence and local interests, budget, ratings and domestic affordability; balanced by country and city.",
            "fare_ranges": "Domestic DOT LightGBM market estimates; other routes use planning allowances.",
        },
        "offline_release": status,
        "ticketmaster_sample": "see event_data_status per itinerary",
    }
