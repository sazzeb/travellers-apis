from planning_fixtures import place

from travel.planning import stay_details


def test_diet_filters_require_one_suitable_item_or_explicit_category(post_search):
    from travel.planning.experience import themes

    assert {"vegan", "vegetarian"} <= themes(place("Cafe", "eat", tags=["Vegan Restaurant"]))
    assert "vegan" not in themes(place("Cafe", "eat", tags=["Vegetarian Restaurant"]))
    items = [
        {"item": "Soup", "suitableForDiet": "https://schema.org/VeganDiet"},
        {"item": "Dessert", "suitableForDiet": "GlutenFreeDiet"},
    ]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "selections": {"FOOD_DRINK": {"Dietary needs": ["Vegan", "Gluten-free"]}},
    }

    def meals():
        records = [place("Hotel"), place("Cafe", "eat", hours="24/7", menu_items=items)]
        days = post_search(records, builder)[0]["itinerary"]
        return [s for d in days for s in d["stops"] + d["meal_suggestions"]]

    assert not meals()
    items.append({"name": "Salad", "suitableForDiet": ["VeganDiet", "GlutenFreeDiet"]})
    assert meals()


def test_unverified_meal_contacts_are_opt_in_not_scheduled(post_search):
    records = [
        place("Hotel"),
        place("Museum", "see", hours="24/7"),
        place("Cafe", "eat", hours="24/7", website="https://cafe.example/"),
        place("Unsafe", "eat", hours="24/7", menu="javascript:alert(1)"),
    ]
    selections = {
        "ACCESSIBILITY": {"Evidence": ["Ask provider"]},
        "FOOD_DRINK": {"Dietary needs": ["Vegan", "Gluten-free"]},
        "SEARCH_RULES": {"If a field is missing": ["Show as needs review"]},
    }
    builder = {"countries": ["FR"], "days": 3, "selections": selections}
    day = post_search(records, builder)[0]["itinerary"][1]
    assert not day["meal_suggestions"] and day["meal_searches"]
    assert all(s["place"]["kind"] != "eat" for s in day["stops"])
    (contact,) = day["meal_contacts"].values()
    assert contact["name"] == "Cafe" and contact["url"] == "https://cafe.example/"
    assert set(contact["check"]) == {"Vegan", "Gluten-free"}
    del selections["ACCESSIBILITY"]
    assert not post_search(records, builder)[0]["itinerary"][1]["meal_contacts"]


def test_empty_search_explains_requirement_without_weakening_it(post_search):
    records = [place("Hotel"), place("Museum", "see", hours="24/7")]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "include_alternatives": True,
        "exact_matches_only": True,
    }
    for rules, phrase in [
        ({"MUST_HAVES_EXCLUSIONS": {"Must have": ["Step-free entrance"]}}, "step-free"),
        (
            {"SEARCH_RULES": {"If a field is missing": ["Hide for strict filters"]}},
            "required detail",
        ),
    ]:
        response = post_search(records, dict(builder, selections=rules), full_response=True)
        assert not response["recommendations"] and not response["alternatives"]
        assert phrase in response["no_match_reason"]


def test_step_free_website_evidence_checked_before_final_rejection(post_search, monkeypatch):
    from travel.core.settings import settings
    from travel.planning import hotel_http, service

    monkeypatch.setattr(settings, "foursquare_places_api_key", None)
    monkeypatch.setattr(service, "typical_weather", lambda *args: {})
    monkeypatch.setattr(service, "attach_round_trips", lambda *args: None)
    monkeypatch.setattr(service, "enrich_prices", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "local_places", lambda *args: [])
    monkeypatch.setattr(service, "enrich_photos", lambda rows: rows)

    def get(self, url, **kwargs):
        feature = "Step-free entrance" if "garden" in url else "Elevator"
        return url, f"<title>Example Hotel</title><ul><li>{feature}</li></ul>".encode()

    monkeypatch.setattr(hotel_http.Site, "get", get)
    records = [
        place("Garden", name="Example Hotel", website="https://garden.example/"),
        place("Lake", name="Example Hotel", website="https://lake.example/"),
    ]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "include_alternatives": True,
        "exact_matches_only": True,
        "selections": {"MUST_HAVES_EXCLUSIONS": {"Must have": ["Step-free entrance"]}},
    }
    response = post_search(records, builder, live_data=True, full_response=True)
    assert [r["id"] for r in response["alternatives"]] == ["Garden"]
    assert not response["recommendations"] and not response["no_match_reason"]


