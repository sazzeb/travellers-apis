from datetime import datetime

import pytest

from test_accommodation_planning import START, place, post_search  # noqa: F401
from travel.planning import activity_prices as prices
from travel.planning import stay_details
from travel.planning.scheduler import opening_intervals

URL = "https://venue.example/"


def test_thumbnail_lookup_keeps_original_and_ignores_unrelated_files(monkeypatch):
    original = "https://commons.wikimedia.org/wiki/Special:FilePath/My%20Park.jpg"
    thumb = "https://thumb.wikimedia.org/wikipedia/commons/thumb/park.jpg"
    park = place("Park", "see", photos=[original])
    bistro = place("Bistro", "eat", photos=[URL + "a.jpg"])
    monkeypatch.setattr(
        stay_details, "_thumbnails", lambda names, hour: {"My Park.jpg": thumb}
    )
    enriched, unchanged = stay_details.activity_photos([park, bistro])
    assert enriched.photos == [thumb, original]
    assert unchanged is bistro
    assert park.photos == [original]


def test_geo_result_requires_matching_name_not_just_nearby():
    site = place("Burg Hülshoff", "see")
    image = {
        "thumburl": "https://upload.wikimedia.org/a.jpg",
        "descriptionurl": "https://commons.wikimedia.org/wiki/File:Burg.jpg",
    }
    wrong = {"title": "File:Nearby castle.jpg", "imageinfo": [image]}
    assert prices.commons_candidate(site, [wrong]) is None
    right = {"title": "File:Burg Hülshoff - West.jpg", "imageinfo": [image]}
    assert prices.commons_candidate(site, [wrong, right]) == (
        image["thumburl"],
        image["descriptionurl"],
    )
    image["thumburl"] = "https://thumb.wikimedia.org/wikipedia/commons/thumb/photo.jpg"
    assert prices.commons_candidate(site, [right])[0] == image["thumburl"]
    image["thumburl"] = "https://thumb.wikimedia.org.invalid/photo.jpg"
    assert prices.commons_candidate(site, [right]) is None


def test_evening_suggestion_respects_split_hours():
    bistro = place(
        "Bistro", "eat", hours="Mon–Fri 12:00–14:30, 19:00–21:00, Sat closed"
    )
    assert opening_intervals(bistro, START) == [(720, 870), (1140, 1260)]
    assert opening_intervals(bistro, START.replace(day=5)) == []


def test_small_inventory_is_spread_across_full_days(post_search):  # noqa: F811
    rows = [place("Hotel")] + [
        place(f"Visit {i}", "eat" if i % 2 else "see", hours="24/7") for i in range(10)
    ]
    (idea,) = post_search(rows, {"days": 6, "countries": ["FR"]})
    days = idea["itinerary"]
    assert all(2 <= len(d["stops"]) <= 5 for d in days[1:-1])
    names = [s["place"]["name"] for day in days for s in day["stops"]]
    assert len(names) == len(set(names))


def test_late_dinner_protects_later_activity_minimum(post_search):  # noqa: F811
    rows = [place("Stay", checkin="6 p.m."), place("Dinner", "eat", hours="24/7")]
    rows.extend(place(f"Gallery {i}", "see", hours="24/7") for i in range(4))
    (trip,) = post_search(
        rows,
        {
            "countries": ["FR"],
            "days": 3,
            "selections": {"ACTIVITY_TIMES": {"Duration & buffer": ["Under 1 hour"]}},
        },
    )
    arrival, full, departure = trip["itinerary"]
    assert arrival["arrival"] == "18:00"
    assert arrival["stops"][0]["place"]["kind"] == "eat"
    assert arrival["activity_count"] == 0
    assert full["activity_count"] == departure["activity_count"] == 2


