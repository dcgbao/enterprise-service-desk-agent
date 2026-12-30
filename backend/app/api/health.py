import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(prefix="/api/health")


@router.get("/live")
def live() -> JSONResponse:
    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})


@router.get("/ready")
def ready(request: Request) -> JSONResponse:
    try:
        available = request.app.state.database.ready()
    except (psycopg.Error, SQLAlchemyError):
        available = False
    if not available:
        return JSONResponse(
            {"status": "unavailable"},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})
