from collections import defaultdict
from datetime import timedelta
from functools import lru_cache
import sqlite3

from fastapi import HTTPException

from travel.core.settings import settings
from travel.catalog.event_store import event_city_hints
from travel.search.catalog import catalog, heritage_records
from travel.search.airports import departure_city
from travel.search.enrichment import typical_weather
from travel.search.geography import distance, gazetteer, normalize
from travel.search.flights import attach_round_trips
from travel.search.intent import SearchRequest, interpret
from travel.search.release_signals import cell, signals_for
from .anchors import compare, diversified, in_scope
from .builder import filter_options, recover_form_choices
from .fit import plan_rank, trip_fit
from .experience import optimize, score_experience, themes
from .foursquare import enrich_stay, local_places, merge_nearby
from .inventory import (
    NEIGHBORHOOD_KM,
    area_tags,
    inventory,
    nearby_interests,
    neighborhood,
    spatial_indexes,
    stays,
)
from .preferences import GROUPS, Preferences, canonical, start_date
from .places import Place
from .providers import check_scheduled_tickets, nearby_matches, shortlist_enrichment
from .responses import DetailedResult
from .scheduler import itinerary


def options():
    return {
        "filters": filter_options(),
        "departure": {"label": "Departure from", "required": True, "builder_field": "departure_from",
                      "example": "DFW", "multi_origin_field": "constraints.origins"},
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


def render_plan(anchor, places, trip, prefs, first, weather, local, event_status, days=None):
    s = anchor.stay
    if days is None:
        days = itinerary(s, places, trip, prefs, first, anchor.costs)
    visits = [v["place"] for d in days for v in d["stops"]]
    evidence = dict(anchor.matched)
    for day in days:
        for stop in day["stops"]:
            place = stop["place"]
            if place.kind in {"see", "do", "buy", "event"} and "morning" in prefs.themes and stop["start"] < "12:00":
                evidence.setdefault("morning", place.name)
            if "culture" in prefs.themes and themes(place) & {"museums", "gallery", "unesco", "monuments", "architecture"}:
                evidence.setdefault("culture", place.name)
    costs, chosen = optimize(anchor, days, trip, prefs)
    flags = []
    extras = {item["place_id"]: item.get("tags", set()) for item in chosen}
    matched = {}
    for place in [s, *visits]:
        tags = themes(place) | extras.get(place.id, set())
        if place is s:
            tags.update(anchor.matched)
        else:
            for tag in prefs.interests_at(place, tags):
                evidence.setdefault(tag, place.name)
        for group, section, tag in sorted(prefs.matches(place, tags)):
            values = matched.setdefault(group, {}).setdefault(section, [])
            if tag not in values:
                values.append(tag)
    missing = (prefs.themes - set(evidence)) | anchor.unknown
    fit = trip_fit(s, visits, prefs, anchor.price_basis == "dated supplier quote", evidence)
    experience = score_experience(anchor, days, trip, prefs, fit, costs, chosen)
    experience["matched_filters"] = matched
    if costs.get("shopping_allowance_usd"):
        flags.append("Shopping allowance is for party purchases, not a verified merchandise price.")
    if experience["upgrades"]:
        flags.append("Selected upgrades are incremental estimates, not included in any base supplier quote.")
    if experience["unpriced_stops"]:
        flags.append("Some stops lack individual prices. Confirm costs before booking.")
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
    if costs["over_by"]:
        flags.append(
            f"Estimate exceeds the spendable budget by USD {costs['over_by']}."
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
        ("ACTIVITY_TIMES", "Earliest start"),
        ("ACTIVITY_TIMES", "Latest start"),
        ("BUDGET_CURRENCY", "Apply to"),
        ("BUDGET_CURRENCY", "Currency"),
        ("SEARCH_RULES", "If a field is missing"),
    ):
        applied.update(canonical(v) for v in prefs.builder.labels(group, section))
    if first:
        applied.update(canonical(v) for v in prefs.builder.labels("ACTIVITY_TIMES", "Days of week"))
    if {"markets", "culture", "morning"} <= evidence.keys():
        applied.add("markets, culture and morning activities")
    if costs["budget_status"] == "within_estimated_budget":
        applied.update({"within total trip budget", "hard cap"})
    for group, labels in prefs.selected.items():
        confirmed = {tag for values in experience["matched_filters"].get(group, {}).values()
                     for tag in values}
        if group == "SHOPPING":
            confirmed.update(canonical(v) for v in prefs.builder.labels(group, "Purchase budget")
                             if v != "Custom amount" or prefs.builder.shopping_budget_usd is not None)
        scoped = {tag for g, _, tag in prefs.priorities if g == group}
        unresolved = sorted(labels - confirmed - (applied - scoped if group in GROUPS else applied))
        if unresolved:
            reviewed[group] = unresolved
    event = next((p for p in visits if p.kind == "event"), None)
    if prefs.wants_events and not event:
        flags.append("No matching event was scheduled. Check dates, time windows and event availability.")
    if event:
        flags.append("Ticket estimates use supplied USD prices or range ceilings. Unknown tickets and fees may cost extra.")
    return {
        "fit": fit,
        "experience": experience,
        "id": s.id,
        "destination": s.city,
        "latitude": s.lat,
        "longitude": s.lon,
        "country": s.country,
        "accommodation": s,
        "lodging_price_basis": anchor.price_basis,
        "itinerary": days,
        "costs": costs,
        "weather": weather,
        "why_it_fits": evidence,
        "unconfirmed_preferences": sorted(missing),
        "flags": flags,
        "sources": list(dict.fromkeys(p.source for p in [s, *visits])),
        "local_data": local,
        "event": {
            "name": event.name,
            "venue": event.details.get("venue") or event.city,
            "url": event.booking_url,
            "availability_url": event.details.get("availability_url"),
            "date": event.event_start.date().isoformat(),
            "starts_at": event.event_start.isoformat(),
            "ends_at": event.event_end.isoformat() if event.event_end else None,
            "category": event.event_category,
            "photos": event.photos,
            "seat_map": event.seat_map,
            "price_ranges": event.details.get("priceRanges") or [],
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


def spaced(items, limit, miles, get_stay):
    """Apply map spacing after scoring competing hotels in the same neighborhood."""
    chosen = []
    for item in items:
        stay = get_stay(item)
        if all(distance(stay.lat, stay.lon, get_stay(other).lat, get_stay(other).lon)
               >= miles * 1.609344 for other in chosen):
            chosen.append(item)
            if len(chosen) == limit:
                break
    return chosen


def search(request: SearchRequest) -> DetailedResult:
    try:
        request = recover_form_choices(request)
        trip, limit = interpret(request)
        prefs = Preferences.from_request(request, trip)
        first = start_date(request, trip)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    _, fares, year, prices, _ = catalog()
    countries = trip.countries or (
        []
        if trip.destination or prefs.builder.regions
        else sorted({departure_city(g.city).country for g in trip.origins})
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
            candidates, area_tags(index, index.stat().st_mtime_ns), prefs.discovery_tags
        )
        if heritage_indexes:
            for identifier, matches in nearby_interests(candidates, heritage_indexes, {"unesco"}).items():
                tags[identifier].update(matches)
        if first and prefs.wants_events:
            try:
                hints = event_city_hints(first, first + timedelta(days=trip.nights))
            except sqlite3.Error:
                hints = {}  # Optional snapshot; normal enrichment reports availability.
            city_tags = {key: {canonical(v) for v in values} for key, values in hints.items()}
            if city_tags:
                for stay in candidates:
                    tags[stay.id].update(city_tags.get((normalize(stay.city), stay.country), ()))
        reprice = bool(trip.mode == "fly" and first and request.live_data and settings.skyscanner_api_key)
        strict_budget = "within total trip budget" in prefs.required
        premium = bool(request.live_data and settings.foursquare_places_api_key
                       and settings.foursquare_places_profile == "premium")
        eligible = (compare(s, trip, prefs, first, fares, prices, tags, reprice and strict_budget,
                            defer_rating=premium)
                    for s in candidates)
        # Only look up a bounded shortlist, never the entire lodging inventory.
        fare_limit = limit * 2 if reprice and strict_budget else limit
        # Check extra local options only. Never expand the live provider shortlist.
        budgeted = bool(trip.total_budget_usd or trip.per_person_budget_usd)
        local_limit = max(fare_limit, limit * 2 if prefs.discovery_tags or budgeted else limit,
                          8 if budgeted else 0)
        check_ratings = premium and (prefs.rating is not None or prefs.builder.require_complete_stay)
        # A nearby alternative can still qualify if the first hotel's rating is too low.
        pool = [a for a in eligible if a]
        selected = diversified(
            pool,
            local_limit * 2 if check_ratings else local_limit,
            0 if check_ratings else prefs.builder.minimum_spacing_miles,
        )
        if budgeted:
            # Include the best individual contenders as well as the geographic sample.
            # This is entirely local and does not multiply external requests.
            ids = {a.stay.id for a in selected}
            selected.extend(a for a in sorted(pool, key=lambda a: a.score, reverse=True)[:local_limit]
                            if a.stay.id not in ids)
        # One area search per trip, never a request per hotel, stop or photo.
        can_enrich = selected and (reprice or not selected[0].costs["over_by"])
        nearby = local_places(selected[0].stay) if request.live_data and can_enrich else []
        if premium and nearby:
            for anchor in selected:
                anchor.stay = enrich_stay(anchor.stay, nearby)
        if check_ratings:
            checked = (compare(a.stay, trip, prefs, first, fares, prices, tags, reprice and strict_budget)
                       for a in selected)
            selected = [a for a in checked if a]
        neighborhoods = {
            a.stay.id: neighborhood(db, a.stay, NEIGHBORHOOD_KM) for a in selected
        }
    for anchor in selected:
        s = anchor.stay
        if nearby:
            merge_nearby(neighborhoods[s.id], nearby_matches(s, nearby, NEIGHBORHOOD_KM))
        neighborhoods[s.id].extend(
            p for p in heritage if p.country == s.country
            and distance(s.lat, s.lon, p.lat, p.lon) <= NEIGHBORHOOD_KM
        )
    previews = {}
    if request.live_data and (len(selected) > fare_limit or check_ratings or budgeted):
        def local_rank(anchor):
            plan = render_plan(anchor, neighborhoods[anchor.stay.id], trip, prefs,
                               first, None, {}, "not requested")
            previews[anchor.stay.id] = plan["itinerary"]
            return plan_rank(plan)
        selected = spaced(sorted(selected, key=local_rank, reverse=True), fare_limit,
                          prefs.builder.minimum_spacing_miles, lambda a: a.stay)
    attach_round_trips([(a.base, a.costs) for a in selected], request, trip, first)
    # A known total above the spendable ceiling is not a viable recommendation.
    # Retain incomplete estimates as flagged fallbacks unless the user requires certainty.
    over_budget = [a for a in selected if a.costs["over_by"] and a.costs["compared_amount"] is not None]
    selected = [a for a in selected if not a.costs["over_by"] or a.costs["compared_amount"] is None]
    if strict_budget:
        selected = [a for a in selected if a.costs["budget_status"] == "within_estimated_budget"]
        if request.live_data:
            selected = selected[:limit]
    bases = [a.base for a in selected]
    weather = typical_weather(bases, trip.month) if request.live_data and bases else {}
    local, status = signals_for(bases, trip) if bases else ({}, "not queried")
    result = []
    notes = [
        "Each result is a separate trip, based at one named accommodation. Times are local suggestions, not reservations.",
        "Transport budgets cover a round trip by the first selected arrival method. Baggage, local transfers, port fees, tolls and rental charges are not separately priced unless supplied in transport_extras_usd. Confirm fare conditions at checkout.",
        "Day 1 and checkout day are included. Travel legs are distance-based estimates, not routed ETAs.",
        "Published prices and guide descriptions may be outdated. Unreported fields are unknown, not confirmations.",
        "Hotel, meal and activity allowances are estimates; only a matching unexpired supplier quote prices a stay for the selected party.",
        "Guide listings adapted from English Wikivoyage contributors (CC BY-SA 4.0). Each listing links to its source; Commons images have separate licenses.",
    ]
    if over_budget:
        notes.append("Excluded estimates above the spendable budget. Lowest excluded estimate: "
                     f"USD {min(a.costs['compared_amount'] for a in over_budget):,.2f}.")
    enriched, enrichment_notes = shortlist_enrichment(
        [a.stay for a in selected],
        first,
        trip.nights,
        prefs.wants_events,
        request.live_data,
        NEIGHBORHOOD_KM,
    )
    if nearby is None:
        notes.append("Foursquare enrichment unavailable.")
    notes.extend(enrichment_notes)
    for a in selected:
        s = a.stay
        places = neighborhoods[s.id]
        additions, event_status = enriched[s.id]
        merge_nearby(places, additions)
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
                days=None if additions or reprice else previews.get(s.id),
            )
        )
    result = spaced(sorted(result, key=plan_rank, reverse=True), limit,
                    prefs.builder.minimum_spacing_miles, lambda plan: plan["accommodation"])
    if request.live_data and settings.ticketmaster_inventory_api_key:
        check_scheduled_tickets(result, notes)
    if len(result) < limit:
        if prefs.builder.require_complete_stay:
            notes.append("Complete stays require a guest rating, a booking link and multiple photos. Missing fields were not invented.")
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
            "ranking": "Spendable budget, requested events, category coverage, interests, matched filters, preference gaps, experience quality and lower cost. Upgrades optimized jointly per itinerary.",
            "fare_ranges": "Domestic DOT LightGBM market estimates; other routes use planning allowances.",
        },
        "offline_release": status,
        "ticketmaster_sample": "see event_data_status per itinerary",
    }
