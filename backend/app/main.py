from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.health import router as health_router
from app.config import load_settings
from app.db.connections import Database


def create_app() -> FastAPI:
    settings = load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with Database(settings) as database:
            app.state.database = database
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
    return app
