from collections import Counter

from fastapi import HTTPException

from travel.core.settings import settings
from travel.planning.result_selection import (
    filter_by_budget,
    no_match_message,
    select_recommendations,
    spaced,
)
from travel.planning.shortlist import (
    collect_interest_tags,
    heritage_sites,
    select_candidate_stays,
)
from travel.search.airports import departure_city
from travel.search.catalog import catalog
from travel.search.enrichment import typical_weather
from travel.search.flights import attach_round_trips
from travel.search.geography import distance, gazetteer
from travel.search.intent import SearchRequest, interpret
from travel.search.release_signals import cell, signals_for

from .activity_prices import enrich_prices
from .anchors import compare, diversified
from .builder import filter_options, recover_form_choices
from .fit import plan_rank, reviewable
from .foursquare import enrich_stay, local_places, merge_nearby
from .hotel_sites import (
    enrich_shortlist,
    has_contact,
    stay_evidence,
)
from .inventory import (
    NEIGHBORHOOD_KM,
    inventory,
    neighborhood,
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
        "departure": {
            "label": "Departure from",
            "required": True,
            "builder_field": "departure_from",
            "example": "DFW",
            "multi_origin_field": "constraints.origins",
        },
        "countries": [
            {"code": code, "name": row["name"], "continent": row["continentcode"]}
            for code, row in gazetteer()[1].items()
        ],
    }


def search(request: SearchRequest) -> DetailedResult:
    return _plan(request)


