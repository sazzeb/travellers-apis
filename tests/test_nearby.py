import pytest
from fastapi.testclient import TestClient

from travel.core.settings import settings
from travel.main import app
from travel.planning import nearby, service
from travel.planning.import_guides import build
from travel.planning.places import Place

PATH = "/api/v1/trips/search/nearby"
SEARCH = {
    "builder": {
        "departure_from": "Dallas, TX",
        "countries": ["FR"],
        "start_date": "2027-06-01",
        "days": 3,
    },
    "live_data": False,
}


def hotel(name, lat, **changes):
    return Place.model_validate(
        {
            "id": name,
            "name": name,
            "kind": "stay",
            "stay_type": "hotel",
            "lat": lat,
            "lon": 2,
            "city": "Example",
            "country": "FR",
            "website": "https://hotel.example/",
            "attribution": "Fixture",
            "source": "https://example.org/guide",
            **changes,
        }
    )


@pytest.fixture
def client(tmp_path, monkeypatch, signed_in_traveler):
    monkeypatch.setattr(settings, "search_data_dir", tmp_path)
    for module in (nearby, service):
        monkeypatch.setattr(module, "catalog", lambda: ([], {}, None, {}, None))
    monkeypatch.setattr(service, "signals_for", lambda bases, trip: ({}, "fixture"))
    build(
        tmp_path / "places.sqlite",
        [
            hotel("Start", 45),
            hotel("Listed", 45.001),
            hotel("No link", 45.002, website=None),
            hotel("Outside", 45, lon=2.25),
            hotel("Other country", 45.003, country="DE"),
            hotel("First", 45.005, published_price="USD 105/night"),
            hotel(
                "Second",
                45.014,
                amenities=["Step-free entrance"],
                published_price="€650-8,500",
                quote={
                    "checkin": "2027-06-01",
                    "checkout": "2027-06-03",
                    "guests": 3,
                    "rooms": 2,
                    "total_usd_including_fees": 463.21,
                    "expires_at": "2099-01-01T00:00:00Z",
                    "booking_url": "https://hotel.example/book",
                },
            ),
            hotel(
                "Beyond", 45.015, details={"rooms": [{"name": "Suite", "price": "€270 per night"}]}
            ),
            *(hotel(f"Stay{i}", 45.02 + i * 0.002) for i in range(38)),
        ],
    )
    return TestClient(app)


def body(radius, **extras):
    return {
        "search": SEARCH,
        "origin_id": "Start",
        "radius": radius,
        "exclude_ids": ["Listed"],
        **extras,
    }


def test_nearby_uses_distance_not_shortlist_and_never_pads(client):
    response = client.post(PATH, json=body(1))
    assert response.status_code == 200, response.text
    data = response.json()
    first, second = data["stays"]
    assert [first["id"], second["id"]] == ["First", "Second"]
    assert 0 < first["miles"] < second["miles"] <= 1
    assert data["nights"] == 2
    assert first["total"] == 105 * data["rooms"] * data["nights"]
    assert first["basis"] == "published guide estimate"
    assert second["basis"] == "allowance"
    assert second["total"] is None
    assert second["published_price"] == "€650-8,500"
    assert second["expires_at"] is None
    stays = client.post(PATH, json=body(10)).json()["stays"]
    example = next(s for s in stays if s["id"] == "Beyond")
    assert example["total"] is None
    assert example["published_room"]["name"] == "Suite"
    assert example["published_room"]["rate"]["amount"] == 270
    assert example["published_room"]["rate"]["currency"] == "EUR"
    assert len(stays) == len({s["id"] for s in stays}) == 30
    assert [s["miles"] for s in stays] == sorted(s["miles"] for s in stays)
    assert all(s["miles"] <= 10 for s in stays)


def test_nearby_keeps_accessibility_and_party_specific_quote(client):
    search = {
        **SEARCH,
        "builder": {
            **SEARCH["builder"],
            "adults": 3,
            "rooms": 2,
            "selections": {"MUST_HAVES_EXCLUSIONS": {"Must have": ["Step-free entrance"]}},
        },
    }
    response = client.post(PATH, json=body(1, search=search))
    assert response.status_code == 200, response.text
    (stay,) = response.json()["stays"]
    assert stay["id"] == "Second"
    assert stay["basis"] == "dated supplier quote"
    assert stay["total"] == 463.21


@pytest.mark.parametrize("radius", [0, 11, 1.5, True])
def test_invalid_radius(client, radius):
    assert client.post(PATH, json=body(radius)).status_code == 422


def test_replacement_rechecks_location_and_rebuilds_trip(client):
    for stay in ("Start", "Listed", "No link", "Beyond", "Outside", "Other country"):
        assert client.post(PATH + "/replace", json=body(1, stay_id=stay)).status_code == 404
    response = client.post(PATH + "/replace", json=body(1, stay_id="First"))
    assert response.status_code == 200, response.text
    data = response.json()
    (selected,) = data["recommendations"] or data["alternatives"]
    assert selected["id"] == "First"
    assert selected["accommodation"]["name"] == "First"
    assert len(selected["itinerary"]) == 3
    assert selected["costs"]["lodging"] == 210 * selected["costs"]["rooms"]
