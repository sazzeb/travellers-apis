"""Exercise the carrier wire contract and real wallet locking, never the network."""

import os
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from travel import booking_provider
from travel import esim_go as go
from travel.core.database import engine, session
from travel.core.settings import settings
from travel.identity.sessions import current
from travel.main import app

URL = "/api/v1/trips/esim"
WALLET = "/api/v1/trips/bookings"
ROUTE = dict(countries=["FR", "ES", "PT", "IT", "DE"], days=14, voice=True)
CHOICE = ROUTE | {"code": "Europe"}
ICCID = "8901234567890123456"
PLAN = dict(
    name="Europe",
    description="Europe 5 GB",
    duration=15,
    countries=[dict(iso="FR")],
    price=12.34,
    speed=["4G", "5G"],
    autostart=True,
    autorenew=False,
    billingType="FixedCost",
    roamingEnabled=[dict(iso=c) for c in ROUTE["countries"][1:]],
    countryNetworks=[dict(country=dict(iso="ES"), networks=[dict(name="Example", speeds=["4G"])])],
    allowances=[
        dict(type="DATA", unit="MB", amount=5000),
        dict(type="VOICE", amount=60, unit="MINS"),
    ],
)


def test_signed_in_only():
    client = TestClient(app)
    assert client.get(URL).status_code == 401
    for path in ("plans", "coverage", "quote", "purchase", "sync", "service", "install", "media"):
        assert client.post(URL + "/" + path, json={}).status_code == 401


@pytest.fixture
def store(monkeypatch):
    if os.getenv("TRAVEL_TEST_ACCOUNTS") != "1":
        pytest.skip("requires PostgreSQL")
    for name, value in dict(
        booking_mode="live",
        stripe_secret_key=SecretStr("sk_live_dummy"),
        stripe_webhook_secret=SecretStr("whsec_dummy"),
        booking_app_url=AnyHttpUrl("https://example.org"),
        esim_go_api_key=SecretStr("dummy"),
        esim_go_sales_enabled=True,
    ).items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(go, "_valid_until", 0)
    monkeypatch.setattr(go, "_catalogue", {})
    state = dict(suspended=False, orders=[], compatible=True, total=12.34)

    def send(method, url, *, json, headers, **kwargs):
        assert headers["X-API-Key"] == "dummy"
        path = url.split("/v2.5/")[1]
        if path == "organisation":
            data = {"organisations": [{"currency": "USD", "balance": 777777, "name": "private"}]}
        elif path == "catalogue":
            data = [
                PLAN,
                PLAN | dict(name="Short", duration=13),
                PLAN | dict(name="Data", allowances=PLAN["allowances"][:1]),
            ]
        elif path == "catalogue/bundle/Europe":
            state["lookups"] = state.get("lookups", 0) + 1
            data = PLAN | dict(
                speed={"speeds": ["5G"]},
                roamingEnabled=[
                    dict(
                        country={"iso": "FR"},
                        networks=[dict(brandName="Paris Mobile", speeds=["5G"])],
                        potentialNetworks=[dict(name="Other", speeds=["4G"])],
                    ),
                    dict(country={"iso": "JP"}, networks=[dict(name="Unknown")]),
                ],
            )
        elif path.startswith("orders"):
            line = dict(item="Europe", quantity=1, iccids=[ICCID])
            data = dict(order=[line], currency="USD", total=state["total"], valid=True)
            if path != "orders" or json["type"] == "transaction":
                if path == "orders":
                    state["orders"].append(json)
                if state.get("timeout"):
                    raise httpx.ReadTimeout("carrier")
                if state.get("reject"):
                    return httpx.Response(400, request=httpx.Request(method, url))
                data.update(
                    status=state.get("status", "completed"),
                    assigned=True,
                    orderReference="order-" + str(len(state["orders"])),
                )
        else:
            assert path.startswith("esims/" + ICCID)
            if path.endswith("/suspend"):
                state["suspended"] = json["suspend"]
                data = {"status": "OK"}
            elif "/compatible/" in path:
                data = {"compatible": state["compatible"]}
            elif path.endswith("/location"):
                data = {"country": state.get("country", "FR"), "networkName": "Example"}
            elif path.endswith("/bundles"):
                data = {
                    "bundles": [
                        dict(
                            name="Europe",
                            assignments=[
                                dict(
                                    bundleState="active",
                                    allowances=[
                                        dict(
                                            type="DATA",
                                            unit="MB",
                                            initialAmount=5000,
                                            remainingAmount=4000,
                                        ),
                                        dict(
                                            type="VOICE",
                                            unit="MINS",
                                            initialAmount=60,
                                            remainingAmount=40,
                                        ),
                                    ],
                                )
                            ],
                        )
                    ]
                }
            else:
                data = dict(
                    iccid=ICCID,
                    profileStatus="Released",
                    matchingId="private-code",
                    smdpAddress="rsp.example.org",
                    appleInstallUrl="https://evil.example.org/",
                    state="suspended" if state["suspended"] else "active",
                )
        return httpx.Response(200, json=data, request=httpx.Request(method, url))

    monkeypatch.setattr(go.httpx, "request", send)
    with engine.connect() as conn:
        tx = conn.begin()
        user = {"id": uuid4(), "email": f"{uuid4()}@example.org"}
        state["connection"] = conn
        conn.execute(
            text("INSERT INTO traveler(id,email) VALUES (:id,:email)"),
            user | {"email": f"{uuid4()}@example.org"},
        )
        conn.execute(text("INSERT INTO booking_account VALUES (:id,'live',NULL)"), user)
        conn.execute(
            text("""INSERT INTO booking_order
            (id,owner_id,environment,kind,amount,status,expires,items)
            VALUES (:order,:id,'live','fund',3000,'confirmed',now(),'[]')"""),
            user | {"order": uuid4()},
        )

        def scoped():
            with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, session, scoped)
        monkeypatch.setitem(app.dependency_overrides, current, lambda: user)
        try:
            yield TestClient(app), state, user
        finally:
            tx.rollback()


