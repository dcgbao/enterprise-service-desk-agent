from decimal import Decimal
from typing import Annotated, Literal, Self

from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict
from pydantic import (
    Field,
    HttpUrl,
    PostgresDsn,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

RDS_CA_PATH = "/etc/ssl/certs/aws-rds.pem"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    database_url: PostgresDsn = Field(repr=False)
    rds_endpoint: str | None = None
    # Health-only deployments can start without exposing authentication routes.
    browser_origin: str | None = None
    # Explicit opt-in for temporary domain-free ALB HTTP demos only.
    allow_demo_http_origin: bool = False
    graph_steps: int = Field(default=16, ge=1, le=16)

    @field_validator("graph_steps", mode="before")
    @classmethod
    def default_graph_steps(cls, value):
        return cls.model_fields["graph_steps"].default if value == "" else value

    @model_validator(mode="after")
    def validate_browser_origin_policy(self) -> Self:
        if self.browser_origin is None:
            return self
        url = HttpUrl(self.browser_origin)
        # Canonicalize mixed-case DNS hostnames (such as AWS ALB DNS outputs) to lowercase.
        canonical = str(url).rstrip("/")
        if (
            canonical != self.browser_origin.lower()
            or url.path != "/"
            or url.username is not None
            or url.password is not None
            or url.query is not None
            or url.fragment is not None
            or not url.port
        ):
            raise ValueError("Expected a canonical HTTPS origin or local loopback HTTP origin")
        if url.scheme == "http":
            host = (url.host or "").lower()
            is_loopback = host in {"127.0.0.1", "localhost", "[::1]"} and self.rds_endpoint is None
            is_demo_alb = (
                self.allow_demo_http_origin
                and host.endswith(".elb.amazonaws.com")
                and url.port == 80
            )
            if not (is_loopback or is_demo_alb):
                raise ValueError(
                    "Expected a canonical HTTPS origin, local loopback HTTP origin, "
                    "or an ALB HTTP origin with ALLOW_DEMO_HTTP_ORIGIN=true"
                )
        self.browser_origin = canonical
        return self

    @field_validator("browser_origin")
    @classmethod
    def reject_empty_browser_origin(cls, value: str | None) -> str | None:
        if value == "":
            raise ValueError("BROWSER_ORIGIN must be omitted or set to a valid origin")
        return value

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
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False)
        locations = {error["loc"] for error in errors}
        origin_error = any("origin" in error.get("msg", "").lower() for error in errors)
        hints = []
        if ("database_url",) in locations or (() in locations and not origin_error):
            hints.append(
                "Set DATABASE_URL to a PostgreSQL URL with one host, desk_runtime credentials "
                "and a database. For RDS use the RDS endpoint, sslmode=verify-full, "
                "the packaged RDS CA and gssencmode=disable."
            )
        if ("browser_origin",) in locations or origin_error:
            hints.append(
                "BROWSER_ORIGIN must be one HTTPS origin, a local loopback HTTP origin, "
                "or an AWS ALB HTTP origin when ALLOW_DEMO_HTTP_ORIGIN=true."
            )
        if ("graph_steps",) in locations:
            hints.append("GRAPH_STEPS must be an integer from 1 to 16. The default is 16.")
        raise RuntimeError("Invalid configuration. " + " ".join(hints)) from None
    except SettingsError:
        raise RuntimeError("Unable to load application configuration.") from None


OPENAI_ENDPOINT = "https://api.openai.com/v1"
PositiveDecimal = Annotated[Decimal, Field(gt=0, max_digits=20, decimal_places=10)]


class ModelSettings(BaseSettings):
    """Load separately so provider configuration never gates deterministic routes."""

    model_config = SettingsConfigDict(hide_input_in_errors=True, frozen=True, env_ignore_empty=True)

    openai_api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    chat_model: Literal["gpt-5.4-mini-2026-03-17"] = "gpt-5.4-mini-2026-03-17"
    embedding_model: Literal["text-embedding-3-small"] = "text-embedding-3-small"
    embedding_dimensions: int = Field(default=1536, ge=1536, le=1536)
    structured_method: Literal["json_schema"] = "json_schema"
    intake_prompt_version: Literal["intake-v1"] = "intake-v1"
    grounding_prompt_version: Literal["grounding-v1"] = "grounding-v1"

    message_chars: int = Field(default=4000, gt=0, le=4000)
    model_input_tokens: int = Field(default=6000, gt=0, le=6000)
    chat_output_tokens: int = Field(default=1200, gt=0, le=1200)
    provider_attempts: int = Field(default=12, gt=0, le=12)
    provider_retries: int = Field(default=1, ge=0, le=1)
    provider_timeout_seconds: float = Field(default=12, gt=0, le=12)
    turn_seconds: float = Field(default=45, gt=0, le=45)
    user_attempts_per_minute: int = Field(default=24, gt=0, le=24)

    # USD per million tokens. Unknown prices and zero spending permission block calls.
    chat_input_rate: PositiveDecimal | None = None
    chat_output_rate: PositiveDecimal | None = None
    embedding_input_rate: PositiveDecimal | None = None
    daily_model_budget: PositiveDecimal | None = None

    def chat(self, timeout: float, http_client):
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=self.chat_model,
            api_key=self.openai_api_key,
            base_url=OPENAI_ENDPOINT,
            openai_proxy=None,
            max_retries=0,
            timeout=timeout,
            max_completion_tokens=self.chat_output_tokens,
            reasoning_effort="none",
            use_responses_api=False,
            store=False,
            cache=False,
            disable_streaming=True,
            verbose=False,
            http_client=http_client,
        )

    def embeddings(self, timeout: float, http_client):
        from langchain_openai import OpenAIEmbeddings

        return OpenAIEmbeddings(
            model=self.embedding_model,
            dimensions=self.embedding_dimensions,
            api_key=self.openai_api_key,
            base_url=OPENAI_ENDPOINT,
            openai_proxy=None,
            max_retries=0,
            timeout=timeout,
            check_embedding_ctx_length=False,
            http_client=http_client,
        )


def load_model_settings() -> ModelSettings | None:
    """Disable model work on configuration failure. Never surface settings exceptions."""
    try:
        settings = ModelSettings()
    except (SettingsError, OSError, ValueError, RuntimeError):
        return None
    key = settings.openai_api_key
    if not key or any(not 33 <= ord(ch) <= 126 for ch in key.get_secret_value()):
        return None
    return settings
