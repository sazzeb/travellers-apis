import sqlite3
from collections import Counter, defaultdict
from datetime import timedelta
from functools import lru_cache

from fastapi import HTTPException

from travel.catalog.event_store import event_city_hints
from travel.core.settings import settings
from travel.search.airports import departure_city
from travel.search.catalog import catalog, heritage_records
from travel.search.enrichment import typical_weather
from travel.search.flights import attach_round_trips
from travel.search.geography import KM_PER_MILE, distance, gazetteer, normalize
from travel.search.intent import SearchRequest, interpret
from travel.search.release_signals import cell, signals_for

from .activity_prices import enrich_prices
from .anchors import compare, diversified, in_scope
from .builder import filter_options, recover_form_choices
from .fit import exact_match, plan_rank, reviewable
from .foursquare import enrich_stay, local_places, merge_nearby
from .hotel_sites import (
    enrich_shortlist,
    has_contact,
    listed_url,
    stay_evidence,
    with_cached_sites,
)
from .inventory import (
    NEIGHBORHOOD_KM,
    area_tags,
    inventory,
    nearby_interests,
    neighborhood,
    spatial_indexes,
    stays,
)
from .meal_suggestions import suggest_meals
from .places import Place
from .plan_summary import render_plan
from .preferences import Preferences, canonical, start_date
from .providers import (
    check_scheduled_tickets,
    nearby_matches,
    shortlist_enrichment,
    start_event_lookups,
)
from .responses import DetailedResult
from .stay_details import enrich_photos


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


def spaced(items, limit, miles, get_stay):
    """Apply map spacing after scoring competing hotels in the same neighborhood."""
    chosen = []
    for item in items:
        stay = get_stay(item)
        if all(distance(stay.lat, stay.lon, get_stay(other).lat, get_stay(other).lon)
               >= miles * KM_PER_MILE for other in chosen):
            chosen.append(item)
            if len(chosen) == limit:
                break
    return chosen


def search(request: SearchRequest) -> DetailedResult:
    return _plan(request)