def test_menu_card_preserves_item_and_original_amount():
    p = place("Bistro", "eat", website=URL)
    tag, links = prices.extract(
        '<a href="/speisekarte">Speisekarte</a><a href="https://other.example/menu">Menu</a>'
        '<a href="/2022/dinner">Dinner</a><a href="/food-lexicon">Food</a>'
        '<a href="/group-menu">Menu</a><p>Gift voucher €40</p>',
        URL,
        p,
    )
    assert tag is None and links == [URL + "speisekarte"]
    tag, _ = prices.extract(
        "<div><h3>Soup</h3><div><span>7,50 €</span></div></div>", links[0], p
    )
    assert tag == dict(label="Soup 7,50 €", basis="Menu example", source=links[0])


def test_three_outings_and_three_meals_are_six_timed_visits(post_search):  # noqa: F811
    rows = [
        place("Hotel", checkin="21:00"),
        place("Breakfast", "eat", opening_windows={3: [(540, 600)]}),
        place("Museum", "see", opening_windows={3: [(660, 780)]}),
        place("Lunch", "eat", opening_windows={3: [(840, 900)]}),
        place("Mall", "buy", opening_windows={3: [(930, 1080)]}),
        place("Dinner", "eat", opening_windows={3: [(1170, 1230)]}),
        place("Comedy", "event", event_start=datetime(2027, 6, 2, 21, 30)),
    ]
    (trip,) = post_search(
        rows, {"countries": ["FR"], "days": 3, "start_date": START.isoformat()}
    )
    day = trip["itinerary"][1]
    assert [s["start"] for s in day["stops"]] == [
        "09:00",
        "11:00",
        "14:00",
        "15:30",
        "19:30",
        "21:30",
    ]
    assert day["activity_count"] == trip["fit"]["scheduled_activities"] == 3
    assert trip["fit"]["scheduled_events"] == 1
    assert trip["fit"]["scheduled_stops"] == 6


@pytest.mark.parametrize("checkin", ["06:00", "11:00-24:00", "2 pm"])
def test_early_arrival_excludes_shops_and_dining_then_counts_shops(
    post_search,  # noqa: F811
    checkin,
):
    rows = [place("Hotel", checkin=checkin)]
    rows.extend(place(f"Shop {i}", "buy", hours="24/7") for i in range(10))
    rows.extend(
        place(f"Museum {i}", "see", tags=["museums"], hours="24/7") for i in range(3)
    )
    rows.extend(
        place(f"Cafe {i}", "drink", tags=["coffee"], hours="24/7") for i in range(8)
    )
    (trip,) = post_search(
        rows,
        {
            "countries": ["FR"],
            "days": 4,
            "start_date": START.isoformat(),
            "selections": {
                "SHOPPING": {"Store or market": ["Malls"]},
                "ACTIVITY_TIMES": {"Duration & buffer": ["Under 1 hour"]},
            },
        },
    )
    first, *later = trip["itinerary"]
    assert first["activity_count"] == 2
    assert [
        s["place"]["kind"] for s in first["stops"] if s["place"]["kind"] != "drink"
    ] == ["see", "see"]
    assert first["stops"][0]["depart"] > first["arrival"]
    for day in later:
        assert 2 <= day["activity_count"] <= 4
        assert day["activity_count"] == sum(
            s["place"]["kind"] in {"see", "buy"} for s in day["stops"]
        )
        assert any(s["place"]["kind"] == "buy" for s in day["stops"])
    assert later[-1]["return_to_stay"]["arrive"] <= later[-1]["checkout"]


