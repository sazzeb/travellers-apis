from typing import Literal

from pydantic import BaseModel, EmailStr, Field, SecretStr

AuthIntent = Literal["signup", "signin", "auto"]

class Email(BaseModel):
    email: EmailStr


class Password(Email):
    password: SecretStr = Field(min_length=1, max_length=256)


class Signup(Password):
    password: SecretStr = Field(min_length=12, max_length=256)
    display_name: str = Field(min_length=1, max_length=100)


class Proof(BaseModel):
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class EmailCode(BaseModel):
    challenge_id: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    code: str = Field(min_length=8, max_length=8, pattern=r"^[0-9]{8}$")


class Profile(BaseModel):
    display_name: str = Field(min_length=1, max_length=100)

class ProviderProof(BaseModel):
    nonce: str = Field(max_length=128)
    id_token: str = Field(max_length=16384)
