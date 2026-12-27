"""Traveler and operator conversation request contracts."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message_id: UUID
    body: str = Field(min_length=1, max_length=2000, pattern=r"^[^\x00]*$")


class NewRequest(Message):
    topic: Literal["trips", "payments", "esim", "sharing", "account", "other"]
    subject: str = Field(min_length=3, max_length=100, pattern=r"^[^\x00\r\n]*$")


class Reply(Message):
    request_id: UUID


class Resolve(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