def _plan(
    request: SearchRequest,
    *,
    audit_limit: int | None = None,
    audit_stays=None,
    selected_stay: Place | None = None,
):
    """Only the local audit may widen the shortlist; never expand live provider calls."""
    if audit_limit is not None and (request.live_data or not 100 <= audit_limit <= 1000):
        raise ValueError("Audit requires offline planning and 100–1000 results")
    try:
        request = recover_form_choices(request)
        trip, limit = interpret(request)
        if audit_limit is not None:
            limit = audit_limit
        preferences = Preferences.from_request(request, trip)
        trip_start = start_date(request, trip)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    allow_review = (
        preferences.builder.exact_matches_only
        and preferences.builder.include_alternatives
        and not preferences.strict
    )
    _, fares, year, prices, _ = catalog()
    countries = trip.countries or (
        []
        if trip.destination or preferences.builder.regions or preferences.builder.cities
        else sorted({departure_city(origin.city).country for origin in trip.origins})
    )
    inventory_path = settings.search_data_dir / "places.sqlite"
    heritage_file = settings.dataset_raw_dir / settings.unesco_input
    heritage, heritage_indexes = (
        heritage_sites(heritage_file, heritage_file.stat().st_mtime_ns)
        if "unesco" in preferences.themes and heritage_file.is_file()
        else ([], {})
    )
    with inventory(inventory_path) as db:
        candidates, omitted_no_url = select_candidate_stays(
            db, countries, trip, preferences, selected_stay, audit_limit, audit_stays
        )
        tags = collect_interest_tags(
            candidates, inventory_path, preferences, heritage_indexes, trip_start, trip.nights
        )
        reprice = bool(
            trip.mode == "fly" and trip_start and request.live_data and settings.skyscanner_api_key
        )
        strict_budget = "within total trip budget" in preferences.required
        use_premium_ratings = bool(
            request.live_data
            and settings.foursquare_places_api_key
            and settings.foursquare_places_profile == "premium"
        )
        rejected = Counter()
        eligible = (
            compare(
                stay,
                trip,
                preferences,
                trip_start,
                fares,
                prices,
                tags,
                reprice and strict_budget,
                defer_rating=use_premium_ratings,
                rejected=rejected,
            )
            for stay in candidates
        )
        # Inspect a bounded reserve before applying final spacing. A failed
        # domain should not rule out a neighboring hotel with useful evidence.
        inspect_sites = request.live_data and preferences.builder.include_alternatives
        fare_limit = limit * 2 if reprice and strict_budget else limit
        # Check extra local options only. Never expand the live provider shortlist.
        budgeted = bool(trip.total_budget_usd or trip.per_person_budget_usd)
        local_limit = max(
            fare_limit,
            limit * 2 if preferences.discovery_tags or budgeted else limit,
            8 if budgeted else 0,
        )
        if inspect_sites:
            local_limit = max(local_limit, limit * 2)
        check_ratings = use_premium_ratings and (
            preferences.rating is not None or preferences.builder.require_complete_stay
        )
        # A nearby alternative can still qualify if the first hotel's rating is too low.
        eligible_stays = [anchor for anchor in eligible if anchor]
        if (
            request.live_data
            and preferences.builder.include_alternatives
            and not eligible_stays
            and candidates
            and rejected["step_free"] == len(candidates)
        ):
            # Missing evidence used to prevent a website check altogether.
            # Inspect at most one normal shortlist. Only a full second pass
            # with positive evidence can admit one of these stays.
            probes = [
                stay
                for stay in candidates
                if not stay.details.get("website_status")
                and has_contact(stay)
                and (
                    not preferences.stay_types
                    or not stay.stay_type
                    or canonical(stay.stay_type) in preferences.stay_types
                    or ("hotel" in preferences.stay_types and stay.stay_type == "boutique hotel")
                )
            ]
            probes.sort(
                key=lambda stay: (
                    bool(
                        {"accessible room", "step free", "wheelchair accessible route"}
                        & {canonical(amenity) for amenity in stay.amenities}
                    ),
                    len(tags.get(stay.id, set()) & preferences.discovery_tags),
                    bool(stay.website),
                ),
                reverse=True,
            )
            checked = enrich_shortlist(probes[: min(10, limit)], live=True)
            for stay in checked:
                if "step free entrance" in {canonical(amenity) for amenity in stay.amenities}:
                    rejected["step_free"] -= 1
                    hit = compare(
                        stay,
                        trip,
                        preferences,
                        trip_start,
                        fares,
                        prices,
                        tags,
                        reprice and strict_budget,
                        defer_rating=use_premium_ratings,
                        rejected=rejected,
                    )
                    if hit:
                        eligible_stays.append(hit)
        selected = diversified(
            eligible_stays,
            local_limit * 2 if check_ratings else local_limit,
            0 if check_ratings else preferences.builder.minimum_spacing_miles,
        )
        if inspect_sites and len(selected) < local_limit:
            # Keep the geographic sample; nearby properties can stand in for
            # a failed site, but can never bypass final minimum spacing.
            picked = {anchor.stay.id for anchor in selected}
            reserves = [anchor for anchor in eligible_stays if anchor.stay.id not in picked]
            selected.extend(diversified(reserves, local_limit - len(selected), 0))
        if budgeted:
            # Include the best individual contenders as well as the geographic sample.
            # This is entirely local and does not multiply external requests.
            selected_ids = {anchor.stay.id for anchor in selected}
            selected.extend(
                anchor
                for anchor in sorted(eligible_stays, key=lambda anchor: anchor.score, reverse=True)[
                    :local_limit
                ]
                if anchor.stay.id not in selected_ids
            )
        # One area search per trip, never a request per hotel, stop or photo.
        can_enrich = selected and (reprice or not selected[0].costs["over_by"])
        nearby = local_places(selected[0].stay) if request.live_data and can_enrich else []
        if use_premium_ratings and nearby:
            for anchor in selected:
                anchor.stay = enrich_stay(anchor.stay, nearby)
        if check_ratings:
            checked = (
                compare(
                    anchor.stay,
                    trip,
                    preferences,
                    trip_start,
                    fares,
                    prices,
                    tags,
                    reprice and strict_budget,
                )
                for anchor in selected
            )
            selected = [anchor for anchor in checked if anchor]
        neighborhoods = {
            anchor.stay.id: neighborhood(db, anchor.stay, NEIGHBORHOOD_KM) for anchor in selected
        }
    for anchor in selected:
        stay = anchor.stay
        if nearby:
            merge_nearby(neighborhoods[stay.id], nearby_matches(stay, nearby, NEIGHBORHOOD_KM))
        neighborhoods[stay.id].extend(
            heritage_site
            for heritage_site in heritage
            if heritage_site.country == stay.country
            and distance(stay.lat, stay.lon, heritage_site.lat, heritage_site.lon)
            <= NEIGHBORHOOD_KM
        )
    previews = {}
    if request.live_data and (len(selected) > fare_limit or check_ratings or budgeted):

        def local_rank(anchor):
            plan = render_plan(
                anchor,
                neighborhoods[anchor.stay.id],
                trip,
                preferences,
                trip_start,
                None,
                {},
                "not requested",
            )
            previews[anchor.stay.id] = plan["itinerary"]
            if allow_review:
                # Don't exhaust the live lookup limit on hotels with no feasible
                # stops when another shortlisted stay already has a day plan.
                return (reviewable(plan, trip.nights), plan_rank(plan))
            return plan_rank(plan)

        ordered = sorted(selected, key=local_rank, reverse=True)
        selected = spaced(
            ordered,
            fare_limit,
            preferences.builder.minimum_spacing_miles,
            lambda anchor: anchor.stay,
        )
        if inspect_sites:
            picked = {anchor.stay.id for anchor in selected}
            reserves = [anchor for anchor in ordered if anchor.stay.id not in picked]
            selected.extend(reserves[: max(0, 2 * limit - len(selected))])
        # Overlap venue discovery with independent stay and transport checks.
        enrich_prices(
            [{"itinerary": previews[anchor.stay.id]} for anchor in selected[:limit]],
            True,
            seconds=0,
        )
    if inspect_sites:
        refreshed = []
        evidence = {}
        inspected = enrich_shortlist([anchor.stay for anchor in selected], live=True)
        for anchor, stay in zip(selected, enrich_photos(inspected)):
            # Recheck exclusions and minimum ratings with the new evidence.
            if stay is not anchor.stay:
                anchor = compare(
                    stay,
                    trip,
                    preferences,
                    trip_start,
                    fares,
                    prices,
                    tags,
                    reprice and strict_budget,
                )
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
            return (
                anchor.score[0][:4],
                bool(anchor.stay.quote),
                scheduled,
                evidence[anchor.stay.id],
            )

        selected = spaced(
            sorted(refreshed, key=evidence_rank, reverse=True),
            fare_limit,
            preferences.builder.minimum_spacing_miles,
            lambda anchor: anchor.stay,
        )
    attach_round_trips(
        [(anchor.base, anchor.costs) for anchor in selected], request, trip, trip_start
    )
    selected, over_budget = filter_by_budget(
        selected,
        strict_budget=strict_budget,
        allow_review=allow_review,
        live_limit=limit if request.live_data else None,
    )
    events = start_event_lookups(
        [anchor.stay for anchor in selected],
        trip_start,
        trip.nights,
        preferences.wants_events,
        request.live_data,
    )
    bases = [anchor.base for anchor in selected]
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
        notes.append(
            "Excluded estimates above the spendable budget. Lowest excluded estimate: "
            f"USD {min(anchor.costs['compared_amount'] for anchor in over_budget):,.2f}."
        )
    enriched, enrichment_notes = shortlist_enrichment(
        [anchor.stay for anchor in selected],
        trip_start,
        trip.nights,
        preferences.wants_events,
        request.live_data,
        NEIGHBORHOOD_KM,
        events=events,
    )
    if nearby is None:
        notes.append("Foursquare enrichment unavailable.")
    notes.extend(enrichment_notes)
    for anchor in selected:
        stay = anchor.stay
        places = neighborhoods[stay.id]
        additions, event_status = enriched[stay.id]
        merge_nearby(places, additions)
        result.append(
            render_plan(
                anchor,
                places,
                trip,
                preferences,
                trip_start,
                weather.get(stay.id),
                local.get(cell(anchor.base), {}),
                event_status,
                days=None
                if additions
                or reprice
                or any(route.get("flight_offer") for route in anchor.costs["routes"])
                else previews.get(stay.id),
            )
        )
    result, alternatives = select_recommendations(
        result,
        preferences,
        trip.nights,
        limit,
        notes,
        strict_budget=strict_budget,
        allow_review=allow_review,
        budgeted=budgeted,
    )
    if request.live_data and settings.ticketmaster_inventory_api_key:
        check_scheduled_tickets(result or alternatives, notes)
    for plan in result or alternatives:
        suggest_meals(plan, neighborhoods[plan["id"]], trip, preferences)
    enrich_prices(result or alternatives, request.live_data)
    no_match_reason = None
    if not result and not alternatives:
        no_match_reason = no_match_message(
            preferences,
            candidate_count=len(candidates),
            omitted_no_url=omitted_no_url,
            unverified_shortlist=inspect_sites and eligible_stays and not refreshed,
            rejected=rejected,
            strict_budget=strict_budget,
            excluded_by_budget=(not eligible_stays and rejected["budget"]) or over_budget,
        )
    if len(result or alternatives) < limit:
        if preferences.builder.require_complete_stay:
            notes.append(
                "Complete stays require a guest rating, a booking link and multiple photos. Missing fields were not invented."
            )
        notes.append(
            "Fewer distinct stays satisfied the geographic, spacing and selection rules; no substitute countries or invented hotels were added."
        )
    return {
        "interpreted": trip,
        "builder": preferences.builder,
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
