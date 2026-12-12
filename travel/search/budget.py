from math import ceil
from statistics import mean

from .fare_models import market_key
from .geography import distance, find_city


def estimate(base, trip, fares, local_factor):
    rooms = trip.rooms or (1 if trip.shared_stay else ceil(trip.travelers / 2))
    days = trip.nights + 1
    nightly = trip.shared_unit_nightly_usd if trip.shared_stay else trip.room_nightly_usd
    if ("shared_unit_nightly_usd" if trip.shared_stay else "room_nightly_usd") not in trip.model_fields_set:
        nightly = round(nightly * local_factor, 2)
    hotel = round(rooms * trip.nights * nightly, 2)
    meals = round(days * trip.travelers * trip.meals_daily_usd *
                  (1 if "meals_daily_usd" in trip.model_fields_set else local_factor))
    activities = round(days * trip.travelers * trip.activities_daily_usd *
                       (1 if "activities_daily_usd" in trip.model_fields_set else local_factor))
    routes, scores, drive_times = [], [], []
    travel_cost = 0 if trip.origins and trip.mode != "unspecified" else None
    for group in trip.origins:
        origin = find_city(group.city)
        km = distance(origin.latitude, origin.longitude, base.latitude, base.longitude)
        row = {"from": origin.market, "travelers": group.travelers}
        if trip.mode == "drive":
            road_km = km * 1.3
            hours = road_km / 80
            drive_times.append(hours)
            cost = round(2 * road_km * 0.15 * ceil(group.travelers / 5))
            travel_cost += cost
            row.update(estimated_hours_one_way=round(hours, 2), estimated_round_trip_fuel_usd=cost)
        elif trip.mode == "fly":
            quarter = (trip.month - 1) // 3 + 1 if trip.month else None
            prediction = fares.get(market_key(origin.market, base.city.market, quarter))
            if prediction and origin.country == base.city.country == "US" and base.kind == "city":
                per_person = prediction.median
                row.update(basis="DOT market-average round-trip approximation; LightGBM",
                           low_usd=prediction.low, high_usd=prediction.high)
                scores.append(prediction.affordability)
            else:
                per_person = trip.domestic_flight_usd if origin.country == base.city.country else trip.international_flight_usd
                row.update(basis="user-adjustable planning allowance; fare unavailable")
            travel_cost += per_person * group.travelers
            row["round_trip_per_person_usd"] = per_person
        routes.append(row)
    ground_subtotal = round(hotel + meals + activities, 2)
    full = round(ground_subtotal + travel_cost, 2) if travel_cost is not None else None
    comparison = (hotel + travel_cost if trip.budget_scope == "transport_and_stay" and full is not None else full)
    budget = trip.total_budget_usd
    if trip.per_person_budget_usd:
        cap = trip.per_person_budget_usd * trip.travelers
        budget = min(cap, budget) if budget else cap
    # A missing flight price cannot establish affordability, but known costs alone may exceed the cap.
    lower_bound = hotel if trip.budget_scope == "transport_and_stay" else ground_subtotal
    known_amount = comparison if comparison is not None else lower_bound
    status = "unknown" if comparison is None or budget is None else (
        "over_estimated_budget" if comparison > budget else "within_estimated_budget")
    if budget is not None and known_amount > budget:
        status = "over_estimated_budget"
    lodging_ceiling = None
    if budget is not None and comparison is not None and trip.nights:
        lodging_ceiling = round((budget - (comparison - hotel)) / (rooms * trip.nights), 2)
    return {"currency": "USD", "local_allowance_factor": round(local_factor, 3),
            "routes": routes, "transport": travel_cost, "rooms": rooms,
            "lodging_type": "shared unit" if trip.shared_stay else "hotel room",
            "nightly_allowance_per_unit": nightly, "lodging": hotel, "meals": meals, "activities": activities,
            "subtotal_excluding_transport": ground_subtotal, "total": full,
            "per_person": round(full / trip.travelers, 2) if full is not None else None,
            "budget_scope": trip.budget_scope, "compared_amount": comparison, "budget_status": status,
            "max_affordable_nightly_per_unit": max(0, lodging_ceiling) if lodging_ceiling is not None else None,
            "over_by": max(0, round(known_amount - budget, 2)) if budget and (comparison is not None or known_amount > budget) else None
            }, max(drive_times, default=None), mean(scores) if scores else None