def test_best_route_prioritizes_coverage_and_keeps_quotes_strict(store, monkeypatch):
    client, state, _ = store
    europe = go.catalogue()["Europe"]
    japan = europe | dict(code="Japan", countries=["JP"], price=dict(currency="USD", amount=2))
    catalogue = {"Europe": europe, "Japan": japan}
    monkeypatch.setattr(go, "catalogue", lambda: catalogue)
    path = URL + "/plans?fallback=true"
    route = ROUTE | dict(countries=["FR", "ES", "IT", "JP"])
    assert client.post(path, json=route).json() == {"plans": [europe], "nearby": []}
    assert client.post(URL + "/quote", json=route | dict(code="Europe")).status_code == 409
    tied = client.post(path, json=route | dict(countries=["FR", "JP"])).json()
    assert tied["plans"] == [japan, europe]
    assert client.post(path, json=route | dict(countries=["JP"])).json()["plans"] == [japan]
    world = europe | dict(code="World", countries=route["countries"])
    catalogue["World"] = world
    assert client.post(path, json=route).json()["plans"] == [world]
    assert not state["orders"]


def test_nearby_only_suggests_eligible_priced_countries(store, monkeypatch):
    client, _, _ = store
    base = go.catalogue()["Europe"]
    catalogue = {
        "korea": base | dict(countries=["KR"]),
        "short": base | dict(countries=["CN"], days=7),
        "data": base | dict(countries=["TW"], allowances=base["allowances"][:1]),
        "unpriced": base | dict(countries=["RU"], price=None),
        "distant": base,
    }
    monkeypatch.setattr(go, "catalogue", lambda: catalogue)
    path = URL + "/plans?fallback=true"
    for country in ("JP", "KP"):
        result = client.post(path, json=ROUTE | dict(countries=[country])).json()
        assert result == {"plans": [], "nearby": ["KR"]}
    assert client.post(path, json=ROUTE | dict(countries=["JP", "KP"])).json() == {
        "plans": [],
        "nearby": [],
    }
    assert client.post(path, json=ROUTE | dict(countries=["RU"])).status_code == 503