def _plan(request: SearchRequest, *, audit_limit: int | None = None, audit_stays=None,
          selected_stay: Place | None = None):
    """Only the local audit may widen the shortlist; never expand live provider calls."""
    if audit_limit is not None and (request.live_data or not 100 <= audit_limit <= 1000):
        raise ValueError("Audit requires offline planning and 100–1000 results")
    try:
        request = recover_form_choices(request)
        trip, limit = interpret(request)
        if audit_limit is not None:
            limit = audit_limit
        prefs = Preferences.from_request(request, trip)
        first = start_date(request, trip)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    allow_review = (
        prefs.builder.exact_matches_only and prefs.builder.include_alternatives
        and not prefs.strict
    )
    _, fares, year, prices, _ = catalog()
    countries = trip.countries or (
        []
        if trip.destination or prefs.builder.regions or prefs.builder.cities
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
        rejected = Counter()
        eligible = (compare(s, trip, prefs, first, fares, prices, tags, reprice and strict_budget,
                            defer_rating=premium, rejected=rejected)
                    for s in candidates)
        # Inspect a bounded reserve before applying final spacing. A failed
        # domain should not rule out a neighboring hotel with useful evidence.
        inspect_sites = request.live_data and prefs.builder.include_alternatives
        fare_limit = limit * 2 if reprice and strict_budget else limit
        # Check extra local options only. Never expand the live provider shortlist.
        budgeted = bool(trip.total_budget_usd or trip.per_person_budget_usd)
        local_limit = max(fare_limit, limit * 2 if prefs.discovery_tags or budgeted else limit,
                          8 if budgeted else 0)
        if inspect_sites:
            local_limit = max(local_limit, limit * 2)
        check_ratings = premium and (prefs.rating is not None or prefs.builder.require_complete_stay)
        # A nearby alternative can still qualify if the first hotel's rating is too low.
        pool = [a for a in eligible if a]
        if (request.live_data and prefs.builder.include_alternatives and not pool
                and candidates and rejected["step_free"] == len(candidates)):
            # Missing evidence used to prevent a website check altogether.
            # Inspect at most one normal shortlist. Only a full second pass
            # with positive evidence can admit one of these stays.
            probes = [
                s for s in candidates if not s.details.get("website_status") and has_contact(s)
                and (not prefs.stay_types or not s.stay_type or canonical(s.stay_type) in prefs.stay_types
                     or ("hotel" in prefs.stay_types and s.stay_type == "boutique hotel"))
            ]
            probes.sort(key=lambda s: (
                bool({"accessible room", "step free", "wheelchair accessible route"}
                     & {canonical(a) for a in s.amenities}),
                len(tags.get(s.id, set()) & prefs.discovery_tags),
                bool(s.website),
            ), reverse=True)
            checked = enrich_shortlist(probes[:min(10, limit)], live=True)
            for stay in checked:
                if "step free entrance" in {canonical(a) for a in stay.amenities}:
                    rejected["step_free"] -= 1
                    hit = compare(stay, trip, prefs, first, fares, prices, tags, reprice and strict_budget,
                                  defer_rating=premium, rejected=rejected)
                    if hit:
                        pool.append(hit)
        selected = diversified(
            pool,
            local_limit * 2 if check_ratings else local_limit,
            0 if check_ratings else prefs.builder.minimum_spacing_miles,
        )
        if inspect_sites and len(selected) < local_limit:
            # Keep the geographic sample; nearby properties can stand in for
            # a failed site, but can never bypass final minimum spacing.
            picked = {a.stay.id for a in selected}
            reserves = [a for a in pool if a.stay.id not in picked]
            selected.extend(diversified(reserves, local_limit - len(selected), 0))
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
            if allow_review:
                # Don't exhaust the live lookup limit on hotels with no feasible
                # stops when another shortlisted stay already has a day plan.
                return (reviewable(plan, trip.nights), plan_rank(plan))
            return plan_rank(plan)
        ordered = sorted(selected, key=local_rank, reverse=True)
        selected = spaced(ordered, fare_limit, prefs.builder.minimum_spacing_miles, lambda a: a.stay)
        if inspect_sites:
            picked = {a.stay.id for a in selected}
            reserves = [a for a in ordered if a.stay.id not in picked]
            selected.extend(reserves[:max(0, 2 * limit - len(selected))])
        # Overlap venue discovery with independent stay and transport checks.
        enrich_prices([{"itinerary": previews[a.stay.id]} for a in selected[:limit]], True, seconds=0)
    if inspect_sites:
        refreshed = []
        evidence = {}
        inspected = enrich_shortlist([a.stay for a in selected], live=True)
        for anchor, stay in zip(selected, enrich_photos(inspected)):
            # Recheck exclusions and minimum ratings with the new evidence.
            if stay is not anchor.stay:
                anchor = compare(stay, trip, prefs, first, fares, prices, tags, reprice and strict_budget)
            status = stay.details.get("website_status")
            if status == "unverified_property":
                continue
            # A pending task is not evidence. Its results will still be cached
            # for the next search even if this website never finishes in time.
            if anchor and (any(facts := stay_evidence(anchor.stay)) or selected_stay):
                evidence[stay.id] = facts
                refreshed.append(anchor)
        # Preserve the original fit order within each evidence tier. Check the
        # same geographic limits again after replacing inaccessible properties.
        def evidence_rank(anchor):
            # Do not promote a nicer photo above budget, required preferences,
            # a matching supplier quote or the ability to schedule a visit.
            days = previews.get(anchor.stay.id)
            scheduled = days is None or any(day["stops"] for day in days)
            return (anchor.score[0][:4], bool(anchor.stay.quote), scheduled,
                    evidence[anchor.stay.id])

        selected = spaced(
            sorted(refreshed, key=evidence_rank, reverse=True),
            fare_limit, prefs.builder.minimum_spacing_miles, lambda a: a.stay,
        )
    attach_round_trips([(a.base, a.costs) for a in selected], request, trip, first)
    # A known total above the spendable ceiling is not a viable recommendation.
    # Retain incomplete estimates as flagged fallbacks unless the user requires certainty.
    over_budget = [a for a in selected if a.costs["over_by"] and a.costs["compared_amount"] is not None]
    selected = [a for a in selected if not a.costs["over_by"] or a.costs["compared_amount"] is None]
    # A missing route price can make a supplied budget unverifiable too.
    # Keep unknown totals for review only, never a known overrun.
    if strict_budget:
        selected = [
            a for a in selected
            if a.costs["budget_status"] == "within_estimated_budget"
            or (allow_review and a.costs["budget_status"] == "unknown" and not a.costs["over_by"])
        ]
        if request.live_data:
            selected = selected[:limit]
    events = start_event_lookups(
        [a.stay for a in selected], first, trip.nights, prefs.wants_events, request.live_data
    )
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
        events=events,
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
                days=None if additions or reprice or any(
                    r.get("flight_offer") for r in a.costs["routes"]
                ) else previews.get(s.id),
            )
        )
    if prefs.builder.additional_preferences:
        notes.append("Unverified selections: " + ", ".join(prefs.builder.additional_preferences))
    alternatives = []
    if prefs.builder.exact_matches_only:
        candidates_for_review = result
        result = [
            plan for plan in result
            if not prefs.builder.additional_preferences
            and (not strict_budget or plan["costs"]["budget_status"] == "within_estimated_budget")
            and exact_match(plan, trip.nights)
        ]
        if not result:
            notes.append("No shortlisted itinerary confirmed all selections and required details.")
            if allow_review:
                eligible_plans = [p for p in candidates_for_review if reviewable(p, trip.nights)]
                if not eligible_plans:
                    # A genuine sourced stay is still useful when no nearby stop
                    # fits. Preserve the requested dates and leave free days empty.
                    eligible_plans = [
                        p for p in candidates_for_review
                        if reviewable(p, trip.nights, stay_only=True)
                    ]
                    if eligible_plans:
                        notes.append("Showing stays only. No activities could be scheduled with these filters.")
                alternatives = spaced(sorted(eligible_plans, key=plan_rank, reverse=True), limit,
                                      prefs.builder.minimum_spacing_miles, lambda p: p["accommodation"])
                if strict_budget and any(p["costs"]["budget_status"] == "unknown" for p in alternatives):
                    notes.append(
                        "Transport costs are incomplete. Budget compliance is unverified."
                        if budgeted else "No budget amount supplied. Budget compliance is unverified."
                    )
    result = spaced(sorted(result, key=plan_rank, reverse=True), limit,
                    prefs.builder.minimum_spacing_miles, lambda plan: plan["accommodation"])
    if request.live_data and settings.ticketmaster_inventory_api_key:
        check_scheduled_tickets(result or alternatives, notes)
    for plan in result or alternatives:
        suggest_meals(plan, neighborhoods[plan["id"]], trip, prefs)
    enrich_prices(result or alternatives, request.live_data)
    no_match_reason = None
    if not result and not alternatives:
        if not candidates and omitted_no_url:
            no_match_reason = "No stays here listed a usable property or booking URL. Try a nearby destination."
        elif not candidates:
            no_match_reason = "No stays were listed for this destination. Try a nearby city or country."
        elif inspect_sites and pool and not refreshed:
            no_match_reason = "No shortlisted stay had usable property details. Try again later or choose a nearby destination."
        elif rejected["step_free"] == len(candidates):
            no_match_reason = (
                "No stay we checked confirmed a step-free entrance. Your accessibility requirement "
                "is still applied. Try a nearby destination or confirm access directly with a property."
            )
        elif prefs.strict and strict_budget:
            no_match_reason = (
                "Strict filters require a verified total trip price. The available costs include "
                "estimates. Choose “Show as needs review” to see alternatives separately."
            )
        elif prefs.strict:
            no_match_reason = (
                "No itinerary confirmed every required detail. To see unverified alternatives "
                "separately, choose “Show as needs review” in Search rules."
            )
        elif (not pool and rejected["budget"]) or over_budget:
            no_match_reason = (
                "The budget ruled out stays for this trip. Try fewer nights, different dates "
                "or a higher budget. Estimates are not booking prices."
            )
        elif "verified access only" in prefs.selected.get("SEARCH_RULES", set()) or (
            "Verified details only" in prefs.builder.labels("ACCESSIBILITY")
        ):
            no_match_reason = "No stay met all filters with verified access details. Try a nearby destination."
    if len(result or alternatives) < limit:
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
        "alternatives": alternatives,
        "no_match_reason": no_match_reason,
        "notes": notes,
        "model": {
            "fare_reference_year": year,
            "ranking": "Spendable budget, requested events, category coverage, interests, matched filters, preference gaps, experience quality and lower cost. Upgrades optimized jointly per itinerary.",
            "fare_ranges": "Domestic DOT LightGBM market estimates; other routes use planning allowances.",
        },
        "offline_release": status,
        "ticketmaster_sample": "see event_data_status per itinerary",
    }
