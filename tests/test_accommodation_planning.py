from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from itertools import combinations
from threading import Barrier

import httpx
import pytest
from planning_fixtures import START, place
from pydantic import SecretStr

from travel.core.settings import settings
from travel.planning import foursquare, service
from travel.search.geography import distance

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
        place(
            "wv:terrace",
            "eat",
            name="Seaside terrace",
            description="Near a beach and a former market.",
            tags=["beach", "markets"],
            hours="24/7",
        ),
        place("wv:shore", "do", name="North Beach", hours="24/7"),
        place(
            "wv:ruins", "see", name="Ruins", description="A proposed UNESCO site.", tags=["unesco"]
        ),
    ]
    (idea,) = post_search(
        records, {"countries": ["FR"], "days": 4}, query="A beach day and local markets"
    )
    visits = [s for d in idea["itinerary"] for s in d["stops"]]
    (beach,) = [s for s in visits if s["label"] == "Beach day"]
    assert beach["place"]["id"] == "wv:shore"
    start, end = (datetime.strptime(beach[k], "%H:%M") for k in ("start", "end"))
    assert end - start == timedelta(hours=5)
    assert idea["why_it_fits"]["beach"] == "North Beach" and "markets" not in idea["why_it_fits"]
    assert all("unesco" not in v["place"]["tags"] for v in visits)


def test_morning_only_includes_the_return_journey(post_search):
    records = [
        place("Stay", checkout="14:00"),
        place("Cafe", "eat", hours="24/7"),
        place("Walk", "do", lat=45.04, hours="Daily 09:00–18:00"),
    ]
    (idea,) = post_search(
        records, {"countries": ["FR"], "days": 3}, query="Leave afternoons open for naps"
    )
    assert all(
        not d["return_to_stay"] or d["return_to_stay"]["arrive"] <= "12:00"
        for d in idea["itinerary"]
    )
    assert [s["place"]["id"] for s in idea["itinerary"][1]["stops"]][:1] == ["Walk"]
    assert idea["itinerary"][-1]["checkout"] == "14:00"


def test_guides_resolve_dutch_country_and_mediawiki_region_titles(monkeypatch):
    from travel.planning import import_guides

    hotel = "{{sleep|name=Example Hotel|lat=51|long=4}}"
    pages = [
        ("Amsterdam", hotel + "{{isPartOf|North_Holland}}"),
        ("North Holland", "{{isPartOf|Netherlands}}"),
        ("Venice", hotel + "{{isPartOf|Northeast_Italy}}"),
        ("Northeast Italy", "{{isPartOf|Italy}}"),
    ]
    monkeypatch.setattr(import_guides, "guide_pages", lambda path: iter(pages))
    assert {(p.city, p.country) for p in import_guides.guides(None)} == {
        ("Amsterdam", "NL"),
        ("Venice", "IT"),
    }


def test_ticketed_show_can_cross_adjacent_selected_windows_not_gaps(post_search):
    start = datetime(2027, 6, 2, 16, 30)
    records = [
        place("Stay"),
        place(
            "Concert",
            "event",
            event_start=start,
            event_end=start + timedelta(hours=2),
            event_category="music",
            details={"priceRanges": [{"min": 15, "max": 25, "currency": "EUR"}]},
        ),
    ]
    windows = ["Afternoon · 12–17", "Evening · 17–21"]
    builder = {
        "countries": ["FR"],
        "start_date": START.isoformat(),
        "days": 3,
        "selections": {
            "ACTIVITY_TIMES": {"Suggested windows": windows},
            "EVENTS_NIGHTLIFE": {"Practical filters": ["Ticketed"]},
        },
    }
    day = post_search(records, builder)[0]["itinerary"][1]
    assert [s["place"]["id"] for s in day["stops"]] == ["Concert"]
    windows[1] = "Late night · 21–02"
    assert not post_search(records, builder)[0]["itinerary"][1]["stops"]


def test_one_to_two_hours_adjusts_shopping_but_does_not_shorten_events(post_search):
    start = datetime.combine(START + timedelta(days=1), datetime.min.time()).replace(hour=18)
    records = [
        place("Base"),
        place("Market", "buy", hours="24/7"),
        place("Evening show", "event", event_start=start, event_end=start + timedelta(hours=3)),
    ]
    (idea,) = post_search(
        records,
        {
            "countries": ["FR"],
            "start_date": START.isoformat(),
            "days": 3,
            "selections": {"ACTIVITY_TIMES": {"Duration & buffer": ["1–2 hours", "30-min buffer"]}},
        },
    )
    visits = [s for day in idea["itinerary"] for s in day["stops"]]
    assert [s["place"]["id"] for s in visits] == ["Market"]
    begin, end = (datetime.strptime(visits[0][key], "%H:%M") for key in ("start", "end"))
    assert end - begin == timedelta(hours=2)


