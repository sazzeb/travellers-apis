import pytest
from fastapi.testclient import TestClient

from travel.main import app
from travel.search import service
from travel.search.catalog import Base
from travel.search.geography import find_city
from travel.search.intent import SearchRequest, interpret

EUROPE = (
    "Compare five destinations in Southern Europe for two adults flying from Dallas for seven nights "
    "in September. Our total budget is $4,000, including flights, hotels, meals, and activities. "
    "We want walkable neighborhoods, local markets, a UNESCO site, and one beach day."
)
WEEKEND = (
    "What’s a good weekend getaway within a three-hour drive of Dallas? "
    "I’d like a quiet place with hiking and a hotel under $150 a night."
)
GROUP = (
    "Six friends want to get away for four nights in June. Three of us are flying from Dallas and three "
    "from Chicago. Where can we meet for under $900 per person, including flights and a shared stay? "
    "Half of us want live music and nightlife, and the others want kayaking or hiking. "
    "Compare flight costs from both cities and suggest one activity we’d all enjoy together."
)
FAMILY = (
    "We’re two adults, a four-year-old, an eight-year-old, and a grandparent who can walk short distances. "
    "Where could we spend five nights in July within a five-hour drive of Dallas for $2,500 total? "
    "We need a step-free place to stay with a pool. Suggest one outing each morning, leave afternoons "
    "open for naps, and include a rainy-day option."
)


@pytest.mark.parametrize(
    "query,limit,people,nights",
    [(EUROPE, 5, 2, 7), (WEEKEND, 10, 1, 2), (GROUP, 10, 6, 4), (FAMILY, 10, 5, 5)],
)
def test_prompt_intent(query, limit, people, nights):
    trip, count = interpret(SearchRequest(query=query))
    assert (count, trip.travelers, trip.nights) == (limit, people, nights)
    if query == GROUP:
        assert [o.travelers for o in trip.origins] == [3, 3]
        assert trip.per_person_budget_usd == 900 and trip.budget_scope == "transport_and_stay"
    if query == EUROPE:
        assert (
            "ES" in trip.countries and "US" not in trip.countries and trip.total_budget_usd == 4000
        )
    if query == WEEKEND:
        assert trip.hotel_cap_usd == 150 and trip.drive_hours == 3
    if query == FAMILY:
        assert trip.child_ages == [4, 8] and trip.mornings_only and trip.rainy_day


def test_android_labeled_departure():
    request = SearchRequest(
        query="Leaving from: Denton, Texas; Departure date: Dec 16, 2026; Return date: Jan 7, 2027; Party type: Solo; Pets & assistance: Pets",
        builder={"start_date": "2026-12-16", "end_date": "2027-01-07", "party": "Solo"},
    )
    trip, _ = interpret(request)
    assert [(o.city, o.travelers) for o in trip.origins] == [("Denton, TX", 1)]
    assert trip.nights == 22
    assert find_city("Denton, Texas") == find_city("Denton, TX")


def test_rank_budget_and_unverified_requirements(monkeypatch, signed_in_traveler):
    city = find_city("Dallas, TX")
    bases = [
        Base(
            f"test:{i}",
            f"Park {i}",
            city,
            32.9 + i / 100,
            -96.9,
            "park",
            {"hiking": "Lake trail"},
            ["Lake trail"],
        )
        for i in range(12)
    ]
    bases.append(Base("distant", "Distant park", city, 35.8, -98.4, "park"))
    monkeypatch.setattr(service, "catalog", lambda: (bases, {}, None, {}, None))
    client = TestClient(app)
    r = client.post(
        "/api/v1/trips/overview",
        json={"query": FAMILY, "live_data": False, "constraints": {"room_nightly_usd": 200}},
    )
    assert r.status_code == 200
    results = r.json()["recommendations"]
    assert len({row["id"] for row in results}) == 10
    for row in results:
        assert row["id"] != "distant"
        assert (
            "step_free" in row["unconfirmed_preferences"]
            and "pool" in row["unconfirmed_preferences"]
        )
        assert row["costs"]["lodging"] == 200 * 3 * 5
        assert row["costs"]["over_by"] > 0
        assert len(row["itinerary"]) == 5 and row["rainy_day_idea"]
    empty = client.post(
        "/api/v1/trips/overview",
        json={"query": FAMILY, "live_data": False, "constraints": {"drive_hours": 0.05}},
    )
    assert empty.json()["recommendations"] == []


def test_invalid_group_size(signed_in_traveler):
    response = TestClient(app).post(
        "/api/v1/trips/search",
        json={"query": GROUP, "constraints": {"travelers": 1}, "live_data": False},
    )
    assert response.status_code == 422


def test_regional_search_and_exclusion():
    trip, _ = interpret(
        SearchRequest(query="Weekend in Texas with museums but no nightlife from Dallas")
    )
    assert trip.countries == ["US"] and trip.us_states == ["TX"]
    assert trip.interests == ["museums"] and trip.excluded_interests == ["nightlife"]


def test_partial_release_signals(tmp_path):
    import duckdb

    from travel.search.release_signals import read_signals

    store = tmp_path / "test.duckdb"
    with duckdb.connect(str(store)) as db:
        for table in ("wikidata", "foursquare", "overture", "openstreetmap"):
            db.execute(f"CREATE TABLE {table} AS SELECT 1 AS x, 2 AS y, 5 AS n")
        db.execute(
            "CREATE TABLE open_meteo AS SELECT 1 AS x, 2 AS y, 6 AS month, 0.7 AS mild_fraction"
        )
        db.execute(
            "CREATE TABLE ticketmaster AS SELECT 1 AS x, 2 AS y, DATE '2027-06-21' AS day, 3 AS n"
        )
    result = read_signals(store, 1, (1441,), 2027, 6)
    assert result[1441]["ticketmaster_events"] == 3 and result[1441]["foursquare"] == 5
    assert float(result[1441]["mild_day_fraction"]) == 0.7


def test_fare_model_roundtrip_and_temporal_validation():
    from travel.search.fare_models import market_key, predict_markets, train_fares

    rows = [
        dict(
            city1="Dallas, TX",
            city2=f"Example {n}, CA",
            year=str(year),
            quarter=str(q),
            nsmiles=str(120 * n),
            fare=str(140 + n * 6 + q),
        )
        for year in (2023, 2024, 2025)
        for q in (1, 2, 3, 4)
        for n in range(1, 10)
    ]
    bundle = train_fares(rows)
    assert bundle["validation"]["held_out"] == "2025-Q4"
    fare = predict_markets(bundle)[market_key("Example 1, CA", "Dallas, TX", 2)]
    assert 0 < fare.low <= fare.median <= fare.high
