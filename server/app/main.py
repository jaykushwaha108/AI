from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .auth import api_auth_middleware
from .db import close_db, init_db
from .logging_cfg import get_logger, setup_logging
from .routes import api as api_routes
from .routes import ws as ws_routes
from .services.llm import close_llm_client
from .utils.async_compat import run_in_thread

setup_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Jarvis AI Server...")
    await run_in_thread(init_db)
    yield
    logger.info("Shutting down Jarvis AI Server...")
    await close_llm_client()
    close_db()


def create_app() -> FastAPI:
    application = FastAPI(title="Jarvis AI Server", lifespan=lifespan)
    application.middleware("http")(api_auth_middleware)
    application.include_router(api_routes.router)
    application.include_router(ws_routes.router)
    return application


app = create_app()
