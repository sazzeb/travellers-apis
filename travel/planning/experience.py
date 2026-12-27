"""Budget-aware scheduling and multiple-choice optimization over actual inventory."""

import re
from math import isfinite
from statistics import mean

from travel.search.budget import update_totals
from travel.search.flights import flight_quality

from .places import DINING, OUTINGS
from .preferences import canonical


def visit_price(place, travelers):
    """Party estimate. Never interpret a price level, foreign currency or 'from' as a quote."""
    price = place.visit_price_per_person_usd
    if price is None and place.kind == "event":
        ranges = place.details.get("priceRanges") or []
        if ranges and all(
            isinstance(row, dict)
            and row.get("currency") == "USD"
            and isinstance(row.get("max"), (int, float))
            and isfinite(row["max"])
            and row["max"] >= 0
            for row in ranges
        ):
            price = max(row["max"] for row in ranges)
    if price is None:
        text = (place.published_price or "").strip()
        currency = r"(?:USD|US\$|\$)" if place.country == "US" else r"(?:USD|US\$)"
        match = re.fullmatch(
            currency + r"\s*(\d{1,5}(?:\.\d{1,2})?)\s*(?:per person|/person|per adult)", text, re.I
        )
        if match and place.kind != "buy":
            price = float(match[1])
    return round(price * travelers, 2) if price is not None else None


def themes(place):
    tags = {place.kind, *(canonical(x) for x in (*place.tags, *place.amenities))}
    if place.kind in DINING:
        # Use explicit supplier categories, not restaurant names or reviews.
        for label in ("vegan", "vegetarian", "halal", "kosher", "gluten free"):
            if {label + " restaurant", label + " cafe"} & tags:
                tags.add(label)
        if "vegan" in tags:
            tags.add("vegetarian")
    if "farmers market" in tags:
        tags.add("markets")
    if "botanical gardens" in tags:
        tags.add("gardens")
    if place.stay_type:
        tags.add(canonical(place.stay_type))
    if place.kind == "buy":
        tags.add("shopping")
    if place.kind == "do":
        tags.add("recreation")
    if place.kind == "see" and visit_price(place, 1) == 0:
        tags.add("free entry")
    if place.kind == "event" and place.event_start:
        tags.update({"known start time", "in my trip window"})
        if place.event_category:
            tags.add(canonical(place.event_category))
        price = visit_price(place, 1)
        if price == 0:
            tags.add("free admission")
        elif price is not None or any(
            isinstance(row, dict)
            and isinstance(row.get("min"), (float, int))
            and row["min"] > 0
            and row.get("currency")
            for row in (place.details.get("priceRanges") or [])
        ):
            # A foreign-currency ticket is still ticketed. Do not bill it as USD.
            tags.add("ticketed")
    return tags


def category(place):
    if place.kind == "stay":
        return "lodging"
    if place.kind == "event":
        return "event_tickets_usd"
    return "meals" if place.kind in DINING else "activities"


class VisitBudget:
    """Charge only the amount above the meal/activity pools; tickets are separate."""

    def __init__(self, costs, trip):
        self.pools = {k: round(costs[k] * 100) for k in ("meals", "activities")}
        self.pools["event_tickets_usd"] = 0
        self.remaining = None
        if trip.budget_scope == "whole_trip" and costs["budget_limit_usd"] is not None:
            self.remaining = max(0, round((costs["remaining_usd"] or 0) * 100))

    def fits(self, place, price, hold=0):
        return (
            price is None
            or self.remaining is None
            or round(price * 100) <= self.pools[category(place)] + self.remaining - hold
        )

    def preserves_choices(self, place, price, hold, outstanding):
        """Soft look-ahead: can we still fund one quoted option per other group?"""
        if self.remaining is None or not outstanding:
            return True
        amounts = {key: 0 for key in self.pools}
        amounts[category(place)] = round((price or 0) * 100)
        for key, cents in outstanding:
            amounts[key] += cents
        return (
            hold + sum(max(0, amount - self.pools[key]) for key, amount in amounts.items())
            <= self.remaining
        )

    def charge(self, place, price):
        if price is None:
            return
        key = category(place)
        balance = self.pools[key] - round(price * 100)
        self.pools[key] = max(0, balance)
        if self.remaining is not None:
            self.remaining += min(0, balance)


def best_bundle(groups, available):
    """Sparse multiple-choice knapsack. Keep only the cheapest state for each benefit."""
    states = {0: (0, ())}
    for options in groups:
        candidates = states.copy()  # skipping a group is always possible
        for gain, (spent, choices) in states.items():
            for option in options:
                cost = spent + round(option["extra_usd"] * 100)
                score = gain + option["benefit"]
                if cost <= available and (score not in candidates or cost < candidates[score][0]):
                    candidates[score] = (cost, choices + (option,))
        states = {}
        cheapest = available + 1
        for score in sorted(candidates, reverse=True):
            if candidates[score][0] < cheapest:
                states[score] = candidates[score]
                cheapest = candidates[score][0]
    return states[max(states)][1]


