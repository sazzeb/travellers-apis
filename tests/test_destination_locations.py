from fastapi.testclient import TestClient
from planning_fixtures import place

from travel.main import app


def locations(code):
    return TestClient(app).get("/api/v1/trips/search/locations", params={"country": code})


def test_search_worldwide_towns_and_states():
    client = TestClient(app)
    url = "/api/v1/destinations/suggestions"
    assert client.get(url, params={"q": "H"}).status_code == 422

    def search(query, offset=0):
        return client.get(url, params={"q": query, "offset": offset}).json()["places"]

    assert search("Hou")[0] == {
        "city": "Houston",
        "region": "Texas",
        "code": "US",
        "label": "Houston, TX (USA)",
    }
    assert any(not p["city"] and p["region"] == "Texas" for p in search("texas"))
    assert any(p["code"] == "BR" for p in search("sao paulo"))
    assert any(p["code"] == "US" for p in search("Argyle"))
    assert search("pa", 20) and search("pa", 20) != search("pa")


def test_searched_places_match_as_independent_alternatives(post_search):
    stays = [
        place("Paris TX", country="US", city="Paris", regions=["Texas"], lat=33.66, lon=-95.56),
        place("Paris TN", country="US", city="Paris", regions=["Tennessee"], lat=36.3, lon=-88.33),
        place(
            "Lyon", country="FR", city="Lyon", regions=["Auvergne-Rhône-Alpes"], lat=45.76, lon=4.83
        ),
    ]
    query = {
        "countries": ["US", "FR"],
        "days": 3,
        "destination_choices": [
            {"code": "US", "city": "Paris", "region": "Texas"},
            {"code": "FR", "city": "", "region": "Auvergne-Rhône-Alpes"},
        ],
    }
    assert {r["id"] for r in post_search(stays, query)} == {"Paris TX", "Lyon"}


def test_guest_can_select_locations_but_not_request_a_plan():
    client = TestClient(app)
    response = client.get("/api/v1/destinations/locations", params={"country": "FR"})
    assert response.status_code == 200
    assert any(
        city["name"] == "Paris"
        for region in response.json()["regions"]
        for city in region["cities"]
    )
    assert client.get("/api/v1/trips/search/options").status_code == 401
    assert client.post("/api/v1/trips/search", json={}).status_code == 401


def test_state_directory_includes_states_without_inventory(post_search):
    post_search(
        [place("Inn", country="US", city="Denton", regions=["TX"])],
        {"countries": ["US"], "days": 3},
    )
    response = locations("us")
    assert response.status_code == 200
    result = response.json()
    assert result["country"] == "US"
    states = {row["name"]: row["cities"] for row in result["regions"]}
    assert len(states) == 51  # 50 states and DC
    assert all(row.get("symbol") for row in result["regions"])
    texas = next(row for row in result["regions"] if row["name"] == "Texas")
    assert texas["symbol"] == {"kind": "flag", "path": "f/f7/Flag_of_Texas.svg"}
    denton = next(c for c in states["Texas"] if c["name"] == "Denton")
    assert denton["listed"] is True
    assert "Maryland" not in denton.get("symbol", {}).get("path", "")
    boston = next(c for c in states["Massachusetts"] if c["name"] == "Boston")
    assert boston["listed"] is False
    assert boston["symbol"]["path"].endswith("/Flag_of_Boston.svg")
    assert locations("XX").status_code == 422


def test_state_and_city_narrow_the_actual_recommendations(post_search):
    stays = [
        place("Selected", country="US", city="Paris", regions=["Paris", "Texas"]),
        place("Wrong state", country="US", city="Paris", regions=["TN"]),
        place("Wrong city", country="US", city="Dallas", regions=["TX"]),
        place("Wrong country", city="Paris", regions=["Île-de-France"]),
    ]
    builder = {"countries": ["US"], "regions": ["Texas"], "city": "Paris", "days": 3}
    assert [r["id"] for r in post_search(stays, builder)] == ["Selected"]
    assert [r["id"] for r in post_search(stays, {**builder, "regions": ["Tennessee"]})] == [
        "Wrong state"
    ]
    assert not post_search(stays, {**builder, "regions": ["Alaska"]})


