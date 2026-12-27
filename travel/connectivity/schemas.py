"""eSIM plan, profile and usage request contracts."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Route(Payload):
    countries: set[str] = Field(min_length=1, max_length=260)
    days: int = Field(ge=1, le=365, strict=True)
    voice: bool = False
    sms: bool = False
    test: bool = Field(False, strict=True)


class Choice(Route):
    code: str = Field(min_length=1, max_length=200)
    profile: UUID | None = None


class Target(Payload):
    id: UUID


class Coverage(Payload):
    code: str = Field(min_length=1, max_length=200)


class Switch(Target):
    suspend: bool = Field(strict=True)


class Media(Target):
    audio: int = Field(ge=0, le=1_000_000_000, strict=True)
    video: int = Field(ge=0, le=1_000_000_000, strict=True)