def test_roaming_and_reuse(store):
    client, state, user = store

    def post(path, body):
        result = client.post(URL + "/" + path, json=body)
        assert result.is_success, result.text
        return result.json() if result.content else None

    (plan,) = post("plans", ROUTE)
    assert plan["networks"]["ES"] == ["Example"]
    assert post("plans", ROUTE | {"countries": ["FR", "AU"]}) == []
    assert post("plans", ROUTE | {"days": 16}) == []
    target = dict(id=post("quote", CHOICE)["id"])
    assert client.post(WALLET + "/checkout", json=target | dict(method="wallet")).status_code == 409
    for _ in range(2):
        assert post("purchase", target)["status"] == "confirmed"
    assert len(state["orders"]) == 1
    assert client.get(WALLET).json()["balance"] == 1766
    profile = dict(id=client.get(URL).json()["profiles"][0]["id"])
    for country in ROUTE["countries"]:
        state["country"] = country
        info = post("sync", profile)
        assert info["location"]["country"] == country
        assert info["bundles"][0]["meters"][1]["remainingAmount"] == 40
    assert len(state["orders"]) == 1
    installation = post("install", profile)
    assert installation["matchingId"] == "private-code" and "appleInstallUrl" not in installation
    for suspended in (True, False):
        post("service", profile | dict(suspend=suspended))
        assert post("sync", profile)["state"] == ("suspended" if suspended else "active")
    post("media", profile | dict(audio=55, video=200))
    result = client.get(URL)
    assert "private-code" not in result.text and ICCID not in result.text
    assert result.json()["profiles"][0]["audio_mb"] == 55
    topup = CHOICE | {"profile": profile["id"]}
    state["compatible"] = False
    assert client.post(URL + "/quote", json=topup).status_code == 412
    state["compatible"] = True
    assert post("purchase", dict(id=post("quote", topup)["id"]))["status"] == "confirmed"
    assert state["orders"][-1]["order"][0]["iccids"] == [ICCID]
    assert len(client.get(URL).json()["profiles"]) == 1
    assert (
        client.post(URL + "/purchase", json=dict(id=post("quote", topup)["id"])).status_code == 402
    )
    user["id"] = uuid4()
    assert client.get(URL).json()["profiles"] == []
    for path, data in [
        ("sync", profile),
        ("install", profile),
        ("service", profile | dict(suspend=True)),
        ("quote", topup),
    ]:
        assert client.post(URL + "/" + path, json=data).status_code == 404


@pytest.mark.parametrize("outcome", ["reject", "timeout", "pending"])
def test_safe_settlement(store, outcome):
    client, state, _ = store
    target = {"id": client.post(URL + "/quote", json=CHOICE).json()["id"]}
    state["total"] = 15
    assert client.post(URL + "/purchase", json=target).status_code == 409
    state["total"] = 12.34
    state[outcome] = True
    if outcome == "pending":
        state["status"] = "pending"
    status = client.post(URL + "/purchase", json=target).json()["status"]
    assert status == ("failed" if outcome == "reject" else "processing")
    assert client.get(WALLET).json()["reserved"] == (0 if outcome == "reject" else 1234)
    state["status"] = "completed"
    final = client.post(URL + "/purchase", json=target).json()["status"]
    assert final == ("confirmed" if outcome == "pending" else status)
    assert len(state["orders"]) == 1


def test_mode_and_input_guards(store, monkeypatch):
    client, state, _ = store
    assert client.post(URL + "/quote", json=CHOICE | {"amount": 1}).status_code == 422
    monkeypatch.setattr(settings, "booking_mode", "test")
    assert client.post(URL + "/quote", json=CHOICE).status_code == 503
    assert not state["orders"]
    (meter,) = go.meters(
        dict(callTypeGroup="data", initialQuantity=1000000000, remainingQuantity=750000000)
    )
    assert (meter["initialAmount"], meter["remainingAmount"]) == (1000, 750)


