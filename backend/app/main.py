"""FastAPI app. Run from backend/:

    uvicorn app.main:app --host 127.0.0.1 --port 8000
"""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import ConfigError, Settings, load_email_providers, load_regions
from app.db import DATA_DIR, run_migrations
from app.errors import UnhandledErrorMiddleware, register_error_handlers
from app.routers import health
from app.security import ALLOWED_ORIGIN, LocalOnlyMiddleware

# Local only. Never 0.0.0.0: the app has no login.
HOST = "127.0.0.1"
PORT = 8000

logger = logging.getLogger("app")


def configure_logging(app_name: str) -> None:
    handler = logging.StreamHandler()
    prefix = app_name.replace("%", "%%")
    handler.setFormatter(logging.Formatter(f"{prefix} %(levelname)s %(name)s: %(message)s"))
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False


def create_app(settings: Settings | None = None, data_dir: Path = DATA_DIR) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings.app_name)
        if not settings.sender_name.strip():
            raise ConfigError(
                "SENDER_NAME is missing or empty. Set it in backend/.env "
                "(see .env.example): it is the name recipients see."
            )
        regions = load_regions()
        if settings.default_region not in regions:
            raise ConfigError(
                f"DEFAULT_REGION={settings.default_region!r} is not in regions.yaml "
                f"(available: {', '.join(regions)})"
            )
        app.state.regions = regions
        app.state.free_email_domains = load_email_providers()
        app.state.db_path = data_dir / "app.db"
        version = run_migrations(app.state.db_path)
        logger.info("Started; database schema version %s", version)
        yield

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.state.settings = settings
    # The last middleware added runs first: LocalOnly, then CORS, then this one.
    app.add_middleware(UnhandledErrorMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[ALLOWED_ORIGIN],
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type"],
        allow_credentials=False,
    )
    app.add_middleware(LocalOnlyMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    return app


app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)