def upgrade_groups(places, costs, trip, prefs):
    for index, route in enumerate(costs["routes"]):
        if route.get("_alternatives"):
            base = route["flight_offer"]
            yield [
                dict(
                    place_id=f"route:{index}",
                    category="transport",
                    name=f"Faster or fewer-stop return flight from {route['from']}",
                    extra_usd=round(offer.group_round_trip_usd - base.group_round_trip_usd, 2),
                    benefit=flight_quality(offer) - flight_quality(base),
                    route=index,
                    offer=offer,
                )
                for offer in route["_alternatives"]
            ]
    for place in places:
        if not place.upgrades or (
            trip.budget_scope == "transport_and_stay" and place.kind != "stay"
        ):
            continue
        units = costs["rooms"] * trip.nights
        venue = themes(place)
        relevant = prefs.matches(place, venue) or prefs.interests_at(place, venue)
        options = []
        for upgrade in place.upgrades:
            tags = {canonical(t) for t in upgrade.tags}
            if tags & prefs.excluded or (place.kind != "stay" and upgrade.unit == "room_night"):
                continue
            multiplier = {"person": trip.travelers, "room_night": units, "party": 1}[upgrade.unit]
            amount = round(upgrade.extra_usd * multiplier, 2)
            if place.kind == "stay" and (
                not units
                or (trip.hotel_cap_usd and costs["lodging"] + amount > trip.hotel_cap_usd * units)
            ):
                continue
            # A matching upgrade (e.g. private guide) beats a generic extra.
            # A requested venue also matters when its upgrade has no tags.
            direct = prefs.matches(place, tags) or prefs.interests_at(place, tags)
            weight = 3 if direct else 2 if relevant else 1
            options.append(
                dict(
                    place_id=place.id,
                    name=upgrade.name,
                    category=category(place),
                    tags=tags,
                    extra_usd=amount,
                    benefit=upgrade.benefit * weight,
                )
            )
        if options:
            yield options


def recalculate(costs, trip):
    costs["subtotal_excluding_transport"] = round(
        sum(
            costs.get(k, 0)
            for k in (
                "lodging",
                "meals",
                "activities",
                "event_tickets_usd",
                "shopping_allowance_usd",
            )
        ),
        2,
    )
    update_totals(costs, trip)


def targets(costs, trip, prefs):
    """Indicative headroom only, never booked charges. Reallocate capped lodging."""
    if costs["remaining_usd"] is None or costs["remaining_usd"] <= 0:
        return {}
    weights = {"transport": 2} if trip.mode == "fly" else {}
    if trip.nights:
        weights["lodging"] = 3 + bool(prefs.facilities or prefs.stay_types)
    if trip.budget_scope == "whole_trip":
        weights["meals"] = 1 + bool(
            prefs.selected.get("FOOD_DRINK") or "restaurant" in prefs.themes
        )
        weights["activities"] = 1
        for group, key in (
            ("CULTURE_HISTORY", "culture"),
            ("NATURE_OUTDOORS", "nature"),
            ("WELLNESS_RELAXATION", "wellness"),
            ("ACTIVITIES_RECREATION", "recreation"),
            ("ACCESSIBILITY", "accessibility"),
            ("PRACTICAL_NEEDS", "practical_needs"),
        ):
            if prefs.selected.get(group):
                weights[key] = 2
        if (prefs.selected.get("SHOPPING") or "shopping" in prefs.themes) and not (
            prefs.builder.purchase_allowance or prefs.builder.shopping_budget_usd is not None
        ):
            weights["shopping"] = 2
        if "sports" in prefs.themes:
            weights["sports"] = 2
        if "nightlife" in prefs.themes:
            weights["nightlife"] = 2
        if prefs.wants_events and (
            not {"sports", "nightlife"} & prefs.themes or prefs.dated_interests - {"sports"}
        ):
            weights["events"] = 2
    left = round(costs["remaining_usd"] * 100)
    result = {}
    if "lodging" in weights and trip.hotel_cap_usd:
        cap = max(
            0, round((trip.hotel_cap_usd * costs["rooms"] * trip.nights - costs["lodging"]) * 100)
        )
        if cap < left * weights["lodging"] / sum(weights.values()):
            result["lodging"] = cap / 100
            del weights["lodging"]
            left -= cap
    total = sum(weights.values())
    for key, weight in weights.items():
        share = left * weight // total
        result[key] = share / 100
        left -= share
        total -= weight
    return result


