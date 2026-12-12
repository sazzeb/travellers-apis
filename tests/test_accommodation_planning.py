from datetime import date, datetime, timedelta, timezone
from itertools import combinations

import pytest
from fastapi.testclient import TestClient

from travel.core.settings import settings
from travel.main import app
from travel.planning import service
from travel.planning.import_guides import build
from travel.planning.places import Place
from travel.search.geography import distance


START = date(2027, 6, 1)
COUNTRIES = ["FR", "IT", "DE", "ES", "JP", "KR"]


def test_same_city_anchor_ranked_by_actual_nearby_interests(post_search):
    records = [
        place("A: near venues"),
        place("Z: far across town", lat=45.4),
        place(
            "Covered market",
            "buy",
            tags=["markets"],
            lat=45.01,
            hours="Daily 11:00–18:00",
        ),
    ]
    ideas = post_search(
        records,
        {
            "countries": ["FR"],
            "days": 3,
            "selections": {"SHOPPING": {"Store or market": ["Local markets"]}},
        },
        limit=1,
    )
    assert ideas[0]["id"] == "A: near venues"
    visit = next(
        s
        for d in ideas[0]["itinerary"]
        for s in d["stops"]
        if s["place"]["name"] == "Covered market"
    )
    assert visit["start"] == "11:00" and visit["end"] == "13:15"


def test_beach_day_requires_a_beach_not_a_nearby_restaurant(post_search):
    records = [
        place("Home"),
        place("wv:terrace","eat",name="Seaside terrace",description="Near a beach and a former market.",
              tags=["beach","markets"],hours="24/7"),
        place("wv:shore","do",name="North Beach",hours="24/7"),
        place("wv:ruins","see",name="Ruins",description="A proposed UNESCO site.",tags=["unesco"]),
    ]
    idea, = post_search(records,{"countries":["FR"],"days":4},query="A beach day and local markets")
    visits = [s for d in idea["itinerary"] for s in d["stops"]]
    beach, = [s for s in visits if s["label"]=="Beach day"]
    assert beach["place"]["id"]=="wv:shore"
    start,end = (datetime.strptime(beach[k],"%H:%M") for k in ("start","end"))
    assert end-start == timedelta(hours=5)
    assert idea["why_it_fits"]["beach"]=="North Beach" and "markets" not in idea["why_it_fits"]
    assert all("unesco" not in v["place"]["tags"] for v in visits)


def test_morning_only_includes_the_return_journey(post_search):
    records = [place("Stay",checkout="14:00"), place("Cafe","eat",hours="24/7"),
               place("Walk","do",lat=45.04,hours="Daily 09:00–18:00")]
    idea, = post_search(records,{"countries":["FR"],"days":3},query="Leave afternoons open for naps")
    assert all(not d["return_to_stay"] or d["return_to_stay"]["arrive"] <= "12:00" for d in idea["itinerary"])
    assert [s["place"]["id"] for s in idea["itinerary"][1]["stops"]][:1] == ["Walk"]
    assert idea["itinerary"][-1]["checkout"]=="14:00"


def place(identifier, kind="stay", **kwargs):
    return Place.model_validate(
        dict(
            id=identifier,
            name=identifier,
            kind=kind,
            country="FR",
            city="Example",
            source="https://example.org/places",
            attribution="Test inventory",
            lat=45,
            lon=2,
            **({"stay_type": "hotel"} if kind == "stay" else {}),
        )
        | kwargs
    )


@pytest.fixture
def post_search(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "search_data_dir", tmp_path)
    monkeypatch.setattr(service, "catalog", lambda: ([], {}, None, {}, None))
    monkeypatch.setattr(service, "signals_for", lambda bases, trip: ({}, "fixture"))
    client = TestClient(app)

    def post(records, builder, **extras):
        build(tmp_path / "places.sqlite", records)
        response = client.post(
            "/api/v1/trips/search",
            json={"builder": builder, "live_data": False, **extras},
        )
        assert response.status_code == 200, response.text
        return response.json()["recommendations"]

    return post


