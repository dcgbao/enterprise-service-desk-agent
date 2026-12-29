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
