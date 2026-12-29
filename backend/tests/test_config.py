import pytest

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
