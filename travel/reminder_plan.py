"""Turn local itinerary times into independent UTC delivery jobs."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Name = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=220, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]
Clock = Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d(?: \(\+1d\))?$")]


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    day: date
    start: Clock | None = None
    end: Clock | None = None
    name: Name
    address: Name
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)

    def local_start(self):
        if not self.start:
            return None
        return datetime.combine(self.day, time.fromisoformat(self.start[:5])) + timedelta(
            days=int(self.start.endswith("(+1d)"))
        )

    def directions(self):
        dest = (
            f"{self.lat},{self.lon}"
            if self.lat is not None and self.lon is not None
            else self.address
        )
        return "https://www.google.com/maps/dir/?api=1&destination=" + quote(dest, safe=",")

    def line(self):
        hours = self.start[:5] if self.start else "Flexible"
        if self.end:
            hours += "-" + self.end[:5]
        return f"{hours} | {self.name} | {self.address}"


class TripKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trip_id: Name


class Plan(TripKey):
    title: Name
    zone: str = Field(min_length=1, max_length=100)
    email: bool
    sms: bool
    events: list[Event] = Field(min_length=1, max_length=750)

    @field_validator("zone")
    @classmethod
    def valid_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Invalid time zone") from None
        return value


def sms_parts(lines):
    # Keep whole activities together, including non-BMP names and long map links.
    part = ""
    for line in lines:
        if len((part + "\n" + line).encode("utf-16-le")) > 3000:
            if part:
                yield part
            part = ""
        while len(line.encode("utf-16-le")) > 3000:
            yield line[:740]
            line = line[740:]
        part = (part + "\n" + line).strip()
    if part:
        yield part


def deliveries(plan: Plan, now: datetime):
    zone = ZoneInfo(plan.zone)
    days = defaultdict(list)
    jobs = []

    def queue(due, subject, lines):
        if due <= now:
            return
        if plan.email:
            jobs.append(dict(channel="email", due=due, subject=subject, body="\n".join(lines)))
        if plan.sms:
            for part in sms_parts(lines):
                jobs.append(dict(channel="sms", due=due, subject=subject, body=part))

    for event in plan.events:
        local = event.local_start()
        day = local.date() if local else event.day
        days[day].append(event)
        if not local:
            continue
        # Subtract elapsed minutes in UTC, not wall-clock hours across a DST transition.
        start = local.replace(tzinfo=zone).astimezone(timezone.utc)
        for lead in (60, 15):
            subject = f"TravelWise: {event.name} in {lead} minutes"
            queue(
                start - timedelta(minutes=lead),
                subject,
                [
                    subject,
                    f"{day:%a, %b %d} ({plan.zone})",
                    event.line(),
                    "Directions: " + event.directions(),
                ],
            )

    for day, events in days.items():
        due = datetime.combine(day, time(0, 15), zone).astimezone(timezone.utc)
        subject = f"TravelWise: your activities for {day:%a, %b %d}"
        events.sort(key=lambda e: e.start[:5] if e.start else "99:99")
        queue(
            due,
            subject,
            [subject, f"{plan.title} ({plan.zone})", *(event.line() for event in events)],
        )
    return sorted(jobs, key=lambda job: job["due"])