def test_multiple_cities_match_any_selected_city_only_in_scope(post_search):
    stays = [
        place(
            "Paris Inn",
            country="US",
            city="Paris (Texas)",
            regions=["Texas"],
            lat=33.66,
            lon=-95.56,
        ),
        place(
            "Dallas Inn",
            country="US",
            city="Dallas/Downtown",
            regions=["TX"],
            lat=32.78,
            lon=-96.80,
        ),
        place("Other city", country="US", city="Austin", regions=["TX"]),
        place("Other state", country="US", city="Paris", regions=["Tennessee"]),
        place("Other country", city="Paris", regions=["Île-de-France"]),
    ]
    query = {"countries": ["US"], "regions": ["Texas"], "cities": ["Paris", "DALLAS"], "days": 3}
    assert {r["id"] for r in post_search(stays, query)} == {"Paris Inn", "Dallas Inn"}
    assert not post_search(stays, {**query, "cities": ["Houston", "Denton"]})


def test_symbol_lookup_is_scoped_to_the_parent_region_and_country():
    from travel.planning.locations import SYMBOLS, symbol_index

    symbols = symbol_index(SYMBOLS.stat().st_mtime_ns)
    paris = symbols["FR", "Île-de-France", "paris"]
    texas = symbols["US", "Texas", "paris"]
    assert paris["kind"] == "flag" and texas["kind"] == "photo"
    assert paris["path"] != texas["path"]
    assert "Texas" in texas["path"]
    assert ("US", "Texas", "nonexistent place") not in symbols


def test_importer_skips_historical_flags_and_ambiguous_matches():
    import httpx

    from travel.planning.import_destination_symbols import lookup

    rows = (
        "id,item,kind,file,label\n"
        "1,Q1,flag,Former%20flag.svg,Town\n"
        "1,Q1,flag,Flag%20%281967-1970%29.svg,Town\n"
        "1,Q1,seal,Seal.png,Town\n"
        "1,Q1,photo,Courthouse.jpg,Town\n"
        "2,Q2,flag,Flag2.svg,Springfield\n"
        "2,Q3,flag,Flag3.svg,Springfield\n"
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=rows))
    with httpx.Client(transport=transport) as client:
        matches = dict(lookup(client, {"1": "town", "2": "springfield"}))
    assert matches == {"1": ("Q1", "seal", "Seal.png")}


def test_region_only_and_missing_guide_hierarchy(post_search):
    stays = [place("Paris hotel", city="Paris"), place("Lyon hotel", city="Lyon")]
    builder = {"countries": ["FR"], "regions": ["Île-de-France"], "days": 3}
    assert [r["id"] for r in post_search(stays, builder)] == ["Paris hotel"]
    regions = locations("FR").json()["regions"]
    paris = next(row for row in regions if row["name"] == "Île-de-France")
    assert paris["symbol"]["path"] == "a/ab/IDF_flag.svg"
    city = next(c for c in paris["cities"] if c["name"] == "Paris")
    assert city["listed"] is True
    assert city["symbol"]["path"] == "e/ea/Drapeau_des_armes_de_la_ville_de_Paris.svg"
    assert not any(c["name"] == "Lyon" for c in paris["cities"])


def test_guide_state_qualifiers_take_priority_over_city_names(post_search):
    stays = [
        place("NY hotel", country="US", city="Albany", regions=["Albany", "New York (state)"]),
        place("VA hotel", country="US", city="Washington", regions=["Washington", "Virginia"]),
    ]
    builder = {"countries": ["US"], "regions": ["New York"], "days": 3}
    assert [r["id"] for r in post_search(stays, builder)] == ["NY hotel"]
    assert not post_search(stays, {**builder, "regions": ["Washington"]})