@pytest.fixture
def fsq(monkeypatch):
    monkeypatch.setattr(settings, "foursquare_places_api_key", SecretStr("mock-key"))
    monkeypatch.setattr(settings, "foursquare_places_profile", "premium")
    monkeypatch.setattr(service, "typical_weather", lambda *args: {})
    monkeypatch.setattr(service, "attach_round_trips", lambda *args: None)
    requests = []
    photo = {"prefix": "https://images.example.org/", "suffix": "/one.jpg"}
    hotel = {
        "fsq_place_id": "hotel1",
        "name": "Example Hotel",
        "latitude": 45,
        "longitude": 2,
        "location": {"country": "FR"},
        "categories": [{"name": "Hotel"}],
        "rating": 8.6,
        "stats": {"total_ratings": 120, "total_photos": 30},
        "veracity_rating": 5,
        "photos": [photo, {**photo, "suffix": "/two.jpg"}],
        "place_actions": [
            {"action": "delivery", "url": "https://example.org/order"},
            {"action": "reservation", "url": "https://example.org/reserve"},
        ],
    }
    cafe = {
        "fsq_place_id": "cafe1",
        "name": "Corner Café",
        "latitude": 45,
        "longitude": 2,
        "location": {"country": "FR"},
        "categories": [{"name": "Café"}],
        "rating": 9,
        "tips": [{"text": "Good coffee"}],
        "photos": [photo, photo],
        "hours": {"display": "24/7"},
        "place_actions": [{"action": "delivery", "url": "https://example.org"}],
    }

    def respond(url, *, params, headers, timeout, follow_redirects):
        assert headers["Authorization"] == "Bearer mock-key"
        assert not follow_redirects and url == "https://places-api.foursquare.com/places/search"
        requests.append(params)
        payload = {"results": [None, {}, cafe, cafe, hotel]}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(foursquare.httpx, "get", respond)
    foursquare._cache.clear()
    yield requests, hotel
    foursquare._cache.clear()


def test_premium_search_enriches_stay_and_guide_stop(post_search, fsq):
    requests, _ = fsq
    records = [place("base", name="Example Hotel"), place("guide", "eat", name="Corner Cafe")]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "minimum_rating": 4,
        "selections": {"SEARCH_RULES": {"If a field is missing": ["Hide for strict filters"]}},
    }
    (idea,) = post_search(records, builder, live_data=True)
    stay = idea["accommodation"]
    assert stay["id"] == "base" and stay["rating_out_of_five"] == 4.3
    assert stay["details"]["foursquare"]["stats"]["total_ratings"] == 120
    assert stay["booking_url"] == "https://example.org/reserve"
    assert stay["photos"] == [
        "https://images.example.org/original/one.jpg",
        "https://images.example.org/original/two.jpg",
    ]
    stops = [s["place"] for d in idea["itinerary"] for s in d["stops"]]
    assert {s["id"] for s in stops} == {"guide"}
    assert stops[0]["reviews"] == ["Good coffee"] and len(stops[0]["photos"]) == 1
    assert stops[0]["booking_url"] is None
    (params,) = requests
    assert {"rating", "photos", "stats", "place_actions"} <= set(params["fields"].split(","))


def test_premium_respects_identity_and_existing_booking(fsq):
    _, hotel = fsq
    stay = place("base", name="Example Hotel", booking_url="https://supplier.example.org/book")
    assert foursquare.enrich_stay(stay, [foursquare._place(hotel)]).booking_url == stay.booking_url
    hotel["latitude"] = 45.1
    assert foursquare.enrich_stay(stay, [foursquare._place(hotel)]) is stay
    hotel.update(latitude=45, name="Another Hotel")
    assert foursquare.enrich_stay(stay, [foursquare._place(hotel)]) is stay


def test_premium_rating_before_spacing(post_search, fsq, monkeypatch):
    _, hotel = fsq

    def nearby_hotels(*args):
        return [
            foursquare._place({**hotel, "fsq_place_id": name, "name": name, "rating": rating})
            for name, rating in [("Z", 6), ("A", 9)]
        ]

    monkeypatch.setattr(foursquare, "_search", nearby_hotels)
    records = [place("Z"), place("A", lat=45.0001)]
    (idea,) = post_search(
        records, {"countries": ["FR"], "days": 2, "minimum_rating": 4}, limit=1, live_data=True
    )
    assert idea["id"] == "A"
    assert idea["accommodation"]["rating_out_of_five"] == 4.5


def test_foursquare_offline_and_pro_requests(post_search, fsq, monkeypatch):
    requests, _ = fsq
    records = [place("base", name="Example Hotel")]
    builder = {"countries": ["FR"], "days": 2}
    post_search(records, builder)
    assert not requests
    monkeypatch.setattr(settings, "foursquare_places_profile", "pro")
    post_search(records, builder, live_data=True)
    assert len(requests) == 1
    assert "rating" not in requests[0]["fields"]


def test_premium_failure_retains_guide_but_not_unverified_strict_rating(
    post_search, fsq, monkeypatch
):
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(1)
        raise OSError("offline")

    monkeypatch.setattr(foursquare.httpx, "get", unavailable)
    records = [place("base", name="Example Hotel")]
    builder = {"countries": ["FR"], "days": 2}
    (idea,) = post_search(records, builder, live_data=True)
    assert idea["accommodation"]["rating_out_of_five"] is None
    builder.update(
        minimum_rating=4,
        selections={"SEARCH_RULES": {"If a field is missing": ["Hide for strict filters"]}},
    )
    assert not post_search(records, builder, live_data=True)
    assert len(calls) == 1


