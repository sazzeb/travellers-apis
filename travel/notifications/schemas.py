"""Phone verification contracts for activity reminders."""

from pydantic import BaseModel, Field


class Phone(BaseModel):
    phone: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$")


class Verification(BaseModel):
    challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    code: str = Field(pattern=r"^[0-9]{6}$")