@pytest.fixture
def sandbox(store, monkeypatch):
    client, state, user = store
    monkeypatch.setattr(settings, "booking_mode", "test")
    monkeypatch.setattr(settings, "esim_go_sales_enabled", False)
    monkeypatch.setattr(settings, "stripe_secret_key", SecretStr("sk_test_dummy"))
    go.catalogue()
    monkeypatch.setattr(go, "request", lambda *args, **kw: pytest.fail("Unexpected carrier call"))
    return client, state, user


TEST_PLAN = CHOICE | dict(test=True, code="Data", sms=True)


def test_sandbox_wallet_subscription_and_isolation(sandbox, monkeypatch):
    client, state, user = sandbox
    assert client.get(URL).json()["sales"] is True
    assert client.post(URL + "/quote", json=CHOICE).status_code == 409
    plans = client.post(URL + "/plans", json=ROUTE | dict(test=True, sms=True)).json()
    assert len(plans) == 2
    assert len(go.catalogue()["Data"]["allowances"]) == 1
    assert client.post(URL + "/plans", json=ROUTE | dict(sms=True)).json() == []
    quote = client.post(URL + "/quote", json=TEST_PLAN).json()
    assert quote["balance"] == 0 and quote["amount"] == 1234
    order = dict(id=quote["id"])
    assert client.post(URL + "/purchase", json=order).status_code == 402
    assert not client.get(URL).json()["profiles"]
    state["connection"].execute(
        text("""INSERT INTO booking_order
        (id,owner_id,environment,kind,amount,status,expires,items)
        VALUES (:id,:uid,'test','fund',3000,'confirmed',now(),'[]')"""),
        {"uid": user["id"], "id": uuid4()},
    )
    for _ in range(2):
        assert client.post(URL + "/purchase", json=order).json()["status"] == "confirmed"
    account = client.get(URL).json()
    (line,) = account["profiles"]
    (receipt,) = account["orders"]
    assert receipt["profile"] == line["id"] and receipt["method"] == "wallet"
    assert client.get(WALLET).json()["balance"] == 1766
    target = dict(id=line["id"])
    assert client.post(URL + "/install", json=target).status_code == 409
    for suspend in (True, False):
        assert client.post(URL + "/service", json=target | dict(suspend=suspend)).status_code == 204
        snap = client.post(URL + "/sync", json=target).json()
        assert snap["state"] == ("suspended" if suspend else "active")
        (bundle,) = snap["bundles"]
        assert bundle["state"] == "active"
        assert [a["remainingAmount"] for a in bundle["meters"]] == [5000, 60, 100]
    topup = client.post(URL + "/quote", json=TEST_PLAN | dict(profile=line["id"])).json()
    assert client.post(URL + "/purchase", json={"id": topup["id"]}).json()["status"] == "confirmed"
    first, second = client.post(URL + "/sync", json=target).json()["bundles"]
    assert second["state"] == "queued" and second["starts"] == first["ends"]
    owner = user["id"]
    user["id"] = uuid4()
    assert client.get(URL).json()["profiles"] == []
    assert client.post(URL + "/sync", json=target).status_code == 404
    user["id"] = owner
    monkeypatch.setattr(settings, "booking_mode", "live")
    monkeypatch.setattr(settings, "stripe_secret_key", SecretStr("sk_live_dummy"))
    monkeypatch.setattr(settings, "esim_go_sales_enabled", True)
    assert client.get(URL).json()["profiles"] == []
    assert client.get(URL).json()["orders"] == []
    assert client.post(URL + "/sync", json=target).status_code == 404
    assert client.post(URL + "/quote", json=TEST_PLAN).status_code == 409
    assert client.post(URL + "/purchase", json=order).status_code == 404


