"""Apply budget, spacing and review policies to ranked trip results."""

from travel.search.geography import KM_PER_MILE, distance

from .fit import exact_match, plan_rank, reviewable


def spaced(items, limit, miles, get_stay):
    """Apply map spacing after scoring competing hotels in the same neighborhood."""
    chosen = []
    for item in items:
        stay = get_stay(item)
        if all(
            distance(stay.lat, stay.lon, get_stay(other).lat, get_stay(other).lon)
            >= miles * KM_PER_MILE
            for other in chosen
        ):
            chosen.append(item)
            if len(chosen) == limit:
                break
    return chosen


def filter_by_budget(selected, *, strict_budget, allow_review, live_limit):
    # A known total above the spendable ceiling is not a viable recommendation.
    # Retain incomplete estimates as flagged fallbacks unless the user requires certainty.
    over_budget = [
        anchor
        for anchor in selected
        if anchor.costs["over_by"] and anchor.costs["compared_amount"] is not None
    ]
    selected = [
        anchor
        for anchor in selected
        if not anchor.costs["over_by"] or anchor.costs["compared_amount"] is None
    ]
    # A missing route price can make a supplied budget unverifiable too.
    # Keep unknown totals for review only, never a known overrun.
    if strict_budget:
        selected = [
            anchor
            for anchor in selected
            if anchor.costs["budget_status"] == "within_estimated_budget"
            or (
                allow_review
                and anchor.costs["budget_status"] == "unknown"
                and not anchor.costs["over_by"]
            )
        ]
        if live_limit is not None:
            selected = selected[:live_limit]
    return selected, over_budget


def select_recommendations(
    result, prefs, nights, limit, notes, *, strict_budget, allow_review, budgeted
):
    if prefs.builder.additional_preferences:
        notes.append("Unverified selections: " + ", ".join(prefs.builder.additional_preferences))
    alternatives = []
    if prefs.builder.exact_matches_only:
        candidates_for_review = result
        result = [
            plan
            for plan in result
            if not prefs.builder.additional_preferences
            and (not strict_budget or plan["costs"]["budget_status"] == "within_estimated_budget")
            and exact_match(plan, nights)
        ]
        if not result:
            notes.append("No shortlisted itinerary confirmed all selections and required details.")
            if allow_review:
                eligible_plans = [p for p in candidates_for_review if reviewable(p, nights)]
                if not eligible_plans:
                    # A genuine sourced stay is still useful when no nearby stop
                    # fits. Preserve the requested dates and leave free days empty.
                    eligible_plans = [
                        p for p in candidates_for_review if reviewable(p, nights, stay_only=True)
                    ]
                    if eligible_plans:
                        notes.append(
                            "Showing stays only. No activities could be scheduled with these filters."
                        )
                alternatives = spaced(
                    sorted(eligible_plans, key=plan_rank, reverse=True),
                    limit,
                    prefs.builder.minimum_spacing_miles,
                    lambda p: p["accommodation"],
                )
                if strict_budget and any(
                    p["costs"]["budget_status"] == "unknown" for p in alternatives
                ):
                    notes.append(
                        "Transport costs are incomplete. Budget compliance is unverified."
                        if budgeted
                        else "No budget amount supplied. Budget compliance is unverified."
                    )
    result = spaced(
        sorted(result, key=plan_rank, reverse=True),
        limit,
        prefs.builder.minimum_spacing_miles,
        lambda plan: plan["accommodation"],
    )
    return result, alternatives


def no_match_message(
    prefs,
    *,
    candidate_count,
    omitted_no_url,
    unverified_shortlist,
    rejected,
    strict_budget,
    excluded_by_budget,
):
    if not candidate_count and omitted_no_url:
        return "No stays here listed a usable property or booking URL. Try a nearby destination."
    elif not candidate_count:
        return "No stays were listed for this destination. Try a nearby city or country."
    elif unverified_shortlist:
        return "No shortlisted stay had usable property details. Try again later or choose a nearby destination."
    elif rejected["step_free"] == candidate_count:
        return (
            "No stay we checked confirmed a step-free entrance. Your accessibility requirement "
            "is still applied. Try a nearby destination or confirm access directly with a property."
        )
    elif prefs.strict and strict_budget:
        return (
            "Strict filters require a verified total trip price. The available costs include "
            "estimates. Choose “Show as needs review” to see alternatives separately."
        )
    elif prefs.strict:
        return (
            "No itinerary confirmed every required detail. To see unverified alternatives "
            "separately, choose “Show as needs review” in Search rules."
        )
    elif excluded_by_budget:
        return (
            "The budget ruled out stays for this trip. Try fewer nights, different dates "
            "or a higher budget. Estimates are not booking prices."
        )
    elif "verified access only" in prefs.selected.get("SEARCH_RULES", set()) or (
        "Verified details only" in prefs.builder.labels("ACCESSIBILITY")
    ):
        return "No stay met all filters with verified access details. Try a nearby destination."
    return None