def test_lunch_fits_after_two_short_morning_activities(post_search):  # noqa: F811
    rows = [
        place("Stay", checkin="19:00"),
        place("Cafe", "eat", hours="Daily 09:00–13:00"),
    ]
    rows.extend(
        place(f"Museum {i}", "see", tags=["museums"], hours="Daily 09:00–16:00")
        for i in range(2)
    )
    (trip,) = post_search(
        rows,
        {
            "countries": ["FR"],
            "days": 3,
            "start_date": START.isoformat(),
            "selections": {
                "ACTIVITY_TIMES": {
                    "Earliest start": ["09:00"],
                    "Latest start": ["12:00"],
                    "Duration & buffer": ["Under 1 hour"],
                }
            },
        },
    )
    day = trip["itinerary"][1]
    assert day["activity_count"] == 2
    assert [s["label"] for s in day["stops"]] == ["Activity", "Activity", "Lunch"]
    assert day["stops"][-1]["start"] <= "12:00"


def test_early_arrival_after_latest_start_keeps_real_ideas_separate(post_search):  # noqa: F811
    rows = [
        place("Stay", checkin="14:00"),
        place("Mall", "buy"),
        place("Cafe", "eat"),
        place("Closed", "see", opening_windows={}),
    ]
    rows.extend(
        place(f"Gallery {i}", "see", hours="24/7", published_price="€10")
        for i in range(8)
    )
    (trip,) = post_search(
        rows,
        {
            "countries": ["FR"],
            "days": 3,
            "start_date": START.isoformat(),
            "selections": {
                "ACTIVITY_TIMES": {
                    "Earliest start": ["09:00"],
                    "Latest start": ["12:00"],
                    "Duration & buffer": ["Under 1 hour"],
                }
            },
        },
    )
    first = trip["itinerary"][0]
    assert not first["stops"] and not first["activity_count"]
    assert len(first["activity_ideas"]) == 2
    for idea in first["activity_ideas"]:
        assert idea["place"]["name"].startswith("Gallery")
        assert idea["price_tag"]["label"] == "€10"
    names = [
        s["place"]["id"]
        for d in trip["itinerary"]
        for s in d["activity_ideas"] + d["stops"]
    ]
    assert len(set(names)) == len(names)


def test_event_offer_must_match_name_and_date():
    p = place("Quartet", "event", event_start=datetime(2027, 6, 1, 19), booking_url=URL)
    html = """<script type="application/ld+json">[
    {"@type":"MusicEvent","name":"Other","offers":{"price":12,"priceCurrency":"USD"}},
    {"@type":"MusicEvent","name":"Quartet","startDate":"2027-06-02","offers":{"price":13,"priceCurrency":"USD"}},
    {"@type":"MusicEvent","name":"Quartet","startDate":"2027-06-01","offers":{"lowPrice":18,"highPrice":35,"priceCurrency":"EUR"}}
    ]</script>"""
    tag, _ = prices.extract(html, URL, p)
    assert tag["label"] == "EUR 18.00–35.00"
    assert prices.extract("<h1>Other</h1><p>Admission €20</p>", URL, p)[0] is None
    other_date = """<h1>Quartet</h1><p>Admission €20</p>
    <script type="application/ld+json">
    {"@type":"MusicEvent","name":"Quartet","startDate":"2027-06-02"}
    </script>"""
    assert prices.extract(other_date, URL, p)[0] is None


def test_museum_admission_not_shop_or_parking():
    p = place("Museum", "see", website=URL)
    tag, _ = prices.extract(
        "<p>Adult parking €9</p><p>Gift shop €35</p><div><div>Erwachsene:</div><div><span>12,50 €</span></div></div>",
        URL,
        p,
    )
    assert tag["label"] == "Erwachsene: 12,50 €"
    assert prices.extract("<p>Free entry</p>", URL, p)[0]["label"] == "Free entry"
    assert prices.extract("<p>Free WiFi</p>", URL, p)[0] is None
    prices_html = "<div>Children<p>free admission</p></div><div>Regular / reduced<div><p>€18 / €9</p></div></div>"
    assert (
        prices.extract(prices_html, URL, p)[0]["label"] == "Regular / reduced: €18 / €9"
    )
    assert prices.extract("<div>Children<p>free admission</p></div>", URL, p)[0] is None
    admissions = "<h3>Free entry</h3><ul><li>Members</li></ul><p>Kids tour €8</p><h3>Standard rate</h3><p>11 euros</p>"
    assert prices.extract(admissions, URL, p)[0]["label"] == "Standard rate 11 euros"
    assert (
        prices.extract(
            "<p>Menu: gluten-free supplement +€3.50</p>", URL, place("Bar", "drink")
        )[0]
        is None
    )


