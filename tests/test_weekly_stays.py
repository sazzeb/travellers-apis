import random
from datetime import date, datetime
from hashlib import sha256

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from travel.catalog import stay_store, stays, weekly_stays
from travel.catalog.weekly import ZONE
from travel.images.money import Price


def record(code, number=1):
    return {
        "id": f"{code}-{number}",
        "kind": "stay",
        "name": f"{code} Inn",
        "city": "Town",
        "country": code,
        "website": "https://inn.example/",
        "published_price": "€75 per night",
    }


def checked(row):
    return {"id": row["id"], "country": row["country"], "photo": row["id"]}, b"verified"


@pytest.mark.parametrize(
    "lat,lon", [(None, 3), (0, 0), (True, 1), (91, 0), (-10, -181), (float("nan"), 1)]
)
def test_invalid_coordinates_rejected_before_downloading(lat, lon):
    assert weekly_stays.verify({"lat": lat, "lon": lon}) is None


def test_stored_stay_keeps_source_coordinates(monkeypatch):
    from types import SimpleNamespace

    rate = Price("base", None, "EUR", 75, None, "night", "dataset", None)
    result = SimpleNamespace(
        image=SimpleNamespace(content=b"webp"), prices=[rate], page_url="https://inn.example/"
    )
    monkeypatch.setattr(weekly_stays, "resolve_listing", lambda *_: result)
    stay, _ = weekly_stays.verify({**record("ES"), "lat": 36.74328, "lon": -5.16681})
    assert (stay["lat"], stay["lon"]) == (36.74328, -5.16681)


def test_global_pool_is_distinct_and_refills_failed_countries():
    countries = list(weekly_stays.COUNTRIES)[:32]
    records = [record(code, number) for code in countries for number in (1, 2)]
    seen = set()

    def verify(row):
        if row["country"] not in seen:
            seen.add(row["country"])
            return None
        return checked(row)

    pool = weekly_stays.select_pool(records, rng=random.Random(10), check=verify)
    assert len(pool) == len({stay["country"] for stay, _ in pool}) == 32
    assert seen == set(countries)


def test_previous_week_loses_priority_and_bad_inventory_is_ignored():
    countries = list(weekly_stays.COUNTRIES)[:32]
    records = [record(code, n) for code in countries for n in (1, 2)]
    records += [
        {**record("US"), "description": "The lodge got destroyed in a fire."},
        {**record("GB"), "published_price": "£80 (2010 rates)"},
        {**record("CA"), "last_updated": "2002-01-01"},
        {**record("DE"), "kind": "event"},
        record("invalid"),
    ]
    previous = [record(code)["id"] for code in countries]
    pool = weekly_stays.select_pool(records, previous, rng=random.Random(10), check=checked)
    assert {s["id"] for s, _ in pool} == {record(c, 2)["id"] for c in countries}


def test_duplicate_photos_cannot_fill_the_pool():
    def duplicate(row):
        return {**checked(row)[0], "photo": "same"}, b"same"

    with pytest.raises(RuntimeError, match="not publishing"):
        weekly_stays.select_pool([record(c) for c in weekly_stays.COUNTRIES], check=duplicate)


@pytest.fixture
def postgres(weekly_db):
    return weekly_db


@pytest.fixture
def client(postgres):
    app = FastAPI()
    app.include_router(stays.router)
    with TestClient(app) as client:
        yield client


