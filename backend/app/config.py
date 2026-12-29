from typing import Self

from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict
from pydantic import PostgresDsn, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

RDS_CA_PATH = "/etc/ssl/certs/aws-rds.pem"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    database_url: PostgresDsn
    rds_endpoint: str | None = None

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

    @model_validator(mode="after")
    def validate_rds_connection(self) -> Self:
        if self.rds_endpoint is None:
            return self

        try:
            options = conninfo_to_dict(str(self.database_url))
        except ProgrammingError:
            raise ValueError("Invalid RDS connection parameters") from None

        if (
            not self.rds_endpoint
            or options.get("host") != self.rds_endpoint
            or options.get("user") != "desk_runtime"
            or options.get("sslmode") != "verify-full"
            or options.get("sslrootcert") != RDS_CA_PATH
            or options.get("gssencmode") != "disable"
            or "hostaddr" in options
            or "service" in options
        ):
            raise ValueError("RDS requires the runtime role, endpoint and verified TLS")
        return self


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError:
        raise RuntimeError(
            "Invalid configuration. Set DATABASE_URL to a PostgreSQL URL "
            "with one host, a user and a database. For RDS use desk_runtime, "
            "the RDS endpoint, sslmode=verify-full, the packaged RDS CA and gssencmode=disable."
        ) from None
