from pathlib import Path
from typing import Literal

from pydantic import (
    AliasChoices,
    AnyHttpUrl,
    Field,
    HttpUrl,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatasetSettings(BaseSettings):
    skyscanner_api_key: SecretStr | None = None
    search_data_dir: Path = Path("data/search")
    foursquare_access_token: SecretStr | None = None
    foursquare_places_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("foursquare_places_api_key", "foursqauere_api_key"),
    )
    foursquare_places_profile: Literal["pro", "premium"] = "premium"
    ticketmaster_api_key: SecretStr | None = None
    ticketmaster_inventory_api_key: SecretStr | None = None
    open_meteo_api_key: SecretStr | None = None
    dataset_raw_dir: Path = Path("data/raw")
    dataset_features_dir: Path = Path("data/features")
    dataset_manifest: Path = Path("data/manifest.json")
    dataset_store: Path = Path("data/recommendations.duckdb")
    unesco_input: str = "unesco/list.json"
    wikidata_input: str = "wikidata/**/*.bz2"
    open_meteo_input: str = "open_meteo/**/*.nc"
    foursquare_input: str = "foursquare/places/**/*.parquet"
    overture_input: str = "overture/**/theme=places/type=place/**/*.parquet"
    openstreetmap_input: str = "openstreetmap/**/*.osm.pbf"
    ticketmaster_input: str = "ticketmaster/**/*.json.gz"


class IdentitySettings(BaseSettings):
    signup_app_url: str = "http://10.0.2.2:8000/signup/open"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_security: Literal["ssl", "starttls", "plain"] | None = None
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: SecretStr | None = None
    twilio_from: str | None = None
    google_client_ids: list[str] = []
    apple_client_ids: list[str] = []
    passkey_rp_id: str = "localhost"
    passkey_origins: list[str] = ["http://localhost:3000"]

    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: HttpUrl | None = None

    @model_validator(mode="after")
    def check_identity(self):
        values = (self.oidc_issuer, self.oidc_audience, self.oidc_jwks_url)
        if any(values) and not all(values):
            raise ValueError("Configure issuer, audience and JWKS URL together")
        if self.oidc_jwks_url and self.oidc_jwks_url.scheme != "https":
            raise ValueError("JWKS requires HTTPS")
        return self


class TravelWiseSettings(DatasetSettings, IdentitySettings):
    weekly_cleanup_token: SecretStr | None = None
    esim_go_api_key: SecretStr | None = None
    esim_go_sales_enabled: bool = False
    booking_mode: Literal["off", "test", "live"] = "off"
    booking_app_url: AnyHttpUrl = AnyHttpUrl("http://localhost:3000")
    stripe_secret_key: SecretStr | None = None
    stripe_webhook_secret: SecretStr | None = None
    booking_supplier_url: AnyHttpUrl | None = None
    booking_supplier_token: SecretStr | None = None

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env", extra="ignore"
    )

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        # Local IDE launches can inherit stale SMTP credentials from the shell.
        def local_smtp():
            values = dotenv_settings()
            if str(values.get("local_smtp_from_file", "")).lower() != "true":
                return {}
            return {key: value for key, value in values.items() if key.startswith("smtp_")}

        return init_settings, local_smtp, env_settings, dotenv_settings, file_secret_settings

    database_url: PostgresDsn = "postgresql+psycopg://travel@127.0.0.1:5432/travel"
    redis_url: RedisDsn = "redis://127.0.0.1:6379/0"
    broker_url: RedisDsn = "redis://127.0.0.1:6379/1"
    cors_origins: list[AnyHttpUrl] = ["http://localhost:3000", "http://127.0.0.1:3000"]


settings = TravelWiseSettings()