def test_no_url_is_excluded_before_ranking_and_from_alternatives(post_search):
    builder = {"countries": ["FR"], "days": 3, "include_alternatives": True}
    invalid = [
        place("wv:Q123", website=None, details={"email": "desk@hotel.example"}),
        place("Private", website="http://127.0.0.1/"),
        place("Bad", website="javascript:bad"),
        place("Blank", website=" "),
    ]
    response = post_search(invalid, builder, full_response=True)
    assert not response["recommendations"] and not response["alternatives"]
    assert "URL" in response["no_match_reason"]
    records = invalid + [place("Real", website=None, booking_url="https://supplier.example/book")]
    assert [p["id"] for p in post_search(records, builder, limit=1)] == ["Real"]
    result = post_search(records, dict(builder, exact_matches_only=True), full_response=True)
    assert [p["id"] for p in result["alternatives"]] == ["Real"]


def test_live_reserve_replaces_blocked_hotel_without_relaxing_spacing(post_search, monkeypatch):
    from travel.core.settings import settings
    from travel.planning import hotel_http, service

    monkeypatch.setattr(settings, "foursquare_places_api_key", None)
    monkeypatch.setattr(service, "typical_weather", lambda *args: {})
    monkeypatch.setattr(service, "attach_round_trips", lambda *args: None)
    monkeypatch.setattr(service, "enrich_prices", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "local_places", lambda *args: [])
    monkeypatch.setattr(service, "enrich_photos", lambda rows: rows)

    def get(self, url, **kwargs):
        if "blocked" in url:
            raise ValueError("HTTP 403")
        return (
            url,
            b'<title>Garden Hotel</title><img src="/hotel.jpg"><article><h2>King Room</h2><span class="price">EUR 120 per night</span></article>',
        )

    monkeypatch.setattr(hotel_http.Site, "get", get)
    records = [
        place("Z", name="Blocked Hotel", website="https://blocked.example/"),
        place("A", name="Garden Hotel", website="https://garden.example/"),
    ]
    builder = {"countries": ["FR"], "days": 3, "include_alternatives": True}
    (plan,) = post_search(records, builder, limit=1, live_data=True)
    assert plan["id"] == "A"
    stay = plan["accommodation"]
    assert stay["photos"] == ["https://garden.example/hotel.jpg"]
    assert stay["details"]["official_site"]["rooms"][0]["rate"]["amount"] == 120
    assert not plan["fit"]["lodging_quote_matched"]


def test_photo_enrichment_joins_by_id_and_deduplicates(monkeypatch):
    original = place(
        "wv:Q123", photos=["https://commons.wikimedia.org/wiki/Special:FilePath/Old.jpg"]
    )
    other = place("different")
    monkeypatch.setattr(
        stay_details, "_images", lambda ids, hour: {"Q123": ["Old.jpg", "New view.jpg"]}
    )
    enriched, untouched = stay_details.enrich_photos([original, other])
    assert untouched is other
    assert len(enriched.photos) == 2 and enriched.photos[-1].endswith("New%20view.jpg")
    assert len(original.photos) == 1
    assert enriched.details["photo_credits"][0].endswith("File:New%20view.jpg")


def test_reviewable_results_never_count_as_exact(post_search):
    records = [
        place("Hotel", address="City Square", website="https://example.org"),
        place("Market", "buy", tags=["markets"], lat=45.01, hours="Daily 09:00–18:00"),
    ]
    builder = {
        "countries": ["FR"],
        "days": 1,
        "exact_matches_only": True,
        "include_alternatives": True,
        "selections": {"SHOPPING": {"Store or market": ["Local markets"]}},
    }
    response = post_search(records, builder, full_response=True)
    assert response["recommendations"] == []
    assert response["alternatives"][0]["fit"]["scheduled_stops"] == 1
    assert "reviews" in response["alternatives"][0]["fit"]["missing_stay_fields"]
    builder["selections"]["SEARCH_RULES"] = {"If a field is missing": ["Hide for strict filters"]}
    assert not post_search(records, builder, full_response=True)["alternatives"]