def test_details_lookup_runs_once_and_shops_only_get_photos(monkeypatch):
    calls = []

    def fetch(p):
        calls.append(p.name)
        if p.kind == "eat":
            return {"price_tag": prices.tag("Pasta · EUR 12.00", "Menu example", URL)}
        if p.kind == "buy":
            return {
                "photos": [URL + "shop.jpg"],
                "photo_sources": {URL + "shop.jpg": URL},
            }
        return {}

    monkeypatch.setattr(prices, "fetch_details", fetch)
    monkeypatch.setattr(prices, "_cache", {})
    stops = [
        dict(place=place("Kitchen", "eat", website=URL)),
        dict(place=place("Mall", "buy", website=URL)),
        dict(place=place("Kitchen", "eat", website=URL)),
        dict(place=place("Church", "see", published_price="Free")),
        dict(
            place=place(
                "Concert",
                "event",
                event_start=datetime(2027, 6, 1, 19),
                details={"priceRanges": [{"min": 20, "max": 40, "currency": "GBP"}]},
            )
        ),
    ]
    plans = [{"itinerary": [{"stops": stops}]}]
    prices.enrich_prices(plans, False)
    assert not calls and stops[0]["price_tag"]["label"] == "Check price"
    prices.enrich_prices(plans, True)
    assert (
        sorted(calls) == ["Concert", "Kitchen", "Mall"] and "price_tag" not in stops[1]
    )
    assert stops[1]["place"].photos == [URL + "shop.jpg"]
    assert stops[0]["price_tag"] == stops[2]["price_tag"]
    assert "estimated_party_price_usd" not in stops[0]
    assert stops[3]["price_tag"]["label"] == "Free"
    assert stops[4]["price_tag"]["label"] == "GBP 20.00–40.00"


def test_event_only_uses_matching_poster_and_ticket(monkeypatch):
    venue = place(
        "Quartet", "event", event_start=datetime(2027, 6, 1, 19), booking_url=URL
    )
    html = """<meta property="og:image" content="/calendar.jpg">
    <script type="application/ld+json">[
    {"@type":"Event","name":"Quartet","startDate":"2027-06-02","image":"other.jpg"},
    {"@type":"Event","name":"Quartet","startDate":"2027-06-01","image":{"contentUrl":"/quartet.jpg"},"offers":{"price":28,"priceCurrency":"EUR"}}]</script>"""
    monkeypatch.setattr(prices.Site, "get", lambda *args, **kwargs: (URL, html))
    result = prices.fetch_details(venue)
    assert result["price_tag"]["label"] == "EUR 28.00"
    assert result["photos"] == [URL + "quartet.jpg"]
    assert result["photo_sources"] == {URL + "quartet.jpg": URL}


def test_menu_and_image_survive_separate_pages_and_delayed_result(monkeypatch):
    def read(self, url, **kwargs):
        if url == URL:
            return (
                url,
                '<meta property="og:image" content="/logo.png"><main><img width="28" src="/tiny.png"><img data-src="/cafe.jpg"></main><a href="/menu">Menu</a>',
            )
        return url, "<p>Coffee €4</p>"

    monkeypatch.setattr(prices.Site, "get", read)
    monkeypatch.setattr(prices, "_cache", {})
    p = place("Cafe", "drink", website=URL)
    token, future = prices.lookup(p)
    future.result(timeout=2)
    assert prices.activity_updates(["https://invalid.example", "unrelated"]) == {}
    data = prices.activity_updates([token])[token]
    assert data["photos"] == [URL + "cafe.jpg"]
    assert data["price_tag"]["label"] == "Coffee €4"
    assert data["price_tag"]["source"] == URL + "menu"
    assert data["menu"] == URL + "menu"
    stop = {"place": p}
    prices.apply_details(stop, data)
    assert stop["place"].menu == URL + "menu"
    assert not p.photos


