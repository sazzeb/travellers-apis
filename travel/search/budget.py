from math import ceil
from statistics import mean

from .airports import departure_city
from .fare_models import market_key
from .geography import distance


def estimate(base, trip, fares, local_factor):
    rooms = trip.rooms or (1 if trip.shared_stay else ceil(trip.travelers / 2))
    days = trip.nights + 1
    nightly = trip.shared_unit_nightly_usd if trip.shared_stay else trip.room_nightly_usd
    if (
        "shared_unit_nightly_usd" if trip.shared_stay else "room_nightly_usd"
    ) not in trip.model_fields_set:
        nightly = round(nightly * local_factor, 2)
    hotel = round(rooms * trip.nights * nightly, 2)
    meals = round(
        days
        * trip.travelers
        * trip.meals_daily_usd
        * (1 if "meals_daily_usd" in trip.model_fields_set else local_factor)
    )
    activities = round(
        days
        * trip.travelers
        * trip.activities_daily_usd
        * (1 if "activities_daily_usd" in trip.model_fields_set else local_factor)
    )
    routes, scores, drive_times = [], [], []
    for group in trip.origins:
        origin = departure_city(group.city)
        km = distance(origin.latitude, origin.longitude, base.latitude, base.longitude)
        row = {
            "from": origin.market,
            "to": base.city.market,
            "mode": trip.mode,
            "travelers": group.travelers,
            "group_round_trip_usd": None,
        }
        if trip.mode == "drive" and origin.country == base.city.country:
            road_km = km * 1.3
            hours = road_km / 80
            drive_times.append(hours)
            cost = round(2 * road_km * 0.15 * ceil(group.travelers / 5))
            row.update(
                estimated_hours_one_way=round(hours, 2),
                estimated_round_trip_fuel_usd=cost,
                group_round_trip_usd=cost,
                basis="Estimated return fuel only; road connectivity not verified",
            )
        elif trip.mode == "fly":
            quarter = (trip.month - 1) // 3 + 1 if trip.month else None
            prediction = fares.get(market_key(origin.market, base.city.market, quarter))
            if prediction and origin.country == base.city.country == "US" and base.kind == "city":
                per_person = prediction.median
                row.update(
                    basis="DOT market-average round-trip approximation; LightGBM",
                    low_usd=prediction.low,
                    high_usd=prediction.high,
                )
                scores.append(prediction.affordability)
            else:
                per_person = (
                    trip.domestic_flight_usd
                    if origin.country == base.city.country
                    else trip.international_flight_usd
                )
                row.update(basis="user-adjustable planning allowance; fare unavailable")
            row["round_trip_per_person_usd"] = per_person
            row["group_round_trip_usd"] = round(per_person * group.travelers, 2)
        else:
            row["basis"] = "No verified route or fare; supply a round-trip allowance"
        if trip.round_trip_transport_per_person_usd is not None:
            amount = trip.round_trip_transport_per_person_usd
            row.update(
                basis="Traveler-supplied return transport allowance",
                round_trip_per_person_usd=amount,
                group_round_trip_usd=round(amount * group.travelers, 2),
            )
        routes.append(row)
    ground_subtotal = round(hotel + meals + activities, 2)
    costs = {
        "currency": "USD",
        "local_allowance_factor": round(local_factor, 3),
        "routes": routes,
        "rooms": rooms,
        "lodging_type": "shared unit" if trip.shared_stay else "hotel room",
        "nightly_allowance_per_unit": nightly,
        "lodging": hotel,
        "meals": meals,
        "activities": activities,
        "subtotal_excluding_transport": ground_subtotal,
        "transport_extras_usd": trip.transport_extras_usd,
    }
    update_totals(costs, trip)
    return costs, max(drive_times, default=None), mean(scores) if scores else None


def update_totals(costs, trip):
    hotel, ground_subtotal = costs["lodging"], costs["subtotal_excluding_transport"]
    amounts = [r["group_round_trip_usd"] for r in costs["routes"]]
    known_transport = round(trip.transport_extras_usd + sum(v for v in amounts if v is not None), 2)
    travel_cost = known_transport if amounts and None not in amounts else None
    full = round(ground_subtotal + travel_cost, 2) if travel_cost is not None else None
    comparison = (
        hotel + travel_cost
        if trip.budget_scope == "transport_and_stay" and full is not None
        else full
    )
    budget = trip.total_budget_usd
    if trip.per_person_budget_usd:
        cap = trip.per_person_budget_usd * trip.travelers
        budget = min(cap, budget) if budget else cap
    reserve = round(budget * trip.reserve_percent / 100, 2) if budget else 0
    if budget is not None:
        budget = round(budget - reserve, 2)
    # A missing flight price cannot establish affordability, but known costs alone may exceed the cap.
    lower_bound = (
        hotel if trip.budget_scope == "transport_and_stay" else ground_subtotal
    ) + known_transport
    known_amount = comparison if comparison is not None else lower_bound
    status = (
        "unknown"
        if comparison is None or budget is None
        else ("over_estimated_budget" if comparison > budget else "within_estimated_budget")
    )
    if budget is not None and known_amount > budget:
        status = "over_estimated_budget"
    lodging_ceiling = None
    if budget is not None and comparison is not None and trip.nights:
        lodging_ceiling = round((budget - (comparison - hotel)) / (costs["rooms"] * trip.nights), 2)
    costs.update(
        {
            "transport": travel_cost,
            "total": full,
            "budget_limit_usd": budget,
            "reserve_usd": reserve,
            "remaining_usd": round(budget - comparison, 2)
            if budget is not None and comparison is not None
            else None,
            "known_minimum_usd": round(lower_bound, 2),
            "per_person": round(full / trip.travelers, 2) if full is not None else None,
            "budget_scope": trip.budget_scope,
            "compared_amount": comparison,
            "budget_status": status,
            "max_affordable_nightly_per_unit": max(0, lodging_ceiling)
            if lodging_ceiling is not None
            else None,
            "over_by": max(0, round(known_amount - budget, 2))
            if budget is not None and (comparison is not None or known_amount > budget)
            else None,
        }
    )
