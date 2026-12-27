from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from travel.core.settings import settings
from travel.main import app
from travel.search import flights
from travel.search.airports import departure_city
from travel.search.budget import estimate
from travel.search.catalog import Base
from travel.search.geography import find_city
from travel.search.intent import SearchRequest, interpret
from travel.search.responses import CostEstimate

PARIS = find_city("Paris, FR")
BASE = Base("paris", "Paris", PARIS, PARIS.latitude, PARIS.longitude)
START = date.today() + timedelta(days=30)
END = START + timedelta(days=5)


@pytest.mark.parametrize("endpoint", ["search", "overview"])
def test_departure_required(endpoint, signed_in_traveler):
    response = TestClient(app).post(
        f"/api/v1/trips/{endpoint}", json={"builder": {"countries": ["FR"]}}
    )
    assert response.status_code == 422
    assert "Departure from" in response.json()["detail"]


@pytest.mark.parametrize(
    "mode,city,allowance", [("cruise", "Paris, FR", 650), ("drive", "Austin, TX", None)]
)
def test_transport_both_ways_and_extras(mode, city, allowance):
    req = SearchRequest(
        builder={"departure_from": "Dallas", "adults": 2},
        constraints={
            "mode": mode,
            "round_trip_transport_per_person_usd": allowance,
            "transport_extras_usd": 85,
        },
    )
    trip, _ = interpret(req)
    target = find_city(city)
    costs, _, _ = estimate(
        Base("stay", city, target, target.latitude, target.longitude), trip, {}, 1
    )
    (row,) = costs["routes"]
    main = allowance * 2 if allowance else row["estimated_round_trip_fuel_usd"]
    assert costs["transport"] == main + 85
    assert costs["total"] == costs["subtotal_excluding_transport"] + main + 85


def test_cruise_without_fare_or_transatlantic_drive_is_unpriced():
    for mode in ("drive", "cruise"):
        trip, _ = interpret(
            SearchRequest(builder={"departure_from": "DFW"}, constraints={"mode": mode})
        )
        costs, _, _ = estimate(BASE, trip, {}, 1)
        assert costs["transport"] is costs["total"] is None


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Denton,Texas", "Denton, TX"),
        ("Dallas Texas", "Dallas, TX"),
        ("Denton Texas, USA", "Denton, TX"),
        ("Lagos, Lagos State", "Lagos, NG"),
        ("Abuja, Federal Capital Territory", "Abuja, NG"),
        ("Austin, TX, USA", "Austin, TX"),
        ("Denton,  Texas, United States", "Denton, TX"),
        ("London, England", "London, GB"),
        ("Toronto, Ontario", "Toronto, CA"),
        ("Paris, Île-de-France", "Paris, FR"),
        ("Sydney, New South Wales", "Sydney, AU"),
        ("Berlin, Berlin", "Berlin, DE"),
        ("London, UK", "London, GB"),
        ("New York, NY", "New York City, NY"),
        ("New York, New York", "New York City, NY"),
        ("Washington, D.C.", "Washington, DC"),
        ("Toronto, ON", "Toronto, CA"),
        ("Vancouver, BC", "Vancouver, CA"),
        ("Sydney, NSW", "Sydney, AU"),
    ],
)
def test_search_accepts_browser_departure_labels(label, expected):
    trip, _ = interpret(SearchRequest(builder={"departure_from": label}))
    assert departure_city(trip.origins[0].city) == find_city(expected)


@pytest.mark.parametrize(
    "label",
    [
        "Paris, TX, France",
        "Dallas, Unknown",
        "Denton,,USA",
        "Denton Texas, Canada",
        "Argyle, Texas, GB",
    ],
)
def test_search_does_not_discard_conflicting_or_unknown_regions(label):
    with pytest.raises(ValueError, match="Unknown departure"):
        interpret(SearchRequest(builder={"departure_from": label}))


def test_smaller_departure_town_is_not_replaced_by_a_nearby_city():
    trip, _ = interpret(SearchRequest(builder={"departure_from": "Argyle, Texas"}))
    assert departure_city(trip.origins[0].city).market == "Argyle, TX"


@pytest.mark.parametrize(
    "label",
    [
        "Montalba-Tennessee Colony, Texas",
        "Montalba–Tennessee Colony, TX",
        "Montalba - Tennessee Colony CCD, Texas, USA",
    ],
)
def test_census_division_departure_preserves_the_search_and_reference_point(label):
    trip, _ = interpret(
        SearchRequest(
            builder={
                "departure_from": label,
                "countries": ["BS", "CA"],
                "continents": ["NA"],
                "start_date": "2026-12-24",
                "end_date": "2026-12-31",
                "party": "Solo",
                "total_budget_usd": 6242,
                "selections": {
                    "ACCOMMODATION": {"Stay type": ["Hotel"]},
                    "TRANSPORTATION": {"Getting to the destination": ["Drive"]},
                    "ACTIVITY_TIMES": {"Earliest start": ["09:00"], "Latest start": ["12:00"]},
                },
            }
        )
    )
    assert trip.origins[0].city == label
    origin = departure_city(label)
    assert origin.market == "Montalba-Tennessee Colony, TX"
    assert (origin.latitude, origin.longitude) == (31.890762, -95.803403)
    assert trip.countries == ["BS", "CA"] and trip.nights == 7 and trip.mode == "drive"