@pytest.mark.parametrize("profile", ["pro", "premium"])
def test_one_foursquare_call_across_ten_destinations_and_refresh(
    post_search, fsq, monkeypatch, profile
):
    requests, _ = fsq
    monkeypatch.setattr(settings, "foursquare_places_profile", profile)
    records = [place(str(i), lat=45 + i, city=f"City {i}") for i in range(10)]
    for _ in range(2):
        ideas = post_search(records, {"countries": ["FR"], "days": 3}, live_data=True)
        assert len(ideas) == 10
        assert all(
            not day["stops"]
            for idea in ideas
            if idea["latitude"] != 45
            for day in idea["itinerary"]
        )
    assert len(requests) == 1


def test_concurrent_foursquare_search_and_expiration(fsq, monkeypatch):
    requests, _ = fsq
    barrier = Barrier(8)
    stay = place("shared")
    monkeypatch.setattr(foursquare, "monotonic", lambda: 1)

    def lookup(_):
        barrier.wait(timeout=5)
        return foursquare.local_places(stay)

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(lookup, range(8)))
    assert len(requests) == 1
    monkeypatch.setattr(foursquare, "monotonic", lambda: 3602)
    foursquare.local_places(stay)
    assert len(requests) == 2


@pytest.mark.parametrize("status", [302, 401, 429, 500])
def test_foursquare_never_retries_or_follows_redirects(fsq, monkeypatch, status):
    calls = []

    def reject(url, **kwargs):
        assert kwargs["follow_redirects"] is False
        calls.append(url)
        return httpx.Response(
            status,
            headers={"Location": "https://example.org/other"},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(foursquare.httpx, "get", reject)
    assert foursquare.local_places(place("hotel")) is None
    assert foursquare.local_places(place("hotel")) is None
    assert len(calls) == 1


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
            distance(a["latitude"], a["longitude"], b["latitude"], b["longitude"]) >= 3 * 1.609344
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
                | {"quote": quote | {"expires_at": datetime.now(timezone.utc) - timedelta(hours=1)}}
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
    assert r["costs"]["budget_status"] == "over_estimated_budget" and r["costs"]["total"] is None
    assert r["accommodation"]["room_types"] == ["Double"]
    builder["selections"].pop("SEARCH_RULES")
    results = post_search(rows, builder, constraints={"hotel_cap_usd": 150})
    assert {r["id"] for r in results} == {
        "matched",
        "expired",
        "party mismatch",
        "unconfirmed",
    }
    assert all(r["accommodation"]["quote"] is None for r in results if r["id"] != "matched")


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
    assert "Comedy A" in names and "Comedy B" not in names and "Closed mall" not in names
    event = next(s for s in stops if s["label"] == "Event")
    assert (event["start"], event["end"], event["leave"]) == ("20:30", "23:00", "23:30")
    assert days[0]["return_to_stay"]["arrive"] > event["leave"] and days[0]["checkin"] == "16:00"
    assert days[-1]["checkout"] == "11:00" and days[-1]["return_to_stay"]["arrive"] <= "11:00"
    assert event["depart"] < event["start"] and event["place"]["seat_map"]
    shop = next(s for s in stops if s["place"]["name"] == "Mall")

    def minutes(t):
        h, m = map(int, t.split(":"))
        return h * 60 + m

    assert minutes(shop["end"]) - minutes(shop["start"]) == 135 and shop["place"]["merchandise"]
    meals = [s for s in stops if s["place"]["kind"] == "eat"]
    assert len(meals) > 1 and all(
        minutes(s["end"]) - minutes(s["start"]) == 60 and s["place"]["menu_items"] for s in meals
    )


def test_booking_batch_powers_complete_cards_without_network(post_search, tmp_path):
    import json

    from travel.planning.booking import booking_stays

    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "cities": {"-12": {"name": "Example", "country": "FR"}},
                "types": {"204": "hotel"},
                "facilities": {"1": "Pool"},
            }
        )
    )
    details = tmp_path / "batch.json"
    record = {
        "id": 123,
        "accommodation_status": "open",
        "accommodation_type": 204,
        "name": {"en-us": "Paris Example"},
        "location": {"country": "fr", "city": -12, "coordinates": {"latitude": 45, "longitude": 2}},
        "url": {"web": "https://www.booking.com/hotel/fr/example.html"},
        "rating": {"number_of_reviews": 12, "review_score": 8.6, "stars": 5},
        "photos": [
            {"url": {"large": "https://a.bstatic.com/2.jpg"}},
            {"main_photo": True, "url": {"large": "https://a.bstatic.com/1.jpg"}},
            {"url": {"large": "https://a.bstatic.com/1.jpg"}},
        ],
        "facilities": [{"id": 1}],
        "rooms": [{"name": {"en-gb": "Suite"}}],
        "checkin_checkout_times": {"checkin_from": "15:00:00"},
    }
    details.write_text(
        json.dumps({"data": [record, dict(record, id=124, accommodation_status="closed")]})
    )
    (hotel,) = booking_stays([details], catalog)
    assert (
        hotel.checkin == "15:00" and hotel.room_types == ["Suite"] and hotel.amenities == ["Pool"]
    )
    incomplete = place("unrated", lat=46, website="https://example.org")
    builder = {"countries": ["FR"], "days": 3, "require_complete_stay": True}
    (idea,) = post_search([incomplete, hotel], builder)
    assert idea["id"] == "booking:123"
    assert idea["accommodation"]["rating_out_of_five"] == 4.3
    assert idea["accommodation"]["booking_url"] == record["url"]["web"]
    assert idea["accommodation"]["photos"] == [
        "https://a.bstatic.com/1.jpg",
        "https://a.bstatic.com/2.jpg",
    ]
    assert not idea["fit"]["lodging_quote_matched"]
    assert "reviews" in idea["fit"]["missing_stay_fields"]
    assert post_search([incomplete], builder) == []


