from fastapi import FastAPI

from app.api.health import router as health_router
from app.config import load_settings


def create_app() -> FastAPI:
    settings = load_settings()
    app = FastAPI(
        title="Enterprise Service Desk Agent",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    app.include_router(health_router)
    return app
