from typing import Self

from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, HttpUrl, PostgresDsn, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

RDS_CA_PATH = "/etc/ssl/certs/aws-rds.pem"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    database_url: PostgresDsn = Field(repr=False)
    rds_endpoint: str | None = None
    # Health-only deployments can start without exposing authentication routes.
    browser_origin: str | None = None

    @model_validator(mode="after")
    def validate_browser_origin(self) -> Self:
        if self.browser_origin is None:
            return self
        url = HttpUrl(self.browser_origin)
        if (
            str(url) != self.browser_origin + "/"
            or url.path != "/"
            or url.username is not None
            or url.password is not None
            or url.query is not None
            or url.fragment is not None
            or not url.port
            or (
                url.scheme == "http"
                and (
                    self.rds_endpoint is not None
                    or url.host not in {"127.0.0.1", "localhost", "[::1]"}
                )
            )
        ):
            raise ValueError("Expected a canonical HTTPS origin or local loopback HTTP origin")
        return self

    @property
    def secure_cookie(self) -> bool:
        return bool(self.browser_origin and self.browser_origin.startswith("https://"))

    @property
    def cookie_name(self) -> str:
        return "__Host-desk_session" if self.secure_cookie else "desk_session"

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
        try:
            options = conninfo_to_dict(str(self.database_url))
        except ProgrammingError:
            raise ValueError("Invalid connection parameters") from None

        if (
            options.get("user") != "desk_runtime"
            or not options.get("password")
            or not options.get("host")
            or "," in options["host"]
            or not options.get("port", "5432").isdecimal()
            or not 1 <= int(options.get("port", "5432")) <= 65535
            or not options.get("dbname")
            or set(options)
            - {
                "user",
                "password",
                "host",
                "port",
                "dbname",
                "sslmode",
                "sslrootcert",
                "gssencmode",
            }
        ):
            raise ValueError("Expected the runtime database login")
        if self.rds_endpoint is None and ".rds." not in options["host"].lower():
            return self

        if (
            not self.rds_endpoint
            or options.get("host") != self.rds_endpoint
            or options.get("sslmode") != "verify-full"
            or options.get("sslrootcert") != RDS_CA_PATH
            or options.get("gssencmode") != "disable"
        ):
            raise ValueError("RDS requires the runtime role, endpoint and verified TLS")
        return self


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError:
        raise RuntimeError(
            "Invalid configuration. Set DATABASE_URL to a PostgreSQL URL "
            "with one host, desk_runtime credentials and a database. For RDS use "
            "the RDS endpoint, sslmode=verify-full, the packaged RDS CA and gssencmode=disable. "
            "BROWSER_ORIGIN must be one HTTPS origin or local loopback HTTP origin."
        ) from None