def test_census_divisions_require_unambiguous_state_and_preserve_city_priority():
    assert departure_city("Autaugaville CCD, Alabama").state == "AL"
    assert departure_city("Denton, TX") == find_city("Denton, TX")
    for label in (
        "Montalba-Tennessee Colony",
        "Montalba-Tennessee Colony, TX, Canada",
        "Montalba-Tennessee Colony, Alabama",
        "Fort Apache CCD, AZ",
    ):
        assert departure_city(label) is None


def test_search_preserves_custom_start_minutes():
    times = {"Earliest start": ["09:35"], "Latest start": ["15:10"]}
    request = SearchRequest(
        builder={"departure_from": "DFW", "selections": {"ACTIVITY_TIMES": times}}
    )
    assert request.builder.start_bound("Earliest start", 0) == 575
    assert request.builder.start_bound("Latest start", 0) == 910
    for values in (["09:34"], ["24:01"], ["12:65"], ["10:00", "12:00"], ["invalid"]):
        with pytest.raises(ValueError):
            SearchRequest(
                builder={"selections": {"ACTIVITY_TIMES": {**times, "Latest start": values}}}
            )


def test_airport_departure_implies_flying_and_city_names_are_not_iata_prefixes():
    trip, _ = interpret(SearchRequest(query="From DFW to Paris for five nights"))
    assert trip.mode == "fly" and trip.origins[0].city == "DFW"
    trip, _ = interpret(SearchRequest(query="Flights from San Francisco to Paris for five nights"))
    assert trip.origins[0].city == "San Francisco, CA"


def flight_request():
    return SearchRequest(
        builder={
            "departure_from": "DFW",
            "adults": 2,
            "countries": ["FR"],
            "city": "Paris",
            "start_date": START,
            "end_date": END,
            "selections": {"TRANSPORTATION": {"Getting to the destination": ["Flight"]}},
        },
        constraints={"transport_extras_usd": 100, "total_budget_usd": 2000},
    )


def test_flight_fallback_has_route_but_no_checkout(monkeypatch):
    monkeypatch.setattr(settings, "skyscanner_api_key", None)
    request = flight_request()
    trip, _ = interpret(request)
    costs, _, _ = estimate(BASE, trip, {}, 1)
    flights.attach_round_trips([(BASE, costs)], request, trip, START)
    (row,) = CostEstimate.model_validate(costs).routes
    assert (row.origin_airport, row.destination_airport, row.return_date) == ("DFW", "CDG", END)
    assert row.flight_status == "provider_not_configured" and row.flight_offer is None
    assert row.flight_search_url and costs["transport"] == 1900


def test_provider_offer_replaces_allowance_once_for_each_distinct_itinerary(monkeypatch):
    request = flight_request()
    trip, _ = interpret(request)
    journey = flights.Journey("DFW", "CDG", START, END, 2, (), None, False)

    def leg(start, end, day):
        local = {"year": day.year, "month": day.month, "day": day.day}
        return {
            "originPlaceId": start,
            "destinationPlaceId": end,
            "departureDateTime": dict(local, hour=8),
            "arrivalDateTime": dict(local, hour=18),
            "durationInMinutes": 600,
            "marketingCarrierIds": ["A"],
        }

    results = {
        "itineraries": {
            "offer": {
                "legIds": ["out", "back"],
                "pricingOptions": [
                    {
                        "price": {"amount": "1250000", "unit": "PRICE_UNIT_MILLI"},
                        "items": [{"agentId": "agent", "deepLink": "https://example.org/checkout"}],
                    }
                ],
            }
        },
        "legs": {"out": leg("1", "2", START), "back": leg("2", "1", END)},
        "places": {"1": {"iata": "DFW"}, "2": {"iata": "CDG"}},
        "carriers": {"A": {"name": "Example Airline"}},
        "agents": {"agent": {"name": "Example Seller"}},
    }
    calls = []

    def respond(req):
        import json

        calls.append(req.url.path)
        if req.url.path.endswith("/create"):
            assert json.loads(req.content) == journey.payload()
            return httpx.Response(
                200, json={"sessionToken": "abc", "status": "RESULT_STATUS_INCOMPLETE"}
            )
        return httpx.Response(
            200,
            json={
                "action": "RESULT_ACTION_REPLACED",
                "status": "RESULT_STATUS_COMPLETE",
                "content": {"results": results},
            },
        )

    real_client = httpx.Client
    monkeypatch.setattr(settings, "skyscanner_api_key", SecretStr("testing"))
    monkeypatch.setattr(flights, "sleep", lambda _: None)
    monkeypatch.setattr(
        flights.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw),
    )
    candidates = [(BASE, estimate(BASE, trip, {}, 1)[0]) for _ in range(2)]
    flights.attach_round_trips(candidates, request, trip, START)
    assert len(calls) == 2
    for _, costs in candidates:
        parsed = CostEstimate.model_validate(costs)
        (row,) = parsed.routes
        assert row.flight_offer.inbound.destination == row.flight_offer.outbound.origin == "DFW"
        assert row.flight_offer.purchase_url == "https://example.org/checkout"
        assert row.flight_status == "offer_found" and row.round_trip_per_person_usd == 625
        assert (
            parsed.transport == 1350 and parsed.total == 1350 + parsed.subtotal_excluding_transport
        )
        assert parsed.over_by == parsed.total - 2000