def test_rank_scheduled_interest_before_unusable_nearby_hint(post_search):
    rows = [
        place("Z"),
        place("A", lat=46),
        place("closed", "see", tags=["museums"], opening_windows={}),
        place("open", "see", lat=46, tags=["museums"], hours="24/7"),
    ]
    (idea,) = post_search(
        rows,
        {"countries": ["FR"], "start_date": START.isoformat(), "days": 3},
        query="museums",
        limit=1,
    )
    assert idea["id"] == "A" and idea["fit"]["matched_interests"] == ["museums"]
    assert idea["fit"]["scheduled_stops"] == 1
    assert idea["accommodation"]["booking_url"] is None
    assert "booking_url" in idea["fit"]["missing_stay_fields"]


def test_budget_before_diversity_and_scheduled_events(post_search):
    rows = [
        place("Z", published_price="USD 40/night"),
        place("A", lat=46, published_price="USD 50/night"),
        place("expensive", lat=47, city="Other", published_price="USD 990/night"),
        place(
            "show",
            "event",
            lat=46,
            event_category="music",
            event_start=datetime(2027, 6, 2, 19),
            photos=["https://example.org/photo"],
            booking_url="https://example.org/tickets",
            details={"priceRanges": [{"min": 15, "max": 20}]},
        ),
        place(
            "early", "event", lat=46, event_category="music", event_start=datetime(2027, 6, 1, 10)
        ),
    ]
    builder = {
        "countries": ["FR"],
        "start_date": START.isoformat(),
        "days": 3,
        "total_budget_usd": 900,
        "selections": {
            "EVENTS_NIGHTLIFE": {"Event type": ["Concerts"], "Time preferences": ["Evening"]}
        },
    }
    results = post_search(
        rows, builder, constraints={"round_trip_transport_per_person_usd": 100}, limit=2
    )
    assert [x["id"] for x in results] == ["A", "Z"]
    first = results[0]
    assert first["fit"]["scheduled_events"] == 1
    assert first["event"]["photos"] == ["https://example.org/photo"]
    assert first["event"]["price_ranges"][0]["min"] == 15
    assert first["event"]["ticket_availability"] == "unknown"
    assert first["costs"]["remaining_usd"] == 900 - first["costs"]["compared_amount"]
    assert first["fit"]["requested_interests"] == ["music"]


def test_no_concerts_does_not_trigger_event_lookup(post_search, monkeypatch):
    from travel.planning import providers

    monkeypatch.setattr(
        providers, "trip_events", lambda *args: pytest.fail("unexpected event lookup")
    )
    monkeypatch.setattr(service, "typical_weather", lambda *args: {})
    monkeypatch.setattr(settings, "foursquare_places_api_key", None)
    (idea,) = post_search(
        [place("base")],
        {"countries": ["FR"], "start_date": START.isoformat()},
        query="no concerts",
        live_data=True,
    )
    assert not idea["fit"]["event_requested"] and idea["event_data_status"] == "not requested"


def test_music_venue_is_not_a_scheduled_concert(post_search):
    (idea,) = post_search(
        [place("home"), place("bar", "do", tags=["music"], hours="24/7")],
        {"countries": ["FR"], "days": 3},
        query="concerts",
    )
    assert "music" not in idea["why_it_fits"]
    assert idea["fit"]["unmatched_interests"] == ["music"]
    assert not idea["event"] and idea["fit"]["scheduled_events"] == 0


def test_snapshot_shortlist_finds_matching_city_outside_initial_top_two(post_search, tmp_path):
    import json

    from travel.catalog import event_store

    row = {
        "eventId": "A1",
        "eventName": "Jazz concert",
        "eventStartLocalDate": "2027-06-02",
        "eventStartLocalTime": "19:00",
        "classificationSegment": "Music",
        "eventStatus": "onsale",
        "venue": {
            "venueName": "Hall",
            "venueCity": "Example",
            "venueCountryCode": "FR",
            "venueLatitude": 45,
            "venueLongitude": 2,
        },
    }
    path = tmp_path / "events.json"
    path.write_text(json.dumps([row]))
    event_store.publish([(path, 1, "2027-05-01")], event_store.store_path())
    ideas = post_search(
        [place("A"), place("B", city="Second", lat=46), place("C", city="Third", lat=47)],
        {"countries": ["FR"], "days": 3, "start_date": START.isoformat()},
        query="concerts",
        limit=1,
    )
    assert ideas[0]["id"] == "A"
    assert ideas[0]["event"]["name"] == "Jazz concert"
    assert ideas[0]["fit"]["matched_interests"] == ["music"]


