import os
import re
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from travel import reminders
from travel.core.database import engine, session
from travel.identity.sessions import current
from travel.main import app
from travel.reminder_plan import Plan, deliveries

BASE = "/api/v1/trips/reminders"
TRIP = {
    "trip_id": "houston",
    "title": "Houston · Hotel ZaZa",
    "zone": "America/Chicago",
    "email": True,
    "sms": True,
    "events": [
        {
            "day": "2031-01-02",
            "name": "Museum",
            "address": "1515 Sul Ross, Houston",
            "lat": 29.7,
            "lon": -95.3,
            "start": "11:25",
            "end": "12:00",
        },
        {
            "day": "2031-01-02",
            "name": "Breakfast",
            "address": "Katy Fwy, Houston",
            "start": "09:00",
            "end": "09:50",
        },
        {"day": "2031-01-02", "name": "Flexible walk", "address": "Houston"},
    ],
}


def test_provider_payloads(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(reminders.settings, "twilio_account_sid", "ACtest")
    monkeypatch.setattr(reminders.settings, "twilio_auth_token", SecretStr("fake"))
    monkeypatch.setattr(reminders.settings, "twilio_from", "+15550100100")
    monkeypatch.setattr(reminders.settings, "smtp_from", "travel@example.org")
    sms, smtp = Mock(), Mock()
    monkeypatch.setattr(reminders.httpx, "post", sms)
    monkeypatch.setattr(reminders, "send_message", smtp)
    job = deliveries(Plan(**TRIP), datetime(2030, 1, 1, tzinfo=timezone.utc))[-1]
    reminders.send_sms("+15550100101", job["body"])
    assert (
        sms.call_args.args[0] == "https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages.json"
    )
    assert sms.call_args.kwargs["data"] == {
        "From": "+15550100100",
        "To": "+15550100101",
        "Body": job["body"],
    }
    reminders.send_email("me@example.org", job["subject"], job["body"])
    message = smtp.call_args.args[0]
    assert message["To"] == "me@example.org"
    assert message["From"] == "travel@example.org"
    assert "15 minutes" in message["Subject"]
    assert "Directions:" in message.get_content()
    assert "11:25-12:00" in message.get_content()


def test_day_list_and_countdowns_per_channel():
    jobs = deliveries(Plan(**TRIP), datetime(2031, 1, 1, tzinfo=timezone.utc))
    for channel in ("email", "sms"):
        items = [j for j in jobs if j["channel"] == channel]
        assert [j["due"].strftime("%d %H:%M") for j in items] == [
            "02 06:15",
            "02 14:00",
            "02 14:45",
            "02 16:25",
            "02 17:10",
        ]
        summary = items[0]["body"]
        assert summary.index("Breakfast") < summary.index("Museum") < summary.index("Flexible walk")
        assert "11:25-12:00" in summary and "1515 Sul Ross" in summary
        assert "in 60 minutes" in items[-2]["body"]
        assert "in 15 minutes" in items[-1]["body"]
        assert "destination=29.7,-95.3" in items[-1]["body"]
        assert "Katy%20Fwy" in items[1]["body"]


@pytest.mark.parametrize(
    "date,start,expected",
    [
        ("2031-01-02", "00:10", ["02 05:10", "02 05:55", "02 06:15"]),
        ("2027-03-14", "03:25", ["14 06:15", "14 07:25", "14 08:10"]),
        ("2027-07-01", "11:25", ["01 05:15", "01 15:25", "01 16:10"]),
    ],
)
def test_midnight_and_summer_time(date, start, expected):
    plan = Plan(
        **(TRIP | {"sms": False, "events": [TRIP["events"][0] | {"day": date, "start": start}]})
    )
    jobs = deliveries(plan, datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert [j["due"].strftime("%d %H:%M") for j in jobs] == expected
    assert not deliveries(plan, datetime(2032, 1, 1, tzinfo=timezone.utc))


def test_large_sms_preserves_each_event():
    trip = TRIP | {"events": [TRIP["events"][0] | {"name": str(i) + "✈" * 150} for i in range(20)]}
    jobs = deliveries(Plan(**trip), datetime(2030, 1, 1, tzinfo=timezone.utc))
    parts = [j["body"] for j in jobs if j["channel"] == "sms" and j["due"].hour == 6]
    assert len(parts) > 1
    assert all(len(p.encode("utf-16-le")) <= 3000 for p in parts)
    assert sum(p.count("1515 Sul Ross") for p in parts) == 20


@pytest.mark.skipif(os.getenv("TRAVEL_TEST_ACCOUNTS") != "1", reason="needs migrated PostgreSQL")
def test_verified_channels_replacement_cancellation_and_worker(monkeypatch):
    out = []
    monkeypatch.setattr(reminders, "channels", lambda: {"sms": True, "email": True})
    monkeypatch.setattr(reminders, "send_sms", lambda phone, body: out.append((phone, body)))
    monkeypatch.setattr(
        reminders, "send_email", lambda email, subject, body: out.append((email, body))
    )
    client = TestClient(app)
    assert client.get(BASE).status_code == 401
    with engine.connect() as conn:
        tx = conn.begin()
        conn.execute(
            text(
                "CREATE TEMP TABLE activity_reminder (LIKE public.activity_reminder INCLUDING ALL) ON COMMIT DROP"
            )
        )
        ids = [uuid4(), uuid4()]
        for uid in ids:
            conn.execute(
                text("INSERT INTO traveler(id,email) VALUES (:id,:email)"),
                {"id": uid, "email": f"{uid}@example.org"},
            )
        user = {"id": ids[0]}

        def scoped():
            with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                yield db

        app.dependency_overrides[session] = scoped
        app.dependency_overrides[current] = lambda: user
        try:
            assert client.post(BASE, json=TRIP).status_code == 409
            phone = "+15550100101"
            challenge = client.post(BASE + "/phone", json={"phone": phone}).json()["challenge"]
            proof = {"challenge": challenge, "code": re.search(r"\d{6}", out.pop()[1])[0]}
            user["id"] = ids[1]
            assert client.post(BASE + "/verify", json=proof).status_code == 400
            user["id"] = ids[0]
            assert client.post(BASE + "/verify", json=proof).json()["last4"] == "0101"
            assert client.post(BASE + "/verify", json=proof).status_code == 400
            for _ in range(2):
                assert client.post(BASE, json=TRIP).json()["trips"][0]["sms"]
            assert conn.scalar(text("SELECT count(*) FROM activity_reminder")) == 10
            user["id"] = ids[1]
            assert not client.post(BASE + "/cancel", json={"trip_id": "houston"}).json()["trips"]
            user["id"] = ids[0]
            conn.execute(
                text("""UPDATE activity_reminder SET due_at=now(), retry_at=now()
                WHERE id IN (SELECT id FROM activity_reminder ORDER BY due_at LIMIT 2)""")
            )
            assert reminders.deliver_one(conn)
            assert reminders.deliver_one(conn)
            assert not reminders.deliver_one(conn)
            assert {r[0] for r in out} == {phone, f"{ids[0]}@example.org"}
            conn.execute(
                text(
                    "UPDATE activity_reminder SET due_at=now(), retry_at=now() WHERE channel='sms'"
                )
            )

            def fail(*args):
                raise HTTPException(503)

            monkeypatch.setattr(reminders, "send_sms", fail)
            assert reminders.deliver_one(conn)
            assert (
                conn.scalar(
                    text(
                        "SELECT count(*) FROM activity_reminder WHERE attempts=1 AND retry_at>now()"
                    )
                )
                == 1
            )
            assert not client.post(BASE + "/cancel", json={"trip_id": "houston"}).json()["trips"]
            assert not reminders.deliver_one(conn)
        finally:
            app.dependency_overrides.pop(session)
            app.dependency_overrides.pop(current)
            tx.rollback()
