import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.config import Settings

router = APIRouter(prefix="/api/health")


@router.get("/live")
def live() -> JSONResponse:
    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})


@router.get("/ready")
def ready(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    # Migration readiness will be checked once migrations exist.
    try:
        with psycopg.connect(
            str(settings.database_url),
            connect_timeout=2,
            options="-c statement_timeout=2000",
            autocommit=True,
        ) as connection:
            connection.execute("SELECT 1")
    except psycopg.Error:
        return JSONResponse(
            {"status": "unavailable"},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})