def test_accessibility_evidence_and_unverified_budget_are_scoped(post_search):
    records = [
        place("Hotel", address="Square"),
        place("Museum", "see", tags=["museums"], hours="24/7"),
    ]
    selections = {
        "ACCESSIBILITY": {"Evidence": ["Verified details only"]},
        "MUST_HAVES_EXCLUSIONS": {"Must have": ["Within total trip budget"]},
        "SEARCH_RULES": {
            "If a field is missing": ["Show as needs review"],
            "Accessibility evidence": ["Show unverified separately"],
        },
    }
    builder = {
        "countries": ["FR"],
        "days": 3,
        "selections": selections,
        "exact_matches_only": True,
        "include_alternatives": True,
    }
    result = post_search(records, builder, full_response=True)
    assert not result["recommendations"] and len(result["alternatives"]) == 1
    assert "No budget amount supplied" in str(result["notes"])
    selections["ACCESSIBILITY"]["Movement & facilities"] = ["Elevator"]
    assert not post_search(records, builder, full_response=True)["alternatives"]


def test_unknown_return_fare_does_not_erase_affordable_stays_for_review(post_search):
    records = [place("Hotel", address="Square"), place("Market", "buy", hours="24/7")]
    builder = {
        "departure_from": "Denton, Texas",
        "countries": ["BE", "FR", "DE", "ES"],
        "days": 8,
        "party": "Solo",
        "total_budget_usd": 3500,
        "exact_matches_only": True,
        "include_alternatives": True,
        "selections": {
            "TRANSPORTATION": {"Getting to the destination": ["Drive"]},
            "ACCESSIBILITY": {"Evidence": ["Verified details only"]},
            "ACTIVITY_TIMES": {"Earliest start": ["09:00"], "Latest start": ["12:00"]},
            "MUST_HAVES_EXCLUSIONS": {"Must have": ["Within total trip budget"]},
            "SEARCH_RULES": {"If a field is missing": ["Show as needs review"]},
        },
    }
    result = post_search(records, builder, full_response=True)
    assert not result["recommendations"]
    (plan,) = result["alternatives"]
    assert plan["accommodation"]["id"] == "Hotel"
    assert plan["costs"]["budget_status"] == "unknown" and plan["costs"]["total"] is None
    assert plan["costs"]["known_minimum_usd"] <= 3500
    assert "verified total trip price" in plan["unconfirmed_preferences"]
    assert "Transport costs are incomplete" in str(result["notes"])
    assert not post_search(records, dict(builder, total_budget_usd=1), full_response=True)[
        "alternatives"
    ]
    assert not post_search(records, dict(builder, include_alternatives=False), full_response=True)[
        "alternatives"
    ]
    builder["selections"]["SEARCH_RULES"]["If a field is missing"] = ["Hide for strict filters"]
    assert not post_search(records, builder, full_response=True)["alternatives"]


def test_sourced_stay_survives_empty_activity_window_as_last_resort(post_search):
    builder = {
        "countries": ["FR"],
        "days": 3,
        "exact_matches_only": True,
        "include_alternatives": True,
        "selections": {"ACTIVITY_TIMES": {"Earliest start": ["09:00"], "Latest start": ["12:00"]}},
    }
    records = [
        place("Seaside", address="Beach Road"),
        place("Evening museum", "see", hours="Daily 18:00–21:00"),
    ]
    result = post_search(records, builder, full_response=True)
    assert not result["recommendations"]
    (plan,) = result["alternatives"]
    assert plan["id"] == "Seaside" and len(plan["itinerary"]) == 3
    assert all(not day["stops"] for day in plan["itinerary"])
    assert "Showing stays only" in str(result["notes"])
    records += [
        place("City", lat=46, address="Main Street"),
        place("Museum", "see", lat=46, hours="24/7"),
    ]
    result = post_search(records, builder, full_response=True)
    assert [p["id"] for p in result["alternatives"]] == ["City"]
    assert not post_search(records, dict(builder, countries=["ES"]), full_response=True)[
        "alternatives"
    ]


