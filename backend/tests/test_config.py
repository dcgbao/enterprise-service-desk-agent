import pytest
from pydantic import ValidationError

from app.config import RDS_CA_PATH, Settings
from app.db.initialize import InitSettings
from app.main import create_app


@pytest.mark.parametrize(
    "database_url",
    [None, "not-a-url-secret", "postgresql://user:secret@db", "postgresql://db/desk"],
)
def test_missing_or_invalid_configuration_fails_safely(monkeypatch, database_url):
    if database_url is None:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("DATABASE_URL", database_url)

    with pytest.raises(RuntimeError, match="Set DATABASE_URL") as error:
        create_app()

    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    ("user", "host", "options", "valid"),
    [
        ("desk_runtime", "db.example", "", True),
        ("desk_init", "db.example", "", False),
        ("desk_runtime", "other.example", "", False),
        ("desk_runtime", "db.example", "&sslmode=require", False),
        ("desk_runtime", "db.example", "&sslrootcert=system", False),
        ("desk_runtime", "db.example", "&hostaddr=192.0.2.1", False),
    ],
)
def test_rds_requires_verified_tls_and_runtime_credentials(monkeypatch, user, host, options, valid):
    monkeypatch.setenv("RDS_ENDPOINT", "db.example")
    monkeypatch.setenv(
        "DATABASE_URL",
        f"postgresql://{user}:sentinel@{host}/desk?"
        f"sslmode=verify-full&sslrootcert=/etc/ssl/certs/aws-rds.pem&gssencmode=disable{options}",
    )

    if valid:
        create_app()
    else:
        with pytest.raises(RuntimeError, match="sslmode=verify-full") as error:
            create_app()
        assert "sentinel" not in str(error.value)


@pytest.mark.parametrize("user", ["desk", "postgres", "desk_init"])
def test_api_rejects_owner_credentials_even_locally(user):
    with pytest.raises(ValidationError):
        Settings(database_url=f"postgresql://{user}:fixture@db/desk")


@pytest.mark.parametrize(
    "override",
    [
        {"pgpassword": "runtime-sentinel"},
        {"pguser": "desk_runtime"},
        {"pghost": "other.example"},
        {"pgport": 5433},
        {"pgdatabase": "other"},
        {"pgsslmode": "require"},
        {"pgsslrootcert": "system"},
        {"pggssencmode": "prefer"},
        {"runtime_database_url": "postgresql://desk_runtime:runtime-sentinel@db.example/desk"},
    ],
)
def test_initializer_requires_separate_credentials_and_verified_rds_tls(override):
    values = {
        "pghost": "db.example",
        "pgport": 5432,
        "pgdatabase": "desk",
        "pguser": "desk_init",
        "pgpassword": "owner-sentinel",
        "pgsslmode": "verify-full",
        "pgsslrootcert": RDS_CA_PATH,
        "pggssencmode": "disable",
        "runtime_database_url": (
            "postgresql://desk_runtime:runtime-sentinel@db.example/desk?"
            f"sslmode=verify-full&sslrootcert={RDS_CA_PATH}&gssencmode=disable"
        ),
    }
    valid = InitSettings(**values)
    assert "sentinel" not in repr(valid)
    assert "sentinel" not in repr(valid.runtime())
    with pytest.raises(ValidationError) as error:
        InitSettings(**(values | override))
    assert "sentinel" not in str(error.value)


@pytest.mark.parametrize(("value", "expected"), [("", 16), ("3", 3)])
def test_graph_steps_defaults_for_empty_environment(monkeypatch, value, expected):
    monkeypatch.setenv("DATABASE_URL", "postgresql://desk_runtime:fixture@db/desk")
    monkeypatch.setenv("GRAPH_STEPS", value)
    assert create_app().state.settings.graph_steps == expected


@pytest.mark.parametrize("value", ["0", "17", "graph-input-sentinel"])
def test_invalid_graph_steps_has_sanitized_diagnostic(monkeypatch, value):
    monkeypatch.setenv("DATABASE_URL", "postgresql://desk_runtime:fixture@db/desk")
    monkeypatch.setenv("GRAPH_STEPS", value)
    with pytest.raises(RuntimeError, match="GRAPH_STEPS must be an integer from 1 to 16") as exc:
        create_app()
    assert "fixture" not in str(exc.value)
    assert "graph-input-sentinel" not in str(exc.value)


def test_empty_graph_steps_does_not_ignore_invalid_origin(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://desk_runtime:fixture@db/desk")
    monkeypatch.setenv("GRAPH_STEPS", "")
    monkeypatch.setenv("BROWSER_ORIGIN", "http://origin-sentinel.invalid")
    with pytest.raises(RuntimeError, match="BROWSER_ORIGIN must be") as exc:
        create_app()
    assert "origin-sentinel" not in str(exc.value)


def test_unset_browser_origin_is_allowed_but_empty_is_rejected(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://desk_runtime:fixture@db/desk")
    monkeypatch.delenv("BROWSER_ORIGIN", raising=False)
    assert create_app().state.settings.browser_origin is None

    monkeypatch.setenv("BROWSER_ORIGIN", "")
    with pytest.raises(RuntimeError, match="BROWSER_ORIGIN must be"):
        create_app()


def test_demo_http_origin_requires_explicit_opt_in_and_alb_hostname(monkeypatch):
    alb_origin = "http://desk-demo-123456.ap-northeast-2.elb.amazonaws.com"
    rds_url = (
        "postgresql://desk_runtime:fixture@demo.ap-northeast-2.rds.amazonaws.com:5432/desk?"
        f"sslmode=verify-full&sslrootcert={RDS_CA_PATH}&gssencmode=disable"
    )
    monkeypatch.setenv("RDS_ENDPOINT", "demo.ap-northeast-2.rds.amazonaws.com")
    monkeypatch.setenv("DATABASE_URL", rds_url)
    monkeypatch.setenv("BROWSER_ORIGIN", alb_origin)

    # Default (opt-in disabled) must reject ALB HTTP origin.
    monkeypatch.delenv("ALLOW_DEMO_HTTP_ORIGIN", raising=False)
    with pytest.raises(RuntimeError, match="BROWSER_ORIGIN must be"):
        create_app()

    # Explicit opt-in allows canonical port-80 AWS ALB HTTP origin (including mixed-case ALB DNS).
    monkeypatch.setenv("ALLOW_DEMO_HTTP_ORIGIN", "true")
    monkeypatch.setenv("BROWSER_ORIGIN", "http://desk-d-LoadB-MixedCase-123456.ap-northeast-2.elb.amazonaws.com")
    app = create_app()
    assert app.state.settings.browser_origin == "http://desk-d-loadb-mixedcase-123456.ap-northeast-2.elb.amazonaws.com"
    assert app.state.settings.secure_cookie is False
    assert app.state.settings.cookie_name == "desk_session"

    # Non-ALB HTTP host and non-80 ALB HTTP port remain rejected even when opt-in is enabled.
    for bad_origin in (
        "http://example.com",
        "http://desk-demo-123456.ap-northeast-2.elb.amazonaws.com:8080",
    ):
        monkeypatch.setenv("BROWSER_ORIGIN", bad_origin)
        with pytest.raises(RuntimeError, match="BROWSER_ORIGIN must be"):
            create_app()

    # HTTPS origin keeps secure __Host- cookie semantics.
    monkeypatch.setenv("BROWSER_ORIGIN", "https://desk.example.com")
    https_app = create_app()
    assert https_app.state.settings.secure_cookie is True
    assert https_app.state.settings.cookie_name == "__Host-desk_session"
