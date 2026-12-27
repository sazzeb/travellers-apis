"""Invitation permissions and shared trip contribution contracts."""

from datetime import date, time
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

Permission = Literal[
    "itinerary",
    "stay",
    "saved",
    "balances",
    "suggest",
    "search",
    "activity",
    "save",
    "fund",
    "manage",
]


Label = Annotated[str, Field(min_length=1, max_length=200)]


ALL = frozenset(get_args(Permission))


class Payload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class Access(Payload):
    permissions: set[Permission]

    @model_validator(mode="after")
    def dependencies(self):
        for action, view in [("manage", "balances"), ("save", "saved"), ("activity", "itinerary")]:
            if action in self.permissions and view not in self.permissions:
                raise ValueError("Missing visibility permission")
        return self


class Stop(Payload):
    name: Label
    info: str = Field(max_length=60)


class Day(Payload):
    date: date
    stops: list[Stop] = Field(max_length=100)


class Invitation(Access):
    email: EmailStr
    name: str = Field(min_length=1, max_length=70, pattern=r"^[^\r\n<>@:/]+$")
    destination: str = Field(min_length=1, max_length=150, pattern=r"^[^\r\n<>@:/]+$")
    trip: str = Field(min_length=1, max_length=300)
    start: date | None = None
    end: date | None = None
    stay: Label | None = None
    itinerary: list[Day] = Field(default_factory=list, max_length=62)


class Decision(Payload):
    id: UUID
    action: Literal["accept", "reject", "approve", "revoke", "edit"]
    access: Access | None = None


class Entry(Payload):
    kind: Literal["suggest", "search", "save", "activity"]
    title: Label
    destination: Label | None = None
    day: date | None = None
    at: time | None = None


class Deposit(Payload):
    kind: Literal["fund"]
    amount: int = Field(strict=True, ge=1, le=500000)
    request_id: UUID


class Release(Payload):
    kind: Literal["release"]
    allocation: UUID


class Contribution(Payload):
    id: UUID
    entry: Entry | Deposit | Release = Field(discriminator="kind")