def test_short_visits_include_scheduled_meals(post_search):
    records = [place("Hotel"), place("Cafe", "eat", hours="Daily 07:00–22:00")]
    builder = {
        "countries": ["FR"],
        "days": 3,
        "selections": {
            "ACTIVITY_TIMES": {
                "Duration & buffer": ["Under 1 hour"],
                "Earliest start": ["09:00"],
                "Latest start": ["12:00"],
            }
        },
    }
    (plan,) = post_search(records, builder)
    stops = [stop for day in plan["itinerary"] for stop in day["stops"]]
    assert stops and stops[0]["start"] == "09:00" and stops[0]["end"] == "09:50"


def test_supplier_supplement_preserves_guide_and_checks_identity(tmp_path):
    import pytest

    from travel.planning.import_guides import build
    from travel.planning.inventory import inventory, stays

    path = tmp_path / "places.sqlite"
    guide = place(
        "wv:Q123", description="Guide description", photos=["https://example.org/one.jpg"]
    )
    supplement = place(
        "wv:Q123",
        source="https://provider.example/stay",
        rating_out_of_five=4.2,
        reviews=["Verified review"],
        room_types=["Double"],
        amenities=["Pool"],
        photos=["https://example.org/two.jpg"],
        booking_url="https://provider.example/book",
    )
    build(path, [guide], supplements=[supplement])
    with inventory(path) as db:
        (merged,) = stays(db, ["FR"])
    assert merged.description == guide.description and merged.reviews == supplement.reviews
    assert merged.details["listing_source"] == guide.source and len(merged.photos) == 2
    assert merged.booking_url == supplement.booking_url
    with pytest.raises(ValueError, match="Conflicting supplier identity"):
        build(path, [guide], supplements=[supplement.model_copy(update={"lat": 12})])
    with inventory(path) as db:
        assert list(stays(db, ["FR"])) == [merged]


def test_guide_excerpts_do_not_become_verified_room_types():
    stay = place("wv:Q123", description="Central location. Double rooms have air conditioning.")
    enriched = stay_details.guide_room_notes(stay)
    assert enriched.details["guide_room_notes"] == ["Double rooms have air conditioning."]
    assert not enriched.room_types and not enriched.amenities


def test_overnight_exact_match_requires_current_party_quote(post_search):
    from datetime import datetime, timedelta, timezone

    from planning_fixtures import START

    hotel = place(
        "Hotel",
        description="By the market",
        rating_out_of_five=4.5,
        amenities=["Pool"],
        room_types=["Twin"],
        reviews=["Quiet"],
        booking_url="https://example.org/hotel",
        photos=["https://example.org/a.jpg", "https://example.org/b.jpg"],
    )
    nearby = [
        place(f"Cafe {i}", "eat", lat=45.001 + i / 1000, hours="Daily 07:00–22:00")
        for i in range(3)
    ]
    builder = {
        "countries": ["FR"],
        "adults": 2,
        "rooms": 1,
        "days": 2,
        "start_date": START.isoformat(),
        "exact_matches_only": True,
        "include_alternatives": True,
    }

    def search(stay):
        return post_search(
            [stay, *nearby], builder, full_response=True, constraints={"mode": "fly"}
        )

    assert search(hotel)["alternatives"]
    quote = dict(
        checkin=START,
        checkout=START + timedelta(days=1),
        guests=2,
        rooms=1,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        total_usd_including_fees=130.25,
        booking_url="https://example.org/quote",
    )
    quoted = type(hotel).model_validate(hotel.model_dump() | {"quote": quote})
    result = search(quoted)
    assert not result["alternatives"]
    assert result["recommendations"][0]["costs"]["lodging"] == 130.25
    builder["adults"] = 3
    assert not search(quoted)["recommendations"]
