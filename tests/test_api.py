from fastapi.testclient import TestClient

from travel.main import app

client = TestClient(app)


def test_liveness_and_contract():
    assert client.get("/health/live").json() == {"status": "alive"}
    assert "/api/v1/destinations/semantic" in client.get("/openapi.json").json()["paths"]


def test_writes_require_token():
    response = client.post(
        "/api/v1/destinations",
        json={"name": "Austin", "description": "Texas", "latitude": 30.27, "longitude": -97.74},
    )
    assert response.status_code == 401


def test_invalid_search_never_queries_catalog():
    assert client.get("/api/v1/destinations/nearby?latitude=91&longitude=0").status_code == 422
    assert (
        client.post("/api/v1/destinations/semantic", json={"embedding": [0] * 384}).status_code
        == 422
    )


def test_cross_origin_web_client():
    headers = {
        "Origin": "http://localhost:3000",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    }
    result = client.options("/api/v1/destinations", headers=headers)
    assert result.headers["access-control-allow-origin"] == headers["Origin"]
    headers["Origin"] = "https://unlisted.example"
    assert (
        "access-control-allow-origin"
        not in client.options("/api/v1/destinations", headers=headers).headers
    )