def optimize(anchor, days, trip, prefs):
    costs = anchor.costs.copy()  # previews must never change the fare or base quote
    costs["routes"] = [row.copy() for row in costs["routes"]]
    stops = [stop for day in days for stop in day["stops"]]
    visits = [stop["place"] for stop in stops]
    for key in ("meals", "activities", "event_tickets_usd"):
        priced = sum(
            stop["estimated_party_price_usd"] or 0
            for stop in stops
            if category(stop["place"]) == key
        )
        costs[key] = max(costs.get(key, 0), round(priced, 2))
    recalculate(costs, trip)
    chosen = ()
    if costs["remaining_usd"] is not None and costs["remaining_usd"] >= 0:
        chosen = best_bundle(
            upgrade_groups([anchor.stay, *visits], costs, trip, prefs),
            round(costs["remaining_usd"] * 100),
        )
        for item in chosen:
            key = item["category"]
            if key == "transport":
                route = costs["routes"][item["route"]]
                offer = item["offer"]
                route.update(
                    flight_offer=offer,
                    group_round_trip_usd=offer.group_round_trip_usd,
                    round_trip_per_person_usd=round(
                        offer.group_round_trip_usd / route["travelers"], 2
                    ),
                )
                continue
            costs[key] = round(costs[key] + item["extra_usd"], 2)
        if trip.nights:
            costs["nightly_allowance_per_unit"] = round(
                costs["lodging"] / (trip.nights * costs["rooms"]), 2
            )
        recalculate(costs, trip)

    return costs, chosen


def spending_breakdown(stops, prefs, costs, chosen):
    """Assign each dollar once, keeping unassigned allowance separate from stop prices."""
    amounts = {
        "lodging": costs["lodging"],
        "transport": costs["transport"],
        "shopping_purchases": costs.get("shopping_allowance_usd", 0),
    }
    remaining = {k: round(costs[k] * 100) for k in ("meals", "activities", "event_tickets_usd")}
    extras = {
        item["place_id"]: item
        for item in chosen
        if item["category"] not in {"transport", "lodging"}
    }
    for stop in stops:
        place = stop["place"]
        extra = extras.get(place.id, {})
        tags = themes(place) | extra.get("tags", set())
        groups = {g for g, _, _ in prefs.matches(place, tags)}
        if place.kind == "event":
            key = "sports" if "sports" in tags else "events"
        elif "nightlife" in tags:
            key = "nightlife"
        elif place.kind == "buy":
            key = "shopping_visits"
        elif place.kind in DINING or "FOOD_DRINK" in groups:
            key = "dining"
        else:
            key = next(
                (
                    name
                    for group, name in (
                        ("WELLNESS_RELAXATION", "wellness"),
                        ("NATURE_OUTDOORS", "nature"),
                        ("CULTURE_HISTORY", "culture"),
                        ("ACTIVITIES_RECREATION", "recreation"),
                    )
                    if group in groups
                ),
                "other_activities",
            )
        cents = round((stop["estimated_party_price_usd"] or 0) * 100) + round(
            extra.get("extra_usd", 0) * 100
        )
        remaining[category(place)] -= cents
        if cents:
            amounts[key] = round(amounts.get(key, 0) + cents / 100, 2)
    for key, cents in remaining.items():
        if cents:
            amounts[key + "_allowance"] = cents / 100
    return amounts


def score_experience(anchor, days, trip, prefs, fit, costs, chosen):
    stops = [stop for day in days for stop in day["stops"]]
    visits = [stop["place"] for stop in stops]
    # Score evidence, not spending. Diminishing returns keep extras from dominating fit.
    stay = anchor.stay

    def quality(p):
        return p.rating_out_of_five / 5 if p.rating_out_of_five is not None else 0.5

    gain = sum(item["benefit"] for item in chosen)
    components = {
        "stay": 15 * quality(stay),
        "evidence": 5
        * (
            sum(
                bool(v)
                for v in (
                    stay.booking_url,
                    stay.photos,
                    stay.description,
                    stay.rating_out_of_five is not None,
                    stay.quote,
                )
            )
            / 5
        ),
        "coverage": 10 * mean(bool(day["stops"]) for day in days),
        "convenience": 7 * mean(30 / (30 + s["travel_minutes"]) for s in stops) if stops else 0,
        "upgrades": 10 * gain / (100 + gain),
    }
    if prefs.themes:
        components["interests"] = 25 * len(fit["matched_interests"]) / len(prefs.themes)
    if prefs.wants_events:
        components["events"] = 15 * bool(fit["scheduled_events"])
    for key, kinds in (("dining", DINING), ("activities", OUTINGS)):
        values = [quality(p) for p in visits if p.kind in kinds]
        components[key] = 6.5 * mean(values) if values else 0
    flights = [
        flight_quality(row["flight_offer"])
        for row in anchor.costs["routes"]
        if row.get("flight_offer")
    ]
    if flights:
        # Flight improvements are already scored in upgrades; count the base fare here.
        components["convenience"] = (components["convenience"] + 7 * mean(flights) / 100) / 2
    maximum = 60 + 25 * bool(prefs.themes) + 15 * prefs.wants_events
    return {
        "score": round(100 * sum(components.values()) / maximum, 4),
        "components": {k: round(100 * v / maximum, 4) for k, v in components.items()},
        "upgrades": chosen,
        "unpriced_stops": sum(s["estimated_party_price_usd"] is None for s in stops),
        "upgrade_targets_usd": targets(costs, trip, prefs),
        "spending_usd": spending_breakdown(stops, prefs, costs, chosen),
    }
