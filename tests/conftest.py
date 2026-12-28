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


@pytest.fixture
def weekly_db(monkeypatch, request):
    import os

    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import StaticPool

    from travel.catalog import stay_store, weekly_events, weekly_interests, weekly_scheduler
    from travel.core.database import engine

    flag = request.module.__name__.split("_")[-1].upper()
    if os.getenv("TRAVEL_TEST_" + flag) != "1":
        pytest.skip("requires migrated PostgreSQL")
    test_engine = create_engine(
        engine.url, poolclass=StaticPool, connect_args={"options": "-c search_path=pg_temp"}
    )
    try:
        with test_engine.begin() as db:
            db.exec_driver_sql(
                "CREATE TEMP TABLE homepage_week (LIKE public.homepage_week INCLUDING ALL)"
            )
            for index, module in enumerate((stay_store, weekly_events, weekly_interests)):
                table = ("weekly_stay", "weekly_event", "weekly_interest")[index]
                db.exec_driver_sql(
                    f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING ALL, FOREIGN KEY(week_start) REFERENCES homepage_week ON DELETE CASCADE)"
                )
                monkeypatch.setattr(module, "engine", test_engine)
                monkeypatch.setattr(
                    module, "REFRESH_KEY", -10 * db.scalar(text("SELECT pg_backend_pid()")) - index
                )
            monkeypatch.setattr(weekly_scheduler, "engine", test_engine)
        yield test_engine
    finally:
        test_engine.dispose()