def test_persistent_seven_day_pool_atomic_rollover_and_photo_access(client, postgres, monkeypatch):
    clock = [int(datetime(2026, 12, 29, 14, tzinfo=ZONE).timestamp())]
    monkeypatch.setattr(stays, "time", lambda: clock[0])
    monkeypatch.setattr(weekly_stays, "time", lambda: clock[0])
    calls = []

    def build(records, previous):
        calls.append(previous)
        return [
            (
                {
                    "id": f"{len(calls)}-{country}",
                    "country": country,
                    "photo": sha256(f"{len(calls)}:{country}".encode()).hexdigest(),
                },
                f"{len(calls)}:{country}".encode(),
            )
            for country in list(weekly_stays.COUNTRIES)[:32]
        ]

    monkeypatch.setattr(weekly_stays, "select_pool", build)
    path = "/api/v1/weekly-stays"
    assert client.get(path).status_code == 202
    assert weekly_stays.refresh()
    pool = client.get(path).json()
    assert pool["expires"] == int(datetime(2027, 1, 3, tzinfo=ZONE).timestamp())
    clock[0] = pool["expires"] - 1801
    assert weekly_stays.refresh()
    assert client.get(path).json() == pool and calls == [[]]
    clock[0] = pool["expires"] - 1800
    assert weekly_stays.refresh()
    assert client.get(path).json() == pool and len(calls) == 2
    clock[0] = pool["expires"] - 1
    assert weekly_stays.refresh()
    assert client.get(path).json() == pool and len(calls) == 2
    photo_url = path + "/" + pool["stays"][0]["photo"]
    photo = client.get(photo_url)
    assert photo.content.startswith(b"1:") and photo.headers["content-type"] == "image/webp"
    assert photo.headers["cache-control"] == "no-store"
    assert [pool["currencies"][c] for c in ("US", "GB", "ES", "CN", "JP")] == [
        "USD",
        "GBP",
        "EUR",
        "CNY",
        "JPY",
    ]
    assert client.get(path + "/pool.json").status_code == 422
    assert client.get(path + "/" + "f" * 64).status_code == 404
    clock[0] += 1
    replacement = client.get(path).json()
    assert replacement["expires"] == pool["expires"] + 7 * 86400
    assert replacement["stays"] != pool["stays"]
    assert calls[1] == [s["id"] for s in pool["stays"]]
    assert client.get(photo_url).status_code == 404
    assert weekly_stays.read_pool(clock[0])["stays"] == replacement["stays"]
    clock[0] = replacement["expires"] - 1
    assert client.get(photo_url).status_code == 404
    clock[0] += 1
    assert client.get(photo_url).status_code == 404
    weekly_stays.refresh()
    with postgres.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM weekly_stay WHERE listing_id LIKE '1-%'")) == 0
        assert (
            db.scalar(text("SELECT count(webp) FROM weekly_stay WHERE listing_id LIKE '2-%'")) == 32
        )


@pytest.mark.parametrize(
    "name,description,kind",
    [
        ("Arctic Char Suites", "", "Suites"),
        ("Ritz-Carlton Tokyo", "", "Hotel"),
        ("Casa Azul", "Beach resort near the docks", "Resort"),
        ("Hill House", "A friendly hostel", "Hostel"),
        ("The White Hart", "A timbered old coaching inn.", "Inn"),
    ],
)
def test_infer_missing_category(name, description, kind):
    assert (
        weekly_stays.stay_type(
            {"name": name, "description": description, "stay_type": "Accommodation"}
        )
        == kind
    )


@pytest.mark.parametrize("invalid", ["country", "id", "photo", "digest"])
def test_failed_batch_rolls_back_metadata_and_images(postgres, invalid):
    selected = []
    for country in list(weekly_stays.COUNTRIES)[:32]:
        image = country.encode()
        selected.append(({**record(country), "photo": sha256(image).hexdigest()}, image))
    last, image = selected[-1]
    if invalid == "digest":
        selected[-1] = (last, b"corrupt")
    elif invalid == "photo":
        selected[-1] = ({**last, "photo": selected[0][0]["photo"]}, selected[0][1])
    else:
        last[invalid] = selected[0][0][invalid]
    with pytest.raises(IntegrityError), postgres.begin() as db:
        stay_store.save_batch(db, date(2026, 12, 27), selected)
    with postgres.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM weekly_stay")) == 0


def test_refresh_lock_excludes_other_workers_and_releases_on_failure(postgres):
    from travel.core.database import engine

    with engine.connect() as other:
        lock = text("SELECT pg_try_advisory_xact_lock(:key)")
        params = {"key": stay_store.REFRESH_KEY}
        with pytest.raises(ValueError, match="Incomplete"):
            with stay_store.refresh_connection() as db:
                db.commit()
                assert not other.scalar(lock, params)
                with db.begin():
                    stay_store.save_batch(db, date(2026, 12, 27), [])
        assert other.scalar(lock, params)
        with stay_store.refresh_connection() as blocked:
            assert blocked is None
