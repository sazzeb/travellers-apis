import gzip
import json
from datetime import date
from io import BytesIO

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr

from travel.catalog import event_store, events
from travel.core.settings import settings
from travel.main import app
from travel.planning import providers
from travel.planning.places import Place

client = TestClient(app)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "search_data_dir", tmp_path)
    monkeypatch.setattr(settings, "ticketmaster_inventory_api_key", None)
    monkeypatch.setattr(settings, "foursquare_places_api_key", None)
    monkeypatch.setattr(
        events, "urlopen", lambda *a, **kw: pytest.fail("unexpected network request")
    )
    providers.city_events.cache_clear()


def test_deep_pagination_splits_windows_and_deduplicates(monkeypatch):
    calls = []

    def page(params):
        calls.append(params)
        left, right = params["localStartDateTime"].split(",")
        if left != right:
            return {"page": {"totalElements": 1200, "totalPages": 12, "size": 100}}
        suffix = left[-1]
        ids = ["shared", suffix + str(params["page"])]
        return {
            "page": {"totalPages": 2, "size": 2},
            "_embedded": {"events": [{"id": key} for key in ids]},
        }

    monkeypatch.setattr(events, "discovery_page", page)
    result = events.discovery_events(
        {
            "size": 100,
            "city": "Paris",
            "localStartDateTime": "2027-03-01T18:00:00,2027-03-01T18:00:01",
        }
    )
    assert [e["id"] for e in result] == ["shared", "00", "01", "10", "11"]
    assert [c["page"] for c in calls] == [0, 0, 1, 0, 1]
    assert all(c["city"] == "Paris" for c in calls)


def test_discovery_limit_not_silently_truncated(monkeypatch):
    monkeypatch.setattr(events, "discovery_page", lambda p: {"page": {"totalElements": 1001}})
    with pytest.raises(HTTPException, match="single start time"):
        events.discovery_events(
            {"size": 100, "localStartDateTime": "2027-03-01T18:00:00,2027-03-01T18:00:00"}
        )


def test_inventory_is_not_a_guarantee(monkeypatch):
    url = "/api/v1/events/A1/availability"
    assert client.get(url).status_code == 503
    monkeypatch.setattr(settings, "ticketmaster_inventory_api_key", SecretStr("fixture"))

    def inventory(request):
        assert request.method == "POST" and "events=A1&" in request.full_url
        return [
            {"eventId": "A2", "status": "TICKETS_NOT_AVAILABLE"},
            {"eventId": "A1", "status": "TICKETS_AVAILABLE", "resaleStatus": "UNKNOWN"},
        ]

    monkeypatch.setattr(events, "_ticketmaster", inventory)
    response = client.get(url)
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["primary"] == "TICKETS_AVAILABLE"
    assert not response.json()["guaranteed"]
    monkeypatch.setattr(events, "_ticketmaster", lambda request: [])
    assert client.get(url).json()["primary"] == "UNKNOWN"


def test_snapshot_search_planning_and_failed_refresh(tmp_path, monkeypatch):
    row = {
        "eventId": "A1",
        "eventName": "Jazz show",
        "eventStartLocalDate": "2027-03-01",
        "eventStartLocalTime": "19:00",
        "classificationSegment": "Music",
        "eventStatus": "onsale",
        "primaryEventUrl": "https://example.org/tickets",
        "eventImageUrl": "https://example.org/image",
        "venue": {
            "venueName": "Hall",
            "venueCity": "Paris",
            "venueCountryCode": "FR",
            "venueLatitude": 48.85,
            "venueLongitude": 2.35,
        },
    }
    path = tmp_path / "FR.json.gz"
    with gzip.open(path, "wt") as stream:
        json.dump({"events": [row, {**row, "eventId": "A2", "eventStatus": "cancelled"}]}, stream)
    assert event_store.publish([(path, 2, "2027-02-28")], event_store.store_path()) == 2
    with pytest.raises(ValueError, match="Incomplete feed"):
        event_store.publish([(path, 3, "2027-03-01")], event_store.store_path())
    url = "/api/v1/events/search?q=jazz&city=PARIS&live_data=false&limit=1"
    response = client.get(url)
    assert response.headers["x-next-page"] == "1"
    assert response.json()[0]["snapshot_updated"] == "2027-02-28"
    assert client.get(url + "&page=1").json()[0]["id"] == "A2"
    stay = Place(
        id="base",
        kind="stay",
        name="Hotel",
        city="Paris",
        country="FR",
        lat=48.85,
        lon=2.35,
        source="test",
        attribution="test",
    )
    monkeypatch.setattr(settings, "ticketmaster_api_key", None)
    for live in (False, True):
        result, notes = providers.shortlist_enrichment([stay], date(2027, 3, 1), 1, True, live, 10)
        places, status = result["base"]
        assert status == "offline: available" and notes
        (event,) = places
        assert event.id == "tm:A1" and event.booking_url == row["primaryEventUrl"]
        assert event.photos == [row["eventImageUrl"]]
        assert event.details["ticket_availability"] == "unknown"
    summary = {"availability_url": event.details["availability_url"]}
    stop = {"place": event}
    plan = {"event": summary, "itinerary": [{"stops": [stop]}]}
    monkeypatch.setattr(
        providers,
        "inventory_status",
        lambda event_id: {"id": event_id, "primary": "FEW_TICKETS_LEFT", "guaranteed": False},
    )
    providers.check_scheduled_tickets([plan], [])
    assert summary["ticket_availability"] == "FEW_TICKETS_LEFT"
    assert stop["place"].details["inventory"]["guaranteed"] is False
    assert event.details["ticket_availability"] == "unknown"


def test_all_country_feed_download_is_atomic(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ticketmaster_api_key", SecretStr("fixture"))
    countries = {
        code: {
            "JSON": {
                "country_code": code,
                "uri": f"https://example.org/{code}",
                "num_events": 1,
                "last_updated": "2027-01-01",
            }
        }
        for code in ("US", "CA")
    }

    def fetch(url, timeout):
        if "discovery-feed" in url:
            return BytesIO(json.dumps({"countries": countries}).encode())
        row = {"eventId": url[-2:], "eventName": "Local concert"}
        return BytesIO(gzip.compress(json.dumps([row]).encode()))

    monkeypatch.setattr(event_store, "urlopen", fetch)
    output = event_store.store_path()
    assert event_store.publish(event_store.download_feeds(tmp_path), output) == 2
    countries["CA"]["JSON"]["num_events"] = 2
    with pytest.raises(ValueError, match="Incomplete feed"):
        event_store.publish(event_store.download_feeds(tmp_path), output)
    assert len(event_store.offline_events()) == 2
