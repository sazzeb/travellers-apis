import pytest


@pytest.fixture
def signed_in_traveler(monkeypatch):
    """Business-logic tests use a traveler; security tests use the real dependency."""
    from travel.identity.sessions import current
    from travel.main import app

    monkeypatch.setitem(app.dependency_overrides, current, lambda: {"id": "test-traveler"})