@pytest.mark.parametrize("cancel", [True, False])
def test_sandbox_stripe_subscription(sandbox, monkeypatch, cancel):
    client, state, user = sandbox
    oid = client.post(URL + "/quote", json=TEST_PLAN).json()["id"]
    session = dict(
        id="cs_test",
        customer="cus_test",
        client_reference_id=oid,
        livemode=False,
        status="open",
        url="https://checkout.stripe.com/test",
    )
    charge = dict(
        payment_intent="pi_test",
        status="succeeded",
        paid=True,
        captured=False,
        amount_captured=1234,
        currency="usd",
        amount_refunded=0,
        disputed=False,
    )

    def stripe(path, data=None, key=None):
        if path == "customers":
            return dict(id="cus_test")
        if path == "checkout/sessions":
            assert data["success_url"].endswith("/account/esim?order=" + oid)
            assert data["line_items[0][price_data][unit_amount]"] == 1234
            assert "test eSIM" in data["line_items[0][price_data][product_data][name]"]
        elif path == "checkout/sessions/cs_test/expire":
            session.update(status="expired")
        elif path.startswith("payment_intents/"):
            return dict(id="pi_test", livemode=False, status="succeeded", latest_charge=charge)
        else:
            assert path == "checkout/sessions/cs_test"
        return session

    monkeypatch.setattr(booking_provider, "stripe", stripe)
    for _ in range(2):
        assert (
            client.post(WALLET + "/checkout", json=dict(id=oid, method="stripe")).json()["url"]
            == session["url"]
        )
    assert client.post(URL + "/purchase", json=dict(id=oid)).status_code == 409
    assert not client.get(URL).json()["profiles"]
    if cancel:
        assert (
            client.post(WALLET + "/refresh", json=dict(id=oid, cancel=True)).json()["status"]
            == "cancelled"
        )
        assert not client.get(URL).json()["profiles"]
        return
    session.update(
        status="complete",
        payment_status="paid",
        mode="payment",
        currency="usd",
        payment_intent="pi_test",
        amount_total=1235,
    )
    assert client.post(WALLET + "/refresh", json=dict(id=oid)).status_code == 409
    session.update(amount_total=1234)
    assert client.post(WALLET + "/refresh", json=dict(id=oid)).status_code == 503
    assert not client.get(URL).json()["profiles"]
    charge["captured"] = True
    for _ in range(2):
        assert client.post(WALLET + "/refresh", json=dict(id=oid)).json()["status"] == "confirmed"
    (line,) = client.get(URL).json()["profiles"]
    assert len(line["snapshot"]["bundles"]) == 1
    assert client.get(WALLET).json()["balance"] == 0


def test_paged_catalogue_and_roaming(monkeypatch):
    monkeypatch.setattr(go, "_valid_until", 0)
    monkeypatch.setattr(go, "_catalogue", {})
    calls = []

    def page(path, params=None):
        if path == "organisation":
            return {"organisations": [{"currency": "EUR"}]}
        assert params["perPage"] == 500
        calls.append(params["page"])
        return dict(pageCount=2, bundles=[PLAN | {"name": str(params["page"])}])

    monkeypatch.setattr(go, "request", page)
    assert set(go.catalogue()) == {"1", "2"}
    assert go.catalogue()["1"]["price"] == {"currency": "EUR", "amount": 12.34}
    assert go.catalogue()["2"]["countries"] == sorted(ROUTE["countries"])
    assert calls == [1, 2]


def test_browsing_prices_without_sales(store, monkeypatch):
    client, state, _ = store
    monkeypatch.setattr(settings, "esim_go_sales_enabled", False)
    response = client.post(URL + "/plans", json=ROUTE)
    (plan,) = response.json()
    assert plan["price"] == {"amount": 12.34, "currency": "USD"}
    assert plan["autostart"] and not plan["autorenew"]
    assert plan["speeds"] == ["4G", "5G"] and plan["networkSpeeds"]["ES"]["Example"] == ["4G"]
    assert "private" not in response.text and "777777" not in response.text
    assert not state["orders"]
    for _ in range(2):
        details = client.post(URL + "/coverage", json={"code": "Europe"}).json()
        assert details["networkSpeeds"]["FR"] == {"Paris Mobile": ["5G"]}
        assert details["possibleNetworks"]["FR"] == {"Other": ["4G"]}
        assert "JP" not in details["networks"]
    assert client.post(URL + "/coverage", json={"code": "unknown"}).status_code == 404
    assert state["lookups"] == 1


