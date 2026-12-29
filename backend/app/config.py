from pydantic import PostgresDsn, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    database_url: PostgresDsn

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: PostgresDsn) -> PostgresDsn:
        if (
            value.scheme not in {"postgres", "postgresql"}
            or len(value.hosts()) != 1
            or not value.hosts()[0]["username"]
            or not (value.path or "").strip("/")
        ):
            raise ValueError("Expected a PostgreSQL URL with one host, a user and a database")
        return value


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError:
        raise RuntimeError(
            "Invalid configuration. Set DATABASE_URL to a PostgreSQL URL "
            "with one host, a user and a database."
        ) from None
