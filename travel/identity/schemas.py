from typing import Literal

import phonenumbers
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr, field_validator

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


class DisplayTheme(BaseModel):
    dark: bool = Field(strict=True)


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str = Field(min_length=1, max_length=100)
    phone: str | None = Field(None, max_length=40)
    photo: str | None = Field(None, min_length=1, max_length=350_000)

    @field_validator("phone")
    @classmethod
    def international_phone(cls, value):
        if not value:
            return None
        if not value.startswith("+") or not all(c in "+0123456789 ()-." for c in value):
            raise ValueError("Include the country code")
        try:
            number = phonenumbers.parse(value, None)
        except phonenumbers.NumberParseException:
            raise ValueError("Invalid phone number") from None
        formatted = phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
        if not phonenumbers.is_valid_number(number) or len(formatted) > 16:
            raise ValueError("Invalid phone number")
        return formatted


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: SecretStr | None = Field(None, max_length=256)
    new_password: SecretStr = Field(min_length=12, max_length=256)


class ProviderProof(BaseModel):
    nonce: str = Field(max_length=128)
    id_token: str = Field(max_length=16384)
