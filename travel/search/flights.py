"""Round-trip air shopping for shortlisted destinations only. No ticket is purchased."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from time import sleep
from urllib.parse import quote, urlencode, urlsplit

import httpx
from pydantic import BaseModel

from travel.core.settings import settings

from .airports import airports, departure_city, gateway
from .budget import update_totals

LIVE_URL = "https://partners.api.skyscanner.net/apiservices/v3/flights/live/search/"
UNITS = {
    "PRICE_UNIT_WHOLE": 1,
    "PRICE_UNIT_CENTI": 100,
    "PRICE_UNIT_MILLI": 1000,
    "PRICE_UNIT_MICRO": 1_000_000,
}


class FlightSegment(BaseModel):
    origin: str
    destination: str
    departure_local: datetime
    arrival_local: datetime
    marketing_carrier: str | None
    flight_number: str | None


class FlightLeg(BaseModel):
    origin: str
    destination: str
    departure_local: datetime
    arrival_local: datetime
    duration_minutes: int
    stops: int
    airlines: list[str]
    segments: list[FlightSegment]


class FlightOffer(BaseModel):
    provider: str = "Skyscanner"
    checked_at: datetime
    group_round_trip_usd: float
    outbound: FlightLeg
    inbound: FlightLeg
    seller: str
    purchase_url: str


@dataclass(frozen=True)
class Journey:
    origin: str
    destination: str
    outbound: date
    inbound: date
    adults: int
    children: tuple[int, ...]
    max_stops: int | None
    avoid_overnight: bool

    def payload(self):
        def leg(a, b, d):
            return {
                "originPlaceId": {"iata": a},
                "destinationPlaceId": {"iata": b},
                "date": {"year": d.year, "month": d.month, "day": d.day},
            }

        return {
            "query": {
                "market": "US",
                "locale": "en-US",
                "currency": "USD",
                "queryLegs": [
                    leg(self.origin, self.destination, self.outbound),
                    leg(self.destination, self.origin, self.inbound),
                ],
                "adults": self.adults,
                "childrenAges": list(self.children),
            }
        }


def local_time(value):
    return datetime(
        value["year"], value["month"], value["day"], value.get("hour", 0), value.get("minute", 0)
    )


def flight_leg(results, leg_id):
    leg = results["legs"][leg_id]
    segments = []
    for segment_id in leg.get("segmentIds", []):
        s = results["segments"][segment_id]
        carrier = results["carriers"].get(s.get("marketingCarrierId"), {})
        segments.append(
            FlightSegment(
                origin=results["places"][s["originPlaceId"]]["iata"],
                destination=results["places"][s["destinationPlaceId"]]["iata"],
                departure_local=local_time(s["departureDateTime"]),
                arrival_local=local_time(s["arrivalDateTime"]),
                marketing_carrier=carrier.get("name"),
                flight_number=s.get("marketingFlightNumber"),
            )
        )
    return FlightLeg(
        origin=results["places"][leg["originPlaceId"]]["iata"],
        destination=results["places"][leg["destinationPlaceId"]]["iata"],
        departure_local=local_time(leg["departureDateTime"]),
        arrival_local=local_time(leg["arrivalDateTime"]),
        duration_minutes=leg["durationInMinutes"],
        stops=leg.get("stopCount", max(0, len(segments) - 1)),
        segments=segments,
        airlines=[results["carriers"][c]["name"] for c in leg.get("marketingCarrierIds", [])],
    )


def flight_quality(offer):
    """Bounded convenience points for duration and connections, independent of fare."""
    return round(
        sum(
            50 / (1 + leg.stops + leg.duration_minutes / 600)
            for leg in (offer.outbound, offer.inbound)
        )
    )


def flight_options(results, journey):
    offers = []
    for itinerary in results.get("itineraries", {}).values():
        try:
            outbound, inbound = (flight_leg(results, key) for key in itinerary["legIds"])
        except (KeyError, ValueError, TypeError):
            continue
        if (outbound.origin, outbound.destination, inbound.origin, inbound.destination) != (
            journey.origin,
            journey.destination,
            journey.destination,
            journey.origin,
        ):
            continue
        if (outbound.departure_local.date(), inbound.departure_local.date()) != (
            journey.outbound,
            journey.inbound,
        ):
            continue
        if journey.max_stops is not None and max(outbound.stops, inbound.stops) > journey.max_stops:
            continue
        if journey.avoid_overnight and any(
            leg.departure_local.date() != leg.arrival_local.date() for leg in (outbound, inbound)
        ):
            continue
        for option in itinerary.get("pricingOptions", []):
            # Split tickets can require several transactions. Never point at just half a return fare.
            try:
                (item,) = option["items"]
                link = item["deepLink"]
                parts = urlsplit(link)
                price = option["price"]
                total = round(float(price["amount"]) / UNITS[price["unit"]], 2)
                if (
                    not isfinite(total)
                    or total <= 0
                    or parts.scheme != "https"
                    or not parts.hostname
                ):
                    continue
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            seller = (
                results.get("agents", {}).get(item.get("agentId"), {}).get("name")
                or "Booking partner"
            )
            if (
                min(
                    outbound.duration_minutes,
                    inbound.duration_minutes,
                    outbound.stops,
                    inbound.stops,
                )
                >= 0
            ):
                offers.append(
                    FlightOffer(
                        checked_at=datetime.now(timezone.utc),
                        group_round_trip_usd=total,
                        outbound=outbound,
                        inbound=inbound,
                        seller=seller,
                        purchase_url=link,
                    )
                )
    # Retain only options that improve on every cheaper fare without shortening the stay.
    frontier = []
    for offer in sorted(offers, key=lambda o: (o.group_round_trip_usd, -flight_quality(o))):
        if frontier and (
            flight_quality(offer) <= flight_quality(frontier[-1])
            or offer.outbound.arrival_local > frontier[0].outbound.arrival_local
            or offer.inbound.departure_local < frontier[0].inbound.departure_local
        ):
            continue
        frontier.append(offer)
    return frontier


def shop(journey):
    try:
        with httpx.Client(
            headers={"x-api-key": settings.skyscanner_api_key.get_secret_value()}, timeout=5
        ) as client:
            page = (
                client.post(LIVE_URL + "create", json=journey.payload()).raise_for_status().json()
            )
            results = page.get("content", {}).get("results", {})
            token = page.get("sessionToken")
            for _ in range(2):
                if page.get("status") != "RESULT_STATUS_INCOMPLETE" or not token:
                    break
                sleep(0.4)
                page = (
                    client.post(LIVE_URL + "poll/" + quote(token, safe=""))
                    .raise_for_status()
                    .json()
                )
                if page.get("action") == "RESULT_ACTION_REPLACED":
                    results = page.get("content", {}).get("results", {})
            if page.get("status") == "RESULT_STATUS_FAILED":
                return "provider_unavailable", None
            offers = flight_options(results, journey)
            if offers:
                return "offer_found", offers
            return (
                "no_matching_offer"
                if page.get("status") == "RESULT_STATUS_COMPLETE"
                else "search_incomplete"
            ), None
    except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        return "provider_unavailable", None


def attach_round_trips(candidates, request, trip, first):
    """Resolve airports once per shortlisted city and share lookups for identical routes."""
    if trip.mode != "fly":
        return
    checkout = first + timedelta(days=trip.nights) if first else None
    builder = request.builder
    limits = builder.labels("TRANSPORTATION", "Route limits") if builder else []
    if builder and "Overnight transport" in builder.labels("SEARCH_RULES", "Exclude"):
        limits = [*limits, "Avoid overnight routes"]
    stops = 0 if "Direct only" in limits else 1 if "1 connection max" in limits else None
    ages = tuple(trip.child_ages)
    children = builder.children if builder and "children" in builder.model_fields_set else len(ages)
    pending = {}
    for base, costs in candidates:
        dest = gateway(base.city)
        for group, row in zip(trip.origins, costs["routes"], strict=True):
            explicit = group.city.upper()
            origin = explicit if explicit in airports() else gateway(departure_city(group.city))
            row.update(
                origin_airport=origin,
                destination_airport=dest,
                outbound_date=first,
                return_date=checkout,
            )
            if origin and dest and origin != dest:
                terms = f"Round trip flights from {origin} to {dest}"
                if first:
                    terms += f" departing {first} returning {checkout}"
                row["flight_search_url"] = "https://www.google.com/travel/flights?" + urlencode(
                    {"q": terms}
                )
            if not origin or not dest or origin == dest:
                status = "airport_pair_unresolved"
            elif not request.live_data:
                status = "live_disabled"
            elif not first or not trip.nights or first < date.today():
                status = "future_round_trip_dates_required"
            elif (
                not settings.skyscanner_api_key
                or not settings.skyscanner_api_key.get_secret_value()
            ):
                status = "provider_not_configured"
            elif children and (
                len(ages) != children or len(trip.origins) != 1 or children >= group.travelers
            ):
                status = "child_ages_by_origin_required"
            else:
                journey = Journey(
                    origin,
                    dest,
                    first,
                    checkout,
                    group.travelers - children,
                    ages,
                    stops,
                    "Avoid overnight routes" in limits,
                )
                if journey in pending or len(pending) < 20:
                    pending.setdefault(journey, []).append(row)
                    continue
                status = "lookup_limit_reached"
            row["flight_status"] = status
    if pending:
        with ThreadPoolExecutor(max_workers=5) as pool:
            for rows, (status, offers) in zip(pending.values(), pool.map(shop, pending)):
                for row in rows:
                    row["flight_status"] = status
                    if offers:
                        offer = offers[0]
                        row["_alternatives"] = offers[1:]
                        row.pop("low_usd", None)
                        row.pop("high_usd", None)
                        total = offer.group_round_trip_usd
                        row.update(
                            flight_offer=offer,
                            basis="Skyscanner dated return offer; reconfirm at checkout",
                            group_round_trip_usd=total,
                            round_trip_per_person_usd=round(total / row["travelers"], 2),
                        )
        for _, costs in candidates:
            update_totals(costs, trip)