def test_linked_meals_fill_gaps_without_moving_morning_outings(post_search):  # noqa: F811
    rows = [
        place("Stay", checkin="16:00", checkout="11:00"),
        place("Bakery", "eat", menu=URL + "menu", hours="Daily 07:00–08:30"),
        place("Bistro", "eat", website=URL, hours="Daily 12:30–15:00"),
        place("Supper", "eat", booking_url=URL + "book", hours="Daily 18:00–21:00"),
        place("Closed", "eat", opening_windows={}),
        *[place(f"Gallery {i}", "see", hours="24/7") for i in range(6)],
    ]
    (trip,) = post_search(
        rows,
        {
            "countries": ["FR"],
            "days": 3,
            "start_date": START.isoformat(),
            "selections": {
                "ACTIVITY_TIMES": {
                    "Duration & buffer": ["Under 1 hour"],
                    "Earliest start": ["09:00"],
                    "Latest start": ["12:00"],
                }
            },
        },
    )
    arrival, day, departure = trip["itinerary"]
    assert day["activity_count"] == len(day["stops"]) == 2
    breakfast, lunch, dinner = day["meal_suggestions"]
    assert [v["label"] for v in day["meal_suggestions"]] == [
        "Breakfast",
        "Lunch",
        "Dinner",
    ]
    assert breakfast["place"]["menu"] == URL + "menu"
    assert lunch["place"]["website"] == URL
    assert dinner["place"]["booking_url"] == URL + "book"
    assert breakfast["end"] < day["stops"][0]["start"]
    assert day["stops"][-1]["leave"] < lunch["start"] < dinner["start"]
    assert all(s["start"] >= "17:00" for s in arrival["meal_suggestions"])
    assert all(s["end"] <= "11:00" for s in departure["meal_suggestions"])
    assert not day["meal_searches"]


@pytest.mark.parametrize("checkin", ["16:00", "19:00"])
def test_arrival_and_full_days_with_short_visits(post_search, checkin):  # noqa: F811
    rows = [place("hotel", checkin=checkin)] + [
        place(f"Place {i}", "eat" if i % 2 else "see", hours="24/7") for i in range(28)
    ]
    builder = {
        "countries": ["FR"],
        "days": 4,
        "start_date": START.isoformat(),
        "selections": {"ACTIVITY_TIMES": {"Duration & buffer": ["Under 1 hour"]}},
    }
    (idea,) = post_search(rows, builder)
    arrival, first, second, _ = idea["itinerary"]
    assert len(arrival["stops"]) == 1 and arrival["stops"][0]["depart"] > checkin
    for day in (first, second):
        assert day["activity_count"] == 4
        assert len(day["stops"]) == 7  # four outings plus three meals
    builder["selections"]["ACTIVITY_TIMES"].update(
        {"Earliest start": ["09:00"], "Latest start": ["12:00"]}
    )
    builder["selections"]["TRIP_STYLE"] = {"Pace": ["Relaxed"]}
    (idea,) = post_search(rows, builder)
    arrival, first, second, _ = idea["itinerary"]
    assert not arrival["stops"] and arrival["arrival_suggestion"]["start"] > checkin
    assert len(first["stops"]) == len(second["stops"]) == 3
    assert first["activity_count"] == second["activity_count"] == 2
    assert all(
        "09:00" <= s["start"] <= "12:00" for d in idea["itinerary"] for s in d["stops"]
    )
    assert idea["fit"]["scheduled_stops"] == sum(
        len(d["stops"]) for d in idea["itinerary"]
    )