def test_live_shortlist_reuses_one_area_for_complete_cards(post_search, fsq):
    calls, _ = fsq
    records = [place("base", name="Example Hotel"), place("Z", lat=45.05)]
    (idea,) = post_search(
        records,
        {"countries": ["FR"], "days": 3, "require_complete_stay": True},
        query="restaurants",
        live_data=True,
        limit=1,
    )
    assert idea["id"] == "base" and len(calls) == 1
    assert not {"rating_out_of_five", "multiple_photos", "booking_url"}.intersection(
        idea["fit"]["missing_stay_fields"]
    )


def test_budget_continuum_not_three_presets(post_search):
    # Same map location: quality must win within budget before map de-duplication.
    rows = [
        place(str(i), rating_out_of_five=3 + i / 4, published_price=f"USD {100 * i}/night")
        for i in range(1, 9)
    ]
    scores = []
    for i in range(1, 9):
        (idea,) = post_search(
            rows,
            {"countries": ["FR"], "days": 3, "total_budget_usd": 295 + i * 200},
            constraints={"round_trip_transport_per_person_usd": 100},
            limit=1,
        )
        assert idea["id"] == str(i)
        assert idea["costs"]["remaining_usd"] == 0
        scores.append(idea["experience"]["score"])
    assert all(a < b for a, b in zip(scores, scores[1:]))


def test_package_optimization_reallocates_and_respects_party_and_caps(post_search):
    # Base = 2 x $100 transport + 2 x $140 lodging + 6 x $65 meals/activities.
    rows = [
        place(
            "stay", upgrades=[dict(name="Room view", extra_usd=40, unit="room_night", benefit=9)]
        ),
        place(
            "Museum",
            "see",
            hours="24/7",
            tags=["museums"],
            upgrades=[dict(name="Guide", extra_usd=20, unit="person", benefit=6)],
        ),
        place(
            "Lunch",
            "eat",
            hours="24/7",
            upgrades=[dict(name="Tasting", extra_usd=40, unit="party", benefit=6)],
        ),
    ]
    builder = {"countries": ["FR"], "days": 3, "adults": 2, "rooms": 1, "total_budget_usd": 2000}
    constraints = {
        "round_trip_transport_per_person_usd": 100,
        "per_person_budget_usd": 500,
        "reserve_percent": 5,
    }
    (idea,) = post_search(rows, builder, constraints=constraints)
    assert {x["name"] for x in idea["experience"]["upgrades"]} == {"Guide", "Tasting"}
    assert idea["costs"]["reserve_usd"] == 50
    assert idea["costs"]["budget_limit_usd"] == idea["costs"]["total"] == 950
    assert idea["costs"]["remaining_usd"] == 0
    constraints.update(per_person_budget_usd=900, hotel_cap_usd=150)
    (idea,) = post_search(rows, builder, constraints=constraints)
    assert idea["costs"]["lodging"] == 280 and len(idea["experience"]["upgrades"]) == 2
    assert idea["experience"]["upgrade_targets_usd"]["lodging"] == 20
    constraints.update(budget_scope="transport_and_stay", hotel_cap_usd=200)
    (idea,) = post_search(rows, builder, constraints=constraints)
    assert [x["name"] for x in idea["experience"]["upgrades"]] == ["Room view"]
    assert idea["costs"]["compared_amount"] == 560 and idea["costs"]["total"] == 950


def test_ticket_ceiling_and_unknown_transport(post_search):
    rows = [
        place("stay", upgrades=[dict(name="Suite", extra_usd=10, unit="party", benefit=10)]),
        place(
            "Jazz",
            "event",
            event_start=datetime(2027, 6, 2, 19),
            event_category="music",
            details={"priceRanges": [{"currency": "USD", "min": 25, "max": 75.25}]},
        ),
    ]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "adults": 2,
        "start_date": START.isoformat(),
        "total_budget_usd": 1020.50,
    }
    constraints = {"round_trip_transport_per_person_usd": 100}
    (idea,) = post_search(rows, builder, constraints=constraints, query="concerts")
    assert idea["costs"]["event_tickets_usd"] == 150.50
    assert idea["costs"]["remaining_usd"] == 0 and idea["event"]["name"] == "Jazz"
    builder["total_budget_usd"] -= 0.01
    (idea,) = post_search(rows, builder, constraints=constraints, query="concerts")
    assert idea["event"] is None and idea["costs"]["event_tickets_usd"] == 0
    (idea,) = post_search(rows, builder, constraints={"mode": "train"}, query="concerts")
    assert idea["costs"]["total"] is None and not idea["experience"]["upgrades"]