@pytest.mark.parametrize("days", [3, 8, 15])
def test_six_countries_ten_spaced_stays_and_exact_days(post_search, days):
    records = [
        place(
            f"{country}-{j}-{offset}",
            city=f"City {j}",
            country=country,
            lat=10 + 5 * i + j + offset,
        )
        for i, country in enumerate(COUNTRIES)
        for j in range(3)
        for offset in (0, 0.001)
    ]
    results = post_search(
        records, {"countries": COUNTRIES, "start_date": START.isoformat(), "days": days}
    )
    assert len(results) == 10 and {r["country"] for r in results} == set(COUNTRIES)
    for a, b in combinations(results, 2):
        assert (
            distance(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
            >= 3 * 1.609344
        )
    for r in results:
        assert r["id"] == r["accommodation"]["id"]
        assert [d["date"] for d in r["itinerary"]] == [
            (START + timedelta(days=i)).isoformat() for i in range(days)
        ]


def test_scoped_city_state_and_supplier_quote(post_search):
    quote = dict(
        checkin=START,
        checkout=START + timedelta(days=2),
        guests=2,
        rooms=1,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
        total_usd_including_fees=230.17,
        booking_url="https://example.org/book",
    )
    hotel = dict(
        amenities=["pool"],
        rating_out_of_five=4.6,
        regions=["Example state"],
        quote=quote,
        room_types=["Double"],
    )
    rows = [
        place("matched", **hotel),
        place("wrong city", **(hotel | {"city": "Other"})),
        place("wrong state", **(hotel | {"regions": ["Other state"]})),
        place(
            "expired",
            lat=45.1,
            **(
                hotel
                | {
                    "quote": quote
                    | {"expires_at": datetime.now(timezone.utc) - timedelta(hours=1)}
                }
            ),
        ),
        place("party mismatch", lat=45.2, **(hotel | {"quote": quote | {"guests": 3}})),
        place("unconfirmed", lat=45.3, regions=["Example state"]),
        place("low rating", lat=45.4, **(hotel | {"rating_out_of_five": 2})),
    ]
    builder = dict(
        countries=["FR"],
        city="Example",
        regions=["Example state"],
        days=3,
        adults=2,
        start_date=START.isoformat(),
        minimum_rating=4,
        total_budget_usd=100,
        selections={
            "ACCOMMODATION": {"Room & facilities": ["Pool"]},
            "SEARCH_RULES": {"If a field is missing": ["Hide for strict filters"]},
        },
    )
    results = post_search(rows, builder, constraints={"hotel_cap_usd": 150})
    assert [r["id"] for r in results] == ["matched"]
    r = results[0]
    assert (
        r["costs"]["lodging"] == 230.17
        and r["accommodation"]["quote"]["booking_url"] == quote["booking_url"]
    )
    assert (
        r["costs"]["budget_status"] == "over_estimated_budget"
        and r["costs"]["total"] is None
    )
    assert r["accommodation"]["room_types"] == ["Double"]
    builder["selections"].pop("SEARCH_RULES")
    results = post_search(rows, builder, constraints={"hotel_cap_usd": 150})
    assert {r["id"] for r in results} == {
        "matched",
        "expired",
        "party mismatch",
        "unconfirmed",
    }
    assert all(
        r["accommodation"]["quote"] is None for r in results if r["id"] != "matched"
    )


def test_day_schedule_respects_event_times_transfers_hours_and_no_repeats(post_search):
    start = datetime.combine(START, datetime.min.time()).replace(hour=20, minute=30)
    rows = [
        place("Base", checkin="4 pm", checkout="11:00"),
        place(
            "Comedy A",
            "event",
            tags=["comedy"],
            event_category="comedy",
            event_start=start,
            event_end=start + timedelta(hours=2, minutes=30),
            seat_map="https://example.org/seats",
        ),
        place(
            "Comedy B",
            "event",
            tags=["comedy"],
            event_category="comedy",
            event_start=start + timedelta(days=1),
        ),
        place("Closed mall", "buy", opening_windows={}),
        place(
            "Mall",
            "buy",
            tags=["mall"],
            hours="24/7",
            merchandise=[{"name": "Jacket", "USD": 85}],
        ),
        place("Museum", "see", tags=["museums"], hours="24/7"),
        place("Museum duplicate", "see", name="Museum", hours="24/7"),
    ]
    rows.extend(
        place(
            f"Restaurant {i}",
            "eat",
            hours="24/7",
            menu_items=[{"item": "Soup", "USD": 5}],
        )
        for i in range(10)
    )
    results = post_search(
        rows,
        dict(
            days=3,
            countries=["FR"],
            start_date=START.isoformat(),
            selections={"SHOPPING": {"Store or market": ["Malls"]}},
        ),
    )
    days = results[0]["itinerary"]
    stops = [s for d in days for s in d["stops"]]
    names = [s["place"]["name"] for s in stops]
    assert len(set(names)) == len(names)
    assert (
        "Comedy A" in names and "Comedy B" not in names and "Closed mall" not in names
    )
    event = next(s for s in stops if s["label"] == "Event")
    assert (event["start"], event["end"], event["leave"]) == ("20:30", "23:00", "23:30")
    assert (
        days[0]["return_to_stay"]["arrive"] > event["leave"]
        and days[0]["checkin"] == "16:00"
    )
    assert (
        days[-1]["checkout"] == "11:00"
        and days[-1]["return_to_stay"]["arrive"] <= "11:00"
    )
    assert event["depart"] < event["start"] and event["place"]["seat_map"]
    shop = next(s for s in stops if s["place"]["name"] == "Mall")

    def minutes(t):
        h, m = map(int, t.split(":"))
        return h * 60 + m

    assert (
        minutes(shop["end"]) - minutes(shop["start"]) == 135
        and shop["place"]["merchandise"]
    )
    meals = [s for s in stops if s["place"]["kind"] == "eat"]
    assert len(meals) > 1 and all(
        minutes(s["end"]) - minutes(s["start"]) == 60 and s["place"]["menu_items"]
        for s in meals
    )
