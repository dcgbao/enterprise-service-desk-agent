import os
import secrets
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

from app.db.initialize import InitSettings


@contextmanager
def disposable_postgres():
    dockerfile = Path(__file__).resolve().parents[2] / "docker/postgres.Dockerfile"
    image = dockerfile.read_text().split()[1]
    owner_password = secrets.token_hex(24)
    runtime_password = secrets.token_hex(24)
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--detach",
            "--rm",
            "--platform",
            "linux/amd64",
            "--publish",
            "127.0.0.1::5432",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "--env",
            "POSTGRES_USER=desk",
            "--env",
            "POSTGRES_PASSWORD",
            image,
        ],
        env={**os.environ, "POSTGRES_PASSWORD": owner_password},
        text=True,
    ).strip()
    try:
        address = subprocess.check_output(
            ["docker", "port", container, "5432/tcp"], text=True
        ).strip()
        settings = InitSettings(
            pghost="127.0.0.1",
            pgport=int(address.split(":")[-1]),
            pgdatabase="desk",
            pguser="desk",
            pgpassword=owner_password,
            pgsslmode="disable",
            runtime_database_url=f"postgresql://desk_runtime:{runtime_password}@{address}/desk",
        )
        for _ in range(60):
            try:
                with settings.connect():
                    break
            except psycopg.OperationalError:
                time.sleep(0.5)
        else:
            pytest.fail("Disposable PostgreSQL did not start")
        yield settings
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)