def test_best_bundle_matches_exhaustive_search():
    from itertools import product

    from travel.planning.experience import best_bundle

    groups = [
        [dict(extra_usd=cost, benefit=gain) for cost, gain in options]
        for options in (
            [(0.23, 3), (0.37, 5)],
            [(0.11, 2), (0.29, 5)],
            [(0.31, 6)],
            [(0.12, 2), (0.15, 2)],
        )
    ]

    def outcome(items):
        return sum(o["benefit"] for o in items if o), -sum(
            round(o["extra_usd"] * 100) for o in items if o
        )

    possibilities = [outcome(items) for items in product(*([None, *g] for g in groups))]
    for cents in range(120):
        assert outcome(best_bundle(groups, cents)) == max(
            pair for pair in possibilities if -pair[1] <= cents
        )


def test_flight_upgrade_same_lookup_and_price_boundary(post_search, monkeypatch):
    from travel.search import flights

    calls = []

    def offers(journey):
        calls.append(journey)

        def leg(start, end, day, minutes):
            local = {"year": day.year, "month": day.month, "day": day.day}
            return {
                "originPlaceId": start,
                "destinationPlaceId": end,
                "departureDateTime": dict(local, hour=8),
                "arrivalDateTime": dict(local, hour=18),
                "durationInMinutes": minutes,
            }

        results = {
            "itineraries": {},
            "legs": {},
            "places": {"1": {"iata": "DFW"}, "2": {"iata": "CDG"}},
        }
        for fare, minutes in [(500, 900), (600, 600), (700, 750)]:
            out, back = str(fare) + "out", str(fare) + "back"
            results["legs"][out] = leg("1", "2", journey.outbound, minutes)
            results["legs"][back] = leg("2", "1", journey.inbound, minutes)
            results["itineraries"][str(fare)] = {
                "legIds": [out, back],
                "pricingOptions": [
                    {
                        "price": {"amount": fare, "unit": "PRICE_UNIT_WHOLE"},
                        "items": [{"deepLink": f"https://example.org/{fare}"}],
                    }
                ],
            }
        options = flights.flight_options(results, journey)
        assert len(options) == 2
        return "offer_found", options

    monkeypatch.setattr(settings, "skyscanner_api_key", SecretStr("mock"))
    monkeypatch.setattr(settings, "foursquare_places_api_key", None)
    monkeypatch.setattr(flights, "shop", offers)
    monkeypatch.setattr(flights, "gateway", lambda city: "CDG")
    monkeypatch.setattr(service, "typical_weather", lambda *args: {})
    for budget, fare in [(1074.99, 500), (1075, 600)]:
        (idea,) = post_search(
            [place("base")],
            {
                "departure_from": "DFW",
                "countries": ["FR"],
                "days": 3,
                "start_date": (date.today() + timedelta(days=30)).isoformat(),
                "total_budget_usd": budget,
            },
            constraints={"mode": "fly"},
            live_data=True,
        )
        costs = idea["costs"]
        assert costs["transport"] == fare and costs["total"] == 475 + fare
        assert costs["routes"][0]["flight_offer"]["purchase_url"] == f"https://example.org/{fare}"
    assert len(calls) == 2


def test_known_over_budget_and_no_budget(post_search):
    constraints = {"round_trip_transport_per_person_usd": 100}
    rows = [place("stay", upgrades=[dict(name="View", extra_usd=1, unit="party", benefit=1)])]
    builder = {"countries": ["FR"], "days": 3}
    assert not post_search(rows, dict(builder, total_budget_usd=574.99), constraints=constraints)
    (idea,) = post_search(rows, builder, constraints=constraints)
    assert idea["costs"]["total"] == 575
    assert idea["experience"]["upgrades"] == []
    assert idea["experience"]["upgrade_targets_usd"] == {}


def test_discretionary_stop_preserves_requested_ticket_budget(post_search):
    rows = [
        place("stay"),
        place(
            "premium",
            "see",
            rating_out_of_five=5,
            visit_price_per_person_usd=90,
            opening_windows={3: [(540, 960)]},
        ),
        place(
            "included",
            "see",
            rating_out_of_five=4,
            visit_price_per_person_usd=10,
            opening_windows={3: [(540, 960)]},
        ),
        place(
            "show",
            "event",
            event_start=datetime(2027, 6, 2, 19),
            event_category="music",
            visit_price_per_person_usd=50,
        ),
    ]
    (idea,) = post_search(
        rows,
        {"countries": ["FR"], "days": 3, "start_date": START.isoformat(), "total_budget_usd": 625},
        query="concerts",
        constraints={"round_trip_transport_per_person_usd": 100},
    )
    assert idea["event"]["name"] == "show" and idea["costs"]["remaining_usd"] == 0
    assert "included" in [s["place"]["id"] for d in idea["itinerary"] for s in d["stops"]]