def test_price_fallbacks(monkeypatch):
    assert go.catalogue_price("1.001", "USD") == {"amount": 1.01, "currency": "USD"}
    assert go.catalogue_price("1.25", None) is None
    for price in (None, 0, -1, "bad", "NaN", "Infinity"):
        assert go.catalogue_price(price, "USD") is None
    monkeypatch.setattr(
        go, "request", lambda path: {"organisations": [{"currency": "EUR"}, {"currency": "USD"}]}
    )
    assert go.catalogue_currency() is None


def test_catalogue_recovers_after_currency_or_price_failure(monkeypatch):
    monkeypatch.setattr(go, "_valid_until", 0)
    monkeypatch.setattr(go, "_catalogue", {})
    currencies = iter([None, "USD", "USD"])
    prices = iter([None, "2.30"])

    def request(path, **kwargs):
        if path == "organisation":
            return {"organisations": [{"currency": next(currencies)}]}
        assert path == "catalogue"
        return [PLAN | {"price": next(prices)}]

    monkeypatch.setattr(go, "request", request)
    for _ in range(2):
        with pytest.raises(go.HTTPException) as error:
            go.catalogue()
        assert error.value.status_code == 503
    assert go.catalogue()["Europe"]["price"] == {"amount": 2.3, "currency": "USD"}


def test_sms_and_voice_only_match_real_allowances_and_priced_plans(store, monkeypatch):
    client, state, _ = store
    sms = dict(type="SMS", unit="SMS", amount=25)
    combined = PLAN | dict(name="Combined", allowances=PLAN["allowances"] + [sms])
    rows = [
        PLAN,
        combined,
        combined | dict(name="NoPrice", price=None),
        PLAN | dict(name="Texts", dataAmount=1000, price=2.30, allowances=[sms]),
        PLAN | dict(name="Zero", allowances=PLAN["allowances"] + [sms | dict(amount=0)]),
    ]

    def request(path, **kwargs):
        if path == "organisation":
            return {"organisations": [{"currency": "USD"}]}
        assert path == "catalogue"
        return rows

    monkeypatch.setattr(go, "request", request)
    for voice, expected in [(False, ["Texts", "Combined"]), (True, ["Combined"])]:
        result = client.post(URL + "/plans", json=ROUTE | dict(voice=voice, sms=True)).json()
        assert [row["code"] for row in result] == expected
        assert all(row["price"]["amount"] > 0 for row in result)
    assert client.post(URL + "/quote", json=CHOICE | dict(sms=True)).status_code == 409
    assert client.post(URL + "/quote", json=CHOICE | dict(code="NoPrice")).status_code == 409
    assert not state["orders"]


def test_expired_offer_and_explicit_sales_gate(store, monkeypatch):
    client, state, _ = store
    target = {"id": client.post(URL + "/quote", json=CHOICE).json()["id"]}
    monkeypatch.setattr(settings, "esim_go_sales_enabled", False)
    assert client.post(URL + "/purchase", json=target).status_code == 409
    assert client.post(URL + "/quote", json=CHOICE).status_code == 503
    monkeypatch.setattr(settings, "esim_go_sales_enabled", True)
    from datetime import datetime, timedelta

    from travel import esim

    class Future(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=10)

    monkeypatch.setattr(esim, "datetime", Future)
    assert client.post(URL + "/purchase", json=target).status_code == 409
    assert state["orders"] == []
    assert client.get(WALLET).json()["balance"] == 3000
