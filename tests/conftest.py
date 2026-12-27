import pytest


@pytest.fixture
def signed_in_traveler(monkeypatch):
    """Business-logic tests use a traveler; security tests use the real dependency."""
    from travel.identity.sessions import current
    from travel.main import app

    monkeypatch.setitem(app.dependency_overrides, current, lambda: {"id": "test-traveler"})


@pytest.fixture
def post_search(tmp_path, monkeypatch, signed_in_traveler):
    from fastapi.testclient import TestClient

    from travel.core.settings import settings
    from travel.main import app
    from travel.planning import service
    from travel.planning.import_guides import build

    monkeypatch.setattr(settings, "search_data_dir", tmp_path)
    monkeypatch.setattr(service, "catalog", lambda: ([], {}, None, {}, None))
    monkeypatch.setattr(service, "signals_for", lambda bases, trip: ({}, "fixture"))
    client = TestClient(app)

    def post(records, builder, full_response=False, **extras):
        build(tmp_path / "places.sqlite", records)
        response = client.post(
            "/api/v1/trips/search",
            json={
                "builder": {"departure_from": "Dallas, TX", **builder},
                "live_data": False,
                **extras,
            },
        )
        assert response.status_code == 200, response.text
        return response.json() if full_response else response.json()["recommendations"]

    return post