def test_experience_budget_protects_sports_and_funds_better_outing(post_search):
    rows = [
        place("hotel", amenities=["Workspace"]),
        place("dinner", "eat", tags=["Fine dining"], visit_price_per_person_usd=210),
        place(
            "basic", "do", tags=["Kayaking"], rating_out_of_five=3, visit_price_per_person_usd=60
        ),
        place(
            "premium",
            "do",
            tags=["Kayaking", "Equipment included"],
            rating_out_of_five=5,
            visit_price_per_person_usd=160,
        ),
        place(
            "game",
            "event",
            event_category="sports",
            event_start=datetime(2027, 6, 2, 19),
            visit_price_per_person_usd=80,
        ),
    ]
    builder = {
        "countries": ["FR"],
        "start_date": START.isoformat(),
        "days": 3,
        "selections": {
            "EVENTS_NIGHTLIFE": {"Event type": ["Sports"], "Practical filters": ["Ticketed"]},
            "ACTIVITIES_RECREATION": {
                "Outdoor activities": ["Kayaking"],
                "Effort, equipment & access": ["Equipment included"],
            },
            "FOOD_DRINK": {"Food experiences": ["Fine dining"]},
            "PRACTICAL_NEEDS": {"Practical preferences": ["Remote-work space"]},
            "ACCOMMODATION": {"Stay type": ["Hotel"]},
        },
    }
    for budget, outing in [(655, "basic"), (830, "premium")]:
        (idea,) = post_search(
            rows,
            dict(builder, total_budget_usd=budget),
            constraints={"round_trip_transport_per_person_usd": 100},
        )
        ids = {stop["place"]["id"] for day in idea["itinerary"] for stop in day["stops"]}
        assert ids == ({"basic", "game"} if outing == "basic" else {"premium", "dinner", "game"})
        assert idea["costs"]["total"] == budget
        assert idea["costs"]["event_tickets_usd"] == 80
        matched = idea["experience"]["matched_filters"]
        assert matched["PRACTICAL_NEEDS"]["Practical preferences"] == ["workspace"]
        assert matched["EVENTS_NIGHTLIFE"]["Event type"] == ["sports"]
        assert ("equipment included" in idea["fit"]["matched_interests"]) == (outing == "premium")


def test_purchase_reserve_and_scoped_upgrade_evidence(post_search):
    rows = [
        place("hotel", upgrades=[dict(name="View", extra_usd=40, unit="party", benefit=10)]),
        place("mall", "buy", tags=["Mall", "Indoor", "Fashion"]),
        place(
            "gallery",
            "see",
            tags=["Gallery"],
            upgrades=[
                dict(
                    name="Private guide",
                    tags=["Private tour"],
                    extra_usd=40,
                    unit="party",
                    benefit=6,
                )
            ],
        ),
        place("club", "drink", tags=["Nightclub"]),
    ]
    builder = {
        "countries": ["FR"],
        "days": 4,
        "total_budget_usd": 869.99,
        "selections": {
            "SHOPPING": {
                "Store or market": ["Malls"],
                "What to buy": ["Fashion"],
                "Purchase budget": ["Under $50"],
                "Visit preferences": ["Indoor"],
            },
            "CULTURE_HISTORY": {
                "Site or experience": ["Art galleries"],
                "How to visit": ["Private tour"],
            },
            "EVENTS_NIGHTLIFE": {"Event type": ["Nightclubs"], "Practical filters": ["Indoor"]},
        },
    }
    constraints = {"round_trip_transport_per_person_usd": 100}
    (idea,) = post_search(rows, builder, constraints=constraints)
    assert idea["costs"]["total"] == 869.99
    assert idea["costs"]["shopping_allowance_usd"] == 49.99
    assert [u["name"] for u in idea["experience"]["upgrades"]] == ["Private guide"]
    assert "private tour" in idea["fit"]["matched_interests"]
    assert "nightlife" in idea["fit"]["matched_interests"]
    assert "SHOPPING" not in idea["preference_review"]
    assert "indoor" in idea["preference_review"]["EVENTS_NIGHTLIFE"]
    builder["selections"]["SHOPPING"]["Purchase budget"] = ["Custom amount"]
    builder.update(shopping_budget_usd=90, total_budget_usd=870)
    (idea,) = post_search(rows, builder, constraints=constraints)
    assert idea["costs"]["total"] == 870 and not idea["experience"]["upgrades"]
    assert "private tour" in idea["fit"]["unmatched_interests"]
    assert post_search(rows, dict(builder, total_budget_usd=869.99), constraints=constraints) == []


def test_form_fallback_and_group_diversity_before_repeat_visits(post_search):
    rows = [
        place("hotel"),
        place("forest", "see", tags=["Forests"], rating_out_of_five=3),
        place("yoga", "do", tags=["Yoga"], rating_out_of_five=3),
        *[
            place(f"arena-{i}", "do", tags=["Stadium", "Indoor"], rating_out_of_five=5)
            for i in range(6)
        ],
    ]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "total_budget_usd": 1500,
        "selections": {"ACCESSIBILITY": {"Movement & facilities": ["Elevator"]}},
    }
    (idea,) = post_search(
        rows,
        builder,
        constraints={"round_trip_transport_per_person_usd": 100},
        query="Indoor & social: Sports venues; Landscape: Forests; Experiences: Yoga; "
        "Purchase budget: Under $25",
    )
    assert idea["costs"]["budget_limit_usd"] == 1500
    assert idea["costs"]["shopping_allowance_usd"] == 24.99
    assert not idea["fit"]["event_requested"]
    assert {"sports venues", "forests", "yoga"} <= set(idea["fit"]["matched_interests"])
    assert "elevator" in idea["preference_review"]["ACCESSIBILITY"]
    targets = idea["experience"]["upgrade_targets_usd"]
    assert {"nature", "wellness", "recreation", "accessibility"} <= targets.keys()
    assert round(sum(targets.values()), 2) == idea["costs"]["remaining_usd"]


