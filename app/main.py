from __future__ import annotations

import logging

from fastapi import FastAPI

from app.config import get_settings
from app.routes.health import router as health_router
from app.routes.media import router as media_router


def create_app() -> FastAPI:
    settings = get_settings()
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
    app = FastAPI(title=settings.app_name)
    app.include_router(health_router)
    app.include_router(media_router, prefix=settings.normalized_api_prefix)
    return app


app = create_app()
