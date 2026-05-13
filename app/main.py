from __future__ import annotations

from fastapi import FastAPI

from app.config import get_settings
from app.logging_config import configure_logging
from app.routes.health import router as health_router
from app.routes.media import router as media_router


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(
        settings.log_level,
        runtime_level_path=settings.runtime_log_level_path,
        watch=settings.app_env != "test",
        poll_seconds=settings.runtime_log_level_poll_seconds,
    )
    app = FastAPI(title=settings.app_name)
    app.include_router(health_router)
    app.include_router(media_router, prefix=settings.normalized_api_prefix)
    return app


app = create_app()