def test_budget_balances_dining_with_next_day_recreation(post_search):
    rows = [
        place("hotel"),
        place(
            "tasting",
            "eat",
            tags=["Fine dining"],
            rating_out_of_five=5,
            visit_price_per_person_usd=205,
        ),
        place(
            "bistro",
            "eat",
            tags=["Fine dining"],
            rating_out_of_five=4,
            visit_price_per_person_usd=135,
        ),
        place("water", "do", tags=["Kayaking"], visit_price_per_person_usd=130),
    ]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "selections": {
            "FOOD_DRINK": {"Food experiences": ["Fine dining"]},
            "ACTIVITIES_RECREATION": {"Outdoor activities": ["Kayaking"]},
        },
    }
    for amount, restaurant in [(645, "bistro"), (715, "tasting")]:
        (idea,) = post_search(
            rows,
            dict(builder, total_budget_usd=amount),
            constraints={"round_trip_transport_per_person_usd": 100},
        )
        assert {stop["place"]["id"] for day in idea["itinerary"] for stop in day["stops"]} == {
            restaurant,
            "water",
        }
        assert idea["costs"]["total"] == amount


@pytest.mark.parametrize(
    "unit,expected",
    [("Total trip", 1200), ("Per person", 2400), ("Per day", 3600), ("Per night", 2400)],
)
def test_web_budget_units_and_itemized_experiences(post_search, unit, expected):
    rows = [
        place("home"),
        place("dinner", "eat", visit_price_per_person_usd=70),
        place(
            "match",
            "event",
            event_start=datetime(2027, 6, 2, 19),
            event_category="sports",
            visit_price_per_person_usd=100,
            upgrades=[dict(name="Box seats", extra_usd=200, unit="party", benefit=12)],
        ),
    ]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "adults": 2,
        "total_budget_usd": 1200,
        "start_date": START.isoformat(),
        "selections": {
            "BUDGET_CURRENCY": {"Apply to": [unit], "Currency": ["USD"]},
            "EVENTS_NIGHTLIFE": {"Event type": ["Sports"]},
            "MUST_HAVES_EXCLUSIONS": {"Must have": ["Within total trip budget"]},
        },
    }
    (idea,) = post_search(rows, builder, constraints={"round_trip_transport_per_person_usd": 100})
    spending = idea["experience"]["spending_usd"]
    assert idea["costs"]["budget_limit_usd"] == expected
    assert spending["sports"] == (200 if unit == "Total trip" else 400)
    assert spending["dining"] == 140
    assert sum(spending.values()) == idea["costs"]["total"]


def test_web_form_required_access_and_schedule(post_search):
    access = ["Step-free entrance"]
    rows = [
        place("inaccessible"),
        place("home", amenities=access),
        place("unknown", "do", tags=["Hiking"]),
        place("trail", "do", tags=["Hiking"], amenities=access),
    ]
    builder = {
        "countries": ["FR"],
        "days": 4,
        "adults": 2,
        "total_budget_usd": 900,
        "start_date": START.isoformat(),
    }
    (idea,) = post_search(
        rows,
        builder,
        constraints={"round_trip_transport_per_person_usd": 100},
        query="Apply to: Per person; Must have: Step-free entrance; Days of week: Wednesday; "
        "Earliest start: 12:00; Latest start: 17:00; Outdoor activities: Hiking",
    )
    assert idea["id"] == "home" and idea["costs"]["budget_limit_usd"] == 1800
    assert [len(day["stops"]) for day in idea["itinerary"]] == [0, 1, 0, 0]
    (stop,) = idea["itinerary"][1]["stops"]
    assert stop["place"]["id"] == "trail" and "12:00" <= stop["start"] <= "17:00"


def test_exact_search_rejects_incomplete_preview(post_search):
    records = [place("Incomplete hotel"), place("Local market", "buy", tags=["markets"])]
    builder = {"countries": ["FR"], "days": 2, "exact_matches_only": True}
    assert post_search(records, builder) == []


def test_exact_search_returns_detailed_supported_match(post_search):
    records = [
        place(
            "Complete hotel",
            rating_out_of_five=4.5,
            booking_url="https://example.org/stay",
            photos=["https://example.org/a.jpg", "https://example.org/b.jpg"],
            description="Central hotel",
            amenities=["Wifi"],
            room_types=["Queen"],
            reviews=["Great"],
        ),
        place("Local market", "buy", tags=["markets"], lat=45.01, hours="Daily 09:00–18:00"),
    ]
    builder = {
        "countries": ["FR"],
        "days": 1,
        "exact_matches_only": True,
        "require_complete_stay": True,
        "selections": {
            "SHOPPING": {"Store or market": ["Local markets"]},
            "TRANSPORTATION": {"Getting to the destination": ["Flight"]},
        },
    }
    (idea,) = post_search(records, builder)
    assert idea["accommodation"]["name"] == "Complete hotel"
    assert idea["itinerary"][0]["stops"][0]["place"]["name"] == "Local market"
    assert not idea["preference_review"]
