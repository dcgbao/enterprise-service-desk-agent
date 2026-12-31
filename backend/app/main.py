import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.ai.adapter import ModelAdapter
from app.ai.intake import Intake
from app.api.approvals import router as approvals_router
from app.api.auth import router as auth_router
from app.api.conversations import router as conversations_router
from app.api.health import router as health_router
from app.api.kb import router as kb_router
from app.api.support_actions import router as support_actions_router
from app.api.tickets import router as tickets_router
from app.config import load_model_settings, load_settings
from app.db.connections import Database
from app.services.authorization import Conflict, Inaccessible
from app.services.credentials import LoginThrottle, dummy_hash
from app.services.intake import InvalidInput
from app.services.recovery import ApprovalRecovery

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    settings = load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.browser_origin:
            dummy_hash()
        with Database(settings) as database:
            app.state.database = database
            if not settings.browser_origin:
                yield
                return
            app.state.intake = Intake(
                database, ModelAdapter(database.engine, load_model_settings()), settings.graph_steps
            )
            app.state.recovery = ApprovalRecovery(database)
            async with app.state.recovery.running():
                yield

    app = FastAPI(
        lifespan=lifespan,
        title="Enterprise Service Desk Agent",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    app.include_router(health_router)
    if settings.browser_origin:
        app.state.login_throttle = LoginThrottle()
        app.include_router(auth_router)
        app.include_router(kb_router)
        app.include_router(conversations_router)
        app.include_router(tickets_router)
        app.include_router(approvals_router)
        app.include_router(support_actions_router)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        # The default error body can include raw submitted credentials.
        return JSONResponse({"detail": "Invalid request"}, status_code=422)

    @app.exception_handler(InvalidInput)
    async def invalid_domain_input(request: Request, exc: InvalidInput):
        return JSONResponse({"detail": exc.detail}, status_code=422)

    @app.exception_handler(Inaccessible)
    async def inaccessible(request: Request, exc: Inaccessible):
        return JSONResponse({"detail": "Not found"}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(request: Request, exc: Conflict):
        return JSONResponse({"detail": "Conflicting state"}, status_code=409)

    @app.middleware("http")
    async def browser_security(request: Request, call_next):
        if request.method == "GET" and request.scope["path"] in {
            "/api/health/live",
            "/api/health/ready",
        }:
            return await call_next(request)
        started = monotonic()
        correlation_id = uuid4()
        request.state.correlation_id = correlation_id
        error_class = None
        origins = request.headers.getlist("origin")
        write = request.method not in {"GET", "HEAD", "OPTIONS"}
        if (write or origins) and origins != [settings.browser_origin]:
            response = JSONResponse({"detail": "Invalid origin"}, status_code=403)
            reason = "origin"
        else:
            try:
                response = await call_next(request)
            except (SQLAlchemyError, psycopg.Error) as exc:
                # Never serialize exception text, parameters or connection details.
                error_class = type(exc).__name__
                response = JSONResponse({"detail": "Service unavailable"}, status_code=503)
            reason = {
                401: "authentication",
                403: "csrf" if getattr(request.state, "csrf_rejected", False) else "forbidden",
                404: "inaccessible",
                409: "conflict",
                422: "validation",
                429: "throttled",
                503: "unavailable",
            }.get(response.status_code)
        response.headers["Cache-Control"] = "no-store"
        if reason:
            logger.warning(
                json.dumps(
                    {
                        "timestamp": datetime.now(UTC).isoformat(),
                        "correlation_id": str(correlation_id),
                        "route": getattr(request.scope.get("route"), "path", None),
                        "actor_id": str(request.state.actor_id)
                        if hasattr(request.state, "actor_id")
                        else None,
                        "duration_ms": round(1000 * (monotonic() - started)),
                        "status": response.status_code,
                        "reason": reason,
                        "error_class": error_class,
                    }
                )
            )
        return response

    return app
